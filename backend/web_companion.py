"""Online Manga Web Companion backend (supports lulumiru.com and browser manga viewers).

Pipeline for a captured browser tab screenshot:
1. Decode base64/data-URL screenshot and compute a 64-bit perceptual difference hash (dHash)
   ignoring outer 2% scrollbar edges.
2. If auto-triggered and perceptually unchanged from the tab's last frame (Hamming <= 3),
   short-circuit immediately (`unchanged: True`, 0 OCR, 0 AI).
3. Look up SQLite `web_captures` for `(series_key, frame_hash)` (with Hamming <= 3 tolerance):
   if cached, return immediately in <5ms!
4. Run warm local `MangaPageOcr` (mokuro) to extract Japanese lines + exact boxes offline,
   then send PURE TEXT + rolling 4-screen dialogue context to Gemini (`0 image tokens!`).
   Falls back automatically to OpenCV Set-of-Mark + Gemini Vision if mokuro isn't installed.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
import subprocess
import tempfile
import threading
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from PIL import Image

from backend.bubble_detector import detect_bubble_regions, detect_from_jpeg
from backend.config import SettingsManager
from backend.db import Database
from backend.gemini_service import LAYOUT_VERSION, GeminiService
from backend.manga_ocr_runner import find_manga_ocr_environment

logger = logging.getLogger(__name__)

WORKER_SCRIPT = Path(__file__).resolve().parent / "mokuro_worker.py"


def compute_dhash_64(image: Image.Image) -> str:
    """Compute a 64-bit horizontal gradient dHash (16-char hex), trimming 2% outer edges."""
    w, h = image.size
    mx = int(w * 0.02)
    my = int(h * 0.02)
    cropped = image.crop((mx, my, max(mx + 8, w - mx), max(my + 8, h - my)))
    small = cropped.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    get_pixels = getattr(small, "get_flattened_data", small.getdata)
    pixels = list(get_pixels())
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
    return f"{bits:016x}"


def hamming_distance_hex(h1: str, h2: str) -> int:
    try:
        return (int(h1, 16) ^ int(h2, 16)).bit_count()
    except ValueError:
        return 64


def derive_series_key(page_url: str, page_title: str) -> tuple[str, str]:
    """Derive a stable series/episode key and readable title from a browser URL & document title."""
    raw_url = (page_url or "").strip()
    title = (page_title or "").strip()
    if not raw_url:
        key = hashlib.sha256(title.encode("utf-8")).hexdigest()[:20]
        return f"web_{key}", (title or "線上漫畫")

    parsed = urlparse(raw_url)
    host = (parsed.netloc or "web").lower()
    # Keep path up to episode/viewer level so pages within the same episode share context & cache
    clean_path = (parsed.path or "/").rstrip("/") or "/"
    basis = f"{host}{clean_path}"
    key = f"web_{hashlib.sha256(basis.encode('utf-8')).hexdigest()[:20]}"
    readable = title if title else f"{host}{clean_path}"
    return key, readable


def decode_data_url_image(image_data: str) -> Image.Image:
    raw = image_data.strip()
    if raw.startswith("data:") and "," in raw:
        raw = raw.split(",", 1)[1]
    img_bytes = base64.b64decode(raw)
    return Image.open(io.BytesIO(img_bytes)).convert("RGB")


class WarmMokuroClient:
    """Thread-safe client managing a warm persistent `mokuro_worker.py` subprocess."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[str] | None = None

    def shutdown(self) -> None:
        with self._lock:
            if self._proc is not None:
                try:
                    if self._proc.stdin:
                        self._proc.stdin.write('{"cmd":"quit"}\n')
                        self._proc.stdin.flush()
                    self._proc.terminate()
                except Exception:
                    pass
                self._proc = None

    def _ensure_started(self, custom_tool_dir: str = "") -> subprocess.Popen[str] | None:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc

        env_info = find_manga_ocr_environment(custom_tool_dir)
        py_bin = env_info.get("python_bin") or ""
        if not env_info["available"] or not py_bin or not Path(py_bin).is_file():
            return None

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        proc = subprocess.Popen(
            [py_bin, str(WORKER_SCRIPT)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=env,
        )
        # Wait for MOKURO_READY banner
        assert proc.stdout is not None
        while True:
            line = proc.stdout.readline()
            if not line:
                proc.terminate()
                return None
            if "MOKURO_READY" in line:
                break
        self._proc = proc
        return proc

    def run_ocr(
        self, image: Image.Image, custom_tool_dir: str = ""
    ) -> dict[str, Any] | None:
        with self._lock:
            proc = self._ensure_started(custom_tool_dir)
            if proc is None or proc.stdin is None or proc.stdout is None:
                return None

            fd, tmp_name = tempfile.mkstemp(prefix="web_cap_", suffix=".jpg")
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                image.save(str(tmp_path), format="JPEG", quality=92)
                proc.stdin.write(
                    json.dumps({"img_path": str(tmp_path)}, ensure_ascii=False) + "\n"
                )
                proc.stdin.flush()

                while True:
                    line = proc.stdout.readline()
                    if not line:
                        self._proc = None
                        return None
                    if line.startswith("MOKURO_JSON:"):
                        payload = json.loads(line[len("MOKURO_JSON:") :].strip())
                        if payload.get("ok"):
                            return payload["result"]
                        logger.warning("Warm mokuro error: %s", payload.get("error"))
                        return None
            except Exception as exc:
                logger.warning("Warm mokuro call failed: %s", exc)
                self.shutdown()
                return None
            finally:
                tmp_path.unlink(missing_ok=True)


def mokuro_result_to_ocr_units(
    mokuro_data: dict[str, Any], pil_img: Image.Image
) -> list[dict[str, Any]]:
    """Convert raw `MangaPageOcr` output blocks into normalized 0-1000 `ocr_units`."""
    iw = max(1.0, float(mokuro_data.get("img_width") or pil_img.width))
    ih = max(1.0, float(mokuro_data.get("img_height") or pil_img.height))
    blocks = mokuro_data.get("blocks") or []
    if not blocks:
        return []

    raw_groups: list[dict[str, Any]] = []
    for blk in blocks:
        lines = [str(ln).strip() for ln in (blk.get("lines") or []) if str(ln).strip()]
        if not lines:
            continue
        bb = blk.get("box") or [0, 0, iw, ih]
        if len(bb) < 4:
            continue
        xmin = max(0, min(1000, int(round(bb[0] * 1000.0 / iw))))
        ymin = max(0, min(1000, int(round(bb[1] * 1000.0 / ih))))
        xmax = max(0, min(1000, int(round(bb[2] * 1000.0 / iw))))
        ymax = max(0, min(1000, int(round(bb[3] * 1000.0 / ih))))
        if xmax <= xmin or ymax <= ymin:
            continue
        raw_groups.append({"box": [ymin, xmin, ymax, xmax], "text": "\n".join(lines)})

    if not raw_groups:
        return []

    # Snap uniquely-owned text boxes to crisp OpenCV white bubble contours when available
    try:
        cv_boxes = [
            r.to_box_2d(pil_img.width, pil_img.height)
            for r in detect_bubble_regions(pil_img)
        ]
    except Exception:
        cv_boxes = []

    centers = [
        ((g["box"][1] + g["box"][3]) * 0.5, (g["box"][0] + g["box"][2]) * 0.5)
        for g in raw_groups
    ]
    for gi, g in enumerate(raw_groups):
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
            shared = any(
                oi != gi and (cx1 - 4 <= ocx <= cx2 + 4 and cy1 - 4 <= ocy <= cy2 + 4)
                for oi, (ocx, ocy) in enumerate(centers)
            )
            if not shared and c_area < best_area:
                best_cb = cb
                best_area = c_area

        if best_cb is not None:
            cy1, cx1, cy2, cx2 = best_cb
            g["final_box"] = [min(gy1, cy1), min(gx1, cx1), max(gy2, cy2), max(gx2, cx2)]
        else:
            g["final_box"] = [
                max(0, gy1 - 12),
                max(0, gx1 - 14),
                min(1000, gy2 + 12),
                min(1000, gx2 + 14),
            ]

    raw_groups.sort(key=lambda g: (g["final_box"][0] // 140, -g["final_box"][3]))
    units: list[dict[str, Any]] = []
    for idx, g in enumerate(raw_groups, start=1):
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


def build_rolling_web_context(recent_captures: list[dict[str, Any]]) -> str:
    """Build rolling context from the last few analyzed screens of the online manga."""
    if not recent_captures:
        return ""
    lines: list[str] = []
    known_speakers: list[str] = []
    for idx, cap in enumerate(recent_captures, start=1):
        bubbles = cap.get("data", {}).get("bubbles") or []
        if not bubbles:
            continue
        snippets: list[str] = []
        for b in bubbles[:12]:
            spk = (b.get("speaker") or "未知").strip()
            if spk and spk not in ("未知", "旁白") and spk not in known_speakers:
                known_speakers.append(spk)
            ja = (b.get("japanese_raw") or "").replace("\n", " ")
            zh = (b.get("translation_zh") or "").replace("\n", " ")
            snippets.append(f"  - {spk}：「{ja}」→「{zh}」")
        lines.append(f"【前段畫面 #{idx} 已譯台詞】：\n" + "\n".join(snippets))

    header = ""
    if known_speakers:
        header = "【目前已登場角色譯名（請維持一致）】： " + "、".join(known_speakers) + "\n\n"
    return header + "\n".join(lines)


class WebCompanionService:
    """Handles live screenshot OCR, perceptual caching, rolling context, and bubble cropping."""

    def __init__(
        self,
        db: Database,
        settings: SettingsManager,
        gemini: GeminiService,
        ocr_extractor: Callable[[Image.Image], list[dict[str, Any]] | None] | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.gemini = gemini
        self._custom_ocr_extractor = ocr_extractor
        self._mokuro = WarmMokuroClient()
        self._lock = threading.RLock()
        self._last_tab_hashes: dict[str, str] = {}
        self._recent_images: OrderedDict[str, Image.Image] = OrderedDict()
        self._max_recent_images = 20

    def shutdown(self) -> None:
        self._mokuro.shutdown()

    def _store_capture_image(self, image: Image.Image) -> str:
        capture_id = uuid.uuid4().hex[:16]
        with self._lock:
            self._recent_images[capture_id] = image
            if len(self._recent_images) > self._max_recent_images:
                self._recent_images.popitem(last=False)
        return capture_id

    def crop_from_capture(
        self, capture_id: str, box_2d: list[int], padding_ratio: float = 0.035
    ) -> bytes | None:
        if not capture_id or not box_2d or len(box_2d) != 4:
            return None
        with self._lock:
            img = self._recent_images.get(capture_id)
        if img is None:
            return None

        y1, x1, y2, x2 = box_2d
        ymin, ymax = max(0, min(1000, min(y1, y2))), max(0, min(1000, max(y1, y2)))
        xmin, xmax = max(0, min(1000, min(x1, x2))), max(0, min(1000, max(x1, x2)))
        if ymax - ymin < 5 or xmax - xmin < 5:
            return None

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
        if cropped.width > 560:
            ratio = 560 / cropped.width
            cropped = cropped.resize(
                (560, max(1, int(cropped.height * ratio))), Image.Resampling.LANCZOS
            )
        buf = io.BytesIO()
        cropped.save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    def analyze_screenshot(
        self,
        image_data: str,
        page_url: str = "",
        page_title: str = "",
        tab_key: str = "default",
        jlpt_level: str | None = None,
        force: bool = False,
        auto_triggered: bool = False,
    ) -> dict[str, Any]:
        pil_img = decode_data_url_image(image_data)
        if pil_img.width > 1600:
            ratio = 1600 / pil_img.width
            pil_img = pil_img.resize(
                (1600, max(1, int(pil_img.height * ratio))), Image.Resampling.LANCZOS
            )

        frame_hash = compute_dhash_64(pil_img)
        series_key, readable_title = derive_series_key(page_url, page_title)
        cfg = self.settings.get_all()
        level = jlpt_level or cfg["jlpt_level"]

        # 1. If auto-triggered on scroll/click settle and screen didn't meaningfully change, skip!
        with self._lock:
            prev_hash = self._last_tab_hashes.get(tab_key)
            if (
                auto_triggered
                and not force
                and prev_hash
                and hamming_distance_hex(prev_hash, frame_hash) <= 3
            ):
                return {
                    "unchanged": True,
                    "frame_hash": frame_hash,
                    "series_key": series_key,
                }
            self._last_tab_hashes[tab_key] = frame_hash

        capture_id = self._store_capture_image(pil_img)

        # 2. Check perceptual SQLite cache first (works offline / without API key!)
        if not force:
            cached = self.db.find_cached_web_capture(series_key, frame_hash, level)
            if cached and int(cached["data"].get("layout_version", 1)) >= LAYOUT_VERSION:
                return {
                    "unchanged": False,
                    "cached": True,
                    "matched_level": cached["matched_level"],
                    "capture_id": capture_id,
                    "series_key": series_key,
                    "series_title": readable_title,
                    "frame_hash": frame_hash,
                    "jlpt_level": cached["jlpt_level"],
                    "model": cached["model"],
                    "cached_count": self.db.count_web_series_captures(series_key),
                    "data": cached["data"],
                }

            if cfg.get("cache_only_mode"):
                return {
                    "unchanged": False,
                    "cached": False,
                    "cache_only_miss": True,
                    "capture_id": capture_id,
                    "series_key": series_key,
                    "series_title": readable_title,
                    "frame_hash": frame_hash,
                    "jlpt_level": level,
                    "cached_count": self.db.count_web_series_captures(series_key),
                    "data": None,
                }

        if not self.settings.is_ai_ready():
            return {
                "unchanged": False,
                "cached": False,
                "needs_api_key": True,
                "capture_id": capture_id,
                "series_key": series_key,
                "series_title": readable_title,
                "frame_hash": frame_hash,
                "jlpt_level": level,
                "cached_count": self.db.count_web_series_captures(series_key),
                "data": None,
            }

        ai_cfg = self.settings.get_ai_call_config()
        api_key = ai_cfg["api_key"]
        model = ai_cfg["model"]
        provider_kwargs = (
            {
                "provider": ai_cfg["provider"],
                "api_base": ai_cfg["api_base"],
                "enable_thinking": ai_cfg["enable_thinking"],
            }
            if getattr(self.gemini, "supports_provider_kwargs", False)
            else {}
        )
        recent_caps = self.db.list_recent_web_captures(series_key, limit=4)
        rolling_ctx = build_rolling_web_context(recent_caps)

        # 3. Prefer warm local Mokuro OCR -> 0 image tokens sent to AI!
        ocr_units: list[dict[str, Any]] | None = None
        if cfg.get("prefer_embedded_ocr", True):
            if self._custom_ocr_extractor is not None:
                ocr_units = self._custom_ocr_extractor(pil_img)
            else:
                mokuro_raw = self._mokuro.run_ocr(
                    pil_img, custom_tool_dir=str(cfg.get("manga_ocr_tool_dir") or "")
                )
                if mokuro_raw is not None:
                    ocr_units = mokuro_result_to_ocr_units(mokuro_raw, pil_img)

        if ocr_units is not None:
            analysis_data = self.gemini.analyze_page_from_ocr(
                page_number=len(recent_caps) + 1,
                ocr_units=ocr_units,
                jlpt_level=level,
                model=model,
                api_key=api_key,
                story_bible=None,
                nearby_context=rolling_ctx,
                **provider_kwargs,
            )
        else:
            # Fallback to OpenCV Set-of-Mark + Vision if local Mokuro isn't available
            buf = io.BytesIO()
            pil_img.save(buf, format="JPEG", quality=88)
            jpeg_bytes = buf.getvalue()
            cand_boxes, annotated = detect_from_jpeg(jpeg_bytes)
            analysis_data = self.gemini.analyze_page(
                page_number=len(recent_caps) + 1,
                image_bytes=jpeg_bytes,
                jlpt_level=level,
                model=model,
                api_key=api_key,
                story_bible=None,
                nearby_context=rolling_ctx,
                candidate_boxes=cand_boxes,
                annotated_image_bytes=annotated,
                **provider_kwargs,
            )

        analysis_data["layout_version"] = LAYOUT_VERSION
        self.db.save_web_capture(
            series_key=series_key,
            frame_hash=frame_hash,
            jlpt_level=level,
            page_url=page_url,
            page_title=readable_title,
            model=model,
            data=analysis_data,
        )

        return {
            "unchanged": False,
            "cached": False,
            "matched_level": True,
            "capture_id": capture_id,
            "series_key": series_key,
            "series_title": readable_title,
            "frame_hash": frame_hash,
            "jlpt_level": level,
            "model": model,
            "cached_count": self.db.count_web_series_captures(series_key),
            "data": analysis_data,
        }
