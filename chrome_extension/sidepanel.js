/* Chrome Side Panel Controller — Connects Tab Captures to Local Manga Backend */

const spState = {
  serverUrl: "http://127.0.0.1:18765",
  connected: false,
  autoFollow: true,
  showMarkers: true,
  showFurigana: true,
  settleMs: 750,
  jlpt: "N3",
  cacheOnly: false,
  busy: false,
  pendingAutoCapture: false,
  activelyScrolling: false,
  reqCounter: 0,
  lastCaptureRes: null,
  activeBubbleId: null,
  nbFilterType: "",
  nbSavedKeys: new Set(),
};

const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

const KANJI_RE = /[\u4E00-\u9FFF\u3400-\u4DBF\uF900-\uFAFF々〆ヵヶ]/;
const TOKEN_SPLIT_RE = /([\u4E00-\u9FFF\u3400-\u4DBF\uF900-\uFAFF々〆ヵヶ]+|[^\u4E00-\u9FFF\u3400-\u4DBF\uF900-\uFAFF々〆ヵヶ]+)/g;
const NON_KANA_STRIP_RE = /[^\u3041-\u3096ー0-9a-zA-Z０-９ａ-ｚＡ-Ｚ]/g;

function hasKanji(str) {
  return KANJI_RE.test(String(str ?? ""));
}

function toHiragana(str) {
  return String(str ?? "").replace(/[\u30A1-\u30F6]/g, (ch) =>
    String.fromCharCode(ch.charCodeAt(0) - 0x60)
  );
}

function kanaCharEq(a, b) {
  if (a === b) return true;
  if ((a === "は" && b === "わ") || (a === "わ" && b === "は")) return true;
  if ((a === "へ" && b === "え") || (a === "え" && b === "へ")) return true;
  return false;
}

