from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.config import (
    CROPS_DIR,
    FRONTEND_DIR,
    SettingsManager,
    normalize_openai_base_url,
    settings_manager,
)
from backend.db import Database
from backend.exporter import export_anki_csv, export_anki_zip, export_markdown
from backend.gemini_service import GeminiService, GeminiServiceError
from backend.manga_loader import MangaDocument
from backend.manga_ocr_runner import (
    MangaOCRJobManager,
    find_existing_ocr_pdf,
    find_manga_ocr_environment,
    has_ocr_filename_marker,
)
from backend.prefetch_manager import AnalysisCoordinator
from backend.sidecar_cache import (
    get_sidecar_path,
    has_sidecar_file,
    import_sidecar_if_present,
    sync_book_to_sidecar,
)
from backend.web_companion import WebCompanionService


class OpenBookRequest(BaseModel):
    path: str
    skip_auto_ocr: bool = False


class SettingsUpdateRequest(BaseModel):
    ai_provider: str | None = None
    api_key: str | None = None
    clear_api_key: bool = False
    model: str | None = None
    local_api_base: str | None = None
    local_api_key: str | None = None
    clear_local_api_key: bool = False
    local_model: str | None = None
    local_enable_thinking: bool | None = None
    jlpt_level: str | None = None
    scroll_mode: str | None = None
    reading_direction: str | None = None
    show_furigana: bool | None = None
    show_markers: bool | None = None
    theme: str | None = None
    prefetch_count: int | None = None
    auto_sidecar_cache: bool | None = None
    cache_only_mode: bool | None = None
    prefer_embedded_ocr: bool | None = None
    auto_run_manga_ocr: bool | None = None
    manga_ocr_tool_dir: str | None = None


class BatchAnalyzeRequest(BaseModel):
    start_page: int = 1
    end_page: int | None = None
    jlpt_level: str | None = None


class ProgressRequest(BaseModel):
    page_number: int


class BubbleBoxUpdateRequest(BaseModel):
    jlpt_level: str
    box_2d: list[int] = Field(min_length=4, max_length=4)


class NotebookCreateRequest(BaseModel):
    item_type: str = Field(pattern="^(vocab|grammar)$")
    expression: str
    reading: str = ""
    part_of_speech: str = ""
    meaning_zh: str = ""
    explanation_zh: str = ""
    jlpt_level: str = ""
    context_ja: str = ""
    context_ruby: list[dict[str, str]] = Field(default_factory=list)
    context_zh: str = ""
    book_hash: str = ""
    book_title: str = ""
    page_number: int = 1
    bubble_id: int = 0
    box_2d: list[int] = Field(default_factory=list)
    capture_id: str = ""


class WebCaptureAnalyzeRequest(BaseModel):
    image_data: str
    page_url: str = ""
    page_title: str = ""
    tab_key: str = "default"
    jlpt_level: str | None = None
    force: bool = False
    auto_triggered: bool = False


