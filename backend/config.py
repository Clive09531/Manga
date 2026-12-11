from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"
DATA_DIR = BASE_DIR / "data"
CROPS_DIR = DATA_DIR / "crops"
DB_PATH = DATA_DIR / "app.db"
SETTINGS_PATH = DATA_DIR / "settings.json"

# Load .env from project root or parent workspace directory if present
load_dotenv(BASE_DIR / ".env")
load_dotenv(BASE_DIR.parent / ".env")

DEFAULT_SETTINGS: dict[str, Any] = {
    "api_key": "",
    "model": "gemini-flash-latest",
    "jlpt_level": "N3",
    "scroll_mode": "vertical",  # "vertical" (連續垂直滑動) or "paged" (單頁翻頁)
    "reading_direction": "rtl",  # "rtl" (日漫右翻) or "ltr"
    "show_furigana": True,
    "show_markers": True,
    "theme": "dark",
    "prefetch_count": 2,
    "auto_sidecar_cache": True,
    "cache_only_mode": False,
    "prefer_embedded_ocr": True,
    "auto_run_manga_ocr": True,
    "manga_ocr_tool_dir": "",
}

VALID_JLPT_LEVELS = ("N5", "N4", "N3", "N2", "N1")
RECOMMENDED_MODELS = (
    "gemini-flash-latest",
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-4-carbon",
)
DEPRECATED_DEFAULT_MODELS = {
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.5-pro",
}


class SettingsManager:
    """Thread-safe local settings manager persisted as JSON."""

    def __init__(self, settings_path: Path = SETTINGS_PATH) -> None:
        self.settings_path = settings_path
        self._lock = threading.RLock()
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        CROPS_DIR.mkdir(parents=True, exist_ok=True)

    def _read_raw(self) -> dict[str, Any]:
        if not self.settings_path.exists():
            return dict(DEFAULT_SETTINGS)
        try:
            data = json.loads(self.settings_path.read_text(encoding="utf-8"))
            merged = dict(DEFAULT_SETTINGS)
            if isinstance(data, dict):
                merged.update(data)
            # Auto-migrate retired Gemini 2.5 defaults to always-current flash alias
            if merged.get("model") in DEPRECATED_DEFAULT_MODELS:
                merged["model"] = DEFAULT_SETTINGS["model"]
            return merged
        except Exception:
            return dict(DEFAULT_SETTINGS)

    def get_all(self) -> dict[str, Any]:
        with self._lock:
            return self._read_raw()

    def get_api_key(self) -> str:
        with self._lock:
            settings = self._read_raw()
            key = (settings.get("api_key") or "").strip()
            if key:
                return key
            return (
                os.environ.get("GEMINI_API_KEY")
                or os.environ.get("GOOGLE_API_KEY")
                or ""
            ).strip()

    def get_public_settings(self) -> dict[str, Any]:
        with self._lock:
            settings = self._read_raw()
            effective_key = self.get_api_key()
            masked = ""
            if effective_key:
                if len(effective_key) > 10:
                    masked = f"{effective_key[:6]}...{effective_key[-4:]}"
                else:
                    masked = "****"
            return {
                "has_api_key": bool(effective_key),
                "api_key_masked": masked,
                "api_key_source": "settings"
                if (settings.get("api_key") or "").strip()
                else ("env" if effective_key else "none"),
                "model": settings.get("model", DEFAULT_SETTINGS["model"]),
                "recommended_models": list(RECOMMENDED_MODELS),
                "jlpt_level": settings.get("jlpt_level", DEFAULT_SETTINGS["jlpt_level"]),
                "scroll_mode": settings.get(
                    "scroll_mode", DEFAULT_SETTINGS["scroll_mode"]
                ),
                "reading_direction": settings.get(
                    "reading_direction", DEFAULT_SETTINGS["reading_direction"]
                ),
                "show_furigana": bool(settings.get("show_furigana", True)),
                "show_markers": bool(settings.get("show_markers", True)),
                "theme": settings.get("theme", DEFAULT_SETTINGS["theme"]),
                "prefetch_count": int(settings.get("prefetch_count", 2)),
                "auto_sidecar_cache": bool(settings.get("auto_sidecar_cache", True)),
                "cache_only_mode": bool(settings.get("cache_only_mode", False)),
                "prefer_embedded_ocr": bool(settings.get("prefer_embedded_ocr", True)),
                "auto_run_manga_ocr": bool(settings.get("auto_run_manga_ocr", True)),
                "manga_ocr_tool_dir": str(settings.get("manga_ocr_tool_dir", "")),
            }

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            current = self._read_raw()
            if "api_key" in patch and patch["api_key"] is not None:
                val = str(patch["api_key"]).strip()
                # Allow explicit clear via empty string only when clear_api_key is true
                if val or patch.get("clear_api_key"):
                    current["api_key"] = val
            if "model" in patch and patch["model"]:
                current["model"] = str(patch["model"]).strip()
            if "jlpt_level" in patch and patch["jlpt_level"] in VALID_JLPT_LEVELS:
                current["jlpt_level"] = patch["jlpt_level"]
            if "scroll_mode" in patch and patch["scroll_mode"] in ("vertical", "paged"):
                current["scroll_mode"] = patch["scroll_mode"]
            if "reading_direction" in patch and patch["reading_direction"] in ("rtl", "ltr"):
                current["reading_direction"] = patch["reading_direction"]
            if "show_furigana" in patch:
                current["show_furigana"] = bool(patch["show_furigana"])
            if "show_markers" in patch:
                current["show_markers"] = bool(patch["show_markers"])
            if "theme" in patch and patch["theme"] in ("dark", "light"):
                current["theme"] = patch["theme"]
            if "prefetch_count" in patch:
                current["prefetch_count"] = max(0, min(4, int(patch["prefetch_count"])))
            if "auto_sidecar_cache" in patch:
                current["auto_sidecar_cache"] = bool(patch["auto_sidecar_cache"])
            if "cache_only_mode" in patch:
                current["cache_only_mode"] = bool(patch["cache_only_mode"])
            if "prefer_embedded_ocr" in patch:
                current["prefer_embedded_ocr"] = bool(patch["prefer_embedded_ocr"])
            if "auto_run_manga_ocr" in patch:
                current["auto_run_manga_ocr"] = bool(patch["auto_run_manga_ocr"])
            if "manga_ocr_tool_dir" in patch and patch["manga_ocr_tool_dir"] is not None:
                current["manga_ocr_tool_dir"] = str(patch["manga_ocr_tool_dir"]).strip()

            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            self.settings_path.write_text(
                json.dumps(current, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            return self.get_public_settings()


settings_manager = SettingsManager()
