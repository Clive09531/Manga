from __future__ import annotations

import itertools
import logging
import os
import queue
import threading
import time
from collections import deque
from concurrent.futures import Future
from typing import Any

from backend.bubble_detector import detect_from_jpeg
from backend.config import SettingsManager
from backend.db import Database
from backend.gemini_service import LAYOUT_VERSION, GeminiService
from backend.manga_loader import MangaDocument
from backend.sidecar_cache import sync_book_to_sidecar

logger = logging.getLogger(__name__)

# Adaptive Story Bible scanning parameters (Cloud Gemini 1M context vs Local 32K–64K context)
SINGLE_PASS_MAX_PAGES = 50
SCAN_BATCH_SIZE = 35
OCR_SINGLE_PASS_MAX_PAGES = 100
OCR_SCAN_BATCH_SIZE = 90

LOCAL_SINGLE_PASS_MAX_PAGES = 10
LOCAL_SCAN_BATCH_SIZE = 8
LOCAL_OCR_SINGLE_PASS_MAX_PAGES = 30
LOCAL_OCR_SCAN_BATCH_SIZE = 25

# Number of concurrent page-analysis worker threads (these mostly wait on the Gemini API,
# so threads are the right tool; processes would not help). Override with the
# MANGA_ANALYSIS_WORKERS environment variable. 1 = original single-worker behaviour.
DEFAULT_ANALYSIS_WORKERS = 2


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


def _is_fresh(cached: dict[str, Any] | None) -> bool:
    if not cached:
        return False
    try:
        return int(cached.get("data", {}).get("layout_version", 1)) >= LAYOUT_VERSION
    except (TypeError, ValueError):
        return False


def build_nearby_context(
    db: Database,
    book_hash: str,
    page_number: int,
    story_bible: dict[str, Any] | None,
) -> str:
    """Assemble context from previous 2 pages' dialogues/summaries and next page's summary."""
    lines: list[str] = []
    summaries: dict[int, str] = {}
    if story_bible:
        for item in story_bible.get("page_summaries", []):
            pno = int(item.get("page_number", 0))
            if pno > 0:
                summaries[pno] = item.get("summary_zh", "")

    for prev_p in (page_number - 2, page_number - 1):
        if prev_p < 1:
            continue
        cached = db.get_any_page_analysis(book_hash, prev_p)
        if cached and cached.get("data", {}).get("bubbles"):
            bubbles = cached["data"]["bubbles"]
            snippets = []
            for b in bubbles[:10]:
                spk = b.get("speaker") or "未知"
                ja = b.get("japanese_raw", "").replace("\n", " ")
                zh = b.get("translation_zh", "").replace("\n", " ")
                snippets.append(f"  - {spk}：「{ja}」→「{zh}」")
            lines.append(f"第 {prev_p} 頁已解析對話：\n" + "\n".join(snippets))
        elif prev_p in summaries:
            lines.append(f"第 {prev_p} 頁摘要：{summaries[prev_p]}")

    if page_number in summaries:
        lines.append(f"本頁（第 {page_number} 頁）預掃描概要：{summaries[page_number]}")
    if (page_number + 1) in summaries:
        lines.append(f"下一頁（第 {page_number + 1} 頁）預掃描概要：{summaries[page_number + 1]}")

    return "\n".join(lines)


