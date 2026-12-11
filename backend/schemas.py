from __future__ import annotations

from pydantic import BaseModel, Field


class CharacterEntry(BaseModel):
    name_ja: str = Field(description="角色日文原名或稱呼")
    name_zh: str = Field(description="固定使用的繁體中文譯名")
    appearance_hint: str = Field(description="外觀特徵簡述，幫助後續頁面辨認說話者")
    speech_style: str = Field(description="自稱詞、語尾特徵、敬語/粗魯/關西腔等說話風格")
    relationships: str = Field(description="與其他主要角色的關係與稱謂")


class GlossaryEntry(BaseModel):
    term_ja: str = Field(description="專有名詞、地名、招式或特殊用語原文")
    term_zh: str = Field(description="固定繁體中文譯名")
    note: str = Field(description="簡短背景說明")


class PageSummary(BaseModel):
    page_number: int = Field(description="1-based 頁碼")
    summary_zh: str = Field(description="該頁發生的核心事件與對話情境（1-2句繁體中文）")


class StoryBible(BaseModel):
    title_guess: str = Field(description="從畫面或內容推斷的作品或章節標題，不確定可留空")
    synopsis_zh: str = Field(description="整段掃描範圍的劇情大綱（繁體中文，100-250字）")
    characters: list[CharacterEntry] = Field(default_factory=list)
    glossary: list[GlossaryEntry] = Field(default_factory=list)
    page_summaries: list[PageSummary] = Field(default_factory=list)


class RubySegment(BaseModel):
    text: str = Field(
        description="文字片段：必須將「純漢字區段」與「送假名／助詞／平片假名／標點」嚴格拆成不同片段（例如「言った」必須拆為 text='言' 與 text='った' 兩段）"
    )
    reading: str = Field(
        description="僅在純漢字片段填入對應平假名讀音（如 'い'）；凡是平假名、片假名、送假名、助詞或標點片段一律填空字串 ''"
    )


class GrammarPoint(BaseModel):
    pattern: str = Field(description="文法句型、助詞用法或口語縮約形式（如 〜ちゃう、〜わけにはいかない）")
    reading: str = Field(description="讀音（平假名），無漢字可留空")
    jlpt_level: str = Field(description="預估 JLPT 級數：N5 / N4 / N3 / N2 / N1 / 口語")
    explanation_zh: str = Field(description="清楚精準的繁體中文文法解說與本句語氣作用")
    spoken_note: str = Field(description="若為口語縮約或省略，寫出原本完整書面形態；否則留空")


class VocabItem(BaseModel):
    word: str = Field(description="單字原形（辭書形）")
    reading: str = Field(description="平假名讀音")
    part_of_speech: str = Field(description="詞性，例如：名詞、五段動詞、い形容詞、副詞、慣用語")
    meaning_zh: str = Field(description="符合本句語境的繁體中文釋義")
    jlpt_level: str = Field(description="預估級數：N5 / N4 / N3 / N2 / N1 / 口語")
    note: str = Field(description="補充用法、雙關或搭配詞，無則留空")


class BubbleAnalysis(BaseModel):
    id: int = Field(description="依日漫標準閱讀順序（由右至左、由上而下）的 1-based 編號")
    region_id: int = Field(
        default=-1,
        description="此對話文字所在的候選框編號（第二張標註圖上彩色方塊內的數字）；若不在任何候選框內或沒有標註圖，填 -1",
    )
    box_2d: list[int] = Field(
        description="對話框在圖片中的正規化座標 [ymin, xmin, ymax, xmax]，範圍 0 到 1000"
    )
    speaker: str = Field(description="推斷說話者（對齊角色表譯名；旁白填「旁白」；無法辨識填「未知」）")
    japanese_raw: str = Field(description="完整辨識出的日文原文（不含漏字）")
    ruby_segments: list[RubySegment] = Field(
        default_factory=list,
        description="將 japanese_raw 完整切分並標注漢字讀音的陣列，串接所有 text 應等於原文",
    )
    translation_zh: str = Field(description="自然道地、符合角色口吻與上下文的繁體中文翻譯")
    grammar_points: list[GrammarPoint] = Field(default_factory=list)
    vocabulary: list[VocabItem] = Field(default_factory=list)


class SfxNote(BaseModel):
    text: str = Field(description="擬聲詞、擬態詞或背景手寫小字原文")
    reading: str = Field(description="讀音或片假名對應平假名")
    meaning_zh: str = Field(description="繁體中文意思與營造的氛圍／聲音效果")
    box_2d: list[int] = Field(
        default_factory=list,
        description="正規化座標 [ymin, xmin, ymax, xmax]（0-1000），可定位畫面位置",
    )


class PageAnalysis(BaseModel):
    page_note_zh: str = Field(description="該頁整體氛圍或分鏡情境一句話簡述（繁體中文）")
    bubbles: list[BubbleAnalysis] = Field(default_factory=list)
    sfx_and_notes: list[SfxNote] = Field(default_factory=list)


class OcrBubbleItem(BaseModel):
    ocr_ids: list[int] = Field(
        description="對應輸入 OCR 文字清單中的 ocr_id（通常為單一 [id]；若同一句話被拆成兩個相鄰區塊可合併填入多個 id）"
    )
    speaker: str = Field(description="推斷說話者（對齊角色表譯名；旁白填「旁白」；無法辨識填「未知」）")
    japanese_raw: str = Field(description="該句日文原文（僅可微調明顯的 OCR 多餘空白或斷行，勿改動原意與用字）")
    ruby_segments: list[RubySegment] = Field(
        default_factory=list,
        description="將 japanese_raw 完整切分並標注漢字讀音的陣列，串接所有 text 應等於 japanese_raw",
    )
    translation_zh: str = Field(description="自然道地、符合角色口吻與上下文的繁體中文翻譯")
    grammar_points: list[GrammarPoint] = Field(default_factory=list)
    vocabulary: list[VocabItem] = Field(default_factory=list)


class OcrSfxItem(BaseModel):
    ocr_id: int = Field(description="對應輸入 OCR 文字清單中的 ocr_id")
    text: str = Field(description="擬聲詞、擬態詞或背景小字原文")
    reading: str = Field(description="讀音（平假名）")
    meaning_zh: str = Field(description="繁體中文意思與營造的氛圍／聲音效果")


class OcrPageAnalysis(BaseModel):
    page_note_zh: str = Field(description="依台詞與上下文推斷該頁對話情境一句話簡述（繁體中文）")
    bubbles: list[OcrBubbleItem] = Field(default_factory=list)
    sfx_and_notes: list[OcrSfxItem] = Field(default_factory=list)

