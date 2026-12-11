from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from backend.config import DB_PATH


class Database:
    """Thread-safe SQLite store for books, Story Bibles, cached analyses, and notebook."""

    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA foreign_keys=ON;")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS books (
                    book_hash TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    page_count INTEGER NOT NULL,
                    last_page INTEGER NOT NULL DEFAULT 1,
                    last_opened_at REAL NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS story_bibles (
                    book_hash TEXT PRIMARY KEY,
                    data_json TEXT NOT NULL,
                    scanned_pages_json TEXT NOT NULL DEFAULT '[]',
                    is_complete INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY (book_hash) REFERENCES books(book_hash) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS page_analyses (
                    book_hash TEXT NOT NULL,
                    page_number INTEGER NOT NULL,
                    jlpt_level TEXT NOT NULL,
                    model TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (book_hash, page_number, jlpt_level),
                    FOREIGN KEY (book_hash) REFERENCES books(book_hash) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS notebook_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_type TEXT NOT NULL,
                    expression TEXT NOT NULL,
                    reading TEXT NOT NULL DEFAULT '',
                    part_of_speech TEXT NOT NULL DEFAULT '',
                    meaning_zh TEXT NOT NULL DEFAULT '',
                    explanation_zh TEXT NOT NULL DEFAULT '',
                    jlpt_level TEXT NOT NULL DEFAULT '',
                    context_ja TEXT NOT NULL DEFAULT '',
                    context_ruby_json TEXT NOT NULL DEFAULT '[]',
                    context_zh TEXT NOT NULL DEFAULT '',
                    book_hash TEXT NOT NULL DEFAULT '',
                    book_title TEXT NOT NULL DEFAULT '',
                    page_number INTEGER NOT NULL DEFAULT 1,
                    bubble_id INTEGER NOT NULL DEFAULT 0,
                    crop_filename TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_notebook_unique
                ON notebook_items (item_type, expression, book_hash, page_number, bubble_id);

                CREATE TABLE IF NOT EXISTS web_captures (
                    series_key TEXT NOT NULL,
                    frame_hash TEXT NOT NULL,
                    jlpt_level TEXT NOT NULL,
                    page_url TEXT NOT NULL DEFAULT '',
                    page_title TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (series_key, frame_hash, jlpt_level)
                );

                CREATE INDEX IF NOT EXISTS idx_web_captures_series
                ON web_captures (series_key, updated_at DESC);
                """
            )
            self._conn.commit()
            self._purge_legacy_layouts(min_version=2)

    def _purge_legacy_layouts(self, min_version: int) -> None:
        """Remove cached page analyses generated before Set-of-Mark bubble alignment."""
        rows = self._conn.execute(
            "SELECT book_hash, page_number, jlpt_level, data_json FROM page_analyses"
        ).fetchall()
        stale_keys: list[tuple[str, int, str]] = []
        for r in rows:
            try:
                ver = int(json.loads(r["data_json"]).get("layout_version", 1))
            except Exception:
                ver = 1
            if ver < min_version:
                stale_keys.append((r["book_hash"], r["page_number"], r["jlpt_level"]))
        if stale_keys:
            self._conn.executemany(
                "DELETE FROM page_analyses WHERE book_hash = ? AND page_number = ? AND jlpt_level = ?",
                stale_keys,
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---- Books ----

    def upsert_book(
        self,
        book_hash: str,
        title: str,
        source_path: str,
        source_type: str,
        page_count: int,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM books WHERE book_hash = ?", (book_hash,)
            ).fetchone()
            if existing:
                self._conn.execute(
                    """
                    UPDATE books
                    SET title = ?, source_path = ?, source_type = ?, page_count = ?, last_opened_at = ?
                    WHERE book_hash = ?
                    """,
                    (title, source_path, source_type, page_count, now, book_hash),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO books (book_hash, title, source_path, source_type, page_count, last_page, last_opened_at, created_at)
                    VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (book_hash, title, source_path, source_type, page_count, now, now),
                )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM books WHERE book_hash = ?", (book_hash,)
            ).fetchone()
            return dict(row)

    def get_book(self, book_hash: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM books WHERE book_hash = ?", (book_hash,)
            ).fetchone()
            return dict(row) if row else None

    def list_recent_books(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT b.*,
                       (SELECT COUNT(DISTINCT pa.page_number) FROM page_analyses pa WHERE pa.book_hash = b.book_hash) AS cached_pages,
                       EXISTS(SELECT 1 FROM story_bibles sb WHERE sb.book_hash = b.book_hash) AS has_bible,
                       COALESCE((SELECT sb.is_complete FROM story_bibles sb WHERE sb.book_hash = b.book_hash), 0) AS bible_complete
                FROM books b
                ORDER BY b.last_opened_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_book(self, book_hash: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM books WHERE book_hash = ?", (book_hash,))
            self._conn.commit()
            return cur.rowcount > 0

    def update_last_page(self, book_hash: str, page_number: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE books SET last_page = ?, last_opened_at = ? WHERE book_hash = ?",
                (page_number, time.time(), book_hash),
            )
            self._conn.commit()

    # ---- Story Bibles ----

    def get_story_bible(self, book_hash: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM story_bibles WHERE book_hash = ?", (book_hash,)
            ).fetchone()
            if not row:
                return None
            return {
                "book_hash": row["book_hash"],
                "data": json.loads(row["data_json"]),
                "scanned_pages": json.loads(row["scanned_pages_json"]),
                "is_complete": bool(row["is_complete"]),
                "updated_at": row["updated_at"],
            }

    def save_story_bible(
        self,
        book_hash: str,
        data: dict[str, Any],
        scanned_pages: list[int],
        is_complete: bool,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO story_bibles (book_hash, data_json, scanned_pages_json, is_complete, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(book_hash) DO UPDATE SET
                    data_json = excluded.data_json,
                    scanned_pages_json = excluded.scanned_pages_json,
                    is_complete = excluded.is_complete,
                    updated_at = excluded.updated_at
                """,
                (
                    book_hash,
                    json.dumps(data, ensure_ascii=False),
                    json.dumps(sorted(set(scanned_pages))),
                    1 if is_complete else 0,
                    time.time(),
                ),
            )
            self._conn.commit()

    # ---- Page Analyses ----

    def get_page_analysis(
        self, book_hash: str, page_number: int, jlpt_level: str
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM page_analyses
                WHERE book_hash = ? AND page_number = ? AND jlpt_level = ?
                """,
                (book_hash, page_number, jlpt_level),
            ).fetchone()
            if not row:
                return None
            return {
                "book_hash": row["book_hash"],
                "page_number": row["page_number"],
                "jlpt_level": row["jlpt_level"],
                "model": row["model"],
                "data": json.loads(row["data_json"]),
                "updated_at": row["updated_at"],
            }

    def get_any_page_analysis(
        self, book_hash: str, page_number: int
    ) -> dict[str, Any] | None:
        """Return latest cached analysis for a page regardless of JLPT level (useful for nearby dialogue context)."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM page_analyses
                WHERE book_hash = ? AND page_number = ?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (book_hash, page_number),
            ).fetchone()
            if not row:
                return None
            return {
                "book_hash": row["book_hash"],
                "page_number": row["page_number"],
                "jlpt_level": row["jlpt_level"],
                "model": row["model"],
                "data": json.loads(row["data_json"]),
                "updated_at": row["updated_at"],
            }

    def save_page_analysis(
        self,
        book_hash: str,
        page_number: int,
        jlpt_level: str,
        model: str,
        data: dict[str, Any],
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO page_analyses (book_hash, page_number, jlpt_level, model, data_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(book_hash, page_number, jlpt_level) DO UPDATE SET
                    model = excluded.model,
                    data_json = excluded.data_json,
                    updated_at = excluded.updated_at
                """,
                (
                    book_hash,
                    page_number,
                    jlpt_level,
                    model,
                    json.dumps(data, ensure_ascii=False),
                    time.time(),
                ),
            )
            self._conn.commit()

    def get_preferred_page_analysis(
        self, book_hash: str, page_number: int, preferred_jlpt: str
    ) -> dict[str, Any] | None:
        """Return cached analysis matching preferred_jlpt, or fall back to any saved level for this page."""
        exact = self.get_page_analysis(book_hash, page_number, preferred_jlpt)
        if exact is not None:
            exact["matched_level"] = True
            return exact
        fallback = self.get_any_page_analysis(book_hash, page_number)
        if fallback is not None:
            fallback["matched_level"] = False
            return fallback
        return None

    def list_cached_pages(self, book_hash: str, jlpt_level: str | None = None) -> list[int]:
        """List distinct cached page numbers for a book (across all levels so saved pages never re-run AI)."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT DISTINCT page_number FROM page_analyses
                WHERE book_hash = ?
                ORDER BY page_number ASC
                """,
                (book_hash,),
            ).fetchall()
            return [int(r["page_number"]) for r in rows]

    def export_book_analyses(self, book_hash: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT page_number, jlpt_level, model, data_json, updated_at
                FROM page_analyses
                WHERE book_hash = ?
                ORDER BY page_number ASC, updated_at DESC
                """,
                (book_hash,),
            ).fetchall()
            return [
                {
                    "page_number": int(r["page_number"]),
                    "jlpt_level": r["jlpt_level"],
                    "model": r["model"],
                    "data": json.loads(r["data_json"]),
                    "updated_at": float(r["updated_at"]),
                }
                for r in rows
            ]

    # ---- Vocabulary & Grammar Notebook ----

    def add_notebook_item(self, item: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            existing = self._conn.execute(
                """
                SELECT * FROM notebook_items
                WHERE item_type = ? AND expression = ? AND book_hash = ? AND page_number = ? AND bubble_id = ?
                """,
                (
                    item["item_type"],
                    item["expression"],
                    item.get("book_hash", ""),
                    int(item.get("page_number", 1)),
                    int(item.get("bubble_id", 0)),
                ),
            ).fetchone()
            if existing:
                return self._format_notebook_row(existing)

            cur = self._conn.execute(
                """
                INSERT INTO notebook_items (
                    item_type, expression, reading, part_of_speech, meaning_zh,
                    explanation_zh, jlpt_level, context_ja, context_ruby_json,
                    context_zh, book_hash, book_title, page_number, bubble_id,
                    crop_filename, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item["item_type"],
                    item["expression"],
                    item.get("reading", ""),
                    item.get("part_of_speech", ""),
                    item.get("meaning_zh", ""),
                    item.get("explanation_zh", ""),
                    item.get("jlpt_level", ""),
                    item.get("context_ja", ""),
                    json.dumps(item.get("context_ruby", []), ensure_ascii=False),
                    item.get("context_zh", ""),
                    item.get("book_hash", ""),
                    item.get("book_title", ""),
                    int(item.get("page_number", 1)),
                    int(item.get("bubble_id", 0)),
                    item.get("crop_filename", ""),
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM notebook_items WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return self._format_notebook_row(row)

    def list_notebook_items(
        self,
        query: str = "",
        item_type: str = "",
        book_hash: str = "",
        jlpt_level: str = "",
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if item_type in ("vocab", "grammar"):
            clauses.append("item_type = ?")
            params.append(item_type)
        if book_hash:
            clauses.append("book_hash = ?")
            params.append(book_hash)
        if jlpt_level:
            clauses.append("jlpt_level = ?")
            params.append(jlpt_level)
        if query.strip():
            q = f"%{query.strip()}%"
            clauses.append(
                "(expression LIKE ? OR reading LIKE ? OR meaning_zh LIKE ? OR explanation_zh LIKE ? OR context_ja LIKE ? OR book_title LIKE ?)"
            )
            params.extend([q, q, q, q, q, q])

        sql = "SELECT * FROM notebook_items"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC"

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            return [self._format_notebook_row(r) for r in rows]

    def delete_notebook_item(self, item_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM notebook_items WHERE id = ?", (item_id,)
            ).fetchone()
            if not row:
                return None
            self._conn.execute("DELETE FROM notebook_items WHERE id = ?", (item_id,))
            self._conn.commit()
            return self._format_notebook_row(row)

    @staticmethod
    def _format_notebook_row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["context_ruby"] = json.loads(d.pop("context_ruby_json", "[]"))
        except Exception:
            d["context_ruby"] = []
        return d

    # ---- Web Companion Captures (Online Manga Platforms e.g. lulumiru.com) ----

    def save_web_capture(
        self,
        series_key: str,
        frame_hash: str,
        jlpt_level: str,
        page_url: str,
        page_title: str,
        model: str,
        data: dict[str, Any],
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO web_captures (
                    series_key, frame_hash, jlpt_level, page_url, page_title, model, data_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(series_key, frame_hash, jlpt_level) DO UPDATE SET
                    page_url = excluded.page_url,
                    page_title = excluded.page_title,
                    model = excluded.model,
                    data_json = excluded.data_json,
                    updated_at = excluded.updated_at
                """,
                (
                    series_key,
                    frame_hash,
                    jlpt_level,
                    page_url,
                    page_title,
                    model,
                    json.dumps(data, ensure_ascii=False),
                    time.time(),
                ),
            )
            self._conn.commit()

    def find_cached_web_capture(
        self,
        series_key: str,
        frame_hash: str,
        preferred_jlpt: str,
        max_hamming: int = 3,
    ) -> dict[str, Any] | None:
        """Find exact or perceptually near-identical cached screen analysis for this web series."""
        target_int = int(frame_hash, 16)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM web_captures
                WHERE series_key = ?
                ORDER BY (jlpt_level = ?) DESC, updated_at DESC
                LIMIT 300
                """,
                (series_key, preferred_jlpt),
            ).fetchall()

        best_row: sqlite3.Row | None = None
        best_dist = max_hamming + 1
        best_exact_level = False

        for r in rows:
            try:
                dist = (int(r["frame_hash"], 16) ^ target_int).bit_count()
            except ValueError:
                continue
            if dist > max_hamming:
                continue
            exact_lvl = r["jlpt_level"] == preferred_jlpt
            if (
                best_row is None
                or (exact_lvl and not best_exact_level and dist <= max_hamming)
                or (exact_lvl == best_exact_level and dist < best_dist)
            ):
                best_row = r
                best_dist = dist
                best_exact_level = exact_lvl
                if dist == 0 and exact_lvl:
                    break

        if best_row is None:
            return None
        return {
            "series_key": best_row["series_key"],
            "frame_hash": best_row["frame_hash"],
            "jlpt_level": best_row["jlpt_level"],
            "matched_level": best_row["jlpt_level"] == preferred_jlpt,
            "model": best_row["model"],
            "data": json.loads(best_row["data_json"]),
            "updated_at": best_row["updated_at"],
        }

    def list_recent_web_captures(
        self, series_key: str, limit: int = 4
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT frame_hash, jlpt_level, data_json, updated_at
                FROM web_captures
                WHERE series_key = ?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (series_key, limit * 2),
            ).fetchall()
        seen_frames: set[str] = set()
        out: list[dict[str, Any]] = []
        for r in rows:
            fh = r["frame_hash"]
            if fh in seen_frames:
                continue
            seen_frames.add(fh)
            out.append(
                {
                    "frame_hash": fh,
                    "jlpt_level": r["jlpt_level"],
                    "data": json.loads(r["data_json"]),
                    "updated_at": r["updated_at"],
                }
            )
            if len(out) >= limit:
                break
        out.reverse()  # chronological order (oldest -> newest)
        return out

    def count_web_series_captures(self, series_key: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(DISTINCT frame_hash) AS c FROM web_captures WHERE series_key = ?",
                (series_key,),
            ).fetchone()
            return int(row["c"]) if row else 0