function escapeRegExp(s) {
  return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function kanaCharPattern(ch) {
  if (ch === "は") return "(?:は|わ)";
  if (ch === "へ") return "(?:へ|え)";
  return escapeRegExp(ch);
}

function kanaPrefixLenInReading(kanaLit, normReading, minRemain) {
  if (!kanaLit || normReading.length - kanaLit.length < minRemain) return 0;
  for (let i = 0; i < kanaLit.length; i += 1) {
    if (!kanaCharEq(kanaLit[i], normReading[i])) return 0;
  }
  return kanaLit.length;
}

function kanaSuffixLenInReading(kanaLit, normReading, minRemain) {
  if (!kanaLit) return 0;
  const maxK = Math.min(kanaLit.length, normReading.length - minRemain);
  for (let k = maxK; k >= 1; k -= 1) {
    const sub = kanaLit.slice(0, k);
    const tail = normReading.slice(normReading.length - k);
    let ok = true;
    for (let i = 0; i < k; i += 1) {
      if (!kanaCharEq(sub[i], tail[i])) {
        ok = false;
        break;
      }
    }
    if (ok) return k;
  }
  return 0;
}

function cleanMangaLineBreaks(str) {
  return String(str ?? "")
    .replace(/([A-Za-z0-9])\r?\n([A-Za-z0-9])/g, "$1 $2")
    .replace(/\s*\r?\n\s*/g, "");
}

function splitRubySegment(rawText, rawReading) {
  const text = cleanMangaLineBreaks(rawText);
  if (!text) return [];
  const reading = String(rawReading ?? "").trim();
  if (!reading || !hasKanji(text)) {
    return [{ text, reading: "" }];
  }

  const matches = text.match(TOKEN_SPLIT_RE) || [text];
  const tokens = matches.map((tok) => ({ isKanji: hasKanji(tok), tok }));
  if (tokens.length === 1) {
    const hira = toHiragana(reading);
    return [{ text, reading: hira === text ? "" : hira }];
  }

  let normReading = toHiragana(reading).replace(NON_KANA_STRIP_RE, "");
  if (!normReading) {
    return [{ text, reading: "" }];
  }

  const prefixSegs = [];
  const suffixSegs = [];
  const kanjiRunCount = tokens.filter((t) => t.isKanji).length;

  if (tokens.length && !tokens[0].isKanji) {
    const leadTok = tokens.shift().tok;
    prefixSegs.push({ text: leadTok, reading: "" });
    const leadKana = toHiragana(leadTok).replace(NON_KANA_STRIP_RE, "");
    const stripN = kanaPrefixLenInReading(leadKana, normReading, kanjiRunCount);
    if (stripN > 0) normReading = normReading.slice(stripN);
  }

  if (tokens.length && !tokens[tokens.length - 1].isKanji) {
    const trailTok = tokens.pop().tok;
    suffixSegs.push({ text: trailTok, reading: "" });
    const trailKana = toHiragana(trailTok).replace(NON_KANA_STRIP_RE, "");
    const stripN = kanaSuffixLenInReading(trailKana, normReading, kanjiRunCount);
    if (stripN > 0) normReading = normReading.slice(0, normReading.length - stripN);
  }

  if (!tokens.length) return [...prefixSegs, ...suffixSegs];

  if (tokens.length === 1) {
    const kTok = tokens[0].tok;
    return [
      ...prefixSegs,
      { text: kTok, reading: normReading === kTok ? "" : normReading },
      ...suffixSegs,
    ];
  }

  const lastKanjiIdx = tokens.length - 1;
  const patternParts = tokens.map((t, idx) => {
    if (t.isKanji) return idx === lastKanjiIdx ? "(.+)" : "(.+?)";
    const lit = toHiragana(t.tok).replace(NON_KANA_STRIP_RE, "");
    if (!lit) return "";
    return Array.from(lit).map(kanaCharPattern).join("");
  });

  try {
    const m = new RegExp(`^${patternParts.join("")}$`).exec(normReading);
    if (m) {
      let g = 1;
      const mid = tokens.map((t) => {
        if (!t.isKanji) return { text: t.tok, reading: "" };
        const rVal = m[g++] || "";
        return { text: t.tok, reading: rVal === t.tok ? "" : rVal };
      });
      return [...prefixSegs, ...mid, ...suffixSegs];
    }
  } catch {
    // fall through
  }

  const kanjiTokens = tokens.filter((t) => t.isKanji);
  const totalKChars = Math.max(1, kanjiTokens.reduce((acc, t) => acc + t.tok.length, 0));
  let remR = normReading;
  let kSeen = 0;
  const midFallback = tokens.map((t) => {
    if (!t.isKanji) return { text: t.tok, reading: "" };
    kSeen += 1;
    let rPiece;
    if (kSeen === kanjiTokens.length) {
      rPiece = remR;
    } else {
      const maxTake = Math.max(1, remR.length - (kanjiTokens.length - kSeen));
      const take = Math.min(maxTake, Math.max(1, Math.round((normReading.length * t.tok.length) / totalKChars)));
      rPiece = remR.slice(0, take);
      remR = remR.slice(take);
    }
    return { text: t.tok, reading: rPiece === t.tok ? "" : rPiece };
  });

  return [...prefixSegs, ...midFallback, ...suffixSegs];
}

function renderRuby(segments, fallback) {
  if (!Array.isArray(segments) || !segments.length) return esc(cleanMangaLineBreaks(fallback || ""));
  const pieces = [];
  for (const seg of segments) {
    for (const part of splitRubySegment(seg?.text, seg?.reading)) {
      const t = esc(part.text);
      const r = (part.reading || "").trim();
      pieces.push(r && r !== part.text ? `<ruby>${t}<rt>${esc(r)}</rt></ruby>` : t);
    }
  }
  return pieces.join("");
}

function nbKey(type, expr, bookHash, bubbleId) {
  return `${type}::${expr}::${bookHash}::${bubbleId}`;
}

function toast(msg) {
  const box = $("#toast-box");
  const el = document.createElement("div");
  el.className = "toast";
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 2600);
}

