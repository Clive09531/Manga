"""Locate existing OCR'd manga files or run local MangaOCR (mokuro) automatically.

Workflow when opening an un-OCR'd manga file/folder:
1. Search the same directory for an already-OCR'd PDF (e.g. `<name> - OCR.pdf`).
   If found and verified to contain an embedded OCR text layer, redirect immediately.
2. Otherwise, run the local MangaOCR pipeline (`300 DPI images -> mokuro -> add_text_layer`)
   in a managed background job with real-time progress updates, producing `<name> - OCR.pdf`,
   which the frontend then automatically opens.

Multi-core notes (this version):
- Step 1 (PDF -> PNG) renders pages in parallel with a process pool.
- Step 2 (mokuro) splits the pages into N parts and runs N mokuro processes at once.
  N defaults to 2; override with env var MANGA_OCR_WORKERS (1 = original behaviour).
  Render workers: env var MANGA_OCR_RENDER_WORKERS (default min(4, cpu_count)).
- IMPORTANT: because worker processes use "spawn" on macOS, the program entry point
  (app.py) must keep its startup code inside `if __name__ == "__main__":`.
"""

from __future__ import annotations

import logging
import math
import multiprocessing
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Iterator

import pymupdf

from backend.manga_loader import MangaDocument

logger = logging.getLogger(__name__)

_OCR_SUFFIX_RE = re.compile(r"(?:[\s_\-\(\[\（【]+ocr[\)\]\）】]*)$", re.IGNORECASE)


def strip_ocr_suffix(stem: str) -> str:
    """Return base title with trailing ' - OCR' / '_OCR' / '(OCR)' stripped."""
    cleaned = _OCR_SUFFIX_RE.sub("", stem.strip()).strip()
    return cleaned or stem.strip()


def has_ocr_filename_marker(path: Path) -> bool:
    """Return True if filename stem already ends with an OCR suffix like ' - OCR'."""
    return bool(_OCR_SUFFIX_RE.search(path.stem.strip()))


def canonical_ocr_pdf_path(source_path: Path) -> Path:
    """Return canonical `<base> - OCR.pdf` output path matching MangaOCR.app convention."""
    resolved = source_path.expanduser().resolve()
    base_name = strip_ocr_suffix(resolved.stem if resolved.is_file() else resolved.name)
    parent = resolved.parent
    return parent / f"{base_name} - OCR.pdf"


def find_existing_ocr_pdf(source_path: str | Path) -> Path | None:
    """Search alongside `source_path` for an already-OCR'd PDF matching the same manga title."""
    resolved = Path(source_path).expanduser().resolve()
    if not resolved.exists():
        return None

    base_name = strip_ocr_suffix(resolved.stem if resolved.is_file() else resolved.name)
    search_dirs: list[Path] = [resolved.parent]
    if resolved.is_dir():
        search_dirs.append(resolved)

    candidate_names = [
        f"{base_name} - OCR.pdf",
        f"{base_name}-OCR.pdf",
        f"{base_name}_OCR.pdf",
        f"{base_name} OCR.pdf",
        f"{base_name} (OCR).pdf",
        f"{base_name} [OCR].pdf",
    ]
    # If input was CBZ/ZIP/folder, `<base_name>.pdf` itself might already be OCR'd
    if resolved.is_dir() or resolved.suffix.lower() != ".pdf":
        candidate_names.append(f"{base_name}.pdf")

    seen: set[Path] = set()
    ordered_candidates: list[Path] = []

    for d in search_dirs:
        if not d.is_dir():
            continue
        for cname in candidate_names:
            p = (d / cname).resolve()
            if p != resolved and p not in seen and p.is_file():
                seen.add(p)
                ordered_candidates.append(p)

        # Case-insensitive scan in directory for `<base_name> *ocr*.pdf`
        target_norm = base_name.lower()
        try:
            for entry in sorted(d.iterdir()):
                if not entry.is_file() or entry.suffix.lower() != ".pdf":
                    continue
                ep = entry.resolve()
                if ep == resolved or ep in seen:
                    continue
                estem = entry.stem
                if has_ocr_filename_marker(entry) and strip_ocr_suffix(estem).lower() == target_norm:
                    seen.add(ep)
                    ordered_candidates.append(ep)
        except OSError:
            pass

    for cand in ordered_candidates:
        try:
            doc = MangaDocument(cand)
            is_ocr = doc.has_ocr_text
            doc.close()
            if is_ocr:
                return cand
        except Exception:
            continue
    return None


