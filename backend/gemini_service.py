from __future__ import annotations

import base64
import copy
import json
import logging
import re
from typing import Any

from google import genai
from google.genai import types
import httpx

from backend.config import normalize_openai_base_url
from backend.schemas import (
    CharacterEntry,
    GlossaryEntry,
    OcrPageAnalysis,
    PageAnalysis,
    PageSummary,
    RubySegment,
    StoryBible,
)

logger = logging.getLogger(__name__)


class GeminiServiceError(RuntimeError):
    """User-facing error raised by AI (Gemini or Local OpenAI-compatible) operations."""


# Bump when bubble geometry logic changes so stale cached layouts get re-analyzed
LAYOUT_VERSION = 2

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", flags=re.DOTALL | re.IGNORECASE)


JLPT_GUIDANCE: dict[str, str] = {
    "N5": (
        "學習者為日文初學者（JLPT N5）。請詳細拆解每句中的基本助詞（は/が/を/に/で/へ/と）、"
        "動詞活用（ます形、て形、ない形、過去形）、形容詞變化與口語省略，並列出多數實用單字。"
    ),
    "N4": (
        "學習者為初級程度（JLPT N4）。請解說句中重要助詞差異、動詞變化（可能形、使役、受身、〜てしまう、〜てみる等）、"
        "常見口語縮約（〜てる、〜ちゃう、〜なきゃ），以及 N4 以上的核心詞彙。"
    ),
    "N3": (
        "學習者為中級程度（JLPT N3）。略過最基礎的「は／です／ます」，聚焦於 N3 以上句型、"
        "助詞的細微語氣、口語縮約與省略（〜じゃん、〜ってば、〜わけ）、角色語尾特色，以及值得學習的中級以上單字。"
    ),
    "N2": (
        "學習者為中高級程度（JLPT N2）。聚焦於 N2/N1 句型、複合動詞、細微語感與語氣副詞、"
        "漫畫特有的口語／俚語／雙關／敬語切換，只列出 N2 以上或具特殊語境意涵的單字。"
    ),
    "N1": (
        "學習者為高級程度（JLPT N1）。只解說高難度句型、古語／書面語、方言、微妙語氣、雙關語、文化典故與罕見詞彙，"
        "說明精準俐落，不贅述中低級基礎文法。"
    ),
}


def _friendly_error(exc: Exception) -> GeminiServiceError:
    msg = str(exc)
    lower = msg.lower()
    if "api_key" in lower or "api key" in lower or "401" in lower or "403" in lower or "permission_denied" in lower:
        return GeminiServiceError("Gemini API Key 無效或權限不足，請在右上角「設定」中確認 API Key。")
    if "429" in lower or "resource_exhausted" in lower or "quota" in lower or "rate" in lower:
        return GeminiServiceError("已達 Gemini API 速率或配額上限（429），請稍候片刻再重試，或改選 gemini-3.5-flash-lite。")
    if "404" in lower or "not found" in lower or "no longer available" in lower:
        return GeminiServiceError(
            f"目前選用的 Gemini 模型已停用或不支援此 API Key，請到右上角「設定」點擊「偵測可用模型」改選可用版本（建議 gemini-flash-latest）。（原始訊息：{msg[:160]}）"
        )
    if "connect" in lower or "timeout" in lower or "dns" in lower or "network" in lower:
        return GeminiServiceError("無法連線至 Gemini API，請檢查網路連線後重試。")
    return GeminiServiceError(f"Gemini 解析失敗：{msg[:240]}")


def _friendly_local_error(exc: Exception, api_base: str, model: str) -> GeminiServiceError:
    if isinstance(exc, GeminiServiceError):
        return exc
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        body = (exc.response.text or "")[:240]
        lower_body = body.lower()
        if code in (401, 403):
            return GeminiServiceError(
                f"本地模型伺服器 ({api_base}) 需要驗證金鑰（HTTP {code}），請到「設定」填入正確的本地模型 API Key。"
            )
        if code == 404:
            return GeminiServiceError(
                f"本地模型伺服器找不到模型「{model}」或路徑不正確（HTTP 404，端點：{api_base}），請點「偵測可用模型」確認名稱。"
            )
        if "mmproj" in lower_body or ("image" in lower_body and code in (400, 422, 500)):
            return GeminiServiceError(
                f"目前選用的本地模型「{model}」可能未掛載視覺編碼器（mmproj），無法直接做圖片辨識；建議先以 MangaOCR 轉為內嵌文字 PDF，或改選支援視覺的模型。（詳細：{body}）"
            )
        return GeminiServiceError(f"本地模型伺服器回傳錯誤（HTTP {code}）：{body}")
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return GeminiServiceError(
            f"無法連線至本地模型伺服器 ({api_base})，請確認伺服器已啟動（若從外網連線請確認 Tailscale 已開啟）。"
        )
    if isinstance(exc, httpx.TimeoutException):
        return GeminiServiceError(
            f"本地模型 ({model}) 回應逾時，可能正在載入大型權重至顯存或開啟了深度思考模式，請稍候重試。"
        )
    return GeminiServiceError(f"本地模型解析失敗：{str(exc)[:240]}")


