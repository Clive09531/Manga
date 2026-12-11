from __future__ import annotations

import hashlib
import io
import re
import threading
import zipfile
from collections import OrderedDict
from pathlib import Path
from typing import Any, Literal

import pymupdf
from PIL import Image

from backend.bubble_detector import detect_bubble_regions

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
ARCHIVE_EXTENSIONS = {".cbz", ".zip"}


def natural_sort_key(text: str) -> list[int | str]:
    """Sort strings containing numbers naturally (e.g. page_2 before page_10)."""
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", text)]


def compute_book_hash(source: Path) -> str:
    """Compute a fast, deterministic SHA-256 hash identifying a local manga file or folder."""
    h = hashlib.sha256()
    resolved = source.resolve()
    if resolved.is_dir():
        files = _list_folder_images(resolved)
        h.update(b"dir:")
        for p in files:
            st = p.stat()
            rel = p.relative_to(resolved).as_posix()
            h.update(f"{rel}:{st.st_size}:{int(st.st_mtime)}\n".encode("utf-8"))
        return h.hexdigest()[:32]

    st = resolved.stat()
    file_size = st.st_size
    h.update(f"file:{file_size}:".encode("utf-8"))
    with resolved.open("rb") as f:
        if file_size <= 50 * 1024 * 1024:
            while chunk := f.read(1024 * 1024):
                h.update(chunk)
        else:
            # Large file: sample start, middle, and end 1MB chunks
            h.update(f.read(1024 * 1024))
            f.seek(file_size // 2)
            h.update(f.read(1024 * 1024))
            f.seek(max(0, file_size - 1024 * 1024))
            h.update(f.read(1024 * 1024))
    return h.hexdigest()[:32]


def _list_folder_images(folder: Path) -> list[Path]:
    images: list[Path] = []
    for p in folder.iterdir():
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in IMAGE_EXTENSIONS:
            images.append(p)
    images.sort(key=lambda p: natural_sort_key(p.name))
    return images


class MangaDocument:
    """Unified thread-safe reader for PDF, CBZ/ZIP, and image folders."""

    def __init__(self, source_path: str | Path) -> None:
        self.source_path = Path(source_path).expanduser().resolve()
        if not self.source_path.exists():
            raise FileNotFoundError(f"找不到指定的檔案或資料夾：{self.source_path}")

        self._lock = threading.RLock()
        self._cache: OrderedDict[tuple[int, int, int], tuple[bytes, int, int]] = OrderedDict()
        self._cache_limit = 16

        self.source_type: Literal["pdf", "cbz", "folder"]
        self.title: str
        self._pdf_doc: pymupdf.Document | None = None
        self._zip_file: zipfile.ZipFile | None = None
        self._zip_entries: list[str] = []
        self._folder_images: list[Path] = []

        if self.source_path.is_dir():
            self.source_type = "folder"
            self.title = self.source_path.name
            self._folder_images = _list_folder_images(self.source_path)
            if not self._folder_images:
                raise ValueError(f"資料夾內找不到任何圖片檔案：{self.source_path}")
            self.page_count = len(self._folder_images)
        elif self.source_path.suffix.lower() == ".pdf":
            self.source_type = "pdf"
            self.title = self.source_path.stem
            self._pdf_doc = pymupdf.open(str(self.source_path))
            self.page_count = len(self._pdf_doc)
            if self.page_count == 0:
                raise ValueError("PDF 檔案沒有任何頁面。")
        elif self.source_path.suffix.lower() in ARCHIVE_EXTENSIONS:
            self.source_type = "cbz"
            self.title = self.source_path.stem
            self._zip_file = zipfile.ZipFile(str(self.source_path), "r")
            entries: list[str] = []
            for info in self._zip_file.infolist():
                if info.is_dir():
                    continue
                name = info.filename
                parts = Path(name).parts
                if any(part == "__MACOSX" or part.startswith(".") for part in parts):
                    continue
                if Path(name).suffix.lower() in IMAGE_EXTENSIONS:
                    entries.append(name)
            entries.sort(key=natural_sort_key)
            if not entries:
                raise ValueError("壓縮檔內找不到任何圖片頁面。")
            self._zip_entries = entries
            self.page_count = len(entries)
        else:
            raise ValueError(
                f"不支援的檔案格式：{self.source_path.suffix}（支援 PDF、CBZ、ZIP 或圖片資料夾）"
            )

        self.book_hash = compute_book_hash(self.source_path)
        self.has_ocr_text: bool = self._detect_embedded_ocr()

    def _detect_embedded_ocr(self) -> bool:
        """Check whether a PDF contains an embedded Japanese OCR text layer."""
        if self.source_type != "pdf" or self._pdf_doc is None:
            return False
        jp_re = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
        total = self.page_count
        # Check first few pages plus evenly spaced pages across the volume
        sample_indices = sorted(
            set(
                list(range(min(6, total)))
                + [int(i * (total - 1) / 8) for i in range(1, 8) if total > 6]
            )
        )
        with self._lock:
            for idx in sample_indices:
                txt = self._pdf_doc[idx].get_text("text") or ""
                if len(jp_re.findall(txt)) >= 3:
                    return True
        return False

    def _extract_grouped_ocr_blocks(self, page_number: int) -> list[dict[str, Any]]:
        """Extract deduplicated, column-merged OCR text blocks with normalized 0-1000 boxes."""
        if self.source_type != "pdf" or self._pdf_doc is None:
            return []
        if page_number < 1 or page_number > self.page_count:
            return []

        def _norm(s: str) -> str:
            return re.sub(r"\s+", "", s)

        with self._lock:
            page = self._pdf_doc[page_number - 1]
            pr = page.rect
            if pr.width <= 0 or pr.height <= 0:
                return []
            raw_blocks: list[dict[str, Any]] = []
            for b in page.get_text("blocks"):
                if len(b) >= 7 and b[6] != 0:
                    continue
                txt = str(b[4]).strip()
                if not txt:
                    continue
                xmin = max(0, min(1000, int(round((b[0] - pr.x0) * 1000 / pr.width))))
                ymin = max(0, min(1000, int(round((b[1] - pr.y0) * 1000 / pr.height))))
                xmax = max(0, min(1000, int(round((b[2] - pr.x0) * 1000 / pr.width))))
                ymax = max(0, min(1000, int(round((b[3] - pr.y0) * 1000 / pr.height))))
                if xmax <= xmin or ymax <= ymin:
                    continue
                raw_blocks.append({"box": [ymin, xmin, ymax, xmax], "text": txt})

        if not raw_blocks:
            return []

        # 1. Deduplicate overlapping duplicate OCR blocks (e.g. furigana/line duplicate layers)
        deduped: list[dict[str, Any]] = []
        for blk in sorted(raw_blocks, key=lambda x: len(_norm(x["text"])), reverse=True):
            ns = _norm(blk["text"])
            if not ns:
                continue
            y1, x1, y2, x2 = blk["box"]
            a1 = max(1, (x2 - x1) * (y2 - y1))
            is_dup = False
            for u in deduped:
                uy1, ux1, uy2, ux2 = u["box"]
                a2 = max(1, (ux2 - ux1) * (uy2 - uy1))
                ix = max(0, min(x2, ux2) - max(x1, ux1))
                iy = max(0, min(y2, uy2) - max(y1, uy1))
                if (ix * iy) / min(a1, a2) > 0.55 and ns in _norm(u["text"]):
                    is_dup = True
                    break
            if not is_dup:
                deduped.append(blk)

        # 2. Group horizontally adjacent vertical columns belonging to the same speech bubble
        deduped.sort(key=lambda b: -b["box"][3])
        groups: list[dict[str, Any]] = []
        for blk in deduped:
            y1, x1, y2, x2 = blk["box"]
            bh = max(1, y2 - y1)
            merged = False
            for g in groups:
                gy1, gx1, gy2, gx2 = g["box"]
                gh = max(1, gy2 - gy1)
                v_overlap = max(0, min(y2, gy2) - max(y1, gy1)) / min(bh, gh)
                h_gap = max(0, max(x1, gx1) - min(x2, gx2))
                if v_overlap >= 0.45 and h_gap <= 26:
                    g["items"].append(blk)
                    g["box"] = [min(gy1, y1), min(gx1, x1), max(gy2, y2), max(gx2, x2)]
                    merged = True
                    break
            if not merged:
                groups.append({"box": list(blk["box"]), "items": [blk]})

        for g in groups:
            cols = sorted(g["items"], key=lambda it: -it["box"][3])
            g["text"] = "\n".join(c["text"] for c in cols)
        return groups

    def extract_raw_page_text(self, page_number: int) -> str:
        """Fast pure-text extraction for Stage 1 Story Bible pre-scanning (no image rendering)."""
        groups = self._extract_grouped_ocr_blocks(page_number)
        if not groups:
            return ""
        groups.sort(key=lambda g: (g["box"][0] // 140, -g["box"][3]))
        return "\n".join(
            f"- {g['text'].replace(chr(10), ' ')}" for g in groups
        )

    def extract_page_ocr_units(self, page_number: int) -> list[dict[str, Any]]:
        """Extract OCR speech units with exact boxes (snapped to single-owner bubble contours)."""
        groups = self._extract_grouped_ocr_blocks(page_number)
        if not groups:
            return []

        # Snap to locally-detected OpenCV speech bubble contour when uniquely owned by 1 OCR unit
        cv_boxes: list[list[int]] = []
        try:
            with self._lock:
                pil_img = self._load_pil_image(page_number, max_width=1200)
            cv_boxes = [
                r.to_box_2d(pil_img.width, pil_img.height)
                for r in detect_bubble_regions(pil_img)
            ]
        except Exception:
            cv_boxes = []

        centers = [
            ((g["box"][1] + g["box"][3]) * 0.5, (g["box"][0] + g["box"][2]) * 0.5)
            for g in groups
        ]

        for gi, g in enumerate(groups):
            gy1, gx1, gy2, gx2 = g["box"]
            gcx, gcy = centers[gi]
            t_area = max(1, (gx2 - gx1) * (gy2 - gy1))
            best_cb: list[int] | None = None
            best_area = 10**9

            for cb in cv_boxes:
                cy1, cx1, cy2, cx2 = cb
                if not (cx1 - 8 <= gcx <= cx2 + 8 and cy1 - 8 <= gcy <= cy2 + 8):
                    continue
                c_area = max(1, (cx2 - cx1) * (cy2 - cy1))
                if c_area > t_area * 7.5:
                    continue
                # Ensure no OTHER OCR group's center also falls inside this contour (avoids merging double-bubbles)
                shared = any(
                    oi != gi and (cx1 - 4 <= ocx <= cx2 + 4 and cy1 - 4 <= ocy <= cy2 + 4)
                    for oi, (ocx, ocy) in enumerate(centers)
                )
                if not shared and c_area < best_area:
                    best_cb = cb
                    best_area = c_area

            if best_cb is not None:
                cy1, cx1, cy2, cx2 = best_cb
                g["final_box"] = [
                    min(gy1, cy1),
                    min(gx1, cx1),
                    max(gy2, cy2),
                    max(gx2, cx2),
                ]
            else:
                g["final_box"] = [
                    max(0, gy1 - 14),
                    max(0, gx1 - 16),
                    min(1000, gy2 + 14),
                    min(1000, gx2 + 16),
                ]

        groups.sort(key=lambda g: (g["final_box"][0] // 140, -g["final_box"][3]))
        units: list[dict[str, Any]] = []
        for idx, g in enumerate(groups, start=1):
            fy1, fx1, fy2, fx2 = g["final_box"]
            cx = int(round((fx1 + fx2) * 0.5))
            cy = int(round((fy1 + fy2) * 0.5))
            units.append(
                {
                    "ocr_id": idx,
                    "text": g["text"],
                    "box_2d": g["final_box"],
                    "pos_hint": f"(x={cx}, y={cy})",
                }
            )
        return units

    def close(self) -> None:
        with self._lock:
            if self._pdf_doc is not None:
                self._pdf_doc.close()
                self._pdf_doc = None
            if self._zip_file is not None:
                self._zip_file.close()
                self._zip_file = None
            self._cache.clear()

    def _load_pil_image(self, page_number: int, max_width: int) -> Image.Image:
        """Load 1-based page as RGB PIL Image scaled so width <= max_width."""
        if page_number < 1 or page_number > self.page_count:
            raise IndexError(f"頁碼超出範圍：{page_number}（共 {self.page_count} 頁）")
        idx = page_number - 1

        if self.source_type == "pdf":
            assert self._pdf_doc is not None
            page = self._pdf_doc[idx]
            rect = page.rect
            scale = max_width / max(rect.width, 1.0)
            # Keep PDF rendering sharp without blowing up tiny pages
            scale = min(max(scale, 0.5), 3.0)
            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            if img.width > max_width:
                ratio = max_width / img.width
                img = img.resize(
                    (max_width, max(1, int(img.height * ratio))), Image.Resampling.LANCZOS
                )
            return img

        if self.source_type == "cbz":
            assert self._zip_file is not None
            raw = self._zip_file.read(self._zip_entries[idx])
            img = Image.open(io.BytesIO(raw)).convert("RGB")
        else:
            img = Image.open(self._folder_images[idx]).convert("RGB")

        if img.width > max_width:
            ratio = max_width / img.width
            img = img.resize(
                (max_width, max(1, int(img.height * ratio))), Image.Resampling.LANCZOS
            )
        return img

    def render_page_jpeg(
        self, page_number: int, max_width: int = 1600, quality: int = 88
    ) -> tuple[bytes, int, int]:
        """Render 1-based page as JPEG bytes with LRU caching."""
        cache_key = (page_number, max_width, quality)
        with self._lock:
            if cache_key in self._cache:
                self._cache.move_to_end(cache_key)
                return self._cache[cache_key]

            img = self._load_pil_image(page_number, max_width=max_width)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            result = (buf.getvalue(), img.width, img.height)

            self._cache[cache_key] = result
            if len(self._cache) > self._cache_limit:
                self._cache.popitem(last=False)
            return result

    def crop_bubble_png(
        self,
        page_number: int,
        box_2d: list[int],
        padding_ratio: float = 0.035,
        max_width: int = 1600,
    ) -> bytes | None:
        """Crop a speech bubble from the page using normalized [ymin, xmin, ymax, xmax] (0-1000)."""
        if not box_2d or len(box_2d) != 4:
            return None
        y1, x1, y2, x2 = box_2d
        # Normalize ordering & clamp to [0, 1000]
        ymin = max(0, min(1000, min(y1, y2)))
        ymax = max(0, min(1000, max(y1, y2)))
        xmin = max(0, min(1000, min(x1, x2)))
        xmax = max(0, min(1000, max(x1, x2)))
        if ymax - ymin < 5 or xmax - xmin < 5:
            return None

        with self._lock:
            img = self._load_pil_image(page_number, max_width=max_width)
            w, h = img.size
            pad_x = int(w * padding_ratio)
            pad_y = int(h * padding_ratio)

            left = max(0, int((xmin / 1000.0) * w) - pad_x)
            top = max(0, int((ymin / 1000.0) * h) - pad_y)
            right = min(w, int((xmax / 1000.0) * w) + pad_x)
            bottom = min(h, int((ymax / 1000.0) * h) + pad_y)
            if right - left < 8 or bottom - top < 8:
                return None

            cropped = img.crop((left, top, right, bottom))
            # Cap crop dimensions for crisp but compact notebook thumbnails
            if cropped.width > 560:
                ratio = 560 / cropped.width
                cropped = cropped.resize(
                    (560, max(1, int(cropped.height * ratio))), Image.Resampling.LANCZOS
                )
            buf = io.BytesIO()
            cropped.save(buf, format="PNG", optimize=True)
            return buf.getvalue()