def find_manga_ocr_environment(custom_tool_dir: str = "") -> dict[str, Any]:
    """Locate `mokuro` executable and optional `MangaOCRTool/add_text_layer.py`."""
    tool_dirs: list[Path] = []
    if custom_tool_dir.strip():
        tool_dirs.append(Path(custom_tool_dir).expanduser().resolve())
    tool_dirs.append((Path.home() / "MangaOCRTool").resolve())

    for td in tool_dirs:
        mokuro_bin = td / "venv" / "bin" / "mokuro"
        py_bin = td / "venv" / "bin" / "python"
        add_layer = td / "add_text_layer.py"
        if mokuro_bin.is_file() and os.access(mokuro_bin, os.X_OK):
            return {
                "available": True,
                "mokuro_bin": str(mokuro_bin),
                "python_bin": str(py_bin) if py_bin.is_file() else "",
                "add_text_layer_script": str(add_layer) if add_layer.is_file() else "",
                "tool_dir": str(td),
            }

    which_mokuro = shutil.which(
        "mokuro",
        path=f"/opt/homebrew/bin:/usr/local/bin:{os.environ.get('PATH', '')}",
    )
    if which_mokuro:
        return {
            "available": True,
            "mokuro_bin": which_mokuro,
            "python_bin": "",
            "add_text_layer_script": "",
            "tool_dir": "",
        }

    return {
        "available": False,
        "mokuro_bin": "",
        "python_bin": "",
        "add_text_layer_script": "",
        "tool_dir": str(Path.home() / "MangaOCRTool"),
    }


def embed_mokuro_text_layer_pymupdf(
    pdf_path: Path, ocr_json_dir: Path, out_pdf_path: Path
) -> None:
    """Built-in equivalent of MangaOCRTool/add_text_layer.py using PyMuPDF."""
    import json

    font_name = "japan"

    def _adv(text: str) -> float:
        try:
            return pymupdf.get_text_length(text, fontname=font_name, fontsize=1000) / 1000.0
        except Exception:
            return float(len(text))

    def _calibrate(vertical: bool) -> tuple[float, float, float, float]:
        rot = 270 if vertical else 0
        pts: list[tuple[float, float, float]] = []
        for s in ("あ", "あいうえお"):
            d = pymupdf.open()
            pg = d.new_page(width=2000, height=2000)
            pg.insert_text((1000, 1000), s, fontsize=100, fontname=font_name, rotate=rot)
            try:
                pg = d.reload_page(pg)
            except Exception:
                pass
            boxes = [
                sp["bbox"]
                for b in pg.get_text("dict")["blocks"]
                for ln in b.get("lines", [])
                for sp in ln.get("spans", [])
            ]
            d.close()
            if not boxes:
                return (0.0, 0.0, 0.0, 0.0)
            pts.append(
                (
                    (min(b[0] for b in boxes) - 1000) / 100.0,
                    (min(b[1] for b in boxes) - 1000) / 100.0,
                    _adv(s),
                )
            )
        (dx1, dy1, a1), (dx2, dy2, a2) = pts
        if abs(a2 - a1) < 1e-6:
            return (dx1, 0.0, dy1, 0.0)
        kx = (dx2 - dx1) / (a2 - a1)
        bx = dx1 - kx * a1
        ky = (dy2 - dy1) / (a2 - a1)
        by = dy1 - ky * a1
        return (bx, kx, by, ky)

    cal = {True: _calibrate(True), False: _calibrate(False)}
    doc = pymupdf.open(str(pdf_path))
    try:
        jsons = sorted(ocr_json_dir.glob("*.json"))
        for page, jf in zip(doc, jsons):
            data = json.loads(jf.read_text(encoding="utf-8"))
            iw = data.get("img_width") or page.rect.width
            ih = data.get("img_height") or page.rect.height
            sx = page.rect.width / max(1.0, float(iw))
            sy = page.rect.height / max(1.0, float(ih))
            ox, oy = page.rect.x0, page.rect.y0
            for blk in data.get("blocks", []):
                vertical = bool(blk.get("vertical", True))
                bx, kx, by, ky = cal[vertical]
                coords = blk.get("lines_coords") or []
                for idx, raw in enumerate(blk.get("lines", [])):
                    text = str(raw).strip()
                    if not text:
                        continue
                    if idx < len(coords) and coords[idx]:
                        xs = [p[0] for p in coords[idx]]
                        ys = [p[1] for p in coords[idx]]
                    else:
                        bb = blk.get("box") or [0, 0, iw, ih]
                        xs = [bb[0], bb[2]]
                        ys = [bb[1], bb[3]]
                    x0 = ox + min(xs) * sx
                    x1 = ox + max(xs) * sx
                    y0 = oy + min(ys) * sy
                    y1 = oy + max(ys) * sy
                    a = max(_adv(text), 0.1)
                    fs = (y1 - y0) / a if vertical else (x1 - x0) / a
                    fs = max(1.0, min(fs, 300.0))
                    px = x0 - (bx + kx * a) * fs
                    py = y0 - (by + ky * a) * fs
                    try:
                        page.insert_text(
                            (px, py),
                            text,
                            fontsize=fs,
                            fontname=font_name,
                            render_mode=3,
                            rotate=270 if vertical else 0,
                        )
                    except Exception as exc:
                        logger.warning("Failed to insert OCR text %r: %s", text[:10], exc)

        tmp_out = out_pdf_path.with_suffix(".ocr_tmp.pdf")
        doc.save(str(tmp_out), garbage=3, deflate=True)
        os.replace(tmp_out, out_pdf_path)
    finally:
        doc.close()


