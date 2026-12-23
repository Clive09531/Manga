from __future__ import annotations

import io
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.bubble_detector import detect_from_jpeg
from backend.config import SettingsManager
from backend.db import Database
from backend.exporter import export_anki_csv, export_anki_zip, export_markdown
from backend.gemini_service import (
    LAYOUT_VERSION,
    GeminiService,
    apply_region_assignment,
    merge_story_bibles,
)
from backend.manga_loader import MangaDocument, compute_book_hash
from backend.schemas import (
    CharacterEntry,
    GlossaryEntry,
    OcrBubbleItem,
    OcrPageAnalysis,
    OcrSfxItem,
    PageSummary,
    RubySegment,
    StoryBible,
)
from backend.server import create_app

_EXTERNAL_SAMPLE_PDF = Path(__file__).resolve().parent.parent.parent / "temp_test.pdf"


def _get_or_build_sample_pdf() -> Path:
    """Use workspace temp_test.pdf when present, or build a deterministic 4-page OCR PDF fixture."""
    if _EXTERNAL_SAMPLE_PDF.is_file():
        return _EXTERNAL_SAMPLE_PDF

    import tempfile
    import pymupdf
    from PIL import ImageDraw

    fallback = Path(tempfile.gettempdir()) / "manga_reader_test_fixture_ocr_v3.pdf"
    if fallback.is_file():
        return fallback

    doc = pymupdf.open()
    for pno in range(1, 5):
        img = Image.new("RGB", (700, 1000), (210, 210, 210))
        draw = ImageDraw.Draw(img)
        bubbles = [
            ((485, 40, 675, 190), "見た目チャラいんだし"),
            ((345, 155, 445, 275), "ああ"),
            ((525, 265, 650, 405), "高校ん時は"),
            ((375, 425, 495, 555), "実家から通いだと"),
            ((340, 620, 450, 750), "あれ"),
            ((175, 185, 315, 370), "今日はさっさと"),
            ((55, 55, 160, 215), "一人暮らし率"),
            ((60, 510, 215, 745), "今日のお酒\nなんか美味しい"),
            ((40, 315, 135, 465), "そこ狙うわ"),
        ]
        for rect_px, _ in bubbles:
            draw.ellipse(rect_px, fill=(252, 252, 252), outline=(20, 20, 20), width=3)
            cx = (rect_px[0] + rect_px[2]) // 2
            cy = (rect_px[1] + rect_px[3]) // 2
            draw.rectangle((cx - 8, cy - 22, cx + 8, cy - 6), fill=(30, 30, 30))
            draw.rectangle((cx - 8, cy + 4, cx + 8, cy + 20), fill=(30, 30, 30))

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        img_pdf_src = pymupdf.open("png", buf.getvalue())
        pdf_bytes = img_pdf_src.convert_to_pdf()
        img_pdf_src.close()
        img_pdf = pymupdf.open("pdf", pdf_bytes)
        page = doc.new_page(width=350, height=500)
        page.show_pdf_page(page.rect, img_pdf, 0)
        img_pdf.close()

        for rect_px, txt in bubbles:
            x0 = rect_px[0] * 0.5 + 6
            y0 = rect_px[1] * 0.5 + 22
            page.insert_text(
                (x0, y0),
                f"{txt}" if pno == 1 else f"第{pno}頁{txt}",
                fontsize=7.5,
                fontname="japan",
                render_mode=3,
            )
    doc.save(str(fallback), deflate=True)
    doc.close()
    return fallback


WORKSPACE_SAMPLE_PDF = _get_or_build_sample_pdf()