async function api(path, opts = {}) {
  const url = `${spState.serverUrl.replace(/\/+$/, "")}${path}`;
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
    ...opts,
  });
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try {
      const d = await resp.json();
      if (d.detail) detail = d.detail;
    } catch {
      // ignore
    }
    throw new Error(detail);
  }
  return resp.json();
}

function sendToPage(payload) {
  chrome.runtime.sendMessage({ type: "SEND_TO_ACTIVE_TAB", payload }).catch(() => {});
}

async function sendToPageWithReply(payload) {
  try {
    const wrapped = await chrome.runtime.sendMessage({ type: "SEND_TO_ACTIVE_TAB", payload });
    return wrapped?.res || null;
  } catch {
    return null;
  }
}

// ---- Storage & Server Connection ----

async function loadLocalPrefs() {
  const stored = await chrome.storage.local.get([
    "serverUrl",
    "autoFollow",
    "showMarkers",
    "showFurigana",
    "settleMs",
    "jlpt",
  ]);
  if (stored.serverUrl) spState.serverUrl = stored.serverUrl;
  if (typeof stored.autoFollow === "boolean") spState.autoFollow = stored.autoFollow;
  if (typeof stored.showMarkers === "boolean") spState.showMarkers = stored.showMarkers;
  if (typeof stored.showFurigana === "boolean") spState.showFurigana = stored.showFurigana;
  if (stored.settleMs) {
    const ms = Number(stored.settleMs);
    spState.settleMs = ms === 680 ? 750 : ms;
  }
  if (stored.jlpt) spState.jlpt = stored.jlpt;

  $("#input-server-url").value = spState.serverUrl;
  $("#select-settle").value = String(spState.settleMs);
  if (!$("#select-settle").value) $("#select-settle").value = "750";
  $("#select-jlpt").value = spState.jlpt;
  syncToggleUI();
}

function saveLocalPrefs() {
  chrome.storage.local.set({
    serverUrl: spState.serverUrl,
    autoFollow: spState.autoFollow,
    showMarkers: spState.showMarkers,
    showFurigana: spState.showFurigana,
    settleMs: spState.settleMs,
    jlpt: spState.jlpt,
  });
}

function syncToggleUI() {
  const autoBtn = $("#btn-auto-follow");
  autoBtn.classList.toggle("active", spState.autoFollow);
  autoBtn.textContent = spState.autoFollow ? "自動跟隨 ON" : "自動跟隨 OFF";

  $("#btn-markers").classList.toggle("active", spState.showMarkers);
  $("#btn-furigana").classList.toggle("active", spState.showFurigana);
  document.body.classList.toggle("hide-furigana", !spState.showFurigana);

  sendToPage({
    type: "UPDATE_OVERLAY_OPTIONS",
    showMarkers: spState.showMarkers,
    autoFollow: spState.autoFollow,
    settleMs: spState.settleMs,
  });
}

async function checkBackendConnection() {
  try {
    const s = await api("/api/settings");
    spState.connected = true;
    spState.cacheOnly = Boolean(s.cache_only_mode);
    $("#select-cache-only").value = String(spState.cacheOnly);
    $("#conn-dot").className = "dot ok";
    const ocrNote = s.manga_ocr_available ? " · 本機 Mokuro 省流就緒" : "";
    const engineTag = s.ai_provider === "local" ? `本地:${s.active_model || s.local_model}` : (s.active_model || s.model || "Gemini");
    $("#conn-text").textContent = `已連線至本機服務 (${engineTag}${ocrNote})`;
    syncNotebookCount();
    return true;
  } catch {
    spState.connected = false;
    $("#conn-dot").className = "dot err";
    $("#conn-text").textContent = "尚未連線：請先在 Mac 雙擊啟動 launch.command";
    return false;
  }
}

// ---- Capture & Analyze Flow ----