class AnalysisCoordinator:
    """Coordinates Story Bible pre-scanning, page analysis, prefetching, and batch pre-saving."""

    def __init__(
        self,
        db: Database,
        settings: SettingsManager,
        gemini: GeminiService,
    ) -> None:
        self.db = db
        self.settings = settings
        self.gemini = gemini

        self._lock = threading.RLock()
        self._documents: dict[str, MangaDocument] = {}

        # Story Bible scan status per book_hash
        self._scan_states: dict[str, dict[str, Any]] = {}
        self._scan_events: dict[str, threading.Event] = {}

        # Batch pre-analysis jobs per book_hash
        self._batch_states: dict[str, dict[str, Any]] = {}
        self._batch_cancel: dict[str, threading.Event] = {}

        # Priority queue for page analysis & prefetching
        self._counter = itertools.count()
        self._queue: queue.PriorityQueue[tuple[int, int, str, int, str, bool]] = (
            queue.PriorityQueue()
        )
        self._inflight: dict[tuple[str, int, str], Future[dict[str, Any]]] = {}
        self._stop_event = threading.Event()

        # Several worker threads pull from the same priority queue, so multiple
        # Gemini requests can be in flight at once.
        self._n_workers = _env_int("MANGA_ANALYSIS_WORKERS", DEFAULT_ANALYSIS_WORKERS)
        self._workers: list[threading.Thread] = []
        for i in range(self._n_workers):
            t = threading.Thread(
                target=self._worker_loop, name=f"manga-prefetch-worker-{i}", daemon=True
            )
            t.start()
            self._workers.append(t)

    def maybe_sync_sidecar(self, book_hash: str) -> None:
        if not self.settings.get_all().get("auto_sidecar_cache", True):
            return
        try:
            sync_book_to_sidecar(self.db, book_hash)
        except Exception:
            logger.exception("Sidecar sync failed for %s", book_hash)

    def register_document(self, doc: MangaDocument) -> None:
        with self._lock:
            existing = self._documents.get(doc.book_hash)
            if existing is not None and existing is not doc:
                existing.close()
            self._documents[doc.book_hash] = doc

    def get_document(self, book_hash: str) -> MangaDocument | None:
        # Open + register inside the lock so that several worker threads asking for
        # the same not-yet-open book can't each create their own MangaDocument
        # (register_document would close the one another thread is still using).
        with self._lock:
            doc = self._documents.get(book_hash)
            if doc is not None:
                return doc
            book = self.db.get_book(book_hash)
            if not book:
                return None
            try:
                doc = MangaDocument(book["source_path"])
            except Exception:
                return None
            self._documents[book_hash] = doc
            return doc

    def shutdown(self) -> None:
        self._stop_event.set()
        for ev in list(self._batch_cancel.values()):
            ev.set()
        # One sentinel per worker so every blocked worker wakes up immediately.
        for _ in self._workers:
            self._queue.put((999, next(self._counter), "", 0, "", False))
        with self._lock:
            for doc in self._documents.values():
                doc.close()
            self._documents.clear()

    # ---- Stage 1: Story Bible Pre-scan (with Incremental Resume) ----

    def get_scan_state(self, book_hash: str) -> dict[str, Any]:
        with self._lock:
            state = self._scan_states.get(book_hash)
            if state:
                return dict(state)
        bible = self.db.get_story_bible(book_hash)
        book = self.db.get_book(book_hash)
        total = int(book["page_count"]) if book else 0
        if bible and bible["is_complete"]:
            return {
                "book_hash": book_hash,
                "status": "completed",
                "ready_to_read": True,
                "scanned_count": len(bible["scanned_pages"]),
                "total_pages": total,
                "current_batch": 1,
                "total_batches": 1,
                "message": "已載入本機快取的劇情大綱與角色譯名表（免重新掃描）",
                "error": "",
                "bible": bible["data"],
            }
        return {
            "book_hash": book_hash,
            "status": "idle",
            "ready_to_read": bool(bible),
            "scanned_count": len(bible["scanned_pages"]) if bible else 0,
            "total_pages": total,
            "current_batch": 0,
            "total_batches": 0,
            "message": (
                f"已載入部分大綱快取（{len(bible['scanned_pages'])}/{total} 頁）"
                if bible
                else "尚未執行整話預掃描"
            ),
            "error": "",
            "bible": bible["data"] if bible else None,
        }

    def start_story_bible_scan(
        self, book_hash: str, start_page: int = 1, force: bool = False
    ) -> dict[str, Any]:
        doc = self.get_document(book_hash)
        if not doc:
            raise ValueError("找不到已開啟的漫畫檔案。")

        with self._lock:
            existing_state = self._scan_states.get(book_hash)
            if existing_state and existing_state.get("status") == "scanning":
                return dict(existing_state)

            cached_bible = self.db.get_story_bible(book_hash)
            already_scanned: set[int] = (
                set()
                if force or not cached_bible
                else {int(p) for p in cached_bible["scanned_pages"]}
            )

            if not force and cached_bible and (
                cached_bible["is_complete"] or len(already_scanned) >= doc.page_count
            ):
                if not cached_bible["is_complete"]:
                    self.db.save_story_bible(
                        book_hash, cached_bible["data"], list(already_scanned), True
                    )
                state = {
                    "book_hash": book_hash,
                    "status": "completed",
                    "ready_to_read": True,
                    "scanned_count": len(already_scanned),
                    "total_pages": doc.page_count,
                    "current_batch": 1,
                    "total_batches": 1,
                    "message": "已載入本機快取的劇情大綱與角色譯名表（免重新掃描）",
                    "error": "",
                    "bible": cached_bible["data"],
                }
                self._scan_states[book_hash] = state
                return dict(state)

            cfg = self.settings.get_all()
            if cfg.get("cache_only_mode") and not force:
                state = {
                    "book_hash": book_hash,
                    "status": "idle",
                    "ready_to_read": True,
                    "scanned_count": len(already_scanned),
                    "total_pages": doc.page_count,
                    "current_batch": 0,
                    "total_batches": 0,
                    "message": "目前為「僅讀快取」模式，已暫停自動預掃描。",
                    "error": "",
                    "bible": cached_bible["data"] if cached_bible else None,
                }
                self._scan_states[book_hash] = state
                return dict(state)

            if not self.settings.is_ai_ready():
                state = {
                    "book_hash": book_hash,
                    "status": "needs_key",
                    "ready_to_read": True,
                    "scanned_count": len(already_scanned),
                    "total_pages": doc.page_count,
                    "current_batch": 0,
                    "total_batches": 0,
                    "message": (
                        "尚未完成 AI 設定（仍可直接閱讀所有已存快取頁面）。"
                        if self.db.list_cached_pages(book_hash)
                        else "請先於右上角「設定」選擇本地模型或輸入 Gemini API Key，即可開始整話預掃描與即時解析。"
                    ),
                    "error": "",
                    "bible": cached_bible["data"] if cached_bible else None,
                }
                self._scan_states[book_hash] = state
                return dict(state)

            use_ocr = bool(doc.has_ocr_text and cfg.get("prefer_embedded_ocr", True))
            is_local = self.settings.get_provider() == "local"
            batches = self._plan_scan_batches(
                doc.page_count,
                start_page,
                already_scanned,
                use_ocr=use_ocr,
                is_local=is_local,
            )
            if not batches:
                state = self.get_scan_state(book_hash)
                self._scan_states[book_hash] = state
                return dict(state)

            ready_now = start_page in already_scanned and bool(cached_bible)
            ready_event = threading.Event()
            if ready_now:
                ready_event.set()
            self._scan_events[book_hash] = ready_event
            mode_hint = "（內嵌 OCR 純文字模式・免傳圖片）" if use_ocr else ""
            state = {
                "book_hash": book_hash,
                "status": "scanning",
                "ready_to_read": ready_now,
                "scanned_count": len(already_scanned),
                "total_pages": doc.page_count,
                "current_batch": 1,
                "total_batches": len(batches),
                "message": (
                    f"正在續掃剩餘第 {batches[0][0]}–{batches[0][-1]} 頁{mode_hint}（已跳過先前掃過的 {len(already_scanned)} 頁）…"
                    if already_scanned
                    else f"正在快速預掃描第 {batches[0][0]}–{batches[0][-1]} 頁以建立劇情大綱與角色表{mode_hint}…"
                ),
                "error": "",
                "bible": None if force else (cached_bible["data"] if cached_bible else None),
            }
            self._scan_states[book_hash] = state

            t = threading.Thread(
                target=self._run_scan_batches,
                args=(book_hash, doc, batches, force, ready_event, use_ocr),
                name=f"story-scan-{book_hash[:8]}",
                daemon=True,
            )
            t.start()
            return dict(state)

    @staticmethod
    def _plan_scan_batches(
        page_count: int,
        start_page: int,
        already_scanned: set[int] | None = None,
        use_ocr: bool = False,
        is_local: bool = False,
    ) -> list[list[int]]:
        done = already_scanned or set()
        remaining = [p for p in range(1, page_count + 1) if p not in done]
        if not remaining:
            return []
        if is_local:
            single_max = (
                LOCAL_OCR_SINGLE_PASS_MAX_PAGES
                if use_ocr
                else LOCAL_SINGLE_PASS_MAX_PAGES
            )
            batch_sz = LOCAL_OCR_SCAN_BATCH_SIZE if use_ocr else LOCAL_SCAN_BATCH_SIZE
        else:
            single_max = (
                OCR_SINGLE_PASS_MAX_PAGES if use_ocr else SINGLE_PASS_MAX_PAGES
            )
            batch_sz = OCR_SCAN_BATCH_SIZE if use_ocr else SCAN_BATCH_SIZE
        if len(remaining) <= single_max and not done:
            return [remaining]

        batches = [
            remaining[i : i + batch_sz]
            for i in range(0, len(remaining), batch_sz)
        ]
        # Prioritize the batch closest to start_page so the user can start reading quickly
        target_idx = min(
            range(len(batches)),
            key=lambda idx: min(abs(p - start_page) for p in batches[idx]),
        )
        if target_idx != 0:
            prioritized = batches.pop(target_idx)
            batches.insert(0, prioritized)
        return batches

    def _run_scan_batches(
        self,
        book_hash: str,
        doc: MangaDocument,
        batches: list[list[int]],
        force: bool,
        ready_event: threading.Event,
        use_ocr: bool = False,
    ) -> None:
        scanned_pages: list[int] = []
        current_bible: dict[str, Any] | None = None
        if not force:
            cached = self.db.get_story_bible(book_hash)
            if cached:
                current_bible = cached["data"]
                scanned_pages = list(cached["scanned_pages"])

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
        mode_tag = "（OCR 純文字直讀）" if use_ocr else ""

        try:
            for b_idx, page_list in enumerate(batches, start=1):
                with self._lock:
                    self._scan_states[book_hash].update(
                        {
                            "current_batch": b_idx,
                            "message": f"正在快速預掃描第 {page_list[0]}–{page_list[-1]} 頁{mode_tag}（第 {b_idx}/{len(batches)} 批）…",
                        }
                    )

                if use_ocr:
                    page_texts = [
                        (pno, doc.extract_raw_page_text(pno)) for pno in page_list
                    ]
                    current_bible = self.gemini.scan_story_bible_text_batch(
                        page_texts=page_texts,
                        book_title=doc.title,
                        model=model,
                        api_key=api_key,
                        existing_bible=current_bible,
                        **provider_kwargs,
                    )
                else:
                    page_images: list[tuple[int, bytes]] = []
                    for pno in page_list:
                        img_bytes, _, _ = doc.render_page_jpeg(
                            pno, max_width=768, quality=70
                        )
                        page_images.append((pno, img_bytes))

                    current_bible = self.gemini.scan_story_bible_batch(
                        page_images=page_images,
                        book_title=doc.title,
                        model=model,
                        api_key=api_key,
                        existing_bible=current_bible,
                        **provider_kwargs,
                    )
                scanned_pages = sorted(set(scanned_pages) | set(page_list))
                is_complete = len(scanned_pages) >= doc.page_count
                self.db.save_story_bible(
                    book_hash=book_hash,
                    data=current_bible,
                    scanned_pages=scanned_pages,
                    is_complete=is_complete,
                )
                self.maybe_sync_sidecar(book_hash)

                with self._lock:
                    self._scan_states[book_hash].update(
                        {
                            "scanned_count": len(scanned_pages),
                            "ready_to_read": True,
                            "bible": current_bible,
                            "status": "completed" if is_complete else "scanning",
                            "message": (
                                f"預掃描完成！已建立 {len(current_bible.get('characters', []))} 位角色與全篇劇情大綱。"
                                if is_complete
                                else f"前段預掃描完成，可立即開始閱讀；背景持續建立後續章節上下文（{len(scanned_pages)}/{doc.page_count} 頁）…"
                            ),
                        }
                    )
                ready_event.set()
        except Exception as exc:
            logger.exception("Story Bible batch scan error")
            with self._lock:
                self._scan_states[book_hash].update(
                    {
                        "status": "error",
                        "ready_to_read": True,
                        "error": str(exc),
                        "message": f"預掃描未完成：{exc}",
                    }
                )
            ready_event.set()

    # ---- Stage 2: Page Analysis & Background Prefetch ----

    def get_or_analyze_page(
        self,
        book_hash: str,
        page_number: int,
        jlpt_level: str | None = None,
        force: bool = False,
        trigger_prefetch: bool = True,
    ) -> dict[str, Any]:
        doc = self.get_document(book_hash)
        if not doc:
            raise ValueError("找不到指定的漫畫檔案。")
        if page_number < 1 or page_number > doc.page_count:
            raise ValueError(f"頁碼超出範圍（1–{doc.page_count}）。")

        cfg = self.settings.get_all()
        level = jlpt_level or cfg["jlpt_level"]

        # 1. Always check local cache FIRST (even without API key or across JLPT changes!)
        if not force:
            cached = self.db.get_preferred_page_analysis(book_hash, page_number, level)
            if _is_fresh(cached):
                if trigger_prefetch:
                    self.schedule_prefetch(book_hash, page_number, level)
                return {
                    "cached": True,
                    "matched_level": bool(cached.get("matched_level", True)),
                    "page_number": page_number,
                    "jlpt_level": cached["jlpt_level"],
                    "requested_jlpt_level": level,
                    "model": cached["model"],
                    "data": cached["data"],
                }

            # Not in cache: respect Cache-Only mode and missing API key cleanly without calling AI
            if cfg.get("cache_only_mode"):
                return {
                    "cached": False,
                    "cache_only_miss": True,
                    "page_number": page_number,
                    "jlpt_level": level,
                    "model": "",
                    "data": None,
                }
            if not self.settings.is_ai_ready():
                return {
                    "cached": False,
                    "needs_api_key": True,
                    "page_number": page_number,
                    "jlpt_level": level,
                    "model": "",
                    "data": None,
                }

        # Wait briefly if the initial Story Bible batch is actively scanning
        with self._lock:
            scan_event = self._scan_events.get(book_hash)
            scan_state = self._scan_states.get(book_hash)
        if scan_event and scan_state and not scan_state.get("ready_to_read"):
            scan_event.wait(timeout=90.0)

        fut = self._enqueue_page(book_hash, page_number, level, priority=0, force=force)
        result = fut.result()

        if trigger_prefetch:
            self.schedule_prefetch(book_hash, page_number, level)
        return result

    def schedule_prefetch(self, book_hash: str, current_page: int, jlpt_level: str) -> None:
        cfg = self.settings.get_all()
        if cfg.get("cache_only_mode"):
            return
        doc = self.get_document(book_hash)
        if not doc or not self.settings.is_ai_ready():
            return
        prefetch_count = int(cfg.get("prefetch_count", 2))
        for offset in range(1, prefetch_count + 1):
            target = current_page + offset
            if target > doc.page_count:
                break
            if _is_fresh(
                self.db.get_preferred_page_analysis(book_hash, target, jlpt_level)
            ):
                continue
            self._enqueue_page(book_hash, target, jlpt_level, priority=offset, force=False)

    # ---- Optional Background Batch Pre-Analyze (Save Whole Chapter/Book) ----

    def get_batch_state(self, book_hash: str) -> dict[str, Any]:
        with self._lock:
            st = self._batch_states.get(book_hash)
            if st:
                return dict(st)
        return {
            "book_hash": book_hash,
            "status": "idle",
            "start_page": 1,
            "end_page": 1,
            "done_count": 0,
            "total_target": 0,
            "current_page": 0,
            "message": "",
        }

    def start_batch_analyze(
        self,
        book_hash: str,
        start_page: int = 1,
        end_page: int | None = None,
        jlpt_level: str | None = None,
    ) -> dict[str, Any]:
        doc = self.get_document(book_hash)
        if not doc:
            raise ValueError("找不到指定的漫畫檔案。")
        if not self.settings.is_ai_ready():
            raise ValueError("請先於「設定」設定本地模型連線或輸入 Gemini API Key。")

        s_page = max(1, min(doc.page_count, int(start_page)))
        e_page = max(s_page, min(doc.page_count, int(end_page or doc.page_count)))
        level = jlpt_level or self.settings.get_all()["jlpt_level"]

        with self._lock:
            cur = self._batch_states.get(book_hash)
            if cur and cur.get("status") == "running":
                return dict(cur)

            cancel_ev = threading.Event()
            self._batch_cancel[book_hash] = cancel_ev
            target_pages = list(range(s_page, e_page + 1))
            state = {
                "book_hash": book_hash,
                "status": "running",
                "start_page": s_page,
                "end_page": e_page,
                "done_count": 0,
                "total_target": len(target_pages),
                "current_page": s_page,
                "message": f"準備背景預存第 {s_page}–{e_page} 頁…",
            }
            self._batch_states[book_hash] = state

            t = threading.Thread(
                target=self._run_batch_analyze,
                args=(book_hash, target_pages, level, cancel_ev),
                name=f"batch-save-{book_hash[:8]}",
                daemon=True,
            )
            t.start()
            return dict(state)

    def stop_batch_analyze(self, book_hash: str) -> dict[str, Any]:
        with self._lock:
            ev = self._batch_cancel.get(book_hash)
            if ev:
                ev.set()
            st = self._batch_states.get(book_hash)
            if st and st.get("status") == "running":
                st["status"] = "stopped"
                st["message"] = f"已暫停預存（已完成 {st['done_count']}/{st['total_target']} 頁）"
                return dict(st)
        return self.get_batch_state(book_hash)

    def _run_batch_analyze(
        self,
        book_hash: str,
        target_pages: list[int],
        jlpt_level: str,
        cancel_ev: threading.Event,
    ) -> None:
        """Pre-save pages using a sliding window of `self._n_workers` in-flight pages.

        With one worker this behaves exactly like the original sequential version.
        With more, up to N pages are analysed concurrently (their "nearby context" may
        then fall back to Story Bible page summaries instead of the just-analysed
        previous page's dialogue).
        """
        done = 0
        total = len(target_pages)
        window = max(1, self._n_workers)
        pending: deque[tuple[int, Future[dict[str, Any]]]] = deque()

        def _stopped() -> None:
            with self._lock:
                self._batch_states[book_hash].update(
                    {
                        "status": "stopped",
                        "message": f"已暫停預存（已存妥 {done}/{total} 頁）",
                    }
                )

        def _drain_one() -> None:
            nonlocal done
            _pno, fut = pending.popleft()
            fut.result()
            done += 1
            with self._lock:
                self._batch_states[book_hash].update(
                    {
                        "done_count": done,
                        "message": f"已存妥 {done}/{total} 頁",
                    }
                )

        try:
            for pno in target_pages:
                if cancel_ev.is_set() or self._stop_event.is_set():
                    _stopped()
                    return

                existing = self.db.get_preferred_page_analysis(book_hash, pno, jlpt_level)
                if _is_fresh(existing):
                    done += 1
                    with self._lock:
                        self._batch_states[book_hash].update(
                            {
                                "done_count": done,
                                "current_page": pno,
                                "message": f"第 {pno} 頁已有快取，自動跳過（{done}/{total}）",
                            }
                        )
                    continue

                with self._lock:
                    self._batch_states[book_hash].update(
                        {
                            "current_page": pno,
                            "message": f"正在解析並永久保存第 {pno} 頁（{done + 1}/{total}）…",
                        }
                    )
                fut = self._enqueue_page(
                    book_hash, pno, jlpt_level, priority=5, force=False
                )
                pending.append((pno, fut))
                while len(pending) >= window:
                    _drain_one()
                    if cancel_ev.is_set() or self._stop_event.is_set():
                        _stopped()
                        return

            while pending:
                if cancel_ev.is_set() or self._stop_event.is_set():
                    _stopped()
                    return
                _drain_one()

            self.maybe_sync_sidecar(book_hash)
            with self._lock:
                self._batch_states[book_hash].update(
                    {
                        "status": "completed",
                        "done_count": total,
                        "message": f"預存完成！第 {target_pages[0]}–{target_pages[-1]} 頁已永久保存。",
                    }
                )
        except Exception as exc:
            logger.exception("Batch pre-analyze failed")
            with self._lock:
                self._batch_states[book_hash].update(
                    {
                        "status": "error",
                        "message": f"批次預存中斷（已存 {done}/{total} 頁）：{exc}",
                    }
                )

    def _enqueue_page(
        self,
        book_hash: str,
        page_number: int,
        jlpt_level: str,
        priority: int,
        force: bool,
    ) -> Future[dict[str, Any]]:
        key = (book_hash, page_number, jlpt_level)
        with self._lock:
            existing = self._inflight.get(key)
            if existing is not None and not existing.done() and not force:
                return existing
            fut: Future[dict[str, Any]] = Future()
            self._inflight[key] = fut
            self._queue.put(
                (priority, next(self._counter), book_hash, page_number, jlpt_level, force)
            )
            return fut

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                priority, _, book_hash, page_number, jlpt_level, force = self._queue.get(
                    timeout=0.5
                )
            except queue.Empty:
                continue

            if not book_hash or self._stop_event.is_set():
                break

            key = (book_hash, page_number, jlpt_level)
            with self._lock:
                fut = self._inflight.get(key)

            if fut is None or fut.done():
                continue

            try:
                if not force:
                    cached = self.db.get_preferred_page_analysis(
                        book_hash, page_number, jlpt_level
                    )
                    if _is_fresh(cached):
                        result = {
                            "cached": True,
                            "matched_level": bool(cached.get("matched_level", True)),
                            "page_number": page_number,
                            "jlpt_level": cached["jlpt_level"],
                            "requested_jlpt_level": jlpt_level,
                            "model": cached["model"],
                            "data": cached["data"],
                        }
                        if not fut.done():
                            fut.set_result(result)
                        continue

                doc = self.get_document(book_hash)
                if not doc:
                    raise ValueError("漫畫檔案已關閉或不存在。")

                cfg = self.settings.get_all()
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

                bible_record = self.db.get_story_bible(book_hash)
                bible_data = bible_record["data"] if bible_record else None
                nearby_ctx = build_nearby_context(
                    self.db, book_hash, page_number, bible_data
                )

                use_ocr = bool(doc.has_ocr_text and cfg.get("prefer_embedded_ocr", True))
                ocr_units = doc.extract_page_ocr_units(page_number) if use_ocr else []

                if use_ocr and (ocr_units or not force):
                    analysis_data = self.gemini.analyze_page_from_ocr(
                        page_number=page_number,
                        ocr_units=ocr_units,
                        jlpt_level=jlpt_level,
                        model=model,
                        api_key=api_key,
                        story_bible=bible_data,
                        nearby_context=nearby_ctx,
                        **provider_kwargs,
                    )
                else:
                    img_bytes, _, _ = doc.render_page_jpeg(
                        page_number, max_width=1600, quality=88
                    )
                    candidate_boxes: list[list[int]] = []
                    annotated: bytes | None = None
                    try:
                        candidate_boxes, annotated = detect_from_jpeg(img_bytes)
                    except Exception:
                        logger.exception(
                            "Local bubble detection failed on page %s", page_number
                        )

                    analysis_data = self.gemini.analyze_page(
                        page_number=page_number,
                        image_bytes=img_bytes,
                        jlpt_level=jlpt_level,
                        model=model,
                        api_key=api_key,
                        story_bible=bible_data,
                        nearby_context=nearby_ctx,
                        candidate_boxes=candidate_boxes,
                        annotated_image_bytes=annotated,
                        **provider_kwargs,
                    )
                analysis_data["layout_version"] = LAYOUT_VERSION
                self.db.save_page_analysis(
                    book_hash=book_hash,
                    page_number=page_number,
                    jlpt_level=jlpt_level,
                    model=model,
                    data=analysis_data,
                )
                self.maybe_sync_sidecar(book_hash)
                result = {
                    "cached": False,
                    "matched_level": True,
                    "page_number": page_number,
                    "jlpt_level": jlpt_level,
                    "requested_jlpt_level": jlpt_level,
                    "model": model,
                    "data": analysis_data,
                }
                if not fut.done():
                    fut.set_result(result)
            except Exception as exc:
                if priority > 0:
                    logger.warning(
                        "Background prefetch failed for page %s: %s", page_number, exc
                    )
                if not fut.done():
                    fut.set_exception(exc)
            finally:
                with self._lock:
                    if self._inflight.get(key) is fut:
                        self._inflight.pop(key, None)
                if priority > 0:
                    time.sleep(0.25)