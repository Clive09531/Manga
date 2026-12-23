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

VALID_AI_PROVIDERS = ("gemini", "local")
DEFAULT_LOCAL_API_BASE = "http://100.88.71.67:8080/v1"

DEFAULT_SETTINGS: dict[str, Any] = {
    "ai_provider": "gemini",  # "gemini" or "local" (OpenAI-compatible server: llama.cpp / Tailscale / Ollama / LM Studio)
    "api_key": "",
    "model": "gemini-flash-latest",
    "local_api_base": DEFAULT_LOCAL_API_BASE,
    "local_api_key": "",
    "local_model": "qwen4-35b-a3b",
    "local_enable_thinking": False,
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
RECOMMENDED_LOCAL_MODELS = (
    "qwen4-35b-a3b",
    "qwen3.8-27b-uncensored",
    "qwen3.8-27b",
)
DEPRECATED_DEFAULT_MODELS = {
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.5-pro",
}


def normalize_openai_base_url(raw_url: str) -> str:
    """Normalize an OpenAI-compatible server URL so bare host:port automatically resolves to /v1."""
    url = (raw_url or "").strip().rstrip("/")
    if not url:
        return ""
    if not (url.startswith("http://") or url.startswith("https://")):
        url = "http://" + url
    # Strip accidental /chat/completions or /models suffix if user pasted a full endpoint
    for suffix in ("/chat/completions", "/models"):
        if url.endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
    # If user entered bare http://host:port with no path segment, append /v1
    scheme_sep = url.find("://")
    after_scheme = url[scheme_sep + 3 :] if scheme_sep >= 0 else url
    if "/" not in after_scheme:
        url = url + "/v1"
    return url


def _mask_secret(secret: str) -> str:
    if not secret:
        return ""
    if len(secret) > 10:
        return f"{secret[:6]}...{secret[-4:]}"
    return "****"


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
            data = json.loads(self.settings_path.read_text(encoding="utf-8-sig"))
            merged = dict(DEFAULT_SETTINGS)
            if isinstance(data, dict):
                merged.update(data)
            if merged.get("ai_provider") not in VALID_AI_PROVIDERS:
                merged["ai_provider"] = "gemini"
            # Auto-migrate retired Gemini 2.5 defaults to always-current flash alias
            if merged.get("model") in DEPRECATED_DEFAULT_MODELS:
                merged["model"] = DEFAULT_SETTINGS["model"]
            merged["local_api_base"] = (
                normalize_openai_base_url(str(merged.get("local_api_base") or ""))
                or DEFAULT_LOCAL_API_BASE
            )
            return merged
        except Exception:
            return dict(DEFAULT_SETTINGS)

    def get_all(self) -> dict[str, Any]:
        with self._lock:
            return self._read_raw()

    def get_provider(self) -> str:
        with self._lock:
            p = self._read_raw().get("ai_provider", "gemini")
            return p if p in VALID_AI_PROVIDERS else "gemini"

    def get_gemini_api_key(self) -> str:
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

    def get_local_api_base(self) -> str:
        with self._lock:
            settings = self._read_raw()
            base = normalize_openai_base_url(str(settings.get("local_api_base") or ""))
            if base:
                return base
            env_base = normalize_openai_base_url(
                os.environ.get("LOCAL_LLM_BASE_URL")
                or os.environ.get("OPENAI_BASE_URL")
                or ""
            )
            return env_base or DEFAULT_LOCAL_API_BASE

    def get_local_api_key(self) -> str:
        with self._lock:
            settings = self._read_raw()
            key = (settings.get("local_api_key") or "").strip()
            if key:
                return key
            return (
                os.environ.get("LOCAL_LLM_API_KEY")
                or os.environ.get("OPENAI_API_KEY")
                or ""
            ).strip()

    def get_api_key(self) -> str:
        """Return the effective API key for the active provider."""
        if self.get_provider() == "local":
            return self.get_local_api_key()
        return self.get_gemini_api_key()

    def get_active_model(self) -> str:
        with self._lock:
            settings = self._read_raw()
            if settings.get("ai_provider") == "local":
                return (
                    str(settings.get("local_model") or "").strip()
                    or DEFAULT_SETTINGS["local_model"]
                )
            return (
                str(settings.get("model") or "").strip()
                or DEFAULT_SETTINGS["model"]
            )

    def is_ai_ready(self) -> bool:
        """Whether the active AI provider has sufficient configuration to accept requests.

        Gemini requires a non-empty API key; Local OpenAI-compatible servers require a base URL
        and model name (API key is optional for Ollama / LM Studio, supported for llama-server).
        """
        with self._lock:
            settings = self._read_raw()
            if settings.get("ai_provider") == "local":
                return bool(self.get_local_api_base() and self.get_active_model())
            return bool(self.get_gemini_api_key())

    def get_ai_call_config(self) -> dict[str, Any]:
        """Return unified provider parameters for AI service calls."""
        with self._lock:
            settings = self._read_raw()
            provider = (
                "local" if settings.get("ai_provider") == "local" else "gemini"
            )
            if provider == "local":
                return {
                    "provider": "local",
                    "model": self.get_active_model(),
                    "api_key": self.get_local_api_key(),
                    "api_base": self.get_local_api_base(),
                    "enable_thinking": bool(settings.get("local_enable_thinking", False)),
                }
            return {
                "provider": "gemini",
                "model": self.get_active_model(),
                "api_key": self.get_gemini_api_key(),
                "api_base": "",
                "enable_thinking": False,
            }

    def get_public_settings(self) -> dict[str, Any]:
        with self._lock:
            settings = self._read_raw()
            provider = settings.get("ai_provider", "gemini")
            gemini_key = self.get_gemini_api_key()
            local_key = self.get_local_api_key()
            local_base = self.get_local_api_base()
            ready = self.is_ai_ready()
            return {
                "ai_provider": provider,
                "has_api_key": ready,
                "has_gemini_api_key": bool(gemini_key),
                "api_key_masked": _mask_secret(gemini_key),
                "api_key_source": "settings"
                if (settings.get("api_key") or "").strip()
                else ("env" if gemini_key else "none"),
                "model": settings.get("model", DEFAULT_SETTINGS["model"]),
                "recommended_models": list(RECOMMENDED_MODELS),
                "local_api_base": local_base,
                "has_local_api_key": bool(local_key),
                "local_api_key_masked": _mask_secret(local_key),
                "local_api_key_source": "settings"
                if (settings.get("local_api_key") or "").strip()
                else ("env" if local_key else "none"),
                "local_model": settings.get(
                    "local_model", DEFAULT_SETTINGS["local_model"]
                ),
                "local_enable_thinking": bool(
                    settings.get("local_enable_thinking", False)
                ),
                "recommended_local_models": list(RECOMMENDED_LOCAL_MODELS),
                "active_model": self.get_active_model(),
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
            if "ai_provider" in patch and patch["ai_provider"] in VALID_AI_PROVIDERS:
                current["ai_provider"] = patch["ai_provider"]
            if "api_key" in patch and patch["api_key"] is not None:
                val = str(patch["api_key"]).strip()
                if val or patch.get("clear_api_key"):
                    current["api_key"] = val
            if "model" in patch and patch["model"]:
                current["model"] = str(patch["model"]).strip()
            if "local_api_base" in patch and patch["local_api_base"] is not None:
                norm_base = normalize_openai_base_url(str(patch["local_api_base"]))
                if norm_base:
                    current["local_api_base"] = norm_base
            if "local_api_key" in patch and patch["local_api_key"] is not None:
                lval = str(patch["local_api_key"]).strip()
                if lval or patch.get("clear_local_api_key"):
                    current["local_api_key"] = lval
            if "local_model" in patch and patch["local_model"]:
                current["local_model"] = str(patch["local_model"]).strip()
            if "local_enable_thinking" in patch:
                current["local_enable_thinking"] = bool(patch["local_enable_thinking"])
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