async function captureAndAnalyze({ force = false, autoTriggered = false } = {}) {
  if (spState.busy && autoTriggered) {
    spState.pendingAutoCapture = true;
    return;
  }
  if (!autoTriggered) {
    spState.pendingAutoCapture = false;
  }
  if (!spState.connected) {
    const ok = await checkBackendConnection();
    if (!ok) {
      if (!autoTriggered) toast("請先啟動本機 launch.command 服務！");
      return;
    }
  }

  const reqId = ++spState.reqCounter;
  spState.busy = true;

  const cap = await chrome.runtime.sendMessage({ type: "REQUEST_TAB_CAPTURE", autoTriggered });
  if (!cap || !cap.ok) {
    if (reqId === spState.reqCounter) spState.busy = false;
    if (cap?.transientScroll) return;
    if (!autoTriggered) {
      $("#study-body").innerHTML = `<div class="empty-hint">${esc(cap?.error || "無法擷取目前分頁畫面")}</div>`;
    }
    return;
  }

  if (!autoTriggered) {
    $("#study-body").innerHTML = `
      <div class="loading-box">
        <div class="spinner"></div>
        <div>正在以本機 OCR 與 ${esc(spState.jlpt)} 程度解析目前漫畫畫面…</div>
      </div>`;
  }

  try {
    const res = await api("/api/web/analyze", {
      method: "POST",
      body: JSON.stringify({
        image_data: cap.dataUrl,
        page_url: cap.url,
        page_title: cap.title,
        tab_key: `tab_${cap.tabId}`,
        jlpt_level: spState.jlpt,
        force,
        auto_triggered: autoTriggered,
      }),
    });

    if (reqId !== spState.reqCounter) return;
    if (res.unchanged) return;

    if (res.cache_only_miss) {
      spState.lastCaptureRes = res;
      spState.activeBubbleId = null;
      const metaEl = $("#series-meta");
      metaEl.classList.remove("hidden");
      metaEl.textContent = `作品：${res.series_title || "線上漫畫"} ｜ 本話已快取 ${res.cached_count || 0} 幕`;
      sendToPage({ type: "CLEAR_OVERLAY" });
      $("#study-body").innerHTML = `
        <div class="note-banner">
          此畫面尚無快取（目前為「僅讀快取」模式）。
          <button id="btn-force-one" class="btn btn-primary btn-sm" style="margin-top:6px;">✨ 單獨解析此畫面</button>
        </div>`;
      $("#btn-force-one")?.addEventListener("click", () =>
        captureAndAnalyze({ force: true, autoTriggered: false })
      );
      return;
    }

    if (res.needs_api_key) {
      sendToPage({ type: "CLEAR_OVERLAY" });
      $("#study-body").innerHTML = `<div class="empty-hint">請先在本機閱讀器「設定」選擇本地模型或填入 Gemini API Key。</div>`;
      return;
    }

    const overlayReply = await sendToPageWithReply({
      type: "RENDER_OVERLAY",
      analysis: res.data,
      anchorSeq: cap.anchorSeq ?? null,
    });

    if (reqId !== spState.reqCounter) return;
    if (autoTriggered && overlayReply?.staleSkipped) {
      if (!spState.activelyScrolling) spState.pendingAutoCapture = true;
      return;
    }

    spState.lastCaptureRes = res;
    spState.activeBubbleId = null;

    const metaEl = $("#series-meta");
    metaEl.classList.remove("hidden");
    metaEl.textContent = `作品：${res.series_title || "線上漫畫"} ｜ 本話已快取 ${res.cached_count || 0} 幕`;

    sendToPage({
      type: "UPDATE_OVERLAY_OPTIONS",
      showMarkers: spState.showMarkers,
      autoFollow: spState.autoFollow,
      settleMs: spState.settleMs,
    });
    renderStudyCards(res);

    if (overlayReply?.needsFollowUp && spState.autoFollow && !spState.activelyScrolling) {
      spState.pendingAutoCapture = true;
    }
  } catch (err) {
    if (reqId !== spState.reqCounter) return;
    $("#study-body").innerHTML = `<div class="note-banner">解析失敗：${esc(err.message)}</div>`;
  } finally {
    if (reqId === spState.reqCounter) {
      spState.busy = false;
      if (spState.pendingAutoCapture && spState.autoFollow && !spState.activelyScrolling) {
        spState.pendingAutoCapture = false;
        setTimeout(() => {
          if (!spState.busy && spState.autoFollow && !spState.activelyScrolling) {
            captureAndAnalyze({ force: false, autoTriggered: true });
          }
        }, 60);
      }
    }
  }
}