class FakeGeminiService:
    """Deterministic fake Gemini backend for end-to-end pipeline and prefetch testing."""

    def __init__(self) -> None:
        self.scan_calls: list[list[int]] = []
        self.vision_scan_calls: list[list[int]] = []
        self.text_scan_calls: list[list[int]] = []
        self.page_calls: list[tuple[int, str, str]] = []
        self.vision_page_calls: list[int] = []
        self.ocr_page_calls: list[tuple[int, int]] = []

    def list_available_models(self, api_key: str) -> list[dict[str, str]]:
        return [
            {"id": "gemini-flash-latest", "display_name": "Gemini Flash Latest"},
            {"id": "gemini-3.5-flash-lite", "display_name": "Gemini 3.5 Flash-Lite"},
        ]

    def scan_story_bible_batch(
        self,
        page_images: list[tuple[int, bytes]],
        book_title: str,
        model: str,
        api_key: str,
        existing_bible: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        pages = [p for p, _ in page_images]
        self.scan_calls.append(pages)
        self.vision_scan_calls.append(pages)
        incoming = StoryBible(
            title_guess=book_title,
            synopsis_zh="主角在放學後與好友討論即將到來的社團比賽，氣氛輕鬆帶點緊張。",
            characters=[
                CharacterEntry(
                    name_ja="健太",
                    name_zh="健太",
                    appearance_hint="短黑髮男高中生",
                    speech_style="自稱「俺」，口語直率",
                    relationships="美咲的同班同學",
                )
            ],
            glossary=[
                GlossaryEntry(
                    term_ja="県大会",
                    term_zh="縣大賽",
                    note="高中社團地區預選大賽",
                )
            ],
            page_summaries=[
                PageSummary(page_number=p, summary_zh=f"第 {p} 頁的對話與分鏡進展。")
                for p in pages
            ],
        )
        return merge_story_bibles(existing_bible, incoming)

    def scan_story_bible_text_batch(
        self,
        page_texts: list[tuple[int, str]],
        book_title: str,
        model: str,
        api_key: str,
        existing_bible: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        pages = [p for p, _ in page_texts]
        self.scan_calls.append(pages)
        self.text_scan_calls.append(pages)
        incoming = StoryBible(
            title_guess=book_title,
            synopsis_zh="由內嵌 OCR 純文字直接建立的劇情大綱。",
            characters=[
                CharacterEntry(
                    name_ja="健太",
                    name_zh="健太",
                    appearance_hint="男大學生",
                    speech_style="自稱「俺」",
                    relationships="同學",
                )
            ],
            glossary=[],
            page_summaries=[
                PageSummary(page_number=p, summary_zh=f"第 {p} 頁 OCR 摘要。")
                for p in pages
            ],
        )
        return merge_story_bibles(existing_bible, incoming)

    def analyze_page(
        self,
        page_number: int,
        image_bytes: bytes,
        jlpt_level: str,
        model: str,
        api_key: str,
        story_bible: dict[str, Any] | None = None,
        nearby_context: str = "",
        candidate_boxes: list[list[int]] | None = None,
        annotated_image_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        self.page_calls.append((page_number, jlpt_level, nearby_context))
        self.vision_page_calls.append(page_number)
        chosen_box = candidate_boxes[0] if candidate_boxes else [120, 560, 340, 880]
        return {
            "layout_version": LAYOUT_VERSION,
            "page_note_zh": f"第 {page_number} 頁（程度 {jlpt_level}）：校園走廊對話場景。",
            "bubbles": [
                {
                    "id": 1,
                    "region_id": 1 if candidate_boxes else -1,
                    "box_2d": chosen_box,
                    "box_source": "detected" if candidate_boxes else "ai",
                    "speaker": "健太",
                    "japanese_raw": "もう行っちゃうのか？",
                    "ruby_segments": [
                        {"text": "もう", "reading": ""},
                        {"text": "行", "reading": "い"},
                        {"text": "っちゃうのか？", "reading": ""},
                    ],
                    "translation_zh": "你已經要走了嗎？",
                    "grammar_points": [
                        {
                            "pattern": "〜ちゃう",
                            "reading": "",
                            "jlpt_level": "N4",
                            "explanation_zh": "表示動作完成或帶有遺憾、意外語氣。",
                            "spoken_note": "〜てしまう 的口語縮約",
                        }
                    ],
                    "vocabulary": [
                        {
                            "word": "行く",
                            "reading": "いく",
                            "part_of_speech": "五段動詞",
                            "meaning_zh": "去、離開",
                            "jlpt_level": "N5",
                            "note": "",
                        }
                    ],
                }
            ],
            "sfx_and_notes": [
                {
                    "text": "ドキッ",
                    "reading": "どきっ",
                    "meaning_zh": "心頭一震、嚇一跳的聲音",
                    "box_2d": [400, 100, 520, 260],
                }
            ],
        }

    def analyze_page_from_ocr(
        self,
        page_number: int,
        ocr_units: list[dict[str, Any]],
        jlpt_level: str,
        model: str,
        api_key: str,
        story_bible: dict[str, Any] | None = None,
        nearby_context: str = "",
    ) -> dict[str, Any]:
        self.page_calls.append((page_number, jlpt_level, nearby_context))
        self.ocr_page_calls.append((page_number, len(ocr_units)))
        if not ocr_units:
            return {
                "layout_version": LAYOUT_VERSION,
                "analysis_mode": "ocr_text",
                "page_note_zh": "無文字頁",
                "bubbles": [],
                "sfx_and_notes": [],
            }
        parsed = OcrPageAnalysis(
            page_note_zh=f"第 {page_number} 頁（內嵌 OCR 純文字直譯）",
            bubbles=[
                OcrBubbleItem(
                    ocr_ids=[ocr_units[0]["ocr_id"]],
                    speaker="健太",
                    japanese_raw="もう行っちゃうのか？",
                    ruby_segments=[
                        RubySegment(text="もう", reading=""),
                        RubySegment(text="行", reading="い"),
                        RubySegment(text="っちゃうのか？", reading=""),
                    ],
                    translation_zh="你已經要走了嗎？",
                    grammar_points=[],
                    vocabulary=[],
                )
            ],
            sfx_and_notes=(
                [
                    OcrSfxItem(
                        ocr_id=ocr_units[-1]["ocr_id"],
                        text=ocr_units[-1]["text"],
                        reading="",
                        meaning_zh="背景短句",
                    )
                ]
                if len(ocr_units) > 1
                else []
            ),
        )
        return GeminiService._assemble_ocr_page_analysis(parsed, ocr_units)


def _make_png_bytes(width: int = 400, height: int = 600, color: tuple[int, int, int] = (240, 240, 240)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_manga_loader_pdf_and_crop() -> None:
    assert WORKSPACE_SAMPLE_PDF.exists(), "Expected temp_test.pdf in workspace root"
    doc = MangaDocument(WORKSPACE_SAMPLE_PDF)
    try:
        assert doc.source_type == "pdf"
        assert doc.page_count >= 1
        assert len(doc.book_hash) == 32
        assert doc.book_hash == compute_book_hash(WORKSPACE_SAMPLE_PDF)

        low_bytes, lw, lh = doc.render_page_jpeg(1, max_width=768, quality=70)
        hi_bytes, hw, hh = doc.render_page_jpeg(1, max_width=1600, quality=88)
        assert len(low_bytes) > 1000
        assert len(hi_bytes) > 1000
        assert lw <= 768
        assert hw <= 1600 and hh > 0

        crop_bytes = doc.crop_bubble_png(1, [100, 200, 350, 700])
        assert crop_bytes is not None
        crop_img = Image.open(io.BytesIO(crop_bytes))
        assert crop_img.width > 10 and crop_img.height > 10

        # Degenerate box safely returns None
        assert doc.crop_bubble_png(1, [500, 500, 501, 501]) is None
    finally:
        doc.close()


def test_manga_loader_cbz_and_folder_natural_sort(tmp_path: Path) -> None:
    # Create a CBZ with macOS junk + unsorted filenames
    cbz_path = tmp_path / "chapter_01.cbz"
    with zipfile.ZipFile(cbz_path, "w") as zf:
        zf.writestr("__MACOSX/._page_1.png", b"junk")
        zf.writestr("page_10.png", _make_png_bytes(300, 450, (10, 10, 10)))
        zf.writestr("page_2.png", _make_png_bytes(300, 450, (200, 200, 200)))
        zf.writestr("page_1.png", _make_png_bytes(300, 450, (100, 100, 100)))

    cbz_doc = MangaDocument(cbz_path)
    try:
        assert cbz_doc.source_type == "cbz"
        assert cbz_doc.page_count == 3
        assert cbz_doc._zip_entries == ["page_1.png", "page_2.png", "page_10.png"]
    finally:
        cbz_doc.close()

    # Folder loader
    folder = tmp_path / "manga_folder"
    folder.mkdir()
    (folder / "10.png").write_bytes(_make_png_bytes())
    (folder / "2.png").write_bytes(_make_png_bytes())
    (folder / ".DS_Store").write_bytes(b"ignore")

    folder_doc = MangaDocument(folder)
    try:
        assert folder_doc.source_type == "folder"
        assert folder_doc.page_count == 2
        assert [p.name for p in folder_doc._folder_images] == ["2.png", "10.png"]
    finally:
        folder_doc.close()


def test_story_bible_merge_preserves_established_translations() -> None:
    existing = {
        "title_guess": "測試漫畫",
        "synopsis_zh": "第一段摘要。",
        "characters": [
            {
                "name_ja": "健太",
                "name_zh": "阿健",
                "appearance_hint": "短髮",
                "speech_style": "俺",
                "relationships": "",
            }
        ],
        "glossary": [{"term_ja": "技A", "term_zh": "必殺技A", "note": ""}],
        "page_summaries": [{"page_number": 1, "summary_zh": "第一頁"}],
    }
    incoming = StoryBible(
        title_guess="",
        synopsis_zh="更新後的完整劇情摘要。",
        characters=[
            CharacterEntry(
                name_ja="健太",
                name_zh="健太",  # Should preserve existing "阿健"
                appearance_hint="短黑髮、戴護腕的男高中生",
                speech_style="自稱「俺」，口氣豪爽",
                relationships="隊長",
            ),
            CharacterEntry(
                name_ja="美咲",
                name_zh="美咲",
                appearance_hint="長馬尾",
                speech_style="禮貌但偶爾吐槽",
                relationships="經理",
            ),
        ],
        glossary=[GlossaryEntry(term_ja="技B", term_zh="必殺技B", note="新招式")],
        page_summaries=[PageSummary(page_number=2, summary_zh="第二頁")],
    )
    merged = merge_story_bibles(existing, incoming)
    chars = {c["name_ja"]: c for c in merged["characters"]}
    assert chars["健太"]["name_zh"] == "阿健"
    assert "護腕" in chars["健太"]["appearance_hint"]
    assert "美咲" in chars
    assert [ps["page_number"] for ps in merged["page_summaries"]] == [1, 2]


def test_end_to_end_api_prefetch_notebook_and_exports(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    settings = SettingsManager(tmp_path / "settings.json")
    settings.update(
        {
            "api_key": "test-dummy-key",
            "jlpt_level": "N3",
            "prefetch_count": 2,
            "auto_sidecar_cache": False,
        }
    )
    fake_gemini = FakeGeminiService()
    crops_dir = tmp_path / "crops"

    app = create_app(db=db, settings=settings, gemini=fake_gemini, crops_dir=crops_dir)
    client = TestClient(app)

    try:
        # 1. Open an isolated copy of temp_test.pdf (so any real sidecar next to temp_test.pdf isn't picked up)
        import shutil

        sample_pdf = tmp_path / "fresh_sample.pdf"
        shutil.copyfile(WORKSPACE_SAMPLE_PDF, sample_pdf)
        resp = client.post("/api/books/open", json={"path": str(sample_pdf)})
        assert resp.status_code == 200
        opened = resp.json()
        book_hash = opened["book"]["book_hash"]
        assert opened["book"]["page_count"] == 4

        # 2. Wait briefly for Stage 1 Story Bible scan to finish
        deadline = time.time() + 5.0
        scan_status = None
        while time.time() < deadline:
            scan_status = client.get(f"/api/books/{book_hash}/scan-status").json()
            if scan_status["status"] == "completed":
                break
            time.sleep(0.05)
        assert scan_status is not None and scan_status["status"] == "completed"
        assert fake_gemini.scan_calls == [[1, 2, 3, 4]]

        # 3. Fetch Page 1 image
        img_resp = client.get(f"/api/books/{book_hash}/page/1/image")
        assert img_resp.status_code == 200
        assert img_resp.headers["content-type"] == "image/jpeg"
        assert len(img_resp.content) > 1000

        # 4. Analyze Page 1 -> should trigger background prefetch of Pages 2 and 3
        p1 = client.get(f"/api/books/{book_hash}/page/1/analysis?jlpt=N3").json()
        assert p1["cached"] is False
        assert len(p1["data"]["bubbles"]) == 1

        # Wait for background prefetch of page 2 & 3
        deadline = time.time() + 5.0
        cached_pages: list[int] = []
        while time.time() < deadline:
            cached_pages = client.get(
                f"/api/books/{book_hash}/cached-pages?jlpt=N3"
            ).json()["cached_pages"]
            if 2 in cached_pages and 3 in cached_pages:
                break
            time.sleep(0.08)
        assert 1 in cached_pages and 2 in cached_pages and 3 in cached_pages

        # Page 2 should now be an instant cache hit!
        p2 = client.get(f"/api/books/{book_hash}/page/2/analysis?jlpt=N3").json()
        assert p2["cached"] is True

        # Verify Page 2 received Page 1's translated dialogue as nearby context!
        p2_call = next(c for c in fake_gemini.page_calls if c[0] == 2)
        assert "もう行っちゃうのか？" in p2_call[2]

        # 5. Save vocab & grammar items to Notebook (auto-crops speech bubble from temp_test.pdf!)
        bubble = p1["data"]["bubbles"][0]
        nb1 = client.post(
            "/api/notebook",
            json={
                "item_type": "grammar",
                "expression": "〜ちゃう",
                "reading": "",
                "part_of_speech": "文法",
                "meaning_zh": "口語還原：〜てしまう",
                "explanation_zh": "表示動作完成或遺憾語氣。",
                "jlpt_level": "N4",
                "context_ja": bubble["japanese_raw"],
                "context_ruby": bubble["ruby_segments"],
                "context_zh": bubble["translation_zh"],
                "book_hash": book_hash,
                "book_title": opened["book"]["title"],
                "page_number": 1,
                "bubble_id": bubble["id"],
                "box_2d": bubble["box_2d"],
            },
        )
        assert nb1.status_code == 200
        saved_item = nb1.json()["item"]
        assert saved_item["crop_filename"].endswith(".png")
        assert (crops_dir / saved_item["crop_filename"]).exists()

        # Verify crop image is served cleanly
        crop_resp = client.get(f"/crops/{saved_item['crop_filename']}")
        assert crop_resp.status_code == 200

        # 6. Export Anki CSV, Anki Media ZIP, and Markdown
        csv_resp = client.get("/api/notebook/export?format=anki_csv")
        assert csv_resp.status_code == 200
        assert "〜ちゃう" in csv_resp.content.decode("utf-8-sig")

        zip_resp = client.get("/api/notebook/export?format=anki_zip")
        assert zip_resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(zip_resp.content), "r") as zf:
            names = zf.namelist()
            assert "anki_cards.csv" in names
            assert f"media/{saved_item['crop_filename']}" in names

        md_resp = client.get("/api/notebook/export?format=markdown")
        assert md_resp.status_code == 200
        assert "## 1. 〜ちゃう" in md_resp.content.decode("utf-8")

        # 7. Delete notebook item -> cleans up orphan crop file
        del_resp = client.delete(f"/api/notebook/{saved_item['id']}")
        assert del_resp.status_code == 200
        assert not (crops_dir / saved_item["crop_filename"]).exists()

        # 8. Dynamic model listing & legacy model migration
        models_resp = client.get("/api/models")
        assert models_resp.status_code == 200
        assert models_resp.json()["live"] is True
        assert models_resp.json()["models"][0]["id"] == "gemini-flash-latest"

        legacy_settings_path = tmp_path / "legacy_settings.json"
        legacy_settings_path.write_text('{"model": "gemini-2.5-flash"}', encoding="utf-8")
        migrated = SettingsManager(legacy_settings_path).get_all()
        assert migrated["model"] == "gemini-flash-latest"

        # 9. Manual bubble box drag adjustment endpoint
        box_resp = client.post(
            f"/api/books/{book_hash}/page/1/bubbles/1/box",
            json={"jlpt_level": "N3", "box_2d": [110, 800, 260, 960]},
        )
        assert box_resp.status_code == 200
        assert box_resp.json()["bubble"]["box_2d"] == [110, 800, 260, 960]
        assert box_resp.json()["bubble"]["box_source"] == "manual"
    finally:
        app.state.coordinator.shutdown()
        db.close()


def test_bubble_detector_and_som_region_assignment() -> None:
    doc = MangaDocument(WORKSPACE_SAMPLE_PDF)
    try:
        img_bytes, _, _ = doc.render_page_jpeg(1, max_width=1600)
    finally:
        doc.close()

    boxes, annotated = detect_from_jpeg(img_bytes)
    # Page 1 of temp_test.pdf has 9 speech bubbles; detector should find >= 9 candidates
    assert len(boxes) >= 9
    assert annotated is not None and len(annotated) > 5000

    bubbles = [
        {"id": 1, "region_id": 2, "box_2d": [0, 800, 50, 999]},
        {"id": 2, "region_id": -1, "box_2d": boxes[4]},  # Should snap via IoU
    ]
    apply_region_assignment(bubbles, boxes)
    assert bubbles[0]["box_2d"] == boxes[1]
    assert bubbles[0]["box_source"] == "detected"
    assert bubbles[1]["box_2d"] == boxes[4]
    assert bubbles[1]["box_source"] == "snapped"


def test_persistent_cache_sidecar_resume_and_offline(tmp_path: Path) -> None:
    import shutil

    book_pdf = tmp_path / "saved_manga.pdf"
    shutil.copyfile(WORKSPACE_SAMPLE_PDF, book_pdf)

    db1 = Database(tmp_path / "db1.sqlite")
    settings1 = SettingsManager(tmp_path / "settings1.json")
    settings1.update(
        {
            "api_key": "key-1",
            "jlpt_level": "N3",
            "prefetch_count": 0,
            "auto_sidecar_cache": True,
        }
    )
    gemini1 = FakeGeminiService()
    app1 = create_app(db=db1, settings=settings1, gemini=gemini1, crops_dir=tmp_path / "c1")
    client1 = TestClient(app1)

    try:
        opened = client1.post("/api/books/open", json={"path": str(book_pdf)}).json()
        book_hash = opened["book"]["book_hash"]

        # Wait for Stage 1 Story Bible scan
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if client1.get(f"/api/books/{book_hash}/scan-status").json()["status"] == "completed":
                break
            time.sleep(0.05)

        # Batch pre-save pages 1..3
        client1.post(
            f"/api/books/{book_hash}/batch-analyze",
            json={"start_page": 1, "end_page": 3, "jlpt_level": "N3"},
        )
        deadline = time.time() + 8.0
        while time.time() < deadline:
            st = client1.get(f"/api/books/{book_hash}/cached-pages").json()["batch_state"]
            if st["status"] == "completed":
                break
            time.sleep(0.05)

        client1.post(f"/api/books/{book_hash}/progress", json={"page_number": 3})
        assert len(gemini1.page_calls) == 3

        # Sidecar .manga-cache.json must have been created next to saved_manga.pdf
        sidecar_file = Path(f"{book_pdf}.manga-cache.json")
        assert sidecar_file.is_file()

        # Switch JLPT level to N2 AND remove API key -> reading pages 1..3 must STILL hit cache with 0 new AI calls!
        settings1.update({"jlpt_level": "N2", "api_key": "", "clear_api_key": True})
        before_calls = len(gemini1.page_calls)
        p2 = client1.get(f"/api/books/{book_hash}/page/2/analysis?jlpt=N2").json()
        assert p2["cached"] is True
        assert p2["matched_level"] is False
        assert p2["jlpt_level"] == "N3"
        assert len(gemini1.page_calls) == before_calls

        # Uncached page 4 without API key cleanly reports needs_api_key instead of crashing
        p4_no_key = client1.get(f"/api/books/{book_hash}/page/4/analysis?jlpt=N2").json()
        assert p4_no_key["needs_api_key"] is True
    finally:
        app1.state.coordinator.shutdown()
        db1.close()

    # Now simulate opening the same PDF on a BRAND NEW empty database (e.g. another computer):
    # It must auto-import saved_manga.pdf.manga-cache.json and make ZERO Gemini calls!
    db2 = Database(tmp_path / "brand_new.sqlite")
    settings2 = SettingsManager(tmp_path / "settings2.json")
    settings2.update({"api_key": "key-2", "jlpt_level": "N3", "prefetch_count": 0})
    gemini2 = FakeGeminiService()
    app2 = create_app(db=db2, settings=settings2, gemini=gemini2, crops_dir=tmp_path / "c2")
    client2 = TestClient(app2)

    try:
        reopened = client2.post("/api/books/open", json={"path": str(book_pdf)}).json()
        assert reopened["book"]["last_page"] == 3
        assert reopened["sidecar_info"]["imported_bible"] is True
        assert reopened["sidecar_info"]["imported_pages"] == 3
        assert reopened["scan_state"]["status"] == "completed"
        assert gemini2.scan_calls == []

        p3 = client2.get(f"/api/books/{reopened['book']['book_hash']}/page/3/analysis").json()
        assert p3["cached"] is True
        assert gemini2.page_calls == []
    finally:
        app2.state.coordinator.shutdown()
        db2.close()


def test_incremental_story_bible_resume_skips_scanned_pages(tmp_path: Path) -> None:
    # Build a 60-page CBZ and pre-populate partial Story Bible covering pages 1..35
    cbz_path = tmp_path / "long_volume.cbz"
    page_png = _make_png_bytes(320, 480)
    with zipfile.ZipFile(cbz_path, "w") as zf:
        for i in range(1, 61):
            zf.writestr(f"p_{i:03d}.png", page_png)

    db = Database(tmp_path / "resume.db")
    settings = SettingsManager(tmp_path / "resume_settings.json")
    settings.update(
        {
            "api_key": "key",
            "prefetch_count": 0,
            "auto_sidecar_cache": False,
            "auto_run_manga_ocr": False,
        }
    )
    gemini = FakeGeminiService()
    app = create_app(db=db, settings=settings, gemini=gemini, crops_dir=tmp_path / "crops")
    client = TestClient(app)

    try:
        doc = MangaDocument(cbz_path)
        bh = doc.book_hash
        doc.close()
        db.upsert_book(bh, "long_volume", str(cbz_path), "cbz", 60)
        db.save_story_bible(
            book_hash=bh,
            data={"title_guess": "long", "synopsis_zh": "前段", "characters": [], "glossary": [], "page_summaries": []},
            scanned_pages=list(range(1, 36)),
            is_complete=False,
        )

        client.post("/api/books/open", json={"path": str(cbz_path)})
        deadline = time.time() + 6.0
        while time.time() < deadline:
            if client.get(f"/api/books/{bh}/scan-status").json()["status"] == "completed":
                break
            time.sleep(0.05)

        # Must ONLY have scanned pages 36..60, never re-scanning 1..35!
        assert gemini.scan_calls == [list(range(36, 61))]
    finally:
        app.state.coordinator.shutdown()
        db.close()


def test_embedded_pdf_ocr_skips_ai_vision(tmp_path: Path) -> None:
    import shutil

    ocr_pdf = tmp_path / "ocr_sample.pdf"
    shutil.copyfile(WORKSPACE_SAMPLE_PDF, ocr_pdf)

    # 1. Verify MangaDocument detects embedded OCR and extracts all 9 speech units on Page 1
    doc = MangaDocument(ocr_pdf)
    try:
        assert doc.has_ocr_text is True
        p1_units = doc.extract_page_ocr_units(1)
        assert len(p1_units) == 9
        joined = "\n".join(u["text"] for u in p1_units)
        assert "見た目チャラいんだし" in joined
        assert "今日のお酒\nなんか美味しい" in joined
        assert all(len(u["box_2d"]) == 4 for u in p1_units)
    finally:
        doc.close()

    # 2. Verify full pipeline uses ZERO vision calls when prefer_embedded_ocr is True
    db = Database(tmp_path / "ocr.db")
    settings = SettingsManager(tmp_path / "ocr_settings.json")
    settings.update(
        {
            "api_key": "test-key",
            "prefetch_count": 0,
            "auto_sidecar_cache": False,
            "prefer_embedded_ocr": True,
        }
    )
    gemini = FakeGeminiService()
    app = create_app(db=db, settings=settings, gemini=gemini, crops_dir=tmp_path / "crops")
    client = TestClient(app)

    try:
        opened = client.post("/api/books/open", json={"path": str(ocr_pdf)}).json()
        assert opened["book"]["has_ocr_text"] is True
        bh = opened["book"]["book_hash"]

        deadline = time.time() + 5.0
        while time.time() < deadline:
            if client.get(f"/api/books/{bh}/scan-status").json()["status"] == "completed":
                break
            time.sleep(0.05)

        p1 = client.get(f"/api/books/{bh}/page/1/analysis").json()
        assert p1["data"]["analysis_mode"] == "ocr_text"
        assert p1["data"]["bubbles"][0]["box_source"] == "pdf_ocr"

        # ZERO image vision calls were made for either Stage 1 or Stage 2!
        assert gemini.vision_scan_calls == []
        assert gemini.vision_page_calls == []
        assert gemini.text_scan_calls == [[1, 2, 3, 4]]
        assert gemini.ocr_page_calls == [(1, 9)]
    finally:
        app.state.coordinator.shutdown()
        db.close()


def test_auto_switch_existing_ocr_and_run_manga_ocr(tmp_path: Path) -> None:
    import json
    import shutil
    import pymupdf
    from backend.manga_ocr_runner import (
        MangaOCRJobManager,
        embed_mokuro_text_layer_pymupdf,
    )

    def _make_blank_pdf(path: Path) -> None:
        d = pymupdf.open()
        d.new_page(width=400, height=600)
        d.save(str(path))
        d.close()

    # Case 1: Un-OCR'd PDF when `<name> - OCR.pdf` ALREADY exists in the same folder -> redirects immediately
    folder_a = tmp_path / "case_existing"
    folder_a.mkdir()
    raw_a = folder_a / "テスト漫画.pdf"
    _make_blank_pdf(raw_a)
    existing_ocr_a = folder_a / "テスト漫画 - OCR.pdf"
    shutil.copyfile(WORKSPACE_SAMPLE_PDF, existing_ocr_a)

    # Case 2: Un-OCR'd PDF with NO existing OCR file -> triggers MangaOCR job, embeds text layer, then opens
    folder_b = tmp_path / "case_generate"
    folder_b.mkdir()
    raw_b = folder_b / "新刊コミック.pdf"
    _make_blank_pdf(raw_b)

    ocr_runs: list[Path] = []

    def fake_manga_ocr_runner(src: Path, out_pdf: Path, update_cb: Any, cancel_ev: Any) -> None:
        ocr_runs.append(src)
        update_cb({"step": 2, "progress_percent": 55, "message": "模擬 mokuro 辨識中…"})
        json_dir = tmp_path / "mock_mokuro_json"
        json_dir.mkdir(exist_ok=True)
        (json_dir / "page-0001.json").write_text(
            json.dumps(
                {
                    "img_width": 400,
                    "img_height": 600,
                    "blocks": [
                        {
                            "box": [260, 60, 340, 240],
                            "vertical": True,
                            "lines": ["やったね", "成功だ！"],
                            "lines_coords": [
                                [[310, 60], [335, 60], [335, 220], [310, 220]],
                                [[270, 60], [295, 60], [295, 220], [270, 220]],
                            ],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        embed_mokuro_text_layer_pymupdf(src, json_dir, out_pdf)

    db = Database(tmp_path / "auto_ocr.db")
    settings = SettingsManager(tmp_path / "auto_ocr_settings.json")
    settings.update(
        {
            "api_key": "test-key",
            "prefetch_count": 0,
            "auto_sidecar_cache": False,
            "auto_run_manga_ocr": True,
        }
    )
    gemini = FakeGeminiService()
    ocr_mgr = MangaOCRJobManager(custom_runner=fake_manga_ocr_runner)
    app = create_app(
        db=db,
        settings=settings,
        gemini=gemini,
        crops_dir=tmp_path / "crops",
        ocr_manager=ocr_mgr,
    )
    client = TestClient(app)

    try:
        # 1) Opening raw_a must immediately redirect to existing `テスト漫画 - OCR.pdf` without running MangaOCR
        res_a = client.post("/api/books/open", json={"path": str(raw_a)}).json()
        assert res_a["status"] == "opened"
        assert res_a["ocr_redirect"]["to_name"] == "テスト漫画 - OCR.pdf"
        assert res_a["book"]["has_ocr_text"] is True
        assert ocr_runs == []

        # 2) Opening raw_b with no sibling OCR PDF must start a MangaOCR job
        res_b = client.post("/api/books/open", json={"path": str(raw_b)}).json()
        assert res_b["status"] == "ocr_running"
        job_id = res_b["ocr_job"]["job_id"]

        deadline = time.time() + 5.0
        job_state = None
        while time.time() < deadline:
            job_state = client.get(f"/api/ocr-jobs/{job_id}").json()
            if job_state["status"] in ("completed", "error"):
                break
            time.sleep(0.05)

        assert job_state is not None and job_state["status"] == "completed"
        generated_ocr_pdf = Path(job_state["output_pdf_path"])
        assert generated_ocr_pdf.name == "新刊コミック - OCR.pdf"
        assert generated_ocr_pdf.is_file()
        assert len(ocr_runs) == 1

        # 3) Opening the generated `新刊コミック - OCR.pdf` has embedded Japanese OCR text!
        res_b_ocr = client.post(
            "/api/books/open", json={"path": str(generated_ocr_pdf)}
        ).json()
        assert res_b_ocr["status"] == "opened"
        assert res_b_ocr["book"]["has_ocr_text"] is True

        # 4) Opening raw_b AGAIN now finds `新刊コミック - OCR.pdf` in the folder and redirects without re-running MangaOCR!
        res_b_again = client.post("/api/books/open", json={"path": str(raw_b)}).json()
        assert res_b_again["status"] == "opened"
        assert res_b_again["ocr_redirect"]["to_name"] == "新刊コミック - OCR.pdf"
        assert len(ocr_runs) == 1
    finally:
        app.state.coordinator.shutdown()
        db.close()


def test_web_companion_lulumiru_pipeline_and_notebook_crop(tmp_path: Path) -> None:
    import base64
    from PIL import ImageDraw
    from backend.web_companion import WebCompanionService

    def _make_screen_data_url(variant: int) -> str:
        img = Image.new("RGB", (800, 1100), (245, 245, 245))
        draw = ImageDraw.Draw(img)
        if variant == 1:
            draw.rectangle([120, 80, 680, 420], fill=(35, 35, 35))
            draw.ellipse([480, 120, 650, 340], fill=(255, 255, 255), outline=(0, 0, 0), width=3)
        else:
            draw.rectangle([80, 520, 720, 980], fill=(60, 60, 60))
            draw.ellipse([140, 580, 360, 860], fill=(255, 255, 255), outline=(0, 0, 0), width=3)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=90)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

    screen_1 = _make_screen_data_url(1)
    screen_2 = _make_screen_data_url(2)

    db = Database(tmp_path / "web_comp.db")
    settings = SettingsManager(tmp_path / "web_comp_settings.json")
    settings.update({"api_key": "web-key", "jlpt_level": "N3"})
    gemini = FakeGeminiService()

    def fake_local_ocr(_img: Image.Image) -> list[dict[str, Any]]:
        return [
            {
                "ocr_id": 1,
                "text": "待ってたよ",
                "box_2d": [110, 600, 310, 810],
                "pos_hint": "(x=705, y=210)",
            }
        ]

    web_svc = WebCompanionService(
        db=db, settings=settings, gemini=gemini, ocr_extractor=fake_local_ocr
    )
    app = create_app(
        db=db,
        settings=settings,
        gemini=gemini,
        crops_dir=tmp_path / "crops",
        web_companion=web_svc,
    )
    client = TestClient(app)

    try:
        # 1) First capture on lulumiru.com -> runs local OCR + pure-text Gemini (0 vision calls!)
        r1 = client.post(
            "/api/web/analyze",
            json={
                "image_data": screen_1,
                "page_url": "https://lulumiru.com/viewer/episode/12345?p=1",
                "page_title": "ルルミル テスト作品 第1話",
                "tab_key": "tab_99",
                "auto_triggered": False,
            },
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["unchanged"] is False
        assert d1["cached"] is False
        assert d1["data"]["analysis_mode"] == "ocr_text"
        assert gemini.vision_page_calls == []
        assert len(gemini.ocr_page_calls) == 1

        # 2) Auto-settle trigger on the SAME unchanged screen -> short-circuits with `unchanged: True`!
        r1_same = client.post(
            "/api/web/analyze",
            json={
                "image_data": screen_1,
                "page_url": "https://lulumiru.com/viewer/episode/12345?p=1",
                "page_title": "ルルミル テスト作品 第1話",
                "tab_key": "tab_99",
                "auto_triggered": True,
            },
        ).json()
        assert r1_same["unchanged"] is True
        assert len(gemini.ocr_page_calls) == 1

        # 3) Scroll/flip to Screen 2 -> receives rolling context from Screen 1!
        r2 = client.post(
            "/api/web/analyze",
            json={
                "image_data": screen_2,
                "page_url": "https://lulumiru.com/viewer/episode/12345?p=2",
                "page_title": "ルルミル テスト作品 第1話",
                "tab_key": "tab_99",
                "auto_triggered": True,
            },
        ).json()
        assert r2["unchanged"] is False
        assert r2["cached"] is False
        assert r2["cached_count"] == 2
        assert "もう行っちゃうのか？" in gemini.page_calls[-1][2]

        # 4) Flip BACK to Screen 1 -> instant perceptual SQLite cache hit (`cached: True`, 0 new AI calls!)
        calls_before = len(gemini.ocr_page_calls)
        r1_back = client.post(
            "/api/web/analyze",
            json={
                "image_data": screen_1,
                "page_url": "https://lulumiru.com/viewer/episode/12345?p=1",
                "page_title": "ルルミル テスト作品 第1話",
                "tab_key": "tab_99",
                "auto_triggered": True,
            },
        ).json()
        assert r1_back["cached"] is True
        assert len(gemini.ocr_page_calls) == calls_before

        # 5) Save vocabulary from web capture to shared Notebook -> crops bubble PNG from capture_id!
        nb_resp = client.post(
            "/api/notebook",
            json={
                "item_type": "vocab",
                "expression": "待つ",
                "reading": "まつ",
                "part_of_speech": "五段動詞",
                "meaning_zh": "等待",
                "jlpt_level": "N5",
                "context_ja": "待ってたよ",
                "context_zh": "我等你好久了",
                "book_hash": d1["series_key"],
                "book_title": d1["series_title"],
                "bubble_id": 1,
                "box_2d": [110, 600, 310, 810],
                "capture_id": r1_back["capture_id"],
            },
        )
        assert nb_resp.status_code == 200
        crop_file = nb_resp.json()["item"]["crop_filename"]
        assert crop_file.endswith(".png")
        assert (tmp_path / "crops" / crop_file).is_file()
    finally:
        web_svc.shutdown()
        app.state.coordinator.shutdown()
        db.close()


def test_normalize_ruby_segments_strips_okurigana_and_pure_kana() -> None:
    from backend.gemini_service import normalize_ruby_segments

    # Exact screenshot example: "何それ俺も言ったんだから教えてよ"
    raw_segments = [
        {"text": "何", "reading": "なに"},
        {"text": "それ", "reading": "それ"},
        {"text": "俺も", "reading": "おれも"},
        {"text": "言ったんだから", "reading": "いったんだから"},
        {"text": "教えてよ", "reading": "おしえてよ"},
    ]
    cleaned = normalize_ruby_segments(raw_segments)
    assert cleaned == [
        {"text": "何", "reading": "なに"},
        {"text": "それ", "reading": ""},
        {"text": "俺", "reading": "おれ"},
        {"text": "も", "reading": ""},
        {"text": "言", "reading": "い"},
        {"text": "ったんだから", "reading": ""},
        {"text": "教", "reading": "おし"},
        {"text": "えてよ", "reading": ""},
    ]

    # Compound verb, prefix+suffix, particle は->わ, and pure katakana
    extra = normalize_ruby_segments(
        [
            {"text": "お兄ちゃんは", "reading": "おにいちゃんわ"},
            {"text": "引き受ける", "reading": "ひきうける"},
            {"text": "チャラい", "reading": "ちゃらい"},
        ]
    )
    assert extra == [
        {"text": "お", "reading": ""},
        {"text": "兄", "reading": "にい"},
        {"text": "ちゃんは", "reading": ""},
        {"text": "引", "reading": "ひ"},
        {"text": "き", "reading": ""},
        {"text": "受", "reading": "う"},
        {"text": "けるチャラい", "reading": ""},
    ]

    # Exact screenshot #2 misalignment bug: Gemini omitted leading/trailing kana ("って\n", "ライン") from reading
    omitted_kana = normalize_ruby_segments(
        [
            {"text": "二人", "reading": "ふたり"},
            {"text": "と", "reading": ""},
            {"text": "違", "reading": "ちが"},
            {"text": "って\n合格", "reading": "ごうかく"},
            {"text": "ライン ギリギリ\nだし", "reading": ""},
        ]
    )
    assert omitted_kana == [
        {"text": "二人", "reading": "ふたり"},
        {"text": "と", "reading": ""},
        {"text": "違", "reading": "ちが"},
        {"text": "って\n", "reading": ""},
        {"text": "合格", "reading": "ごうかく"},
        {"text": "ライン ギリギリ\nだし", "reading": ""},
    ]


def test_local_model_settings_and_schema_helpers(tmp_path: Path) -> None:
    from backend.config import normalize_openai_base_url
    from backend.gemini_service import extract_json_object_text, inline_json_schema_refs

    # 1) URL normalization handles bare host:port, missing http://, and pasted /chat/completions
    assert normalize_openai_base_url("100.88.71.67:8080") == "http://100.88.71.67:8080/v1"
    assert normalize_openai_base_url("http://127.0.0.1:11434/") == "http://127.0.0.1:11434/v1"
    assert (
        normalize_openai_base_url("http://100.88.71.67:8080/v1/chat/completions")
        == "http://100.88.71.67:8080/v1"
    )

    # 2) SettingsManager works in local mode both WITH and WITHOUT an API key (Ollama vs llama-server)
    sm = SettingsManager(tmp_path / "local_settings.json")
    pub = sm.update(
        {
            "ai_provider": "local",
            "local_api_base": "127.0.0.1:11434",
            "local_model": "qwen2.5vl:7b",
            "local_enable_thinking": False,
        }
    )
    assert pub["ai_provider"] == "local"
    assert pub["local_api_base"] == "http://127.0.0.1:11434/v1"
    assert pub["has_api_key"] is True
    assert pub["active_model"] == "qwen2.5vl:7b"
    assert sm.is_ai_ready() is True
    assert sm.get_ai_call_config() == {
        "provider": "local",
        "model": "qwen2.5vl:7b",
        "api_key": "",
        "api_base": "http://127.0.0.1:11434/v1",
        "enable_thinking": False,
    }

    pub2 = sm.update({"local_api_key": "sk-local-secret-token-123456"})
    assert pub2["has_local_api_key"] is True
    assert "sk-loc" in pub2["local_api_key_masked"]
    assert sm.get_ai_call_config()["api_key"] == "sk-local-secret-token-123456"

    # 3) inline_json_schema_refs eliminates all $defs / $ref for llama.cpp GBNF & Ollama compatibility
    inlined = inline_json_schema_refs(OcrPageAnalysis.model_json_schema())
    dumped = str(inlined)
    assert "$defs" not in inlined
    assert "$ref" not in dumped

    # 4) extract_json_object_text strips <think>...</think> and ```json fences cleanly
    raw_llm = "<think>\n分析單字「見た目」與「チャラい」...\n</think>\n```json\n{\"page_note_zh\": \"測試\"}\n```"
    assert extract_json_object_text(raw_llm) == '{"page_note_zh": "測試"}'


def test_local_openai_compatible_end_to_end_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import shutil
    import httpx

    ocr_pdf = tmp_path / "local_ocr_manga.pdf"
    shutil.copyfile(WORKSPACE_SAMPLE_PDF, ocr_pdf)

    captured_requests: list[dict[str, Any]] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        if request.url.path == "/v1/models":
            captured_requests.append({"path": "/v1/models", "auth": auth})
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "qwen4-35b-a3b",
                            "status": {"value": "loaded"},
                            "architecture": {"input_modalities": ["text", "image"]},
                        },
                        {"id": "qwen3.8-27b", "status": {"value": "unloaded"}},
                    ]
                },
            )

        if request.url.path == "/v1/chat/completions":
            body = json.loads(request.content.decode("utf-8"))
            captured_requests.append(
                {
                    "path": "/v1/chat/completions",
                    "auth": auth,
                    "model": body.get("model"),
                    "response_format": body.get("response_format"),
                    "chat_template_kwargs": body.get("chat_template_kwargs"),
                    "messages": body.get("messages"),
                }
            )
            schema_name = (
                (body.get("response_format") or {}).get("json_schema", {}).get("name")
            )
            if schema_name == "StoryBible":
                payload = {
                    "title_guess": "飲み会マンガ",
                    "synopsis_zh": "大學生聚會聊到獨居與喝酒的日常。",
                    "characters": [
                        {
                            "name_ja": "翔太",
                            "name_zh": "翔太",
                            "appearance_hint": "輕浮男大生",
                            "speech_style": "口語隨興",
                            "relationships": "主角朋友",
                        }
                    ],
                    "glossary": [],
                    "page_summaries": [
                        {"page_number": 1, "summary_zh": "討論外表輕浮與今天酒很好喝"}
                    ],
                }
            else:
                payload = {
                    "page_note_zh": "聚會閒聊場景",
                    "bubbles": [
                        {
                            "id": 1,
                            "ocr_ids": [1],
                            "speaker": "翔太",
                            "japanese_raw": "見た目チャラいんだし",
                            "ruby_segments": [
                                {"text": "見た目", "reading": "みため"},
                                {"text": "チャラいんだし", "reading": ""},
                            ],
                            "translation_zh": "畢竟外表看起來很輕浮嘛",
                            "grammar_points": [
                                {
                                    "pattern": "〜んだし",
                                    "reading": "",
                                    "jlpt_level": "N3",
                                    "explanation_zh": "列舉理由並帶有暗示語氣",
                                    "spoken_note": "のだし 的口語約音",
                                }
                            ],
                            "vocabulary": [
                                {
                                    "word": "チャラい",
                                    "reading": "ちゃらい",
                                    "part_of_speech": "い形容詞（俗語）",
                                    "meaning_zh": "輕浮的、愛玩的",
                                    "jlpt_level": "口語",
                                    "note": "常見年輕人口語",
                                }
                            ],
                        }
                    ],
                    "sfx_and_notes": [],
                }
            content_str = f"<think>內部推理略過</think>\n{json.dumps(payload, ensure_ascii=False)}"
            return httpx.Response(
                200,
                json={"choices": [{"message": {"role": "assistant", "content": content_str}}]},
            )

        return httpx.Response(404, json={"error": "not found"})

    transport = httpx.MockTransport(mock_handler)
    orig_client = httpx.Client

    def patched_httpx_client(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = transport
        return orig_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", patched_httpx_client)

    db = Database(tmp_path / "local_e2e.db")
    settings = SettingsManager(tmp_path / "local_e2e_settings.json")
    settings.update(
        {
            "ai_provider": "local",
            "local_api_base": "http://100.88.71.67:8080/v1",
            "local_api_key": "local-secret-key",
            "local_model": "qwen4-35b-a3b",
            "local_enable_thinking": False,
            "prefetch_count": 0,
            "auto_sidecar_cache": False,
            "prefer_embedded_ocr": True,
        }
    )
    real_service = GeminiService()
    app = create_app(
        db=db, settings=settings, gemini=real_service, crops_dir=tmp_path / "crops"
    )
    client = TestClient(app)

    try:
        # 1) Test /api/models probing local server
        models_res = client.get("/api/models?provider=local").json()
        assert models_res["live"] is True
        assert models_res["provider"] == "local"
        assert models_res["models"][0]["id"] == "qwen4-35b-a3b"
        assert "支援視覺" in models_res["models"][0]["display_name"]
        assert "已載入顯存" in models_res["models"][0]["display_name"]

        # 2) Open OCR PDF -> runs Stage 1 Story Bible + Stage 2 vocabulary/grammar analysis on local server
        opened = client.post("/api/books/open", json={"path": str(ocr_pdf)}).json()
        bh = opened["book"]["book_hash"]

        deadline = time.time() + 5.0
        while time.time() < deadline:
            st = client.get(f"/api/books/{bh}/scan-status").json()
            if st["status"] == "completed":
                break
            time.sleep(0.05)
        assert st["status"] == "completed"
        assert st["bible"]["characters"][0]["name_zh"] == "翔太"

        p1 = client.get(f"/api/books/{bh}/page/1/analysis").json()
        assert p1["model"] == "qwen4-35b-a3b"
        b1 = p1["data"]["bubbles"][0]
        assert b1["translation_zh"] == "畢竟外表看起來很輕浮嘛"
        assert b1["vocabulary"][0]["word"] == "チャラい"
        assert b1["vocabulary"][0]["meaning_zh"] == "輕浮的、愛玩的"
        assert b1["ruby_segments"] == [
            {"text": "見", "reading": "み"},
            {"text": "た", "reading": ""},
            {"text": "目", "reading": "め"},
            {"text": "チャラいんだし", "reading": ""},
        ]

        chat_calls = [r for r in captured_requests if r["path"] == "/v1/chat/completions"]
        assert len(chat_calls) == 2
        assert all(c["auth"] == "Bearer local-secret-key" for c in chat_calls)
        assert all(c["model"] == "qwen4-35b-a3b" for c in chat_calls)
        assert all(c["chat_template_kwargs"] == {"enable_thinking": False} for c in chat_calls)
    finally:
        app.state.coordinator.shutdown()
        db.close()