def inline_json_schema_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Dereference Pydantic `$defs` / `$ref` inline so all local GBNF engines (llama.cpp, Ollama, LM Studio, MLX) accept the schema."""
    defs = copy.deepcopy(schema.get("$defs") or {})

    def _resolve(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node and isinstance(node["$ref"], str):
                ref_name = node["$ref"].rsplit("/", 1)[-1]
                if ref_name in defs:
                    merged = copy.deepcopy(defs[ref_name])
                    for k, v in node.items():
                        if k != "$ref":
                            merged[k] = v
                    return _resolve(merged)
            return {
                k: _resolve(v)
                for k, v in node.items()
                if k != "$defs"
            }
        if isinstance(node, list):
            return [_resolve(item) for item in node]
        return node

    return _resolve(copy.deepcopy(schema))


def extract_json_object_text(raw_text: str) -> str:
    """Strip `<think>...</think>` blocks and markdown code fences, returning the clean JSON payload."""
    cleaned = _THINK_BLOCK_RE.sub("", raw_text or "").strip()
    if "<think>" in cleaned.lower():
        # Guard against truncated unclosed <think> if max_tokens cut off early
        idx = cleaned.lower().find("</think>")
        if idx >= 0:
            cleaned = cleaned[idx + len("</think>") :].strip()

    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()

    if cleaned.startswith("{") and cleaned.endswith("}"):
        return cleaned

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        return cleaned[start : end + 1]
    return cleaned


def _box_area(box: list[int]) -> int:
    if len(box) != 4:
        return 0
    return max(0, box[2] - box[0]) * max(0, box[3] - box[1])


def _box_iou(a: list[int], b: list[int]) -> float:
    if len(a) != 4 or len(b) != 4:
        return 0.0
    inter = _box_area([max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])])
    union = _box_area(a) + _box_area(b) - inter
    return inter / union if union > 0 else 0.0


_KANJI_CHAR_RE = re.compile(r"[\u4E00-\u9FFF\u3400-\u4DBF\uF900-\uFAFF々〆ヵヶ]")
_TOKEN_SPLIT_RE = re.compile(
    r"([\u4E00-\u9FFF\u3400-\u4DBF\uF900-\uFAFF々〆ヵヶ]+|[^\u4E00-\u9FFF\u3400-\u4DBF\uF900-\uFAFF々〆ヵヶ]+)"
)
_NON_KANA_STRIP_RE = re.compile(r"[^\u3041-\u3096ー0-9a-zA-Z０-９ａ-ｚＡ-Ｚ]")


def has_kanji(text: str) -> bool:
    return bool(_KANJI_CHAR_RE.search(text or ""))


def _to_hiragana(text: str) -> str:
    out: list[str] = []
    for ch in text:
        cp = ord(ch)
        if 0x30A1 <= cp <= 0x30F6:
            out.append(chr(cp - 0x60))
        else:
            out.append(ch)
    return "".join(out)


def _kana_char_equal(a: str, b: str) -> bool:
    if a == b:
        return True
    if (a == "は" and b == "わ") or (a == "わ" and b == "は"):
        return True
    if (a == "へ" and b == "え") or (a == "え" and b == "へ"):
        return True
    return False


def _kana_char_pattern(ch: str) -> str:
    if ch == "は":
        return "(?:は|わ)"
    if ch == "へ":
        return "(?:へ|え)"
    return re.escape(ch)


def _kana_prefix_len_in_reading(kana_lit: str, norm_reading: str, min_remain: int) -> int:
    """If norm_reading starts with kana_lit (allowing は/わ, へ/え) leaving >= min_remain chars, return len."""
    if not kana_lit or len(norm_reading) - len(kana_lit) < min_remain:
        return 0
    for i, ch in enumerate(kana_lit):
        if not _kana_char_equal(ch, norm_reading[i]):
            return 0
    return len(kana_lit)


def _kana_suffix_len_in_reading(kana_lit: str, norm_reading: str, min_remain: int) -> int:
    """Find longest prefix of trailing kana_lit that matches suffix of norm_reading leaving >= min_remain."""
    if not kana_lit:
        return 0
    max_k = min(len(kana_lit), len(norm_reading) - min_remain)
    for k in range(max_k, 0, -1):
        sub = kana_lit[:k]
        tail = norm_reading[len(norm_reading) - k :]
        if all(_kana_char_equal(sub[i], tail[i]) for i in range(k)):
            return k
    return 0


def _split_single_ruby_segment(text: str, reading: str) -> list[dict[str, str]]:
    if not text:
        return []
    clean_reading = (reading or "").strip()
    if not clean_reading or not has_kanji(text):
        return [{"text": text, "reading": ""}]

    tokens = [(has_kanji(tok), tok) for tok in _TOKEN_SPLIT_RE.findall(text) if tok]
    if len(tokens) == 1:
        hira = _to_hiragana(clean_reading)
        return [{"text": text, "reading": "" if hira == text else hira}]

    norm_reading = _NON_KANA_STRIP_RE.sub("", _to_hiragana(clean_reading))
    if not norm_reading:
        return [{"text": text, "reading": ""}]

    prefix_segments: list[dict[str, str]] = []
    suffix_segments: list[dict[str, str]] = []

    kanji_run_count = sum(1 for is_k, _ in tokens if is_k)

    # 1. Always peel leading non-kanji token out of <ruby> (whether or not model included it in reading)
    if tokens and not tokens[0][0]:
        lead_tok = tokens.pop(0)[1]
        prefix_segments.append({"text": lead_tok, "reading": ""})
        lead_kana = _NON_KANA_STRIP_RE.sub("", _to_hiragana(lead_tok))
        strip_n = _kana_prefix_len_in_reading(lead_kana, norm_reading, kanji_run_count)
        if strip_n > 0:
            norm_reading = norm_reading[strip_n:]

    # 2. Always peel trailing non-kanji token out of <ruby> (whether or not model included it in reading)
    if tokens and not tokens[-1][0]:
        trail_tok = tokens.pop(-1)[1]
        suffix_segments.append({"text": trail_tok, "reading": ""})
        trail_kana = _NON_KANA_STRIP_RE.sub("", _to_hiragana(trail_tok))
        strip_n = _kana_suffix_len_in_reading(trail_kana, norm_reading, kanji_run_count)
        if strip_n > 0:
            norm_reading = norm_reading[: len(norm_reading) - strip_n]

    if not tokens:
        return prefix_segments + suffix_segments

    # 3. Single Kanji compound left (most common case, e.g. "って\n合格" -> "って\n" + "合格[ごうかく]")
    if len(tokens) == 1:
        k_tok = tokens[0][1]
        core = [{"text": k_tok, "reading": "" if norm_reading == k_tok else norm_reading}]
        return prefix_segments + core + suffix_segments

    # 4. Multiple Kanji runs separated by internal kana (e.g. "引き受" -> "引[ひ]" + "き" + "受[う]")
    kanji_indices = [i for i, (is_k, _) in enumerate(tokens) if is_k]
    last_k_idx = kanji_indices[-1]
    parts: list[str] = []
    for i, (is_k, tok) in enumerate(tokens):
        if is_k:
            parts.append("(.+)" if i == last_k_idx else "(.+?)")
        else:
            kana_lit = _NON_KANA_STRIP_RE.sub("", _to_hiragana(tok))
            if kana_lit:
                parts.append("".join(_kana_char_pattern(c) for c in kana_lit))

    m = re.match("^" + "".join(parts) + "$", norm_reading)
    if m:
        g_idx = 1
        mid_out: list[dict[str, str]] = []
        for is_k, tok in tokens:
            if is_k:
                r_val = m.group(g_idx)
                g_idx += 1
                mid_out.append({"text": tok, "reading": "" if r_val == tok else r_val})
            else:
                mid_out.append({"text": tok, "reading": ""})
        return prefix_segments + mid_out + suffix_segments

    # 5. Fallback if model omitted internal kana between multiple kanji runs:
    # Proportionally partition norm_reading across kanji runs so non-kanji NEVER enters <ruby>
    kanji_tokens = [tok for is_k, tok in tokens if is_k]
    total_k_chars = max(1, sum(len(t) for t in kanji_tokens))
    rem_r = norm_reading
    mid_fallback: list[dict[str, str]] = []
    k_seen = 0
    for is_k, tok in tokens:
        if not is_k:
            mid_fallback.append({"text": tok, "reading": ""})
            continue
        k_seen += 1
        if k_seen == len(kanji_tokens):
            r_piece = rem_r
        else:
            take = max(1, round(len(norm_reading) * len(tok) / total_k_chars))
            max_take = max(1, len(rem_r) - (len(kanji_tokens) - k_seen))
            take = min(take, max_take)
            r_piece = rem_r[:take]
            rem_r = rem_r[take:]
        mid_fallback.append({"text": tok, "reading": "" if r_piece == tok else r_piece})

    return prefix_segments + mid_fallback + suffix_segments


def normalize_ruby_segments(
    segments: list[dict[str, Any]] | None, fallback_raw: str = ""
) -> list[dict[str, str]]:
    """Ensure furigana readings only attach to Kanji runs, never duplicating kana/okurigana."""
    if not segments:
        return [{"text": fallback_raw, "reading": ""}] if fallback_raw else []

    expanded: list[dict[str, str]] = []
    for seg in segments:
        t = str(seg.get("text") or "")
        r = str(seg.get("reading") or "")
        for piece in _split_single_ruby_segment(t, r):
            if expanded and not piece["reading"] and not expanded[-1]["reading"]:
                expanded[-1]["text"] += piece["text"]
            else:
                expanded.append(piece)
    return expanded


def apply_region_assignment(
    bubbles: list[dict[str, Any]], candidate_boxes: list[list[int]]
) -> None:
    """Replace model-estimated boxes with locally detected, pixel-accurate bubble regions."""
    used: set[int] = set()
    for bubble in bubbles:
        rid = bubble.get("region_id", -1)
        try:
            rid = int(rid)
        except (TypeError, ValueError):
            rid = -1
        if 1 <= rid <= len(candidate_boxes):
            bubble["box_2d"] = list(candidate_boxes[rid - 1])
            bubble["box_source"] = "detected"
            used.add(rid - 1)

    for bubble in bubbles:
        if bubble.get("box_source") == "detected":
            continue
        model_box = bubble.get("box_2d") or []
        best_idx, best_iou = -1, 0.0
        for idx, cand in enumerate(candidate_boxes):
            if idx in used:
                continue
            iou = _box_iou(model_box, cand)
            if iou > best_iou:
                best_idx, best_iou = idx, iou
        if best_idx >= 0 and best_iou >= 0.25:
            bubble["box_2d"] = list(candidate_boxes[best_idx])
            bubble["box_source"] = "snapped"
            used.add(best_idx)


def _clamp_box(box: list[int] | None) -> list[int]:
    if not box or len(box) != 4:
        return []
    vals = [max(0, min(1000, int(round(v)))) for v in box]
    ymin, xmin, ymax, xmax = vals
    if ymin > ymax:
        ymin, ymax = ymax, ymin
    if xmin > xmax:
        xmin, xmax = xmax, xmin
    return [ymin, xmin, ymax, xmax]


def merge_story_bibles(existing: dict[str, Any] | None, incoming: StoryBible) -> dict[str, Any]:
    """Merge an incremental StoryBible scan into an existing one without losing prior records."""
    if not existing:
        data = incoming.model_dump()
        data["page_summaries"] = sorted(
            data.get("page_summaries", []), key=lambda x: x.get("page_number", 0)
        )
        return data

    char_map: dict[str, dict[str, Any]] = {}
    for c in existing.get("characters", []):
        key = (c.get("name_ja") or c.get("name_zh") or "").strip()
        if key:
            char_map[key] = dict(c)
    for c in incoming.characters:
        cd = c.model_dump()
        key = (cd.get("name_ja") or cd.get("name_zh") or "").strip()
        if not key:
            continue
        if key in char_map:
            prev = char_map[key]
            if not prev.get("name_zh") and cd.get("name_zh"):
                prev["name_zh"] = cd["name_zh"]
            for field in ("appearance_hint", "speech_style", "relationships"):
                if len(cd.get(field, "")) > len(prev.get(field, "")):
                    prev[field] = cd[field]
        else:
            char_map[key] = cd

    gloss_map: dict[str, dict[str, Any]] = {}
    for g in existing.get("glossary", []):
        key = (g.get("term_ja") or "").strip()
        if key:
            gloss_map[key] = dict(g)
    for g in incoming.glossary:
        gd = g.model_dump()
        key = (gd.get("term_ja") or "").strip()
        if key and key not in gloss_map:
            gloss_map[key] = gd

    summary_map: dict[int, dict[str, Any]] = {}
    for ps in existing.get("page_summaries", []):
        pno = int(ps.get("page_number", 0))
        if pno > 0:
            summary_map[pno] = dict(ps)
    for ps in incoming.page_summaries:
        psd = ps.model_dump()
        pno = int(psd.get("page_number", 0))
        if pno > 0:
            summary_map[pno] = psd

    merged = {
        "title_guess": incoming.title_guess or existing.get("title_guess", ""),
        "synopsis_zh": incoming.synopsis_zh or existing.get("synopsis_zh", ""),
        "characters": list(char_map.values()),
        "glossary": list(gloss_map.values()),
        "page_summaries": [summary_map[k] for k in sorted(summary_map.keys())],
    }
    return merged


class GeminiService:
    """Two-stage context-aware Japanese manga analyzer supporting both Gemini API and Local OpenAI-compatible LLMs."""

    supports_provider_kwargs: bool = True

    def _create_client(self, api_key: str) -> genai.Client:
        if not api_key or not api_key.strip():
            raise GeminiServiceError("尚未設定 Gemini API Key，請先點擊右上角「設定」輸入 API Key。")
        return genai.Client(api_key=api_key.strip())

    @staticmethod
    def _local_headers(api_key: str) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if api_key and api_key.strip():
            headers["Authorization"] = f"Bearer {api_key.strip()}"
        return headers

    def _list_local_models(self, api_base: str, api_key: str) -> list[dict[str, str]]:
        base = normalize_openai_base_url(api_base)
        if not base:
            raise GeminiServiceError("請先輸入本地模型伺服器的 API 位址（例如 http://100.88.71.67:8080/v1）。")
        try:
            with httpx.Client(timeout=12.0) as client:
                resp = client.get(f"{base}/models", headers=self._local_headers(api_key))
                resp.raise_for_status()
                payload = resp.json()
            items = payload.get("data") if isinstance(payload, dict) else payload
            models: list[dict[str, str]] = []
            seen: set[str] = set()
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("id") or item.get("name") or "").strip()
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                status_val = ((item.get("status") or {}).get("value") or "") if isinstance(item.get("status"), dict) else ""
                modalities = ((item.get("architecture") or {}).get("input_modalities") or []) if isinstance(item.get("architecture"), dict) else []
                tags: list[str] = []
                if "image" in modalities:
                    tags.append("支援視覺")
                if status_val == "loaded":
                    tags.append("已載入顯存")
                display = f"{mid}（{' · '.join(tags)}）" if tags else mid
                models.append({"id": mid, "display_name": display})
            return models
        except Exception as exc:
            logger.exception("Listing local OpenAI-compatible models failed")
            raise _friendly_local_error(exc, base, "") from exc

    def _generate_local_structured(
        self,
        *,
        api_base: str,
        api_key: str,
        model: str,
        prompt_text: str,
        schema_cls: type[StoryBible] | type[PageAnalysis] | type[OcrPageAnalysis],
        images: list[tuple[str, bytes]] | None = None,
        enable_thinking: bool = False,
    ) -> Any:
        """Call an OpenAI-compatible `/v1/chat/completions` server and parse into `schema_cls`."""
        base = normalize_openai_base_url(api_base)
        if not base:
            raise GeminiServiceError("尚未設定本地模型 API 位址，請前往「設定」輸入。")

        inlined_schema = inline_json_schema_refs(schema_cls.model_json_schema())
        sys_instruction = (
            "你是一位精準的日文漫畫翻譯與 JLPT 文法單字解析引擎。"
            "請嚴格依照指定的 JSON Schema 欄位名稱與型別輸出單一合法 JSON 物件，不要輸出任何額外解說或 Markdown 標記。\n"
            f"JSON Schema 結構定義：\n{json.dumps(inlined_schema, ensure_ascii=False)}"
        )

        if images:
            user_content: Any = [{"type": "text", "text": prompt_text}]
            for label, img_bytes in images:
                if label:
                    user_content.append({"type": "text", "text": label})
                b64 = base64.b64encode(img_bytes).decode("ascii")
                user_content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                    }
                )
        else:
            user_content = prompt_text

        base_payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": sys_instruction},
                {"role": "user", "content": user_content},
            ],
            "temperature": 0.2,
            "max_tokens": 8192 if enable_thinking else 4096,
            "chat_template_kwargs": {"enable_thinking": bool(enable_thinking)},
        }
        if not enable_thinking:
            base_payload["reasoning_effort"] = "none"

        response_formats: list[dict[str, Any] | None] = [
            {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_cls.__name__,
                    "strict": True,
                    "schema": inlined_schema,
                },
            },
            {"type": "json_object"},
            None,
        ]

        last_exc: Exception | None = None
        try:
            with httpx.Client(timeout=300.0) as client:
                for rf in response_formats:
                    payload = dict(base_payload)
                    if rf is not None:
                        payload["response_format"] = rf
                    resp = client.post(
                        f"{base}/chat/completions",
                        headers=self._local_headers(api_key),
                        json=payload,
                    )
                    # Fallback gracefully if an older local server rejects `json_schema` / `reasoning_effort` with 400/422
                    if resp.status_code in (400, 422) and rf is not None:
                        lower_err = resp.text.lower()
                        if any(k in lower_err for k in ("response_format", "json_schema", "schema", "grammar", "reasoning_effort")):
                            base_payload.pop("reasoning_effort", None)
                            continue
                    resp.raise_for_status()
                    body = resp.json()
                    choices = body.get("choices") or []
                    if not choices:
                        raise GeminiServiceError("本地模型未回傳任何 choices 結果。")
                    msg = choices[0].get("message") or {}
                    raw_content = msg.get("content")
                    if isinstance(raw_content, list):
                        raw_text = "".join(
                            str(part.get("text") or "")
                            for part in raw_content
                            if isinstance(part, dict)
                        )
                    else:
                        raw_text = str(raw_content or "")

                    json_str = extract_json_object_text(raw_text)
                    if not json_str:
                        raise GeminiServiceError("本地模型回傳空白內容，請點擊重算再試一次。")
                    return schema_cls.model_validate_json(json_str)
        except GeminiServiceError:
            raise
        except Exception as exc:
            last_exc = exc
            logger.exception("Local LLM structured generation failed")
            raise _friendly_local_error(exc, base, model) from exc

        raise _friendly_local_error(
            last_exc or RuntimeError("未知錯誤"), base, model
        )

    def list_available_models(
        self,
        api_key: str,
        *,
        provider: str = "gemini",
        api_base: str = "",
    ) -> list[dict[str, str]]:
        """Query either Local OpenAI-compatible `/v1/models` or Gemini API for available models."""
        if provider == "local":
            return self._list_local_models(api_base=api_base, api_key=api_key)

        client = self._create_client(api_key)
        try:
            models: list[dict[str, str]] = []
            seen: set[str] = set()
            for m in client.models.list():
                raw_name = getattr(m, "name", "") or ""
                model_id = raw_name.removeprefix("models/").strip()
                if not model_id or model_id in seen:
                    continue
                lower = model_id.lower()
                if not lower.startswith("gemini"):
                    continue
                if any(
                    skip in lower
                    for skip in (
                        "embedding",
                        "aqa",
                        "imagen",
                        "-image",
                        "nano-banana",
                        "veo",
                        "tts",
                        "audio",
                        "robotics",
                        "computer-use",
                    )
                ):
                    continue
                actions = getattr(m, "supported_actions", None) or getattr(
                    m, "supported_generation_methods", None
                )
                if actions and not any("generatecontent" in str(a).lower() for a in actions):
                    continue
                seen.add(model_id)
                display = (getattr(m, "display_name", "") or model_id).strip()
                models.append({"id": model_id, "display_name": display})

            def _sort_key(item: dict[str, str]) -> tuple[int, str]:
                mid = item["id"].lower()
                if mid == "gemini-flash-latest":
                    return (0, mid)
                if mid.startswith("gemini-4") and ("hydrogen" in mid or "neon" in mid or "flash" in mid):
                    return (1, mid)
                if mid.startswith("gemini-3") and "flash" in mid:
                    return (2, mid)
                if "flash" in mid and "latest" in mid:
                    return (3, mid)
                if mid.startswith("gemini-4"):
                    return (4, mid)
                if mid.startswith("gemini-3"):
                    return (5, mid)
                if "flash" in mid:
                    return (6, mid)
                return (7, mid)

            models.sort(key=_sort_key)
            return models
        except GeminiServiceError:
            raise
        except Exception as exc:
            logger.exception("Listing Gemini models failed")
            raise _friendly_error(exc) from exc

    def scan_story_bible_batch(
        self,
        page_images: list[tuple[int, bytes]],
        book_title: str,
        model: str,
        api_key: str,
        existing_bible: dict[str, Any] | None = None,
        *,
        provider: str = "gemini",
        api_base: str = "",
        enable_thinking: bool = False,
    ) -> dict[str, Any]:
        """Stage 1: Scan a batch of low-res manga pages to build/update the Story Bible."""
        page_numbers = [p for p, _ in page_images]

        existing_context = ""
        if existing_bible:
            compact_existing = {
                "title_guess": existing_bible.get("title_guess", ""),
                "synopsis_zh": existing_bible.get("synopsis_zh", ""),
                "characters": existing_bible.get("characters", []),
                "glossary": existing_bible.get("glossary", []),
            }
            existing_context = (
                "\n\n【已建立的前段劇情與固定譯名表（請務必沿用相同角色譯名與專有名詞，並整合成更新版）】：\n"
                + json.dumps(compact_existing, ensure_ascii=False)
            )

        prompt_text = (
            f"你是一位資深日文漫畫翻譯編輯。以下是日文漫畫《{book_title}》的第 "
            f"{page_numbers[0]} 頁至第 {page_numbers[-1]} 頁（共 {len(page_numbers)} 頁）的快速掃描圖。\n"
            "請以繁體中文（臺灣常用漫畫譯詞）建立「劇情上下文聖經（Story Bible）」，"
            "供接下來逐頁精準翻譯與文法解說使用：\n"
            "1. synopsis_zh：整合劇情發展與核心情境（100–250 字繁體中文）。\n"
            "2. characters：辨識登場角色，記錄日文原名/稱呼、固定繁體中文譯名、外觀特徵（髮色/衣著/性別/身分，方便後續頁面辨認說話者）、說話語氣（自稱詞、敬語、粗魯、關西腔等）與角色間關係。\n"
            "3. glossary：記錄重要專有名詞、地名、招式或重複出現的關鍵詞及其固定譯名。\n"
            "4. page_summaries：務必為本次輸入的「每一頁」各產出一筆精簡事件摘要（page_number 須對應圖片標註的頁碼）。"
            f"{existing_context}"
        )

        if provider == "local":
            labeled_imgs = [(f"--- 第 {pno} 頁 ---", b) for pno, b in page_images]
            parsed = self._generate_local_structured(
                api_base=api_base,
                api_key=api_key,
                model=model,
                prompt_text=prompt_text,
                schema_cls=StoryBible,
                images=labeled_imgs,
                enable_thinking=enable_thinking,
            )
            return merge_story_bibles(existing_bible, parsed)

        client = self._create_client(api_key)
        contents: list[Any] = [prompt_text]
        for page_no, img_bytes in page_images:
            contents.append(f"--- 第 {page_no} 頁 ---")
            contents.append(types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"))

        try:
            response = client.models.generate_content(
                model=model,
                contents=contents,
                config=types.GenerateContentConfig(
                    temperature=0.2,
                    response_mime_type="application/json",
                    response_schema=StoryBible,
                ),
            )
            parsed = self._parse_model(response, StoryBible)
            return merge_story_bibles(existing_bible, parsed)
        except GeminiServiceError:
            raise
        except Exception as exc:
            logger.exception("Story Bible scan failed")
            raise _friendly_error(exc) from exc

    def scan_story_bible_text_batch(
        self,
        page_texts: list[tuple[int, str]],
        book_title: str,
        model: str,
        api_key: str,
        existing_bible: dict[str, Any] | None = None,
        *,
        provider: str = "gemini",
        api_base: str = "",
        enable_thinking: bool = False,
    ) -> dict[str, Any]:
        """Stage 1 (OCR Text Mode): Build/update Story Bible from embedded OCR text with ZERO image tokens."""
        page_numbers = [p for p, _ in page_texts]

        existing_context = ""
        if existing_bible:
            compact_existing = {
                "title_guess": existing_bible.get("title_guess", ""),
                "synopsis_zh": existing_bible.get("synopsis_zh", ""),
                "characters": existing_bible.get("characters", []),
                "glossary": existing_bible.get("glossary", []),
            }
            existing_context = (
                "\n\n【已建立的前段劇情與固定譯名表（請務必沿用相同角色譯名與專有名詞，並整合成更新版）】：\n"
                + json.dumps(compact_existing, ensure_ascii=False)
            )

        transcript_lines: list[str] = []
        for page_no, txt in page_texts:
            body = txt.strip() if txt.strip() else "（本頁無台詞文字）"
            transcript_lines.append(f"--- 第 {page_no} 頁 ---\n{body}")

        prompt_text = (
            f"你是一位資深日文漫畫翻譯編輯。以下是日文漫畫《{book_title}》第 "
            f"{page_numbers[0]} 頁至第 {page_numbers[-1]} 頁（共 {len(page_numbers)} 頁）已預先透過 OCR 擷取出的台詞文字。\n"
            "請直接根據這些日文台詞，以繁體中文（臺灣常用漫畫譯詞）建立「劇情上下文聖經（Story Bible）」，"
            "供接下來逐頁精準翻譯與文法解說使用：\n"
            "1. synopsis_zh：整合劇情發展與核心情境（100–250 字繁體中文）。\n"
            "2. characters：從台詞中出現的名字、稱呼、自稱詞（俺/僕/私等）與語氣辨識登場角色，記錄日文原名/稱呼、固定繁體中文譯名、身分提示（appearance_hint 可填從對話推斷的身分或留簡短說明）、說話語氣（speech_style）與角色間關係。\n"
            "3. glossary：記錄重要專有名詞、地名、學校／組織或重複出現的關鍵詞及其固定譯名。\n"
            "4. page_summaries：為本次有台詞或劇情推進的每一頁產出一筆精簡事件摘要（page_number 須對應頁碼）。"
            f"{existing_context}\n\n【各頁 OCR 台詞內容】：\n"
            + "\n\n".join(transcript_lines)
        )

        if provider == "local":
            parsed = self._generate_local_structured(
                api_base=api_base,
                api_key=api_key,
                model=model,
                prompt_text=prompt_text,
                schema_cls=StoryBible,
                images=None,
                enable_thinking=enable_thinking,
            )
            return merge_story_bibles(existing_bible, parsed)

        client = self._create_client(api_key)
        try:
            response = client.models.generate_content(
                model=model,
                contents=[prompt_text],
                config=types.GenerateContentConfig(
                    temperature=0.2,
                    response_mime_type="application/json",
                    response_schema=StoryBible,
                ),
            )
            parsed = self._parse_model(response, StoryBible)
            return merge_story_bibles(existing_bible, parsed)
        except GeminiServiceError:
            raise
        except Exception as exc:
            logger.exception("Story Bible OCR text scan failed")
            raise _friendly_error(exc) from exc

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
        *,
        provider: str = "gemini",
        api_base: str = "",
        enable_thinking: bool = False,
    ) -> dict[str, Any]:
        """Stage 2: Deep page-level manga OCR, context-aware zh-TW translation, grammar & bounding boxes."""
        guidance = JLPT_GUIDANCE.get(jlpt_level, JLPT_GUIDANCE["N3"])
        use_regions = bool(candidate_boxes) and annotated_image_bytes is not None

        bible_section = ""
        if story_bible:
            compact_bible = {
                "synopsis_zh": story_bible.get("synopsis_zh", ""),
                "characters": story_bible.get("characters", []),
                "glossary": story_bible.get("glossary", []),
            }
            bible_section = (
                "\n\n【整話上下文聖經（Story Bible，請嚴格沿用角色譯名、稱謂與專有名詞，並依角色語氣翻譯）】：\n"
                + json.dumps(compact_bible, ensure_ascii=False)
            )

        nearby_section = ""
        if nearby_context.strip():
            nearby_section = f"\n\n【前後頁上下文參考】：\n{nearby_context.strip()}"

        region_rule = ""
        if use_regions:
            region_rule = (
                f"\n9. 候選框精準對應 region_id（極重要）：第二張圖是同一頁的標註版，已用彩色外框圈出 {len(candidate_boxes or [])} 個候選對話框，"
                "每個框左上角的彩色方塊內有白色數字編號。請對照第一張乾淨原圖辨識文字，並仔細核對該句文字位於第二張圖的哪個彩色外框內，"
                "將該框左上角的數字填入 region_id（若同一個雙連氣泡框內有兩段台詞，可填同一個 region_id）。"
                "候選框中可能包含非對話的誤判區域（如杯子、衣服、網點），請忽略；只有當某句台詞完全不在任何彩色候選框內時，region_id 才填 -1 並自行提供精準 box_2d。"
                "候選框編號只用來定位座標，輸出順序仍須嚴格依日漫閱讀順序（由右至左、由上而下）編號 id。"
            )

        prompt_text = (
            f"你是一位精通日文漫畫翻譯與日語教學的專業老師。請仔細閱讀這張日文漫畫（第 {page_number} 頁），"
            "並輸出結構化學習解析（全部說明與翻譯使用自然流暢的臺灣繁體中文）。\n\n"
            "【核心要求】：\n"
            "1. 閱讀順序：嚴格依照日文漫畫標準閱讀順序（由右至左、由上而下，依分鏡格順序）為所有對話框、旁白框與重要內心獨白編號（id 從 1 開始遞增）。\n"
            "2. 精準座標 box_2d：每個氣泡與擬聲詞都必須提供在圖片中的正規化座標 [ymin, xmin, ymax, xmax]（0 到 1000 整數），確實包住該文字或對話框區域。\n"
            "3. 完整日文與振假名 ruby_segments：精準辨識直書日文、手寫台詞與既有振假名。ruby_segments 必須完整涵蓋 japanese_raw（串接所有 segment.text 等於原文），且必須將「漢字本體」與「送假名／助詞／平片假名／標點」拆成不同 segment（例如「言った」拆為 [{\"text\":\"言\",\"reading\":\"い\"},{\"text\":\"った\",\"reading\":\"\"}]），絕不可把假名包進有 reading 的 segment。\n"
            "4. 上下文精準翻譯：結合畫面表情、動作、Story Bible 與前後頁對話，正確補完日文省略的主詞／受詞，並維持角色口吻與稱謂一致。\n"
            f"5. 學習程度適配（目標：{jlpt_level}）：{guidance}\n"
            "6. 文法與單字：針對每個氣泡整理 grammar_points（含口語縮約原形 spoken_note）與 vocabulary（一律提供辭書形原形 word、平假名 reading、詞性 part_of_speech、符合本句語境的中文釋義 meaning_zh、jlpt_level 與補充 note）。若該氣泡只是極短的感嘆詞（如「っ！」「えっ」），grammar_points 與 vocabulary 可為空陣列。\n"
            "7. 擬聲詞與背景小字：將畫面上的擬聲詞／擬態詞（如 ドキッ、ゴゴゴ）及框外手寫小字整理至 sfx_and_notes，不要混入主要對話 bubbles 中。\n"
            "8. 若本頁為純跨頁插畫或完全沒有台詞，bubbles 可回傳空陣列，並在 page_note_zh 說明該頁畫面情境。"
            f"{region_rule}{bible_section}{nearby_section}"
        )

        if provider == "local":
            imgs: list[tuple[str, bytes]] = [
                ("【第一張：乾淨原圖（用於辨識文字）】", image_bytes)
            ]
            if use_regions and annotated_image_bytes is not None:
                imgs.append(
                    ("【第二張：候選對話框標註圖（用於填寫 region_id）】", annotated_image_bytes)
                )
            parsed = self._generate_local_structured(
                api_base=api_base,
                api_key=api_key,
                model=model,
                prompt_text=prompt_text,
                schema_cls=PageAnalysis,
                images=imgs,
                enable_thinking=enable_thinking,
            )
            return self._sanitize_page_analysis(
                parsed, candidate_boxes if use_regions else None
            )

        client = self._create_client(api_key)
        contents: list[Any] = [
            prompt_text,
            "【第一張：乾淨原圖（用於辨識文字）】",
            types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
        ]
        if use_regions and annotated_image_bytes is not None:
            contents.extend(
                [
                    "【第二張：候選對話框標註圖（用於填寫 region_id）】",
                    types.Part.from_bytes(data=annotated_image_bytes, mime_type="image/jpeg"),
                ]
            )

        try:
            response = client.models.generate_content(
                model=model,
                contents=contents,
                config=types.GenerateContentConfig(
                    temperature=0.2,
                    response_mime_type="application/json",
                    response_schema=PageAnalysis,
                ),
            )
            parsed = self._parse_model(response, PageAnalysis)
            return self._sanitize_page_analysis(parsed, candidate_boxes if use_regions else None)
        except GeminiServiceError:
            raise
        except Exception as exc:
            logger.exception("Page analysis failed on page %s", page_number)
            raise _friendly_error(exc) from exc

    @staticmethod
    def _parse_model(
        response: Any,
        schema_cls: type[StoryBible] | type[PageAnalysis] | type[OcrPageAnalysis],
    ) -> Any:
        parsed = getattr(response, "parsed", None)
        if parsed is not None:
            if isinstance(parsed, schema_cls):
                return parsed
            return schema_cls.model_validate(parsed)

        raw_text = extract_json_object_text(getattr(response, "text", None) or "")
        if not raw_text:
            raise GeminiServiceError("Gemini 回傳空白內容（可能觸發安全過濾或暫時性錯誤），請點擊重新解析再試一次。")
        return schema_cls.model_validate_json(raw_text)

    @staticmethod
    def _sanitize_page_analysis(
        analysis: PageAnalysis, candidate_boxes: list[list[int]] | None = None
    ) -> dict[str, Any]:
        data = analysis.model_dump()
        for idx, bubble in enumerate(data.get("bubbles", []), start=1):
            bubble["id"] = idx
            bubble["box_2d"] = _clamp_box(bubble.get("box_2d"))
            bubble["box_source"] = "ai"
            bubble["ruby_segments"] = normalize_ruby_segments(
                bubble.get("ruby_segments"), bubble.get("japanese_raw", "")
            )
            for g in bubble.get("grammar_points", []):
                if not has_kanji(g.get("pattern", "")):
                    g["reading"] = ""
        for sfx in data.get("sfx_and_notes", []):
            sfx["box_2d"] = _clamp_box(sfx.get("box_2d"))
        if candidate_boxes:
            apply_region_assignment(data.get("bubbles", []), candidate_boxes)
        data["analysis_mode"] = "vision"
        data["layout_version"] = LAYOUT_VERSION
        return data

    def analyze_page_from_ocr(
        self,
        page_number: int,
        ocr_units: list[dict[str, Any]],
        jlpt_level: str,
        model: str,
        api_key: str,
        story_bible: dict[str, Any] | None = None,
        nearby_context: str = "",
        *,
        provider: str = "gemini",
        api_base: str = "",
        enable_thinking: bool = False,
    ) -> dict[str, Any]:
        """Stage 2 (OCR Text Mode): Translate & explain pre-extracted OCR text with ZERO image tokens."""
        if not ocr_units:
            return {
                "page_note_zh": "本頁無內嵌 OCR 台詞文字（純畫面或插畫頁）。",
                "bubbles": [],
                "sfx_and_notes": [],
                "analysis_mode": "ocr_text",
                "layout_version": LAYOUT_VERSION,
            }

        guidance = JLPT_GUIDANCE.get(jlpt_level, JLPT_GUIDANCE["N3"])

        bible_section = ""
        if story_bible:
            compact_bible = {
                "synopsis_zh": story_bible.get("synopsis_zh", ""),
                "characters": story_bible.get("characters", []),
                "glossary": story_bible.get("glossary", []),
            }
            bible_section = (
                "\n\n【整話上下文聖經（Story Bible，請嚴格沿用角色譯名、稱謂與專有名詞，並依角色語氣翻譯）】：\n"
                + json.dumps(compact_bible, ensure_ascii=False)
            )

        nearby_section = ""
        if nearby_context.strip():
            nearby_section = f"\n\n【前後頁上下文參考】：\n{nearby_context.strip()}"

        ocr_payload = [
            {
                "ocr_id": u["ocr_id"],
                "pos": u.get("pos_hint", ""),
                "text": u["text"],
            }
            for u in ocr_units
        ]

        prompt_text = (
            f"你是一位精通日文漫畫翻譯與日語教學的專業老師。本頁（第 {page_number} 頁）已經過 OCR 擷取出文字與版面座標提示（x 越大代表越靠右、y 越大代表越靠下），"
            "不需再做影像辨識。請直接將以下 OCR 日文台詞翻譯為自然流暢的臺灣繁體中文，並輸出結構化文法與單字學習解析。\n\n"
            "【核心要求】：\n"
            "1. 閱讀順序與對應 ocr_ids：依日漫標準閱讀順序（由上而下分鏡、同分鏡由右至左）排列 bubbles。每個 bubble 必須在 ocr_ids 填入對應的輸入 ocr_id（通常為單一 [id]；只有當同一句完整台詞明顯被拆成兩個相鄰區塊時才合併填入多個 id）。所有對話區塊都必須涵蓋，不可遺漏。\n"
            "2. 擬聲詞分流：若某筆 ocr_id 純粹是擬聲詞／擬態詞／狀聲詞（如 ドキッ、ふくっ、ごめっ 等框外音效），請放入 sfx_and_notes（填入對應 ocr_id），不要混入主要對話 bubbles。\n"
            "3. 振假名 ruby_segments：為 japanese_raw 標注漢字讀音。串接所有 segment.text 必須等於 japanese_raw，且必須將「漢字本體」與「送假名／助詞／平片假名／標點」拆成不同 segment（例如「言った」拆為 [{\"text\":\"言\",\"reading\":\"い\"},{\"text\":\"った\",\"reading\":\"\"}]），純假名、送假名、數字與標點的 reading 一律填空字串 \"\"。\n"
            "4. 上下文精準翻譯：結合 Story Bible、說話語氣與前後頁對話推斷 speaker，正確補完日文省略的主詞／受詞。\n"
            f"5. 學習程度適配（目標：{jlpt_level}）：{guidance}\n"
            "6. 文法與單字：整理 grammar_points（含 pattern、reading、jlpt_level、explanation_zh、口語縮約原形 spoken_note）與 vocabulary（辭書形 word、平假名 reading、詞性 part_of_speech、符合本句語境的釋義 meaning_zh、jlpt_level 與補充 note）。極短感嘆詞可留空陣列。"
            f"{bible_section}{nearby_section}\n\n"
            "【本頁已擷取之 OCR 文字清單】：\n"
            + json.dumps(ocr_payload, ensure_ascii=False, indent=2)
        )

        if provider == "local":
            parsed = self._generate_local_structured(
                api_base=api_base,
                api_key=api_key,
                model=model,
                prompt_text=prompt_text,
                schema_cls=OcrPageAnalysis,
                images=None,
                enable_thinking=enable_thinking,
            )
            return self._assemble_ocr_page_analysis(parsed, ocr_units)

        client = self._create_client(api_key)
        try:
            response = client.models.generate_content(
                model=model,
                contents=[prompt_text],
                config=types.GenerateContentConfig(
                    temperature=0.2,
                    response_mime_type="application/json",
                    response_schema=OcrPageAnalysis,
                ),
            )
            parsed = self._parse_model(response, OcrPageAnalysis)
            return self._assemble_ocr_page_analysis(parsed, ocr_units)
        except GeminiServiceError:
            raise
        except Exception as exc:
            logger.exception("OCR text page analysis failed on page %s", page_number)
            raise _friendly_error(exc) from exc

    @staticmethod
    def _assemble_ocr_page_analysis(
        parsed: OcrPageAnalysis, ocr_units: list[dict[str, Any]]
    ) -> dict[str, Any]:
        unit_map: dict[int, dict[str, Any]] = {int(u["ocr_id"]): u for u in ocr_units}

        def _union_boxes(ids: list[int]) -> list[int]:
            boxes = [
                unit_map[i]["box_2d"]
                for i in ids
                if i in unit_map and len(unit_map[i].get("box_2d", [])) == 4
            ]
            if not boxes:
                return []
            return [
                min(b[0] for b in boxes),
                min(b[1] for b in boxes),
                max(b[2] for b in boxes),
                max(b[3] for b in boxes),
            ]

        bubbles_out: list[dict[str, Any]] = []
        for idx, b in enumerate(parsed.bubbles, start=1):
            bd = b.model_dump()
            oids = [int(x) for x in (bd.pop("ocr_ids", None) or []) if int(x) in unit_map]
            box = _clamp_box(_union_boxes(oids))
            if not box and bd.get("japanese_raw"):
                raw_compact = "".join(bd["japanese_raw"].split())
                for u in ocr_units:
                    u_compact = "".join(u["text"].split())
                    if u_compact and (u_compact in raw_compact or raw_compact in u_compact):
                        box = _clamp_box(u["box_2d"])
                        break
            raw_ja = bd.get("japanese_raw") or (
                "\n".join(unit_map[i]["text"] for i in oids) if oids else ""
            )
            ruby_segs = normalize_ruby_segments(bd.get("ruby_segments"), raw_ja)
            grammars = bd.get("grammar_points") or []
            for g in grammars:
                if not has_kanji(g.get("pattern", "")):
                    g["reading"] = ""

            bubbles_out.append(
                {
                    "id": idx,
                    "region_id": oids[0] if oids else -1,
                    "box_2d": box,
                    "box_source": "pdf_ocr",
                    "speaker": bd.get("speaker") or "未知",
                    "japanese_raw": raw_ja,
                    "ruby_segments": ruby_segs,
                    "translation_zh": bd.get("translation_zh") or "",
                    "grammar_points": grammars,
                    "vocabulary": bd.get("vocabulary") or [],
                }
            )

        sfx_out: list[dict[str, Any]] = []
        for s in parsed.sfx_and_notes:
            sd = s.model_dump()
            oid = int(sd.pop("ocr_id", -1))
            box = _clamp_box(unit_map[oid]["box_2d"]) if oid in unit_map else []
            sfx_out.append(
                {
                    "text": sd.get("text") or (unit_map[oid]["text"] if oid in unit_map else ""),
                    "reading": sd.get("reading") or "",
                    "meaning_zh": sd.get("meaning_zh") or "",
                    "box_2d": box,
                }
            )

        return {
            "page_note_zh": parsed.page_note_zh,
            "bubbles": bubbles_out,
            "sfx_and_notes": sfx_out,
            "analysis_mode": "ocr_text",
            "layout_version": LAYOUT_VERSION,
        }