// ---- Render Cards & Bidirectional Highlight ----

function renderStudyCards(res) {
  const analysis = res.data;
  const container = $("#study-body");
  if (!analysis) {
    container.innerHTML = `<div class="empty-hint">尚無解析資料</div>`;
    return;
  }

  const bubbles = analysis.bubbles || [];
  const sfxList = analysis.sfx_and_notes || [];
  const seriesKey = res.series_key || "web";

  const cacheTag = res.cached
    ? `<span class="pill pill-green">⚡ 快取秒讀（免 AI）</span>`
    : `<span class="pill pill-blue">✨ 新解析已存檔</span>`;
  const ocrTag =
    analysis.analysis_mode === "ocr_text"
      ? `<span class="pill pill-green">📄 本機 OCR（0 圖片 Token）</span>`
      : "";

  let html = `<div class="note-banner">${esc(analysis.page_note_zh || "")} ${cacheTag} ${ocrTag}</div>`;

  if (!bubbles.length) {
    html += `<div class="empty-hint">目前畫面未偵測到對話台詞（可能為過場畫面或純插圖）。</div>`;
  } else {
    html += bubbles
      .map((b) => {
        const grammars = (b.grammar_points || [])
          .map((g, gi) => {
            const saved = spState.nbSavedKeys.has(nbKey("grammar", g.pattern, seriesKey, b.id));
            return `
              <div class="sub-item">
                <div class="item-top">
                  <div>
                    <span class="item-expr">${esc(g.pattern)}</span>
                    ${g.reading && hasKanji(g.pattern) ? `<span class="item-reading">${esc(g.reading)}</span>` : ""}
                    ${g.jlpt_level ? `<span class="pill pill-blue">${esc(g.jlpt_level)}</span>` : ""}
                  </div>
                  <button class="btn-star ${saved ? "saved" : ""}" data-kind="grammar" data-bid="${b.id}" data-idx="${gi}">
                    ${saved ? "★ 已收" : "☆ 收藏"}
                  </button>
                </div>
                <div class="item-desc">${esc(g.explanation_zh)}</div>
                ${g.spoken_note ? `<div class="spoken-note">口語還原：${esc(g.spoken_note)}</div>` : ""}
              </div>`;
          })
          .join("");

        const vocabs = (b.vocabulary || [])
          .map((v, vi) => {
            const saved = spState.nbSavedKeys.has(nbKey("vocab", v.word, seriesKey, b.id));
            return `
              <div class="sub-item">
                <div class="item-top">
                  <div>
                    <span class="item-expr">${esc(v.word)}</span>
                    ${v.reading && v.reading !== v.word ? `<span class="item-reading">[${esc(v.reading)}]</span>` : ""}
                    ${v.part_of_speech ? `<span class="pill pill-muted">${esc(v.part_of_speech)}</span>` : ""}
                    ${v.jlpt_level ? `<span class="pill pill-blue">${esc(v.jlpt_level)}</span>` : ""}
                  </div>
                  <button class="btn-star ${saved ? "saved" : ""}" data-kind="vocab" data-bid="${b.id}" data-idx="${vi}">
                    ${saved ? "★ 已收" : "☆ 收藏"}
                  </button>
                </div>
                <div class="item-desc">${esc(v.meaning_zh)}${v.note ? `（${esc(v.note)}）` : ""}</div>
              </div>`;
          })
          .join("");

        return `
          <article class="bubble-card" data-bid="${b.id}">
            <div class="card-head">
              <span class="card-num">${b.id}</span>
              <span class="speaker">${esc(b.speaker || "未知")}</span>
            </div>
            <div class="jp-line">${renderRuby(b.ruby_segments, b.japanese_raw)}</div>
            <div class="zh-line">${esc(b.translation_zh)}</div>
            ${grammars ? `<div class="sub-title">文法與口語拆解</div>${grammars}` : ""}
            ${vocabs ? `<div class="sub-title">重點單字</div>${vocabs}` : ""}
          </article>`;
      })
      .join("");
  }

  if (sfxList.length) {
    html += `
      <details class="sfx-box">
        <summary>擬聲詞與背景小字（${sfxList.length} 項）</summary>
        ${sfxList
          .map(
            (s, idx) => `
          <div class="sfx-row" data-sidx="${idx}">
            <div class="item-expr" style="color:var(--amber)">${esc(s.text)} <span class="item-reading">${esc(s.reading || "")}</span></div>
            <div class="item-desc">${esc(s.meaning_zh)}</div>
          </div>`
          )
          .join("")}
      </details>`;
  }

  container.innerHTML = html;

  container.querySelectorAll(".bubble-card").forEach((card) => {
    const bid = Number(card.dataset.bid);
    card.addEventListener("mouseenter", () => {
      highlightPanelCard(bid, false);
      sendToPage({ type: "HIGHLIGHT_BUBBLE", bubbleId: bid, lock: false });
    });
    card.addEventListener("mouseleave", () => {
      restorePanelHighlight();
      sendToPage({ type: "HIGHLIGHT_BUBBLE", bubbleId: null });
    });
    card.querySelector(".card-num")?.addEventListener("click", () => {
      highlightPanelCard(bid, true);
      sendToPage({ type: "HIGHLIGHT_BUBBLE", bubbleId: bid, lock: true });
    });
  });

  container.querySelectorAll(".sfx-row").forEach((row) => {
    const sidx = Number(row.dataset.sidx);
    row.addEventListener("mouseenter", () => sendToPage({ type: "HIGHLIGHT_SFX", sfxIdx: sidx }));
    row.addEventListener("mouseleave", () => sendToPage({ type: "HIGHLIGHT_SFX", sfxIdx: -1 }));
  });

  container.querySelectorAll(".btn-star").forEach((btn) => {
    btn.addEventListener("click", () =>
      saveToNotebook(btn.dataset.kind, Number(btn.dataset.bid), Number(btn.dataset.idx), btn)
    );
  });
}