def create_app(
    db: Database | None = None,
    settings: SettingsManager | None = None,
    gemini: GeminiService | None = None,
    crops_dir: Path | None = None,
    ocr_manager: MangaOCRJobManager | None = None,
    web_companion: WebCompanionService | None = None,
) -> FastAPI:
    app = FastAPI(title="日文漫畫即時文法翻譯閱讀器")
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^((chrome|safari-web|moz)-extension://.*|http://127\.0\.0\.1(:\d+)?|http://localhost(:\d+)?)$",
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app_db = db or Database()
    app_settings = settings or settings_manager
    app_gemini = gemini or GeminiService()
    app_crops_dir = crops_dir or CROPS_DIR
    app_crops_dir.mkdir(parents=True, exist_ok=True)
    app_ocr_manager = ocr_manager or MangaOCRJobManager()
    app_web_companion = web_companion or WebCompanionService(
        db=app_db, settings=app_settings, gemini=app_gemini
    )

    coordinator = AnalysisCoordinator(
        db=app_db, settings=app_settings, gemini=app_gemini
    )

    # Expose components on app.state for desktop bridge & testing
    app.state.db = app_db
    app.state.settings = app_settings
    app.state.gemini = app_gemini
    app.state.coordinator = coordinator
    app.state.crops_dir = app_crops_dir
    app.state.ocr_manager = app_ocr_manager
    app.state.web_companion = app_web_companion

    if FRONTEND_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")
    app.mount("/crops", StaticFiles(directory=str(app_crops_dir)), name="crops")

    @app.get("/")
    def serve_index() -> FileResponse:
        return FileResponse(str(FRONTEND_DIR / "index.html"))

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    # ---- Settings ----

    @app.get("/api/settings")
    def get_settings() -> dict[str, Any]:
        pub = app_settings.get_public_settings()
        env_info = find_manga_ocr_environment(pub.get("manga_ocr_tool_dir", ""))
        pub["manga_ocr_available"] = bool(
            env_info["available"] or app_ocr_manager._custom_runner is not None
        )
        pub["manga_ocr_resolved_dir"] = env_info.get("tool_dir", "")
        return pub

    @app.post("/api/settings")
    def update_settings(payload: SettingsUpdateRequest) -> dict[str, Any]:
        patch = payload.model_dump(exclude_none=True)
        return app_settings.update(patch)

    @app.get("/api/models")
    def list_models(
        provider: str | None = Query(default=None),
        local_api_base: str | None = Query(default=None),
        local_api_key: str | None = Query(default=None),
    ) -> dict[str, Any]:
        pub = app_settings.get_public_settings()
        target_provider = (
            provider
            if provider in ("gemini", "local")
            else app_settings.get_provider()
        )
        if target_provider == "local":
            base = (
                normalize_openai_base_url(local_api_base)
                if local_api_base
                else app_settings.get_local_api_base()
            )
            lkey = (
                local_api_key.strip()
                if local_api_key is not None and local_api_key.strip()
                else app_settings.get_local_api_key()
            )
            rec_local = pub["recommended_local_models"]
            try:
                if getattr(app_gemini, "supports_provider_kwargs", False):
                    live_models = app_gemini.list_available_models(
                        lkey, provider="local", api_base=base
                    )
                else:
                    live_models = app_gemini.list_available_models(lkey)
                if live_models:
                    return {
                        "live": True,
                        "provider": "local",
                        "api_base": base,
                        "models": live_models,
                    }
            except GeminiServiceError as exc:
                return {
                    "live": False,
                    "provider": "local",
                    "api_base": base,
                    "error": str(exc),
                    "models": [{"id": m, "display_name": m} for m in rec_local],
                }
            return {
                "live": False,
                "provider": "local",
                "api_base": base,
                "models": [{"id": m, "display_name": m} for m in rec_local],
            }

        api_key = app_settings.get_gemini_api_key()
        recommended = pub["recommended_models"]
        if not api_key:
            return {
                "live": False,
                "provider": "gemini",
                "models": [{"id": m, "display_name": m} for m in recommended],
            }
        try:
            live_models = app_gemini.list_available_models(api_key)
            if live_models:
                return {"live": True, "provider": "gemini", "models": live_models}
        except GeminiServiceError as exc:
            return {
                "live": False,
                "provider": "gemini",
                "error": str(exc),
                "models": [{"id": m, "display_name": m} for m in recommended],
            }
        return {
            "live": False,
            "provider": "gemini",
            "models": [{"id": m, "display_name": m} for m in recommended],
        }

    # ---- Books ----

    @app.get("/api/books/recent")
    def list_recent_books() -> dict[str, Any]:
        books = app_db.list_recent_books(limit=50)
        for b in books:
            src = b["source_path"]
            b["exists"] = Path(src).exists()
            b["has_sidecar"] = has_sidecar_file(src)
        return {"books": books}

    @app.delete("/api/books/{book_hash}")
    def delete_book_record(book_hash: str) -> dict[str, Any]:
        removed = app_db.delete_book(book_hash)
        if not removed:
            raise HTTPException(status_code=404, detail="找不到該書籍紀錄。")
        return {"deleted": True, "book_hash": book_hash}

    @app.post("/api/books/open")
    def open_book(payload: OpenBookRequest) -> dict[str, Any]:
        try:
            doc = MangaDocument(payload.path)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        cfg = app_settings.get_all()
        ocr_redirect: dict[str, str] | None = None
        ocr_warning: str = ""

        # Automatic OCR check:
        # 1) Look for existing `<name> - OCR.pdf` in same folder; if found, switch to it.
        # 2) If not found, run MangaOCR first to generate `<name> - OCR.pdf`, then open it.
        if (
            not doc.has_ocr_text
            and not payload.skip_auto_ocr
            and cfg.get("auto_run_manga_ocr", True)
        ):
            orig_path = doc.source_path
            existing_ocr_pdf = find_existing_ocr_pdf(orig_path)
            if existing_ocr_pdf is not None:
                doc.close()
                doc = MangaDocument(existing_ocr_pdf)
                ocr_redirect = {
                    "from_path": str(orig_path),
                    "from_name": orig_path.name,
                    "to_path": str(existing_ocr_pdf),
                    "to_name": existing_ocr_pdf.name,
                }
            elif not (
                orig_path.is_file()
                and orig_path.suffix.lower() == ".pdf"
                and has_ocr_filename_marker(orig_path)
            ):
                custom_dir = str(cfg.get("manga_ocr_tool_dir") or "")
                env_info = find_manga_ocr_environment(custom_dir)
                can_run_ocr = bool(
                    env_info["available"] or app_ocr_manager._custom_runner is not None
                )
                if can_run_ocr:
                    doc.close()
                    job = app_ocr_manager.start_job(
                        orig_path, custom_tool_dir=custom_dir
                    )
                    return {
                        "status": "ocr_running",
                        "ocr_job": job,
                    }
                ocr_warning = (
                    "本機尚未安裝 MangaOCR (~/MangaOCRTool)，已略過自動 OCR 並直接開啟原檔。"
                )

        coordinator.register_document(doc)
        app_db.upsert_book(
            book_hash=doc.book_hash,
            title=doc.title,
            source_path=str(doc.source_path),
            source_type=doc.source_type,
            page_count=doc.page_count,
        )

        # Auto-import portable .manga-cache.json sidecar if present & missing from SQLite
        sidecar_info = import_sidecar_if_present(
            app_db, doc.book_hash, doc.source_path
        )
        # Conversely, if SQLite already has cached data and sidecar doesn't exist yet, create it
        if not sidecar_info["sidecar_exists"]:
            coordinator.maybe_sync_sidecar(doc.book_hash)
            sidecar_info["sidecar_exists"] = has_sidecar_file(doc.source_path)

        book_row = app_db.get_book(doc.book_hash) or {}
        start_page = max(1, min(doc.page_count, int(book_row.get("last_page", 1))))
        scan_state = coordinator.start_story_bible_scan(
            doc.book_hash, start_page=start_page, force=False
        )
        jlpt = cfg["jlpt_level"]
        cached_pages = app_db.list_cached_pages(doc.book_hash, jlpt)

        return {
            "status": "opened",
            "ocr_redirect": ocr_redirect,
            "ocr_warning": ocr_warning,
            "book": {
                **book_row,
                "last_page": start_page,
                "has_sidecar": sidecar_info["sidecar_exists"],
                "has_ocr_text": doc.has_ocr_text,
            },
            "scan_state": scan_state,
            "cached_pages": cached_pages,
            "sidecar_info": sidecar_info,
            "batch_state": coordinator.get_batch_state(doc.book_hash),
        }

    @app.get("/api/ocr-jobs/{job_id}")
    def get_ocr_job(job_id: str) -> dict[str, Any]:
        job = app_ocr_manager.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="找不到指定的 MangaOCR 任務。")
        return job

    @app.get("/api/ocr-jobs/{job_id}/events")
    async def stream_ocr_job_events(job_id: str) -> StreamingResponse:
        if not app_ocr_manager.get_job(job_id):
            raise HTTPException(status_code=404, detail="找不到指定的 MangaOCR 任務。")

        async def event_generator():
            last_payload = ""
            while True:
                job = app_ocr_manager.get_job(job_id)
                if not job:
                    break
                encoded = json.dumps(job, ensure_ascii=False)
                if encoded != last_payload:
                    yield f"data: {encoded}\n\n"
                    last_payload = encoded
                if job.get("status") in ("completed", "error", "cancelled"):
                    break
                await asyncio.sleep(0.35)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/ocr-jobs/{job_id}/cancel")
    def cancel_ocr_job(job_id: str) -> dict[str, Any]:
        job = app_ocr_manager.cancel_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="找不到指定的 MangaOCR 任務。")
        return job

    @app.get("/api/books/{book_hash}/scan-status")
    def get_scan_status(book_hash: str) -> dict[str, Any]:
        return coordinator.get_scan_state(book_hash)

    @app.get("/api/books/{book_hash}/scan-events")
    async def stream_scan_events(book_hash: str) -> StreamingResponse:
        async def event_generator():
            last_payload = ""
            while True:
                state = coordinator.get_scan_state(book_hash)
                encoded = json.dumps(state, ensure_ascii=False)
                if encoded != last_payload:
                    yield f"data: {encoded}\n\n"
                    last_payload = encoded
                if state.get("status") in ("completed", "error", "needs_key", "idle"):
                    break
                await asyncio.sleep(0.45)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/books/{book_hash}/rescan")
    def rescan_story_bible(
        book_hash: str, start_page: int = Query(default=1, ge=1)
    ) -> dict[str, Any]:
        try:
            return coordinator.start_story_bible_scan(
                book_hash, start_page=start_page, force=True
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/books/{book_hash}/cached-pages")
    def get_cached_pages(
        book_hash: str, jlpt: str | None = Query(default=None)
    ) -> dict[str, Any]:
        level = jlpt or app_settings.get_all()["jlpt_level"]
        book = app_db.get_book(book_hash)
        src = book["source_path"] if book else ""
        return {
            "jlpt_level": level,
            "cached_pages": app_db.list_cached_pages(book_hash, level),
            "has_sidecar": has_sidecar_file(src) if src else False,
            "sidecar_path": str(get_sidecar_path(src)) if src else "",
            "batch_state": coordinator.get_batch_state(book_hash),
        }

    @app.post("/api/books/{book_hash}/sync-sidecar")
    def force_sync_sidecar(book_hash: str) -> dict[str, Any]:
        book = app_db.get_book(book_hash)
        if not book:
            raise HTTPException(status_code=404, detail="找不到該書籍紀錄。")
        written = sync_book_to_sidecar(app_db, book_hash)
        if not written:
            raise HTTPException(status_code=400, detail="目前尚無可寫入的快取資料，或目標資料夾無寫入權限。")
        return {
            "saved": True,
            "path": str(written),
            "cached_pages": len(app_db.list_cached_pages(book_hash)),
        }

    @app.post("/api/books/{book_hash}/batch-analyze")
    def start_batch_analyze(
        book_hash: str, payload: BatchAnalyzeRequest
    ) -> dict[str, Any]:
        try:
            return coordinator.start_batch_analyze(
                book_hash=book_hash,
                start_page=payload.start_page,
                end_page=payload.end_page,
                jlpt_level=payload.jlpt_level,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/books/{book_hash}/batch-stop")
    def stop_batch_analyze(book_hash: str) -> dict[str, Any]:
        return coordinator.stop_batch_analyze(book_hash)

    @app.post("/api/books/{book_hash}/progress")
    def save_progress(book_hash: str, payload: ProgressRequest) -> dict[str, Any]:
        book = app_db.get_book(book_hash)
        if not book:
            raise HTTPException(status_code=404, detail="找不到該書籍紀錄。")
        clamped = max(1, min(int(book["page_count"]), int(payload.page_number)))
        app_db.update_last_page(book_hash, clamped)
        coordinator.maybe_sync_sidecar(book_hash)
        return {"book_hash": book_hash, "last_page": clamped}

    @app.get("/api/books/{book_hash}/page/{page_number}/image")
    def get_page_image(
        book_hash: str,
        page_number: int,
        max_width: int = Query(default=1600, ge=320, le=2600),
    ) -> Response:
        doc = coordinator.get_document(book_hash)
        if not doc:
            raise HTTPException(status_code=404, detail="找不到已開啟的漫畫檔案。")
        try:
            img_bytes, w, h = doc.render_page_jpeg(page_number, max_width=max_width)
        except IndexError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return Response(
            content=img_bytes,
            media_type="image/jpeg",
            headers={
                "Cache-Control": "public, max-age=3600",
                "X-Image-Width": str(w),
                "X-Image-Height": str(h),
            },
        )

    @app.get("/api/books/{book_hash}/page/{page_number}/analysis")
    def get_page_analysis(
        book_hash: str,
        page_number: int,
        jlpt: str | None = Query(default=None),
        force: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            result = coordinator.get_or_analyze_page(
                book_hash=book_hash,
                page_number=page_number,
                jlpt_level=jlpt,
                force=force,
                trigger_prefetch=True,
            )
            level = result["jlpt_level"]
            result["cached_pages"] = app_db.list_cached_pages(book_hash, level)
            return result
        except GeminiServiceError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ---- Vocabulary & Grammar Notebook ----

    @app.post("/api/books/{book_hash}/page/{page_number}/bubbles/{bubble_id}/box")
    def update_bubble_box(
        book_hash: str, page_number: int, bubble_id: int, payload: BubbleBoxUpdateRequest
    ) -> dict[str, Any]:
        cached = app_db.get_preferred_page_analysis(
            book_hash, page_number, payload.jlpt_level
        )
        if not cached:
            raise HTTPException(status_code=404, detail="找不到本頁的解析快取。")
        y1, x1, y2, x2 = (max(0, min(1000, int(v))) for v in payload.box_2d)
        box = [min(y1, y2), min(x1, x2), max(y1, y2), max(x1, x2)]
        if box[2] - box[0] < 5 or box[3] - box[1] < 5:
            raise HTTPException(status_code=400, detail="框選範圍太小。")
        data = cached["data"]
        target = next((b for b in data.get("bubbles", []) if int(b.get("id", 0)) == bubble_id), None)
        if target is None:
            raise HTTPException(status_code=404, detail="找不到指定的氣泡。")
        target["box_2d"] = box
        target["box_source"] = "manual"
        app_db.save_page_analysis(
            book_hash=book_hash,
            page_number=page_number,
            jlpt_level=cached["jlpt_level"],
            model=cached["model"],
            data=data,
        )
        coordinator.maybe_sync_sidecar(book_hash)
        return {"bubble": target}

    # ---- Vocabulary & Grammar Notebook ----

    # ---- Web Companion (Online Manga Platforms e.g. lulumiru.com) ----

    @app.post("/api/web/analyze")
    def analyze_web_capture(payload: WebCaptureAnalyzeRequest) -> dict[str, Any]:
        try:
            return app_web_companion.analyze_screenshot(
                image_data=payload.image_data,
                page_url=payload.page_url,
                page_title=payload.page_title,
                tab_key=payload.tab_key,
                jlpt_level=payload.jlpt_level,
                force=payload.force,
                auto_triggered=payload.auto_triggered,
            )
        except GeminiServiceError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"網頁截圖解析失敗：{exc}") from exc

    # ---- Vocabulary & Grammar Notebook ----

    @app.get("/api/notebook")
    def list_notebook(
        q: str = Query(default=""),
        item_type: str = Query(default=""),
        book_hash: str = Query(default=""),
        jlpt: str = Query(default=""),
    ) -> dict[str, Any]:
        items = app_db.list_notebook_items(
            query=q, item_type=item_type, book_hash=book_hash, jlpt_level=jlpt
        )
        return {"items": items, "total": len(items)}

    @app.post("/api/notebook")
    def add_notebook_item(payload: NotebookCreateRequest) -> dict[str, Any]:
        crop_filename = ""
        if payload.box_2d and len(payload.box_2d) == 4:
            png_bytes: bytes | None = None
            if payload.capture_id:
                png_bytes = app_web_companion.crop_from_capture(
                    payload.capture_id, payload.box_2d
                )
            elif payload.book_hash:
                doc = coordinator.get_document(payload.book_hash)
                if doc:
                    png_bytes = doc.crop_bubble_png(payload.page_number, payload.box_2d)
            if png_bytes:
                prefix = (payload.book_hash or "webcap")[:8]
                crop_filename = (
                    f"{prefix}_p{payload.page_number}_"
                    f"b{payload.bubble_id}_{uuid.uuid4().hex[:8]}.png"
                )
                (app_crops_dir / crop_filename).write_bytes(png_bytes)

        item_dict = payload.model_dump()
        item_dict["crop_filename"] = crop_filename
        saved = app_db.add_notebook_item(item_dict)
        return {"item": saved}

    @app.delete("/api/notebook/{item_id}")
    def delete_notebook_item(item_id: int) -> dict[str, Any]:
        deleted = app_db.delete_notebook_item(item_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="找不到該生字本項目。")
        crop = (deleted.get("crop_filename") or "").strip()
        if crop:
            # Clean up crop file if no remaining item references it
            remaining = app_db.list_notebook_items()
            still_used = any(r.get("crop_filename") == crop for r in remaining)
            if not still_used:
                crop_path = app_crops_dir / crop
                if crop_path.exists():
                    crop_path.unlink(missing_ok=True)
        return {"deleted": deleted}

    @app.get("/api/notebook/export")
    def export_notebook(
        format: str = Query(default="anki_csv", pattern="^(anki_csv|anki_zip|markdown)$"),
        book_hash: str = Query(default=""),
        item_type: str = Query(default=""),
    ) -> Response:
        items = app_db.list_notebook_items(item_type=item_type, book_hash=book_hash)
        if format == "anki_csv":
            data = export_anki_csv(items, include_image_tag=False)
            return Response(
                content=data,
                media_type="text/csv; charset=utf-8",
                headers={
                    "Content-Disposition": 'attachment; filename="manga_notebook_anki.csv"'
                },
            )
        if format == "anki_zip":
            data = export_anki_zip(items, app_crops_dir)
            return Response(
                content=data,
                media_type="application/zip",
                headers={
                    "Content-Disposition": 'attachment; filename="manga_notebook_anki_media.zip"'
                },
            )
        md_text = export_markdown(items)
        return Response(
            content=md_text.encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="manga_notebook.md"'
            },
        )

    return app
