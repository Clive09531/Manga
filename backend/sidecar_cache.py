"""Portable sidecar `.manga-cache.json` synchronization next to manga files.

Saving a compact JSON cache alongside the PDF/CBZ/folder ensures that previously
analyzed manga never needs to be re-analyzed by Gemini, even if the user moves the
file to another folder, external drive, or computer, or resets `data/app.db`.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from typing import Any

from backend.db import Database
from backend.gemini_service import LAYOUT_VERSION

logger = logging.getLogger(__name__)

SIDECAR_FORMAT_VERSION = 1
_write_lock = threading.RLock()


def get_sidecar_path(source_path: str | Path) -> Path:
    p = Path(source_path).expanduser().resolve()
    if p.is_dir():
        return p / ".manga-cache.json"
    return Path(f"{p}.manga-cache.json")


def has_sidecar_file(source_path: str | Path) -> bool:
    try:
        return get_sidecar_path(source_path).is_file()
    except Exception:
        return False


def sync_book_to_sidecar(
    db: Database, book_hash: str, source_path: str | Path | None = None
) -> Path | None:
    """Atomically write the book's Story Bible and all cached page analyses to its sidecar JSON."""
    book = db.get_book(book_hash)
    if not book:
        return None
    target_source = source_path or book["source_path"]
    src_path = Path(target_source)
    if not src_path.exists():
        return None

    bible = db.get_story_bible(book_hash)
    analyses = db.export_book_analyses(book_hash)
    if not bible and not analyses:
        return None

    payload = {
        "format_version": SIDECAR_FORMAT_VERSION,
        "book_hash": book_hash,
        "title": book["title"],
        "page_count": int(book["page_count"]),
        "last_page": int(book["last_page"]),
        "story_bible": {
            "data": bible["data"],
            "scanned_pages": bible["scanned_pages"],
            "is_complete": bible["is_complete"],
            "updated_at": bible["updated_at"],
        }
        if bible
        else None,
        "page_analyses": analyses,
    }

    sidecar = get_sidecar_path(src_path)
    tmp_path = sidecar.with_suffix(".json.tmp")
    with _write_lock:
        try:
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            os.replace(tmp_path, sidecar)
            return sidecar
        except OSError as exc:
            logger.warning("Could not write sidecar cache %s: %s", sidecar, exc)
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            return None


def import_sidecar_if_present(
    db: Database, book_hash: str, source_path: str | Path
) -> dict[str, Any]:
    """Import Story Bible and cached page analyses from sidecar JSON if missing in SQLite."""
    sidecar = get_sidecar_path(source_path)
    result = {
        "sidecar_path": str(sidecar),
        "sidecar_exists": sidecar.is_file(),
        "imported_bible": False,
        "imported_pages": 0,
    }
    if not sidecar.is_file():
        return result

    try:
        raw = json.loads(sidecar.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Failed to parse sidecar cache %s: %s", sidecar, exc)
        return result

    if not isinstance(raw, dict):
        return result

    # 1. Import Story Bible if DB lacks one or has fewer scanned pages
    sc_bible = raw.get("story_bible")
    if isinstance(sc_bible, dict) and isinstance(sc_bible.get("data"), dict):
        existing_bible = db.get_story_bible(book_hash)
        sc_pages = sc_bible.get("scanned_pages") or []
        should_import_bible = existing_bible is None or (
            not existing_bible["is_complete"]
            and len(sc_pages) > len(existing_bible["scanned_pages"])
        )
        if should_import_bible:
            db.save_story_bible(
                book_hash=book_hash,
                data=sc_bible["data"],
                scanned_pages=[int(p) for p in sc_pages],
                is_complete=bool(sc_bible.get("is_complete", False)),
            )
            result["imported_bible"] = True

    # 2. Import page analyses that aren't in DB yet (and satisfy current LAYOUT_VERSION)
    sc_analyses = raw.get("page_analyses")
    if isinstance(sc_analyses, list):
        for entry in sc_analyses:
            if not isinstance(entry, dict):
                continue
            pno = int(entry.get("page_number", 0))
            lvl = str(entry.get("jlpt_level") or "N3")
            model = str(entry.get("model") or "cached")
            data = entry.get("data")
            if pno < 1 or not isinstance(data, dict):
                continue
            if int(data.get("layout_version", 1)) < LAYOUT_VERSION:
                continue
            existing_page = db.get_page_analysis(book_hash, pno, lvl)
            if existing_page is None:
                db.save_page_analysis(
                    book_hash=book_hash,
                    page_number=pno,
                    jlpt_level=lvl,
                    model=model,
                    data=data,
                )
                result["imported_pages"] += 1

    # 3. Restore reading position if book record is still on page 1
    sc_last_page = int(raw.get("last_page") or 1)
    book = db.get_book(book_hash)
    if book and int(book.get("last_page", 1)) == 1 and sc_last_page > 1:
        clamped = max(1, min(int(book["page_count"]), sc_last_page))
        db.update_last_page(book_hash, clamped)

    return result