function highlightPanelCard(bubbleId, scroll = false, lock = false) {
  if (lock) spState.activeBubbleId = bubbleId;
  const target = String(bubbleId);
  $$(".bubble-card").forEach((c) => c.classList.toggle("active", c.dataset.bid === target));
  if (scroll) {
    const el = document.querySelector(`.bubble-card[data-bid="${target}"]`);
    el?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
}

function restorePanelHighlight() {
  if (spState.activeBubbleId !== null) {
    highlightPanelCard(spState.activeBubbleId, false, false);
  } else {
    $$(".bubble-card").forEach((c) => c.classList.remove("active"));
  }
}

// ---- Shared Vocabulary Notebook ----

async function saveToNotebook(kind, bubbleId, itemIdx, btn) {
  const res = spState.lastCaptureRes;
  if (!res || !res.data) return;
  const bubble = (res.data.bubbles || []).find((b) => b.id === bubbleId);
  if (!bubble) return;

  let payload;
  if (kind === "vocab") {
    const v = (bubble.vocabulary || [])[itemIdx];
    if (!v) return;
    payload = {
      item_type: "vocab",
      expression: v.word,
      reading: v.reading || "",
      part_of_speech: v.part_of_speech || "",
      meaning_zh: v.meaning_zh || "",
      explanation_zh: v.note || "",
      jlpt_level: v.jlpt_level || "",
    };
  } else {
    const g = (bubble.grammar_points || [])[itemIdx];
    if (!g) return;
    payload = {
      item_type: "grammar",
      expression: g.pattern,
      reading: g.reading || "",
      part_of_speech: "文法",
      meaning_zh: g.spoken_note ? `口語還原：${g.spoken_note}` : "",
      explanation_zh: g.explanation_zh || "",
      jlpt_level: g.jlpt_level || "",
    };
  }

  Object.assign(payload, {
    context_ja: bubble.japanese_raw || "",
    context_ruby: bubble.ruby_segments || [],
    context_zh: bubble.translation_zh || "",
    book_hash: res.series_key || "web",
    book_title: res.series_title || "線上漫畫",
    page_number: 1,
    bubble_id: bubble.id,
    box_2d: bubble.box_2d || [],
    capture_id: res.capture_id || "",
  });

  try {
    btn.disabled = true;
    await api("/api/notebook", { method: "POST", body: JSON.stringify(payload) });
    spState.nbSavedKeys.add(nbKey(payload.item_type, payload.expression, payload.book_hash, bubble.id));
    btn.classList.add("saved");
    btn.textContent = "★ 已收";
    toast(`已加入共用生字本（含截圖）：${payload.expression}`);
    syncNotebookCount();
  } catch (err) {
    toast(`收藏失敗：${err.message}`);
  } finally {
    btn.disabled = false;
  }
}

async function syncNotebookCount() {
  try {
    const d = await api("/api/notebook");
    const items = d.items || [];
    $("#nb-count").textContent = String(items.length);
    spState.nbSavedKeys = new Set(
      items.map((it) => nbKey(it.item_type, it.expression, it.book_hash, it.bubble_id))
    );
  } catch {
    // ignore
  }
}

async function loadNotebookList() {
  try {
    const q = $("#nb-search").value.trim();
    const params = new URLSearchParams();
    if (q) params.set("q", q);
    if (spState.nbFilterType) params.set("item_type", spState.nbFilterType);
    const d = await api(`/api/notebook?${params.toString()}`);
    const items = d.items || [];
    const list = $("#nb-list");
    if (!items.length) {
      list.innerHTML = `<div class="empty-hint">尚無收藏項目（此生字本與你的本地 PDF 閱讀器完全共用！）</div>`;
      return;
    }
    const base = spState.serverUrl.replace(/\/+$/, "");
    list.innerHTML = items
      .map(
        (it) => `
      <div class="nb-card">
        <div class="nb-row">
          <div style="flex:1;min-width:0;">
            <div>
              <span class="item-expr">${esc(it.expression)}</span>
              ${it.reading ? `<span class="item-reading">[${esc(it.reading)}]</span>` : ""}
              <span class="pill pill-muted">${it.item_type === "grammar" ? "文法" : "單字"}</span>
              ${it.jlpt_level ? `<span class="pill pill-blue">${esc(it.jlpt_level)}</span>` : ""}
            </div>
            ${it.meaning_zh ? `<div class="item-desc"><strong>${esc(it.meaning_zh)}</strong></div>` : ""}
            ${it.explanation_zh ? `<div class="item-desc">${esc(it.explanation_zh)}</div>` : ""}
            ${
              it.context_ja
                ? `<div class="sub-item" style="margin-top:6px;">
                     <div style="font-family:var(--font-jp)">${renderRuby(it.context_ruby, it.context_ja)}</div>
                     <div class="item-desc">${esc(it.context_zh)}</div>
                   </div>`
                : ""
            }
          </div>
          ${it.crop_filename ? `<img class="nb-crop" src="${base}/crops/${encodeURIComponent(it.crop_filename)}" alt="截圖" />` : ""}
        </div>
        <div class="nb-foot">
          <span>${esc(it.book_title || "漫畫")}</span>
          <button class="btn-del" data-id="${it.id}">刪除</button>
        </div>
      </div>`
      )
      .join("");

    list.querySelectorAll(".btn-del").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await api(`/api/notebook/${btn.dataset.id}`, { method: "DELETE" });
        syncNotebookCount();
        loadNotebookList();
      });
    });
  } catch (err) {
    $("#nb-list").innerHTML = `<div class="empty-hint">無法讀取生字本：${esc(err.message)}</div>`;
  }
}