_TQDM_PROGRESS_RE = re.compile(r"(\d+)\s*/\s*(\d+)")


# ---------------------------------------------------------------------------
# Multi-core helpers
# ---------------------------------------------------------------------------

def _render_pages_worker(pdf_path: str, out_dir: str, start: int, end: int, dpi: int) -> int:
    """Render pages [start, end) (0-based) to PNG. Runs in a separate process.

    Each worker opens its own copy of the PDF: PyMuPDF documents can't be shared
    across processes.
    """
    doc = pymupdf.open(pdf_path)
    try:
        for i in range(start, end):
            pix = doc[i].get_pixmap(dpi=dpi, alpha=False)
            pix.save(str(Path(out_dir) / f"page-{i + 1:04d}.png"))
    finally:
        doc.close()
    return end - start


def _read_lines(stream) -> Iterator[str]:
    """Yield text lines from a byte stream, treating both \\n and \\r as separators
    (tqdm updates its progress bar with \\r)."""
    buf = bytearray()
    while True:
        chunk = stream.read(128)
        if not chunk:
            break
        for b in chunk:
            if b in (10, 13):
                if buf:
                    line = buf.decode("utf-8", errors="replace").strip()
                    buf.clear()
                    if line:
                        yield line
            else:
                buf.append(b)
    if buf:
        line = buf.decode("utf-8", errors="replace").strip()
        if line:
            yield line


def _split_pages(
    book_img_dir: Path, work_dir: Path, base_name: str, n: int
) -> list[tuple[Path, int]]:
    """Move page PNGs into `n` separate mokuro parent dirs.

    Returns [(parent_dir, page_count), ...]. Page file names stay globally unique
    (page-0001.png ...), so merged JSON results sort back into the original order.
    """
    pages = sorted(book_img_dir.glob("page-*.png"))
    n = max(1, min(n, len(pages)))
    size = math.ceil(len(pages) / n)
    parts: list[tuple[Path, int]] = []
    for k in range(n):
        chunk = pages[k * size:(k + 1) * size]
        if not chunk:
            break
        parent = work_dir / f"part{k}"
        vol = parent / base_name
        vol.mkdir(parents=True)
        for p in chunk:
            p.rename(vol / p.name)
        parts.append((parent, len(chunk)))
    return parts


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


