from __future__ import annotations

import csv
import io
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any


def _format_type_zh(item_type: str) -> str:
    return "文法" if item_type == "grammar" else "單字"


def _format_source(item: dict[str, Any]) -> str:
    title = item.get("book_title") or "未命名漫畫"
    page = item.get("page_number") or 1
    return f"{title} p.{page}"


def export_anki_csv(items: list[dict[str, Any]], include_image_tag: bool = True) -> bytes:
    """Export notebook items as UTF-8 BOM CSV ready for Anki import."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Expression",
            "Reading",
            "Type",
            "JLPT",
            "Meaning_ZH",
            "Explanation_ZH",
            "Context_JA",
            "Context_ZH",
            "Source",
            "Bubble_Image",
            "Tags",
        ]
    )
    for item in items:
        crop = (item.get("crop_filename") or "").strip()
        img_tag = f'<img src="{crop}">' if (include_image_tag and crop) else ""
        tags = ["manga"]
        if item.get("item_type"):
            tags.append(str(item["item_type"]))
        if item.get("jlpt_level"):
            tags.append(str(item["jlpt_level"]).replace(" ", "_"))
        writer.writerow(
            [
                item.get("expression", ""),
                item.get("reading", ""),
                _format_type_zh(item.get("item_type", "vocab")),
                item.get("jlpt_level", ""),
                item.get("meaning_zh", ""),
                item.get("explanation_zh", ""),
                item.get("context_ja", ""),
                item.get("context_zh", ""),
                _format_source(item),
                img_tag,
                " ".join(tags),
            ]
        )
    return buf.getvalue().encode("utf-8-sig")


def export_anki_zip(items: list[dict[str, Any]], crops_dir: Path) -> bytes:
    """Export Anki CSV together with cropped bubble images in one ZIP archive."""
    csv_bytes = export_anki_csv(items, include_image_tag=True)
    readme = (
        "Anki 漫畫生字本匯入說明\n"
        "========================\n\n"
        "1. 解壓縮本 ZIP 檔案。\n"
        "2. 將 media/ 資料夾內的所有 .png 圖片複製到 Anki 的媒體資料夾（collection.media）：\n"
        "   macOS 路徑通常為：~/Library/Application Support/Anki2/<使用者名稱>/collection.media/\n"
        "3. 開啟 Anki →「檔案」→「匯入」→ 選擇 anki_cards.csv。\n"
        "4. 勾選「允許欄位中包含 HTML」，即可在卡片上直接顯示漫畫原圖對話框截圖。\n"
    )

    out = io.BytesIO()
    seen_crops: set[str] = set()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("anki_cards.csv", csv_bytes)
        zf.writestr("README_Anki匯入說明.txt", readme.encode("utf-8"))
        for item in items:
            crop = (item.get("crop_filename") or "").strip()
            if not crop or crop in seen_crops:
                continue
            crop_path = crops_dir / crop
            if crop_path.exists() and crop_path.is_file():
                zf.write(crop_path, arcname=f"media/{crop}")
                seen_crops.add(crop)
    return out.getvalue()


def export_markdown(items: list[dict[str, Any]]) -> str:
    """Export notebook items as clean Traditional Chinese Markdown study notes."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [
        "# 日文漫畫生字與文法筆記",
        "",
        f"> 匯出時間：{now_str} ｜ 共 {len(items)} 筆收藏",
        "",
    ]

    if not items:
        lines.append("_目前尚未收藏任何單字或文法。_")
        return "\n".join(lines) + "\n"

    for idx, item in enumerate(items, start=1):
        kind = _format_type_zh(item.get("item_type", "vocab"))
        expr = item.get("expression", "")
        reading = item.get("reading", "")
        jlpt = item.get("jlpt_level", "")
        pos = item.get("part_of_speech", "")
        header_meta = " · ".join(p for p in (kind, jlpt, pos) if p)
        reading_part = f"（{reading}）" if reading and reading != expr else ""

        lines.append(f"## {idx}. {expr}{reading_part}")
        if header_meta:
            lines.append(f"- **分類**：{header_meta}")
        if item.get("meaning_zh"):
            lines.append(f"- **釋義**：{item['meaning_zh']}")
        if item.get("explanation_zh"):
            lines.append(f"- **說明**：{item['explanation_zh']}")
        if item.get("context_ja"):
            lines.append(f"- **原句**：{item['context_ja']}")
        if item.get("context_zh"):
            lines.append(f"- **翻譯**：{item['context_zh']}")
        lines.append(f"- **出處**：{_format_source(item)}")
        if item.get("crop_filename"):
            lines.append(f"- **氣泡截圖**：`data/crops/{item['crop_filename']}`")
        lines.append("")

    return "\n".join(lines)