// ---- Events ----

function bindUI() {
  $("#btn-capture-now").addEventListener("click", () =>
    captureAndAnalyze({ force: false, autoTriggered: false })
  );
  $("#btn-reanalyze").addEventListener("click", () =>
    captureAndAnalyze({ force: true, autoTriggered: false })
  );

  $("#select-jlpt").addEventListener("change", (e) => {
    spState.jlpt = e.target.value;
    saveLocalPrefs();
    api("/api/settings", { method: "POST", body: JSON.stringify({ jlpt_level: spState.jlpt }) }).catch(() => {});
  });

  $("#btn-auto-follow").addEventListener("click", () => {
    spState.autoFollow = !spState.autoFollow;
    saveLocalPrefs();
    syncToggleUI();
  });

  $("#btn-markers").addEventListener("click", () => {
    spState.showMarkers = !spState.showMarkers;
    saveLocalPrefs();
    syncToggleUI();
  });

  $("#btn-furigana").addEventListener("click", () => {
    spState.showFurigana = !spState.showFurigana;
    saveLocalPrefs();
    syncToggleUI();
  });

  $$(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const t = btn.dataset.tab;
      $$(".tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
      $("#panel-study").classList.toggle("hidden", t !== "study");
      $("#panel-notebook").classList.toggle("hidden", t !== "notebook");
      $("#panel-settings").classList.toggle("hidden", t !== "settings");
      if (t === "notebook") loadNotebookList();
    });
  });

  $("#nb-search").addEventListener("input", () => loadNotebookList());
  $$(".filter-pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      spState.nbFilterType = pill.dataset.type || "";
      $$(".filter-pill").forEach((p) => p.classList.toggle("active", p === pill));
      loadNotebookList();
    });
  });
  $$("[data-export]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const fmt = btn.dataset.export;
      const base = spState.serverUrl.replace(/\/+$/, "");
      chrome.tabs.create({ url: `${base}/api/notebook/export?format=${encodeURIComponent(fmt)}` });
    });
  });

  $("#btn-test-conn").addEventListener("click", async () => {
    spState.serverUrl = $("#input-server-url").value.trim() || "http://127.0.0.1:18765";
    saveLocalPrefs();
    const ok = await checkBackendConnection();
    toast(ok ? "連線成功！" : "連線失敗，請確認 launch.command 已執行");
  });

  $("#select-settle").addEventListener("change", (e) => {
    spState.settleMs = Number(e.target.value);
    saveLocalPrefs();
    syncToggleUI();
  });

  $("#select-cache-only").addEventListener("change", async (e) => {
    const val = e.target.value === "true";
    await api("/api/settings", {
      method: "POST",
      body: JSON.stringify({ cache_only_mode: val }),
    }).catch(() => {});
  });

  // Messages from content script & global shortcuts
  chrome.runtime.onMessage.addListener((msg) => {
    if (!msg || !msg.type) return;
    if (msg.type === "CONTENT_SCROLLING_ACTIVE") {
      spState.activelyScrolling = true;
      spState.pendingAutoCapture = false;
    } else if (msg.type === "CONTENT_AUTO_SETTLED") {
      spState.activelyScrolling = false;
      if (spState.autoFollow) {
        if (spState.busy) {
          spState.pendingAutoCapture = true;
        } else {
          captureAndAnalyze({ force: false, autoTriggered: true });
        }
      }
    } else if (msg.type === "PAGE_BUBBLE_CLICK") {
      highlightPanelCard(msg.bubbleId, true, true);
    } else if (msg.type === "PAGE_BUBBLE_HOVER") {
      highlightPanelCard(msg.bubbleId, false, false);
    } else if (msg.type === "PAGE_BUBBLE_LEAVE") {
      restorePanelHighlight();
    } else if (msg.type === "SHORTCUT_CAPTURE_NOW") {
      spState.activelyScrolling = false;
      captureAndAnalyze({ force: false, autoTriggered: false });
    } else if (msg.type === "SHORTCUT_TOGGLE_OVERLAY") {
      spState.showMarkers = !spState.showMarkers;
      saveLocalPrefs();
      syncToggleUI();
    }
  });
}

async function boot() {
  bindUI();
  await loadLocalPrefs();
  await checkBackendConnection();
}

boot();