class MangaOCRJobManager:
    """Manages background MangaOCR conversion jobs with live progress and cancellation."""

    def __init__(
        self,
        custom_runner: Callable[[Path, Path, Callable[[dict[str, Any]], None], threading.Event], None]
        | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._by_source: dict[str, str] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._procs: dict[str, list[subprocess.Popen[Any]]] = {}
        self._custom_runner = custom_runner

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return dict(job) if job else None

    def start_job(
        self, source_path: str | Path, custom_tool_dir: str = ""
    ) -> dict[str, Any]:
        resolved = Path(source_path).expanduser().resolve()
        source_key = str(resolved)

        with self._lock:
            existing_id = self._by_source.get(source_key)
            if existing_id and existing_id in self._jobs:
                existing_job = self._jobs[existing_id]
                if existing_job["status"] == "running":
                    return dict(existing_job)

            env_info = find_manga_ocr_environment(custom_tool_dir)
            if not env_info["available"] and self._custom_runner is None:
                raise RuntimeError(
                    f"找不到 MangaOCR (mokuro) 執行環境（預期位置：{env_info['tool_dir']}/venv/bin/mokuro）。"
                )

            out_pdf = canonical_ocr_pdf_path(resolved)
            job_id = uuid.uuid4().hex[:12]
            cancel_ev = threading.Event()
            job = {
                "job_id": job_id,
                "status": "running",
                "step": 1,
                "total_steps": 3,
                "progress_percent": 2,
                "current_page": 0,
                "total_pages": 0,
                "title": resolved.stem if resolved.is_file() else resolved.name,
                "source_path": source_key,
                "output_pdf_path": str(out_pdf),
                "message": "1/3 正在準備漫畫頁面圖片（300 DPI）…",
                "error": "",
                "started_at": time.time(),
            }
            self._jobs[job_id] = job
            self._by_source[source_key] = job_id
            self._cancel_events[job_id] = cancel_ev

            t = threading.Thread(
                target=self._run_job,
                args=(job_id, resolved, out_pdf, env_info, cancel_ev),
                name=f"manga-ocr-{job_id[:6]}",
                daemon=True,
            )
            t.start()
            return dict(job)

    def cancel_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None
            ev = self._cancel_events.get(job_id)
            if ev:
                ev.set()
            for proc in self._procs.get(job_id, []):
                if proc.poll() is None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
            if job["status"] == "running":
                job["status"] = "cancelled"
                job["message"] = "已取消 MangaOCR 轉換。"
            return dict(job)

    def _update_job(self, job_id: str, patch: dict[str, Any]) -> None:
        with self._lock:
            if job_id in self._jobs:
                self._jobs[job_id].update(patch)

    def _run_job(
        self,
        job_id: str,
        source_path: Path,
        out_pdf_path: Path,
        env_info: dict[str, Any],
        cancel_ev: threading.Event,
    ) -> None:
        if self._custom_runner is not None:
            try:
                self._custom_runner(
                    source_path,
                    out_pdf_path,
                    lambda patch: self._update_job(job_id, patch),
                    cancel_ev,
                )
                if cancel_ev.is_set():
                    self._update_job(
                        job_id, {"status": "cancelled", "message": "已取消 MangaOCR 轉換。"}
                    )
                else:
                    self._update_job(
                        job_id,
                        {
                            "status": "completed",
                            "step": 3,
                            "progress_percent": 100,
                            "message": f"MangaOCR 完成！已輸出 {out_pdf_path.name}",
                        },
                    )
            except Exception as exc:
                self._update_job(
                    job_id,
                    {
                        "status": "error",
                        "error": str(exc),
                        "message": f"MangaOCR 轉換失敗：{exc}",
                    },
                )
            return

        work_dir = Path(tempfile.mkdtemp(prefix="manga_ocr_"))
        try:
            base_name = strip_ocr_suffix(
                source_path.stem if source_path.is_file() else source_path.name
            )
            img_parent = work_dir / "img"
            book_img_dir = img_parent / base_name
            book_img_dir.mkdir(parents=True, exist_ok=True)

            # ---- Step 1/3: Export 300-DPI page PNGs (& prepare base PDF if input was CBZ/folder) ----
            base_pdf_path = source_path
            if source_path.is_file() and source_path.suffix.lower() == ".pdf":
                # Parallel rendering: each worker process renders a batch of pages.
                with pymupdf.open(str(source_path)) as _d:
                    total_pages = len(_d)
                self._update_job(job_id, {"total_pages": total_pages})

                batch = 8
                render_workers = min(
                    _env_int("MANGA_OCR_RENDER_WORKERS", min(4, os.cpu_count() or 2)),
                    max(1, math.ceil(total_pages / batch)),
                )
                ctx = multiprocessing.get_context("spawn")
                done = 0
                with ProcessPoolExecutor(max_workers=render_workers, mp_context=ctx) as pool:
                    futs = [
                        pool.submit(
                            _render_pages_worker,
                            str(source_path),
                            str(book_img_dir),
                            s,
                            min(s + batch, total_pages),
                            300,
                        )
                        for s in range(0, total_pages, batch)
                    ]
                    for fut in as_completed(futs):
                        if cancel_ev.is_set():
                            for f in futs:
                                f.cancel()
                            return
                        done += fut.result()
                        pct = 2 + int(round((done / max(1, total_pages)) * 18))
                        self._update_job(
                            job_id,
                            {
                                "step": 1,
                                "current_page": done,
                                "progress_percent": pct,
                                "message": f"1/3 正在將 PDF 轉為高解析圖片（{done} / {total_pages} 頁）…",
                            },
                        )
            else:
                # Input is CBZ / ZIP / image folder: export images + build clean base PDF
                src_doc = MangaDocument(source_path)
                built_pdf = pymupdf.open()
                try:
                    total_pages = src_doc.page_count
                    self._update_job(job_id, {"total_pages": total_pages})
                    for idx in range(1, total_pages + 1):
                        if cancel_ev.is_set():
                            return
                        pil_img = src_doc._load_pil_image(idx, max_width=2600)
                        png_path = book_img_dir / f"page-{idx:04d}.png"
                        pil_img.save(str(png_path), format="PNG")

                        img_doc = pymupdf.open(str(png_path))
                        rect = img_doc[0].rect
                        pdf_bytes = img_doc.convert_to_pdf()
                        img_doc.close()
                        img_pdf = pymupdf.open("pdf", pdf_bytes)
                        page = built_pdf.new_page(width=rect.width, height=rect.height)
                        page.show_pdf_page(rect, img_pdf, 0)
                        img_pdf.close()

                        pct = 2 + int(round((idx / max(1, total_pages)) * 18))
                        self._update_job(
                            job_id,
                            {
                                "step": 1,
                                "current_page": idx,
                                "progress_percent": pct,
                                "message": f"1/3 正在準備漫畫圖片與基底 PDF（{idx} / {total_pages} 頁）…",
                            },
                        )
                    base_pdf_path = work_dir / f"{base_name}_base.pdf"
                    built_pdf.save(str(base_pdf_path), deflate=True)
                finally:
                    built_pdf.close()
                    src_doc.close()

            if cancel_ev.is_set():
                return

            # ---- Step 2/3: Run mokuro (possibly several processes in parallel) ----
            self._update_job(
                job_id,
                {
                    "step": 2,
                    "current_page": 0,
                    "progress_percent": 22,
                    "message": "2/3 正在啟動 MangaOCR (mokuro) 載入日文漫畫辨識模型…",
                },
            )

            env = os.environ.copy()
            env["PATH"] = f"/opt/homebrew/bin:/usr/local/bin:{env.get('PATH', '')}"
            env["PYTHONUNBUFFERED"] = "1"

            # Short books aren't worth loading the model several times.
            n_workers = _env_int("MANGA_OCR_WORKERS", 2) if total_pages >= 40 else 1
            parts = _split_pages(book_img_dir, work_dir, base_name, n_workers)
            if not parts:
                raise RuntimeError("沒有可供辨識的頁面圖片。")
            # Avoid every mokuro process trying to use all cores at once.
            env["OMP_NUM_THREADS"] = str(max(1, (os.cpu_count() or 4) // len(parts)))

            procs: list[subprocess.Popen[Any]] = []
            for parent, _count in parts:
                procs.append(
                    subprocess.Popen(
                        [
                            env_info["mokuro_bin"],
                            "--parent_dir",
                            str(parent),
                            "--disable_confirmation",
                        ],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        env=env,
                    )
                )
            with self._lock:
                self._procs[job_id] = procs

            done_per = [0] * len(parts)
            output_tail: list[str] = []

            def _pump(i: int, proc: subprocess.Popen[Any], size: int) -> None:
                assert proc.stdout is not None
                for line in _read_lines(proc.stdout):
                    output_tail.append(line)
                    del output_tail[:-25]
                    for m in _TQDM_PROGRESS_RE.finditer(line):
                        cur_val = int(m.group(1))
                        tot_val = int(m.group(2))
                        if tot_val == size:  # only this part's page counter
                            done_per[i] = max(done_per[i], cur_val)
                            all_done = sum(done_per)
                            pct = 22 + int(round((all_done / max(1, total_pages)) * 68))
                            self._update_job(
                                job_id,
                                {
                                    "step": 2,
                                    "current_page": all_done,
                                    "total_pages": total_pages,
                                    "progress_percent": min(90, max(22, pct)),
                                    "message": (
                                        f"2/3 正在執行 MangaOCR (mokuro) 日文辨識："
                                        f"{all_done} / {total_pages} 頁…"
                                    ),
                                },
                            )
                            break

            pumps = [
                threading.Thread(
                    target=_pump, args=(i, p, parts[i][1]), daemon=True, name=f"mokuro-pump-{i}"
                )
                for i, p in enumerate(procs)
            ]
            for t in pumps:
                t.start()
            rets = [p.wait() for p in procs]
            for t in pumps:
                t.join(timeout=5)
            with self._lock:
                self._procs.pop(job_id, None)

            if cancel_ev.is_set():
                return
            if any(r != 0 for r in rets):
                tail_msg = " | ".join(output_tail[-4:])
                raise RuntimeError(f"mokuro 執行失敗 (exit {rets})：{tail_msg[:260]}")

            # Merge per-part JSON results back into one folder (names sort in page order).
            ocr_json_dir = work_dir / "ocr_merged"
            ocr_json_dir.mkdir(parents=True, exist_ok=True)
            for parent, _count in parts:
                part_json_dir = parent / "_ocr" / base_name
                if part_json_dir.is_dir():
                    for jf in part_json_dir.glob("*.json"):
                        shutil.copy2(jf, ocr_json_dir / jf.name)
            if not list(ocr_json_dir.glob("*.json")):
                raise RuntimeError("mokuro 未產出任何 OCR JSON 結果檔。")

            # ---- Step 3/3: Embed invisible OCR text layer into `<name> - OCR.pdf` ----
            self._update_job(
                job_id,
                {
                    "step": 3,
                    "progress_percent": 92,
                    "message": "3/3 正在將日文文字層嵌回 PDF 檔案…",
                },
            )

            add_script = env_info.get("add_text_layer_script") or ""
            py_bin = env_info.get("python_bin") or ""
            if add_script and py_bin and Path(add_script).is_file() and Path(py_bin).is_file():
                tmp_target = out_pdf_path.with_suffix(".ocr_tmp.pdf")
                res = subprocess.run(
                    [py_bin, add_script, str(base_pdf_path), str(ocr_json_dir), str(tmp_target)],
                    capture_output=True,
                    text=True,
                    env=env,
                )
                if res.returncode != 0 or not tmp_target.is_file():
                    logger.warning(
                        "External add_text_layer.py failed (%s), falling back to built-in embedder",
                        res.stderr,
                    )
                    embed_mokuro_text_layer_pymupdf(base_pdf_path, ocr_json_dir, out_pdf_path)
                else:
                    os.replace(tmp_target, out_pdf_path)
            else:
                embed_mokuro_text_layer_pymupdf(base_pdf_path, ocr_json_dir, out_pdf_path)

            if not out_pdf_path.is_file():
                raise RuntimeError("未能產出最終的 OCR PDF 檔案。")

            self._update_job(
                job_id,
                {
                    "status": "completed",
                    "step": 3,
                    "progress_percent": 100,
                    "message": f"MangaOCR 完成！正在開啟《{out_pdf_path.name}》…",
                },
            )
        except Exception as exc:
            if cancel_ev.is_set():
                self._update_job(
                    job_id, {"status": "cancelled", "message": "已取消 MangaOCR 轉換。"}
                )
            else:
                logger.exception("MangaOCR job %s failed", job_id)
                self._update_job(
                    job_id,
                    {
                        "status": "error",
                        "error": str(exc),
                        "message": f"MangaOCR 轉換失敗：{exc}",
                    },
                )
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    def _parse_mokuro_progress(self, job_id: str, line: str) -> None:
        """Legacy single-process progress parser (kept for compatibility)."""
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return
            total = int(job.get("total_pages") or 0)

        # Look for tqdm page counter like " 42/163 ["
        for m in _TQDM_PROGRESS_RE.finditer(line):
            cur_val = int(m.group(1))
            tot_val = int(m.group(2))
            if tot_val > 0 and (total == 0 or tot_val == total):
                pct = 22 + int(round((cur_val / tot_val) * 68))
                self._update_job(
                    job_id,
                    {
                        "step": 2,
                        "current_page": cur_val,
                        "total_pages": tot_val,
                        "progress_percent": min(90, max(22, pct)),
                        "message": f"2/3 正在執行 MangaOCR (mokuro) 日文辨識：{cur_val} / {tot_val} 頁…",
                    },
                )
                return
