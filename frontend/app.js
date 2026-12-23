/* 日文漫畫即時文法翻譯閱讀器 — Frontend Application */

const state = {
  settings: null,
  book: null,
  currentPage: 1,
  cachedPages: new Set(),
  scanState: null,
  scanEventSource: null,
  analysis: null,
  pageAnalyses: new Map(),
  analysisReqId: 0,
  activeBubbleId: null,
  zoomMode: "fit-width", // "fit-width" | "fit-height" | "custom"
  zoomPercent: 100,
  pageObserver: null,
  programmaticScrollUntil: 0,
  scrollSettleTimer: null,
  progressSaveTimer: null,
  notebookItems: [],
  notebookKeySet: new Set(),
  notebookFilterType: "",
  activeTab: "study",
  bibleExpanded: false,
  batchExpanded: false,
  batchPollTimer: null,
  editingBubbleId: null,
  recentBooks: [],
  activeOcrJob: null,
  ocrEventSource: null,
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

// ---- Helpers ----

function escapeHtml(str) {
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

function renderRubyHtml(segments, fallbackRaw) {
  if (!Array.isArray(segments) || segments.length === 0) {
    return escapeHtml(cleanMangaLineBreaks(fallbackRaw || ""));
  }
  const pieces = [];
  for (const seg of segments) {
    for (const part of splitRubySegment(seg?.text, seg?.reading)) {
      const text = escapeHtml(part.text);
      const reading = (part.reading || "").trim();
      if (reading && reading !== part.text) {
        pieces.push(`<ruby>${text}<rt>${escapeHtml(reading)}</rt></ruby>`);
      } else {
        pieces.push(text);
      }
    }
  }
  return pieces.join("");
}

function makeNotebookKey(itemType, expression, bookHash, pageNumber, bubbleId) {
  return `${itemType}::${expression}::${bookHash}::${pageNumber}::${bubbleId}`;
}

function showToast(message, type = "info") {
  const container = $("#toast-container");
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = message;
  container.appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    el.style.transition = "opacity 0.25s";
    setTimeout(() => el.remove(), 260);
  }, 3200);
}

async function apiFetch(url, options = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try {
      const data = await resp.json();
      if (data.detail) detail = data.detail;
    } catch {
      // ignore
    }
    throw new Error(detail);
  }
  return resp.json();
}

function hasDesktopBridge() {
  return Boolean(window.pywebview && window.pywebview.api);
}

// ---- Settings & Theme ----

async function loadSettings() {
  state.settings = await apiFetch("/api/settings");
  applySettingsToUI();
  if (state.settings?.ai_provider === "local") {
    refreshLocalModels({ silent: true });
  } else if (state.settings?.has_gemini_api_key) {
    refreshAvailableModels({ silent: true });
  }
}

function toggleProviderFieldsUI(provider) {
  const isLocal = provider === "local";
  $("#local-provider-fields")?.classList.toggle("hidden", !isLocal);
  $("#gemini-provider-fields")?.classList.toggle("hidden", isLocal);
  $("#btn-clear-key")?.classList.toggle("hidden", isLocal);
  $("#btn-clear-local-key")?.classList.toggle("hidden", !isLocal);
}

async function refreshAvailableModels({ silent = false } = {}) {
  const select = $("#setting-model");
  const statusEl = $("#model-list-status");
  if (!silent) {
    statusEl.textContent = "正在向 Gemini API 查詢此 Key 可用的模型…";
    statusEl.style.color = "var(--text-secondary)";
  }
  try {
    const res = await apiFetch("/api/models?provider=gemini");
    const models = res.models || [];
    const currentVal = state.settings?.model || select.value || "gemini-flash-latest";
    if (models.length > 0) {
      const hasCurrent = models.some((m) => m.id === currentVal);
      const options = [];
      if (!hasCurrent && currentVal) {
        options.push(`<option value="${escapeHtml(currentVal)}">${escapeHtml(currentVal)}（目前設定）</option>`);
      }
      for (const m of models) {
        const label =
          m.display_name && m.display_name !== m.id
            ? `${m.id}（${m.display_name}）`
            : m.id;
        options.push(`<option value="${escapeHtml(m.id)}">${escapeHtml(label)}</option>`);
      }
      select.innerHTML = options.join("");
      select.value = currentVal;
    }
    if (res.live) {
      statusEl.textContent = `已從你的 API Key 偵測到 ${models.length} 個可用模型`;
      statusEl.style.color = "var(--green)";
      if (!silent) showToast(`已更新可用模型清單（共 ${models.length} 個）`, "success");
    } else if (res.error) {
      statusEl.textContent = res.error;
      statusEl.style.color = "var(--amber)";
    } else {
      statusEl.textContent = "";
    }
  } catch (err) {
    if (!silent) {
      statusEl.textContent = `偵測失敗：${err.message}`;
      statusEl.style.color = "var(--danger)";
    }
  }
}

async function refreshLocalModels({ silent = false } = {}) {
  const select = $("#setting-local-model-select");
  const input = $("#setting-local-model");
  const statusEl = $("#local-model-list-status");
  if (!select || !input || !statusEl) return;

  const typedBase = ($("#setting-local-base")?.value || "").trim();
  const typedKey = ($("#setting-local-key")?.value || "").trim();
  if (!silent) {
    statusEl.textContent = "正在連線查詢本地／遠端伺服器的可用模型…";
    statusEl.style.color = "var(--text-secondary)";
  }
  try {
    const params = new URLSearchParams({ provider: "local" });
    if (typedBase) params.set("local_api_base", typedBase);
    if (typedKey) params.set("local_api_key", typedKey);
    const res = await apiFetch(`/api/models?${params.toString()}`);
    const models = res.models || [];
    const currentVal =
      input.value.trim() || state.settings?.local_model || select.value || "qwen4-35b-a3b";

    if (res.api_base && $("#setting-local-base")) {
      $("#setting-local-base").value = res.api_base;
    }

    if (models.length > 0) {
      const hasCurrent = models.some((m) => m.id === currentVal);
      const options = [];
      if (!hasCurrent && currentVal) {
        options.push(
          `<option value="${escapeHtml(currentVal)}">${escapeHtml(currentVal)}（自訂／目前設定）</option>`
        );
      }
      for (const m of models) {
        const label = m.display_name || m.id;
        options.push(`<option value="${escapeHtml(m.id)}">${escapeHtml(label)}</option>`);
      }
      select.innerHTML = options.join("");
      const chosen = hasCurrent ? currentVal : (res.live ? models[0].id : currentVal);
      select.value = chosen;
      if (!input.value.trim() || (res.live && !hasCurrent && !silent)) {
        input.value = chosen;
      }
    }

    if (res.live) {
      statusEl.textContent = `✓ 連線成功（${res.api_base || ""}）：偵測到 ${models.length} 個可用本地模型`;
      statusEl.style.color = "var(--green)";
      if (!silent) {
        showToast(`本地伺服器連線成功！共偵測到 ${models.length} 個模型`, "success");
      }
    } else if (res.error) {
      statusEl.textContent = res.error;
      statusEl.style.color = "var(--amber)";
      if (!silent) showToast(res.error, "error");
    } else {
      statusEl.textContent = "";
    }
  } catch (err) {
    if (!silent) {
      statusEl.textContent = `連線測試失敗：${err.message}`;
      statusEl.style.color = "var(--danger)";
      showToast(`連線測試失敗：${err.message}`, "error");
    }
  }
}

function applySettingsToUI() {
  const s = state.settings;
  if (!s) return;

  document.documentElement.setAttribute("data-theme", s.theme || "dark");
  document.body.classList.toggle("hide-furigana", !s.show_furigana);
  document.body.classList.toggle("markers-hidden", !s.show_markers);

  $("#btn-toggle-markers").classList.toggle("active", Boolean(s.show_markers));
  $("#btn-toggle-furigana").classList.toggle("active", Boolean(s.show_furigana));

  const provider = s.ai_provider || "gemini";
  if ($("#setting-provider")) {
    $("#setting-provider").value = provider;
  }
  toggleProviderFieldsUI(provider);

  $("#select-jlpt").value = s.jlpt_level || "N3";
  $("#setting-jlpt").value = s.jlpt_level || "N3";
  const modelSel = $("#setting-model");
  const targetModel = s.model || "gemini-flash-latest";
  if (!Array.from(modelSel.options).some((o) => o.value === targetModel)) {
    const opt = document.createElement("option");
    opt.value = targetModel;
    opt.textContent = targetModel;
    modelSel.prepend(opt);
  }
  modelSel.value = targetModel;

  if ($("#setting-local-base")) {
    $("#setting-local-base").value = s.local_api_base || "http://100.88.71.67:8080/v1";
  }
  const localModel = s.local_model || "qwen4-35b-a3b";
  if ($("#setting-local-model")) {
    $("#setting-local-model").value = localModel;
  }
  const localSel = $("#setting-local-model-select");
  if (localSel) {
    if (!Array.from(localSel.options).some((o) => o.value === localModel)) {
      const opt = document.createElement("option");
      opt.value = localModel;
      opt.textContent = localModel;
      localSel.prepend(opt);
    }
    localSel.value = localModel;
  }
  if ($("#setting-local-thinking")) {
    $("#setting-local-thinking").value = String(Boolean(s.local_enable_thinking));
  }
  $("#setting-prefetch").value = String(s.prefetch_count ?? 2);
  $("#setting-scroll-mode").value = s.scroll_mode || "vertical";
  $("#setting-direction").value = s.reading_direction || "rtl";
  $("#setting-theme").value = s.theme || "dark";
  $("#setting-sidecar").value = String(s.auto_sidecar_cache ?? true);
  $("#setting-cache-only").value = String(Boolean(s.cache_only_mode));
  $("#setting-prefer-ocr").value = String(s.prefer_embedded_ocr ?? true);
  $("#setting-auto-manga-ocr").value = String(s.auto_run_manga_ocr ?? true);

  const ocrEnvEl = $("#manga-ocr-env-status");
  if (ocrEnvEl) {
    if (s.manga_ocr_available) {
      ocrEnvEl.textContent = `✓ 已偵測到本機 MangaOCR 環境（${s.manga_ocr_resolved_dir || "mokuro"}）`;
      ocrEnvEl.style.color = "var(--green)";
    } else {
      ocrEnvEl.textContent = "未偵測到 ~/MangaOCRTool（遇到未 OCR 檔案時將直接開啟原檔）";
      ocrEnvEl.style.color = "var(--amber)";
    }
  }

  const showOcrBadge = Boolean(state.book?.has_ocr_text && (s.prefer_embedded_ocr ?? true));
  $("#ocr-mode-badge")?.classList.toggle("hidden", !showOcrBadge);

  const isVert = (s.scroll_mode || "vertical") === "vertical";
  const scrollBtn = $("#btn-scroll-mode");
  scrollBtn.classList.toggle("active", isVert);
  scrollBtn.textContent = isVert ? "垂直滑動 ↕" : "單頁翻頁 ↔";
  $("#btn-direction").classList.toggle("hidden", isVert);
  $("#btn-prev-visual").textContent = isVert ? "▲" : "◀";
  $("#btn-next-visual").textContent = isVert ? "▼" : "▶";

  const cacheOnly = Boolean(s.cache_only_mode);
  const cacheBtn = $("#btn-toggle-cache-only");
  cacheBtn.classList.toggle("active", cacheOnly);
  cacheBtn.textContent = cacheOnly ? "僅讀快取 ON" : "僅讀快取";

  $("#btn-direction").textContent =
    s.reading_direction === "rtl" ? "右翻 ←下頁" : "左翻 →下頁";

  const keyStatus = $("#api-key-status");
  if (s.has_gemini_api_key) {
    const src = s.api_key_source === "env" ? "環境變數 GEMINI_API_KEY" : "本機設定檔";
    keyStatus.textContent = `已設定 Gemini API Key（${s.api_key_masked}，來源：${src}）`;
    keyStatus.style.color = "var(--green)";
  } else {
    keyStatus.textContent = "尚未設定 Gemini API Key（也可於上方切換為本地／遠端自架模型）";
    keyStatus.style.color = "var(--amber)";
  }

  const localKeyStatus = $("#local-api-key-status");
  if (localKeyStatus) {
    if (s.has_local_api_key) {
      const lsrc = s.local_api_key_source === "env" ? "環境變數 LOCAL_LLM_API_KEY" : "本機設定檔";
      localKeyStatus.textContent = `已設定本地 API Key（${s.local_api_key_masked}，來源：${lsrc}）`;
      localKeyStatus.style.color = "var(--green)";
    } else {
      localKeyStatus.textContent = "未設定 API Key（Ollama / LM Studio 免填；若連往設定了 --api-key 的 llama-server 請填入）";
      localKeyStatus.style.color = "var(--text-muted)";
    }
  }

  // Only show missing-key banner when no cached pages are available on the open book
  const hasCachedBook = state.book && state.cachedPages.size > 0;
  $("#banner-needs-key").classList.toggle(
    "hidden",
    Boolean(s.has_api_key) || Boolean(hasCachedBook)
  );
}

async function patchSettings(patch) {
  state.settings = await apiFetch("/api/settings", {
    method: "POST",
    body: JSON.stringify(patch),
  });
  applySettingsToUI();
}

// ---- Tabs ----

function switchTab(tabName) {
  state.activeTab = tabName;
  $$(".tab-btn").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === tabName);
  });
  $("#panel-study").classList.toggle("hidden", tabName !== "study");
  $("#panel-notebook").classList.toggle("hidden", tabName !== "notebook");
  $("#panel-settings").classList.toggle("hidden", tabName !== "settings");
  if (tabName === "notebook") {
    loadNotebook();
  }
}

// ---- Recent Books & Open Flow ----

async function loadRecentBooks() {
  try {
    const data = await apiFetch("/api/books/recent");
    const books = data.books || [];
    state.recentBooks = books;
    $("#library-badge").textContent = String(books.length);

    const section = $("#recent-books-section");
    const list = $("#recent-books-list");
    if (books.length === 0) {
      section.classList.add("hidden");
    } else {
      section.classList.remove("hidden");
      list.innerHTML = books
        .map(
          (b) => `
        <div class="recent-item ${b.exists ? "" : "missing"}" data-path="${escapeHtml(b.source_path)}">
          <div>
            <div class="recent-title">${escapeHtml(b.title)}</div>
            <div class="recent-sub">
              第 ${b.last_page} / ${b.page_count} 頁 · 已存快取 ${b.cached_pages} / ${b.page_count} 頁${b.has_bible ? " · 已有大綱" : ""}${b.has_sidecar ? " · 已存隨檔快取" : ""}${b.exists ? "" : "（檔案已移動或刪除）"}
            </div>
          </div>
          <span class="pill-tag pill-pos">${escapeHtml(b.source_type.toUpperCase())}</span>
        </div>`
        )
        .join("");

      list.querySelectorAll(".recent-item:not(.missing)").forEach((el) => {
        el.addEventListener("click", () => openBookByPath(el.dataset.path));
      });
    }
    renderLibraryModalList();
  } catch (err) {
    console.error("Failed to load recent books", err);
  }
}

function openLibraryModal() {
  loadRecentBooks();
  $("#library-modal").classList.remove("hidden");
}

function closeLibraryModal() {
  $("#library-modal").classList.add("hidden");
}

function renderLibraryModalList() {
  const container = $("#library-modal-list");
  if (!container) return;
  const books = state.recentBooks || [];
  if (books.length === 0) {
    container.innerHTML = `<div class="empty-hint">書庫尚無紀錄。開啟過的漫畫與 AI 解析結果都會自動儲存在這裡。</div>`;
    return;
  }
  container.innerHTML = books
    .map((b) => {
      const pct = b.page_count ? Math.min(100, Math.round((b.cached_pages / b.page_count) * 100)) : 0;
      const isCurrent = state.book && state.book.book_hash === b.book_hash;
      return `
        <div class="lib-item ${isCurrent ? "current" : ""}">
          <div class="lib-info">
            <div class="lib-title-row">
              <span class="lib-title">${escapeHtml(b.title)}</span>
              <span class="pill-tag pill-pos">${escapeHtml(b.source_type.toUpperCase())}</span>
              <span class="pill-tag pill-cache">已存 ${b.cached_pages} / ${b.page_count} 頁 (${pct}%)</span>
              ${b.has_bible ? `<span class="pill-tag pill-jlpt">已有大綱</span>` : ""}
              ${b.has_sidecar ? `<span class="pill-tag pill-pos" title="漫畫同資料夾已附帶 .manga-cache.json">隨檔快取 ✓</span>` : ""}
            </div>
            <div class="lib-meta">
              上次讀到第 <strong>${b.last_page}</strong> 頁 · ${escapeHtml(b.source_path)}
              ${b.exists ? "" : ' <strong style="color:var(--danger)">（原路徑找不到檔案）</strong>'}
            </div>
            <div class="lib-bar-track"><div class="lib-bar-fill" style="width:${pct}%"></div></div>
          </div>
          <div class="lib-actions">
            ${
              b.exists
                ? `<button class="btn btn-primary btn-sm btn-lib-open" data-path="${escapeHtml(b.source_path)}">${isCurrent ? "目前開啟中" : "開啟秒讀"}</button>`
                : ""
            }
            <button class="btn btn-ghost btn-sm btn-danger btn-lib-del" data-hash="${escapeHtml(b.book_hash)}" title="從書庫移除紀錄（不刪除漫畫原檔）">移除</button>
          </div>
        </div>`;
    })
    .join("");

  container.querySelectorAll(".btn-lib-open").forEach((btn) => {
    btn.addEventListener("click", async () => {
      closeLibraryModal();
      await openBookByPath(btn.dataset.path);
    });
  });

  container.querySelectorAll(".btn-lib-del").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const h = btn.dataset.hash;
      if (!window.confirm("確定要從書庫移除這本漫畫的本機快取紀錄嗎？（漫畫檔案本身與 .manga-cache.json 不會被刪除）")) {
        return;
      }
      await apiFetch(`/api/books/${h}`, { method: "DELETE" });
      showToast("已從書庫移除紀錄");
      await loadRecentBooks();
    });
  });
}

async function triggerPickFile() {
  if (hasDesktopBridge()) {
    const path = await window.pywebview.api.pick_manga_file();
    if (path) await openBookByPath(path);
  } else {
    const path = window.prompt("請輸入本地漫畫檔案路徑（PDF / CBZ / ZIP）：");
    if (path && path.trim()) await openBookByPath(path.trim());
  }
}

async function triggerPickFolder() {
  if (hasDesktopBridge()) {
    const path = await window.pywebview.api.pick_manga_folder();
    if (path) await openBookByPath(path);
  } else {
    const path = window.prompt("請輸入漫畫圖片資料夾的完整路徑：");
    if (path && path.trim()) await openBookByPath(path.trim());
  }
}

async function openBookByPath(path, { skipAutoOcr = false } = {}) {
  try {
    showToast("正在檢查並載入漫畫…");
    const res = await apiFetch("/api/books/open", {
      method: "POST",
      body: JSON.stringify({ path, skip_auto_ocr: skipAutoOcr }),
    });

    if (res.status === "ocr_running" && res.ocr_job) {
      showOcrJobModal(res.ocr_job);
      return;
    }

    if (res.ocr_redirect) {
      showToast(
        `偵測到同資料夾已有 OCR 版《${res.ocr_redirect.to_name}》，已自動切換開啟！`,
        "success"
      );
    } else if (res.ocr_warning) {
      showToast(res.ocr_warning);
    }

    state.book = res.book;
    state.cachedPages = new Set(res.cached_pages || []);
    state.currentPage = res.book.last_page || 1;
    state.analysis = null;
    state.pageAnalyses.clear();
    state.activeBubbleId = null;
    delete $("#pages-stack").dataset.aspectSet;

    $("#welcome-view").classList.add("hidden");
    $("#reader-view").classList.remove("hidden");
    $("#book-meta").classList.remove("hidden");
    $("#btn-reanalyze").classList.remove("hidden");
    $("#book-title").textContent = res.book.title;
    $("#book-title").title = res.book.source_path;
    $("#page-total-num").textContent = String(res.book.page_count);
    $("#input-page").max = String(res.book.page_count);
    $("#batch-start").max = String(res.book.page_count);
    $("#batch-end").max = String(res.book.page_count);
    $("#batch-start").value = String(state.currentPage);
    $("#batch-end").value = String(res.book.page_count);
    $("#story-bible-bar").classList.remove("hidden");

    if (res.sidecar_info?.imported_pages > 0 || res.sidecar_info?.imported_bible) {
      showToast(
        `已從隨檔 .manga-cache.json 自動還原 ${res.sidecar_info.imported_pages} 頁快取（免重跑 AI）`,
        "success"
      );
    }
    updateBatchStateUI(res.batch_state);
    applySettingsToUI();

    switchTab("study");
    updateScanStateUI(res.scan_state);
    if (res.scan_state && res.scan_state.status === "scanning") {
      subscribeScanEvents(res.book.book_hash);
    }

    buildPagesStack();
    await goToPage(state.currentPage, { saveProgress: false, instantScroll: true });
    loadRecentBooks();
  } catch (err) {
    showToast(`開啟失敗：${err.message}`, "error");
  }
}

// ---- Local MangaOCR Conversion Modal & SSE ----

function closeOcrJobModal() {
  if (state.ocrEventSource) {
    state.ocrEventSource.close();
    state.ocrEventSource = null;
  }
  state.activeOcrJob = null;
  $("#ocr-job-modal").classList.add("hidden");
}

function updateOcrJobModalUI(job) {
  state.activeOcrJob = job;
  $("#ocr-job-title").textContent = `正在為《${job.title || "漫畫"}》執行 MangaOCR…`;
  $("#ocr-job-msg").textContent = job.message || "處理中…";
  const pct = Math.max(0, Math.min(100, Number(job.progress_percent) || 0));
  $("#ocr-job-pct").textContent = `${pct}%`;
  $("#ocr-job-progress-fill").style.width = `${Math.max(2, pct)}%`;
}

function showOcrJobModal(job) {
  closeOcrJobModal();
  updateOcrJobModalUI(job);
  $("#ocr-job-modal").classList.remove("hidden");

  const es = new EventSource(`/api/ocr-jobs/${job.job_id}/events`);
  state.ocrEventSource = es;
  es.onmessage = async (evt) => {
    try {
      const updated = JSON.parse(evt.data);
      updateOcrJobModalUI(updated);
      if (updated.status === "completed") {
        closeOcrJobModal();
        showToast("MangaOCR 辨識完成！正在自動開啟 OCR 版 PDF…", "success");
        await openBookByPath(updated.output_pdf_path);
      } else if (updated.status === "error") {
        es.close();
        state.ocrEventSource = null;
        showToast(updated.message || "MangaOCR 執行失敗", "error");
      } else if (updated.status === "cancelled") {
        closeOcrJobModal();
      }
    } catch {
      // ignore parse errors
    }
  };
  es.onerror = () => {
    es.close();
    if (state.ocrEventSource === es) state.ocrEventSource = null;
  };
}

// ---- Story Bible SSE ----

function subscribeScanEvents(bookHash) {
  if (state.scanEventSource) {
    state.scanEventSource.close();
    state.scanEventSource = null;
  }
  const es = new EventSource(`/api/books/${bookHash}/scan-events`);
  state.scanEventSource = es;
  es.onmessage = (evt) => {
    try {
      const scanState = JSON.parse(evt.data);
      updateScanStateUI(scanState);
      if (["completed", "error", "needs_key", "idle"].includes(scanState.status)) {
        es.close();
        if (state.scanEventSource === es) state.scanEventSource = null;
      }
    } catch {
      // ignore parse errors
    }
  };
  es.onerror = () => {
    es.close();
    if (state.scanEventSource === es) state.scanEventSource = null;
  };
}

function updateScanStateUI(scanState) {
  state.scanState = scanState;
  if (!scanState) return;

  const dot = $("#bible-dot");
  dot.className = `status-dot ${scanState.status || ""}`;
  $("#bible-status-text").textContent = scanState.message || "";

  const track = $("#bible-progress-track");
  const fill = $("#bible-progress-fill");
  if (scanState.status === "scanning") {
    track.classList.remove("hidden");
    const pct = scanState.total_pages
      ? Math.max(12, Math.round((scanState.scanned_count / scanState.total_pages) * 100))
      : 20;
    fill.style.width = `${pct}%`;
  } else {
    track.classList.add("hidden");
  }

  const toggleBtn = $("#btn-toggle-bible");
  const detailsEl = $("#bible-details");
  if (scanState.bible) {
    toggleBtn.classList.remove("hidden");
    const bible = scanState.bible;
    const chars = bible.characters || [];
    const gloss = bible.glossary || [];
    toggleBtn.textContent = state.bibleExpanded
      ? "收合大綱"
      : `檢視大綱與角色表（${chars.length} 位）`;

    detailsEl.innerHTML = `
      <h4>劇情大綱</h4>
      <p>${escapeHtml(bible.synopsis_zh || "尚無摘要")}</p>
      ${
        chars.length
          ? `<h4>登場角色與固定譯名</h4>
             <div class="char-grid">
               ${chars
                 .map(
                   (c) => `
                 <div class="char-item">
                   <strong>${escapeHtml(c.name_zh || c.name_ja)}</strong>
                   ${c.name_ja && c.name_ja !== c.name_zh ? `<span class="item-reading">(${escapeHtml(c.name_ja)})</span>` : ""}
                   <div class="char-meta">${escapeHtml([c.appearance_hint, c.speech_style, c.relationships].filter(Boolean).join(" ｜ "))}</div>
                 </div>`
                 )
                 .join("")}
             </div>`
          : ""
      }
      ${
        gloss.length
          ? `<h4>專有名詞表</h4>
             <div class="char-grid">
               ${gloss
                 .map(
                   (g) => `
                 <div class="char-item">
                   <strong>${escapeHtml(g.term_zh)}</strong> <span class="item-reading">(${escapeHtml(g.term_ja)})</span>
                   ${g.note ? `<div class="char-meta">${escapeHtml(g.note)}</div>` : ""}
                 </div>`
                 )
                 .join("")}
             </div>`
          : ""
      }
    `;
    detailsEl.classList.toggle("hidden", !state.bibleExpanded);
  } else {
    toggleBtn.classList.add("hidden");
    detailsEl.classList.add("hidden");
  }
}

// ---- Continuous Vertical Stack & Page Navigation ----

function isVerticalMode() {
  return (state.settings?.scroll_mode || "vertical") === "vertical";
}

function getPageStage(pageNumber) {
  return document.querySelector(`.page-stage[data-page="${pageNumber}"]`);
}

function buildPagesStack() {
  if (!state.book) return;
  if (state.pageObserver) {
    state.pageObserver.disconnect();
    state.pageObserver = null;
  }

  const stack = $("#pages-stack");
  const vertical = isVerticalMode();
  stack.classList.toggle("vertical", vertical);
  stack.classList.toggle("paged", !vertical);
  applyZoom();

  const pagesToRender = vertical
    ? Array.from({ length: state.book.page_count }, (_, i) => i + 1)
    : [state.currentPage];

  stack.innerHTML = pagesToRender
    .map((p) => {
      const cachedTag = state.cachedPages.has(p)
        ? `<span class="slot-cache-tag" style="color:var(--green)">✓ 已存</span>`
        : `<span class="slot-cache-tag"></span>`;
      return `
        <div class="page-slot ${p === state.currentPage ? "current-page" : ""}" data-page="${p}">
          <div class="page-slot-label">
            <span>第 ${p} / ${state.book.page_count} 頁</span>
            ${cachedTag}
          </div>
          <div class="page-stage unloaded" data-page="${p}">
            <img class="manga-page-img" data-page="${p}" alt="第 ${p} 頁" draggable="false" />
            <svg class="bubble-overlay" viewBox="0 0 1000 1000" preserveAspectRatio="none"></svg>
            <div class="pin-overlay"></div>
          </div>
        </div>`;
    })
    .join("");

  if (vertical) {
    state.pageObserver = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          if (entry.isIntersecting) {
            const p = Number(entry.target.dataset.page);
            hydratePageImage(p);
          }
        }
      },
      {
        root: $("#canvas-scroll"),
        rootMargin: "1800px 0px 2400px 0px",
      }
    );
    stack.querySelectorAll(".page-slot").forEach((slot) => state.pageObserver.observe(slot));

    for (const p of [state.currentPage - 1, state.currentPage, state.currentPage + 1]) {
      if (p >= 1 && p <= state.book.page_count) {
        hydratePageImage(p);
      }
    }
  } else {
    hydratePageImage(state.currentPage);
  }
}

function hydratePageImage(pageNumber) {
  if (!state.book) return;
  const stage = getPageStage(pageNumber);
  if (!stage) return;
  const img = stage.querySelector("img.manga-page-img");
  if (!img || img.dataset.loaded === "1") return;

  img.dataset.loaded = "1";
  const bookHash = state.book.book_hash;
  img.onload = () => {
    stage.classList.remove("unloaded");
    if (img.naturalWidth && img.naturalHeight && !$("#pages-stack").dataset.aspectSet) {
      $("#pages-stack").style.setProperty(
        "--book-aspect",
        `${img.naturalWidth} / ${img.naturalHeight}`
      );
      $("#pages-stack").dataset.aspectSet = "1";
    }
    const mem = state.pageAnalyses.get(pageNumber);
    if (mem?.data) {
      renderOverlaysForPage(pageNumber, mem.data);
    } else if (state.cachedPages.has(pageNumber) && pageNumber !== state.currentPage) {
      preloadSavedOverlay(pageNumber);
    }
  };
  img.src = `/api/books/${bookHash}/page/${pageNumber}/image`;
}

async function preloadSavedOverlay(pageNumber) {
  if (!state.book || state.pageAnalyses.has(pageNumber) || !state.cachedPages.has(pageNumber)) {
    return;
  }
  const bookHash = state.book.book_hash;
  const jlpt = state.settings?.jlpt_level || "N3";
  try {
    const res = await apiFetch(
      `/api/books/${bookHash}/page/${pageNumber}/analysis?jlpt=${encodeURIComponent(jlpt)}&force=false`
    );
    if (!state.book || state.book.book_hash !== bookHash) return;
    if (res?.data) {
      state.pageAnalyses.set(pageNumber, res);
      renderOverlaysForPage(pageNumber, res.data);
    }
  } catch {
    // ignore background overlay preload failure
  }
}

function updateSlotIndicators() {
  $$(".page-slot").forEach((slot) => {
    const p = Number(slot.dataset.page);
    slot.classList.toggle("current-page", p === state.currentPage);
    const tag = slot.querySelector(".slot-cache-tag");
    if (tag) {
      if (state.cachedPages.has(p)) {
        tag.textContent = "✓ 已存";
        tag.style.color = "var(--green)";
      } else {
        tag.textContent = "";
      }
    }
  });
}

function scheduleProgressSave(pageNumber) {
  if (!state.book) return;
  if (state.progressSaveTimer) clearTimeout(state.progressSaveTimer);
  const bookHash = state.book.book_hash;
  state.progressSaveTimer = setTimeout(() => {
    apiFetch(`/api/books/${bookHash}/progress`, {
      method: "POST",
      body: JSON.stringify({ page_number: pageNumber }),
    }).catch(() => {});
  }, 420);
}

async function goToPage(
  pageNumber,
  { force = false, saveProgress = true, instantScroll = false, fromScroll = false } = {}
) {
  if (!state.book) return;
  const clamped = Math.max(1, Math.min(state.book.page_count, Number(pageNumber) || 1));
  state.currentPage = clamped;
  state.activeBubbleId = null;
  cancelBoxAdjust();

  $("#input-page").value = String(clamped);

  if (!isVerticalMode()) {
    buildPagesStack();
    $("#canvas-scroll").scrollTop = 0;
  } else {
    updateSlotIndicators();
    hydratePageImage(clamped);
    if (!fromScroll) {
      const slot = document.querySelector(`.page-slot[data-page="${clamped}"]`);
      if (slot) {
        state.programmaticScrollUntil = Date.now() + (instantScroll ? 250 : 650);
        slot.scrollIntoView({
          behavior: instantScroll ? "auto" : "smooth",
          block: "start",
        });
      }
    }
  }

  if (saveProgress) {
    scheduleProgressSave(clamped);
  }

  await activatePageAnalysis(clamped, { force });
}

async function activatePageAnalysis(clamped, { force = false } = {}) {
  if (!state.book) return;

  if (!force && state.pageAnalyses.has(clamped)) {
    const mem = state.pageAnalyses.get(clamped);
    state.analysis = mem.data;
    updatePrefetchHud();
    renderOverlaysForPage(clamped, mem.data);
    renderStudyCards(mem.data, true, mem);
    return;
  }

  const reqId = ++state.analysisReqId;
  const bookHash = state.book.book_hash;
  const jlpt = state.settings?.jlpt_level || "N3";
  const isCached = !force && state.cachedPages.has(clamped);

  if (!isCached && !state.settings?.cache_only_mode && state.settings?.has_api_key) {
    const waitingBible =
      state.scanState &&
      state.scanState.status === "scanning" &&
      !state.scanState.ready_to_read;
    $("#study-body").innerHTML = `
      <div class="loading-box">
        <div class="spinner"></div>
        <div>${
          waitingBible
            ? "正在建立整話劇情大綱與角色表，完成後立即開始解析本頁…"
            : `正在以 ${escapeHtml(jlpt)} 程度解析第 ${clamped} 頁的翻譯與文法…`
        }</div>
      </div>`;
  }

  try {
    const res = await apiFetch(
      `/api/books/${bookHash}/page/${clamped}/analysis?jlpt=${encodeURIComponent(jlpt)}&force=${force ? "true" : "false"}`
    );
    if (!state.book || state.book.book_hash !== bookHash) return;

    state.cachedPages = new Set(res.cached_pages || []);
    updateSlotIndicators();

    if (res.data) {
      state.pageAnalyses.set(clamped, res);
      renderOverlaysForPage(clamped, res.data);
    }

    if (reqId !== state.analysisReqId || state.currentPage !== clamped) return;

    updatePrefetchHud();

    if (res.cache_only_miss) {
      state.analysis = null;
      $("#study-body").innerHTML = `
        <div class="alert-banner warning">
          <div>
            <strong>第 ${clamped} 頁尚未建立快取</strong>
            <p>目前開啟了「僅讀快取」模式，滑動不會消耗任何 AI 額度。若想解析本頁，可點右側按鈕單獨解析。</p>
          </div>
          <button id="btn-analyze-single" class="btn btn-primary btn-sm">✨ 解析本頁</button>
        </div>`;
      $("#btn-analyze-single")?.addEventListener("click", () =>
        activatePageAnalysis(clamped, { force: true })
      );
      return;
    }

    if (res.needs_api_key) {
      state.analysis = null;
      $("#study-body").innerHTML = `
        <div class="empty-hint">
          第 ${clamped} 頁尚無本機快取。請先於右上角「設定」選擇本地／遠端自架模型或填入 Gemini API Key，即可解析新頁面（已存妥的 ${state.cachedPages.size} 頁仍可直接滑動翻閱）。
        </div>`;
      return;
    }

    state.analysis = res.data;
    renderStudyCards(res.data, res.cached, res);

    if (!state.settings?.cache_only_mode && state.settings?.has_api_key) {
      setTimeout(refreshCachedPages, 2800);
      setTimeout(refreshCachedPages, 6500);
    }
  } catch (err) {
    if (reqId !== state.analysisReqId) return;
    $("#study-body").innerHTML = `
      <div class="alert-banner warning">
        <div>
          <strong>第 ${clamped} 頁解析失敗</strong>
          <p>${escapeHtml(err.message)}</p>
        </div>
        <button id="btn-retry-page" class="btn btn-primary btn-sm">重試</button>
      </div>`;
    const retryBtn = $("#btn-retry-page");
    if (retryBtn) {
      retryBtn.addEventListener("click", () => activatePageAnalysis(clamped, { force: true }));
    }
  }
}

function initScrollSync() {
  const scroller = $("#canvas-scroll");
  let rafPending = false;

  scroller.addEventListener(
    "scroll",
    () => {
      if (!state.book || !isVerticalMode()) return;
      if (Date.now() < state.programmaticScrollUntil) return;
      if (rafPending) return;
      rafPending = true;

      requestAnimationFrame(() => {
        rafPending = false;
        if (!state.book || !isVerticalMode()) return;
        const scrollerRect = scroller.getBoundingClientRect();
        const readingLineY = scrollerRect.top + scrollerRect.height * 0.36;

        let bestPage = state.currentPage;
        let bestDist = Infinity;
        const slots = scroller.querySelectorAll(".page-slot");
        for (const slot of slots) {
          const r = slot.getBoundingClientRect();
          if (r.top <= readingLineY && r.bottom >= readingLineY) {
            bestPage = Number(slot.dataset.page);
            bestDist = 0;
            break;
          }
          const mid = (r.top + r.bottom) * 0.5;
          const dist = Math.abs(mid - readingLineY);
          if (dist < bestDist) {
            bestDist = dist;
            bestPage = Number(slot.dataset.page);
          }
        }

        if (bestPage !== state.currentPage) {
          onScrolledToNewPage(bestPage);
        }
      });
    },
    { passive: true }
  );
}

function onScrolledToNewPage(newPage) {
  state.currentPage = newPage;
  state.activeBubbleId = null;
  cancelBoxAdjust();
  $("#input-page").value = String(newPage);
  updateSlotIndicators();
  updatePrefetchHud();
  scheduleProgressSave(newPage);

  if (state.scrollSettleTimer) {
    clearTimeout(state.scrollSettleTimer);
    state.scrollSettleTimer = null;
  }

  if (state.pageAnalyses.has(newPage) || state.cachedPages.has(newPage)) {
    activatePageAnalysis(newPage, { force: false });
    return;
  }

  $("#study-body").innerHTML = `
    <div class="loading-box">
      <div class="spinner"></div>
      <div>已滑動至第 ${newPage} 頁，停留即自動解析翻譯與文法…</div>
    </div>`;
  state.scrollSettleTimer = setTimeout(() => {
    if (state.currentPage === newPage) {
      activatePageAnalysis(newPage, { force: false });
    }
  }, 220);
}

async function refreshCachedPages() {
  if (!state.book || !state.settings) return;
  try {
    const jlpt = state.settings.jlpt_level || "N3";
    const res = await apiFetch(
      `/api/books/${state.book.book_hash}/cached-pages?jlpt=${encodeURIComponent(jlpt)}`
    );
    state.cachedPages = new Set(res.cached_pages || []);
    updateSlotIndicators();
    updatePrefetchHud();
    if (res.batch_state) {
      updateBatchStateUI(res.batch_state);
    }
  } catch {
    // ignore
  }
}

function updateBatchStateUI(batchState) {
  if (!batchState) return;
  const running = batchState.status === "running";
  $("#btn-batch-start").classList.toggle("hidden", running);
  $("#btn-batch-stop").classList.toggle("hidden", !running);
  $("#batch-status-text").textContent = batchState.message || "";

  if (running && !state.batchPollTimer) {
    state.batchPollTimer = setInterval(() => {
      refreshCachedPages();
    }, 1800);
  } else if (!running && state.batchPollTimer) {
    clearInterval(state.batchPollTimer);
    state.batchPollTimer = null;
    loadRecentBooks();
  }
}

function updatePrefetchHud() {
  if (!state.book) return;
  const total = state.book.page_count;
  const curCached = state.cachedPages.has(state.currentPage);
  const nextReady = state.cachedPages.has(state.currentPage + 1);
  let tail = "";
  if (state.settings?.cache_only_mode) {
    tail = " · 僅讀快取";
  } else if (state.currentPage < total) {
    tail = nextReady ? " · 下頁已存 ✓" : "";
  }
  $("#prefetch-status").textContent = `已存 ${state.cachedPages.size}/${total} 頁${curCached ? " (本頁免AI)" : ""}${tail}`;
}

function stepPage(delta) {
  if (!state.book) return;
  goToPage(state.currentPage + delta);
}

// ---- SVG & Pin Overlays + Bidirectional Highlight ----

function renderOverlaysForPage(pageNumber, analysis) {
  const stage = getPageStage(pageNumber);
  if (!stage) return;
  const svg = stage.querySelector(".bubble-overlay");
  const pinLayer = stage.querySelector(".pin-overlay");
  if (!svg || !pinLayer) return;

  svg.innerHTML = "";
  pinLayer.innerHTML = "";
  if (!analysis) return;

  const svgNS = "http://www.w3.org/2000/svg";
  const placedPins = [];

  const handleBubbleHover = (bubbleId) => {
    if (pageNumber === state.currentPage) {
      setActiveBubble(bubbleId, { scrollCard: false, pageNumber });
    } else {
      highlightStageBubbleOnly(pageNumber, bubbleId);
    }
  };

  const handleBubbleClick = async (e, bubbleId) => {
    e.stopPropagation();
    if (pageNumber !== state.currentPage) {
      state.currentPage = pageNumber;
      $("#input-page").value = String(pageNumber);
      updateSlotIndicators();
      scheduleProgressSave(pageNumber);
      await activatePageAnalysis(pageNumber, { force: false });
    }
    setActiveBubble(bubbleId, { scrollCard: true, lock: true, pageNumber });
  };

  for (const bubble of analysis.bubbles || []) {
    const box = bubble.box_2d;
    if (!Array.isArray(box) || box.length !== 4) continue;
    const [ymin, xmin, ymax, xmax] = box;
    const w = Math.max(8, xmax - xmin);
    const h = Math.max(8, ymax - ymin);

    const rect = document.createElementNS(svgNS, "rect");
    rect.setAttribute("x", String(xmin));
    rect.setAttribute("y", String(ymin));
    rect.setAttribute("width", String(w));
    rect.setAttribute("height", String(h));
    rect.setAttribute("rx", "10");
    rect.setAttribute("class", "bubble-box");
    rect.dataset.page = String(pageNumber);
    rect.dataset.bubbleId = String(bubble.id);
    rect.addEventListener("mouseenter", () => handleBubbleHover(bubble.id));
    rect.addEventListener("mouseleave", () => clearHoverHighlight());
    rect.addEventListener("click", (e) => handleBubbleClick(e, bubble.id));
    svg.appendChild(rect);

    let px = Math.min(97, Math.max(3, xmax / 10));
    let py = Math.min(97, Math.max(3, ymin / 10));
    while (placedPins.some((p) => Math.hypot(p.x - px, p.y - py) < 3.0)) {
      py = Math.min(97, py + 3.8);
    }
    placedPins.push({ x: px, y: py });

    const pin = document.createElement("div");
    pin.className = "bubble-pin";
    pin.textContent = String(bubble.id);
    pin.dataset.page = String(pageNumber);
    pin.dataset.bubbleId = String(bubble.id);
    pin.style.left = `${px}%`;
    pin.style.top = `${py}%`;
    pin.title = `第 ${pageNumber} 頁 #${bubble.id} ${bubble.speaker || ""}：${bubble.translation_zh || ""}`;
    pin.addEventListener("mouseenter", () => handleBubbleHover(bubble.id));
    pin.addEventListener("mouseleave", () => clearHoverHighlight());
    pin.addEventListener("click", (e) => handleBubbleClick(e, bubble.id));
    pinLayer.appendChild(pin);
  }

  (analysis.sfx_and_notes || []).forEach((sfx, idx) => {
    const box = sfx.box_2d;
    if (!Array.isArray(box) || box.length !== 4) return;
    const [ymin, xmin, ymax, xmax] = box;
    const rect = document.createElementNS(svgNS, "rect");
    rect.setAttribute("x", String(xmin));
    rect.setAttribute("y", String(ymin));
    rect.setAttribute("width", String(Math.max(8, xmax - xmin)));
    rect.setAttribute("height", String(Math.max(8, ymax - ymin)));
    rect.setAttribute("rx", "8");
    rect.setAttribute("class", "sfx-box");
    rect.dataset.page = String(pageNumber);
    rect.dataset.sfxIdx = String(idx);
    svg.appendChild(rect);
  });
}

function highlightStageBubbleOnly(pageNumber, bubbleId) {
  const pStr = String(pageNumber);
  const bStr = String(bubbleId);
  $$(".bubble-box").forEach((el) =>
    el.classList.toggle("active", el.dataset.page === pStr && el.dataset.bubbleId === bStr)
  );
  $$(".bubble-pin").forEach((el) =>
    el.classList.toggle("active", el.dataset.page === pStr && el.dataset.bubbleId === bStr)
  );
}

function setActiveBubble(
  bubbleId,
  { scrollCard = false, scrollBubble = false, lock = false, pageNumber = state.currentPage } = {}
) {
  if (lock) {
    state.activeBubbleId = bubbleId;
  }
  const targetId = String(bubbleId);
  const targetPage = String(pageNumber);
  $$(".bubble-box").forEach((el) =>
    el.classList.toggle(
      "active",
      el.dataset.page === targetPage && el.dataset.bubbleId === targetId
    )
  );
  $$(".bubble-pin").forEach((el) =>
    el.classList.toggle(
      "active",
      el.dataset.page === targetPage && el.dataset.bubbleId === targetId
    )
  );
  $$(".bubble-card").forEach((el) => el.classList.toggle("active", el.dataset.bubbleId === targetId));

  if (scrollCard) {
    const card = document.querySelector(`.bubble-card[data-bubble-id="${targetId}"]`);
    if (card) {
      card.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }
  if (scrollBubble) {
    const pin = document.querySelector(
      `.bubble-pin[data-page="${targetPage}"][data-bubble-id="${targetId}"]`
    );
    if (pin) {
      state.programmaticScrollUntil = Date.now() + 550;
      pin.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }
}

function clearHoverHighlight() {
  if (state.activeBubbleId !== null) {
    setActiveBubble(state.activeBubbleId, { scrollCard: false });
  } else {
    $$(".bubble-box, .bubble-pin, .bubble-card").forEach((el) => el.classList.remove("active"));
  }
}

function setActiveSfx(idx) {
  const pStr = String(state.currentPage);
  $$(".sfx-box").forEach((el) =>
    el.classList.toggle(
      "active",
      el.dataset.page === pStr && el.dataset.sfxIdx === String(idx)
    )
  );
}

// ---- Render Learning Cards ----

function renderStudyCards(analysis, fromCache, meta = {}) {
  const container = $("#study-body");
  if (!analysis) {
    container.innerHTML = `<div class="empty-hint">尚無解析資料。</div>`;
    return;
  }

  const bubbles = analysis.bubbles || [];
  const sfxList = analysis.sfx_and_notes || [];
  const bookHash = state.book?.book_hash || "";
  const pageNum = state.currentPage;

  let html = "";
  const savedLevel = meta.jlpt_level || state.settings?.jlpt_level || "";
  const levelDiffNote =
    fromCache && meta.matched_level === false
      ? ` · 原存程度 ${escapeHtml(savedLevel)}（點「↻ 重算本頁」可改依新程度重算）`
      : "";
  const cacheBadge = fromCache
    ? `<span class="pill-tag pill-cache">⚡ 已存快取（免 AI${savedLevel ? ` · ${escapeHtml(savedLevel)}` : ""}）</span>`
    : `<span class="pill-tag pill-jlpt">✨ AI 新解析並已自動存檔</span>`;
  const ocrBadge =
    analysis.analysis_mode === "ocr_text"
      ? ` <span class="pill-tag pill-cache" title="直接讀取 PDF 內嵌 OCR 文字翻譯，未傳送圖片給 AI">📄 內嵌 OCR 直譯（0 圖片 Token）</span>`
      : "";

  if (analysis.page_note_zh) {
    html += `<div class="page-note-banner">${escapeHtml(analysis.page_note_zh)} ${cacheBadge}${ocrBadge}${levelDiffNote}</div>`;
  } else {
    html += `<div class="page-note-banner">${cacheBadge}${ocrBadge}${levelDiffNote}</div>`;
  }

  if (bubbles.length === 0) {
    html += `<div class="empty-hint">本頁沒有主要對話台詞（可能為封面、跨頁插畫或純分鏡畫面）。</div>`;
  } else {
    html += bubbles
      .map((b) => {
        const rubyHtml = renderRubyHtml(b.ruby_segments, b.japanese_raw);
        const grammars = b.grammar_points || [];
        const vocabs = b.vocabulary || [];

        const grammarHtml = grammars.length
          ? `<div class="sub-section">
               <div class="sub-title">文法與口語拆解</div>
               ${grammars
                 .map((g, gIdx) => {
                   const key = makeNotebookKey("grammar", g.pattern, bookHash, pageNum, b.id);
                   const saved = state.notebookKeySet.has(key);
                   return `
                     <div class="grammar-item">
                       <div class="item-top">
                         <div>
                           <span class="item-expr">${escapeHtml(g.pattern)}</span>
                           ${g.reading && hasKanji(g.pattern) ? `<span class="item-reading">${escapeHtml(g.reading)}</span>` : ""}
                           ${g.jlpt_level ? `<span class="pill-tag pill-jlpt">${escapeHtml(g.jlpt_level)}</span>` : ""}
                         </div>
                         <button class="btn-star ${saved ? "saved" : ""}"
                           data-save-kind="grammar"
                           data-bubble-id="${b.id}"
                           data-item-idx="${gIdx}">
                           ${saved ? "★ 已收藏" : "☆ 加入生字本"}
                         </button>
                       </div>
                       <div class="item-desc">${escapeHtml(g.explanation_zh)}</div>
                       ${g.spoken_note ? `<div class="spoken-note">口語還原：${escapeHtml(g.spoken_note)}</div>` : ""}
                     </div>`;
                 })
                 .join("")}
             </div>`
          : "";

        const vocabHtml = vocabs.length
          ? `<div class="sub-section">
               <div class="sub-title">重點單字</div>
               ${vocabs
                 .map((v, vIdx) => {
                   const key = makeNotebookKey("vocab", v.word, bookHash, pageNum, b.id);
                   const saved = state.notebookKeySet.has(key);
                   return `
                     <div class="vocab-item">
                       <div class="item-top">
                         <div>
                           <span class="item-expr">${escapeHtml(v.word)}</span>
                           ${v.reading ? `<span class="item-reading">[${escapeHtml(v.reading)}]</span>` : ""}
                           ${v.part_of_speech ? `<span class="pill-tag pill-pos">${escapeHtml(v.part_of_speech)}</span>` : ""}
                           ${v.jlpt_level ? `<span class="pill-tag pill-jlpt">${escapeHtml(v.jlpt_level)}</span>` : ""}
                         </div>
                         <button class="btn-star ${saved ? "saved" : ""}"
                           data-save-kind="vocab"
                           data-bubble-id="${b.id}"
                           data-item-idx="${vIdx}">
                           ${saved ? "★ 已收藏" : "☆ 加入生字本"}
                         </button>
                       </div>
                       <div class="item-desc">${escapeHtml(v.meaning_zh)}${v.note ? `（${escapeHtml(v.note)}）` : ""}</div>
                     </div>`;
                 })
                 .join("")}
             </div>`
          : "";

        return `
          <article class="bubble-card" data-bubble-id="${b.id}">
            <div class="card-head">
              <div class="card-head-left">
                <span class="card-num" title="點擊於左側漫畫定位">${b.id}</span>
                <span class="speaker-tag">${escapeHtml(b.speaker || "未知")}</span>
              </div>
              <button class="btn-adjust-box" data-adjust-id="${b.id}" title="在左側漫畫手動拖曳重框此氣泡位置">
                ⌖ 調框
              </button>
            </div>
            <div class="jp-line">${rubyHtml}</div>
            <div class="zh-line">${escapeHtml(b.translation_zh || "")}</div>
            ${grammarHtml}
            ${vocabHtml}
          </article>`;
      })
      .join("");
  }

  if (sfxList.length > 0) {
    html += `
      <details class="sfx-accordion">
        <summary>擬聲詞與背景手寫小字（${sfxList.length} 項）</summary>
        <div class="sfx-list">
          ${sfxList
            .map(
              (sfx, idx) => `
            <div class="sfx-row" data-sfx-idx="${idx}">
              <div class="sfx-head">${escapeHtml(sfx.text)}${sfx.reading ? ` <span class="item-reading">(${escapeHtml(sfx.reading)})</span>` : ""}</div>
              <div class="sfx-meaning">${escapeHtml(sfx.meaning_zh)}</div>
            </div>`
            )
            .join("")}
        </div>
      </details>`;
  }

  container.innerHTML = html;

  // Bind bidirectional highlighting on cards
  container.querySelectorAll(".bubble-card").forEach((card) => {
    const id = Number(card.dataset.bubbleId);
    card.addEventListener("mouseenter", () => setActiveBubble(id, { scrollCard: false }));
    card.addEventListener("mouseleave", () => clearHoverHighlight());
    card.querySelector(".card-num")?.addEventListener("click", () => {
      setActiveBubble(id, { scrollCard: false, scrollBubble: true, lock: true });
    });
  });

  // Bind SFX hover highlight
  container.querySelectorAll(".sfx-row").forEach((row) => {
    const idx = Number(row.dataset.sfxIdx);
    row.addEventListener("mouseenter", () => setActiveSfx(idx));
    row.addEventListener("mouseleave", () => setActiveSfx(-1));
  });

  // Bind "Add to Notebook" buttons
  container.querySelectorAll(".btn-star").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e.stopPropagation();
      const kind = btn.dataset.saveKind;
      const bubbleId = Number(btn.dataset.bubbleId);
      const itemIdx = Number(btn.dataset.itemIdx);
      await saveItemToNotebook(kind, bubbleId, itemIdx, btn);
    });
  });

  // Bind manual box adjustment buttons
  container.querySelectorAll(".btn-adjust-box").forEach((btn) => {
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const id = Number(btn.dataset.adjustId);
      if (state.editingBubbleId === id) {
        cancelBoxAdjust();
      } else {
        startBoxAdjust(id);
      }
    });
  });
}

// ---- Manual Bubble Box Drag Calibration ----

function startBoxAdjust(bubbleId) {
  const stage = getPageStage(state.currentPage);
  if (!stage) return;
  state.editingBubbleId = bubbleId;
  setActiveBubble(bubbleId, { scrollCard: false, scrollBubble: true, lock: true });
  stage.classList.add("drawing-box");
  $$(".btn-adjust-box").forEach((b) =>
    b.classList.toggle("editing", Number(b.dataset.adjustId) === bubbleId)
  );

  let banner = $("#draw-mode-banner");
  if (!banner) {
    banner = document.createElement("div");
    banner.id = "draw-mode-banner";
    banner.className = "draw-mode-banner";
    $("#reader-view").appendChild(banner);
  }
  banner.innerHTML = `<span>請在第 ${state.currentPage} 頁漫畫上按住拖曳，框出第 <strong>#${bubbleId}</strong> 句對話的位置</span>
    <button id="btn-cancel-draw" class="btn btn-secondary btn-sm" type="button">取消 (Esc)</button>`;
  banner.querySelector("#btn-cancel-draw").addEventListener("click", cancelBoxAdjust);
}

function cancelBoxAdjust() {
  state.editingBubbleId = null;
  $$(".page-stage.drawing-box").forEach((el) => el.classList.remove("drawing-box"));
  $("#draw-mode-banner")?.remove();
  $("#draw-preview-rect")?.remove();
  $$(".btn-adjust-box").forEach((b) => b.classList.remove("editing"));
}

function initBoxDrawHandlers() {
  const stack = $("#pages-stack");
  const svgNS = "http://www.w3.org/2000/svg";
  let startPt = null;
  let activeStage = null;
  let previewRect = null;

  function toNormCoords(stageEl, clientX, clientY) {
    const img = stageEl?.querySelector("img.manga-page-img");
    const r = img?.getBoundingClientRect();
    if (!r || !r.width || !r.height) return [0, 0];
    const x = Math.max(0, Math.min(1000, Math.round(((clientX - r.left) / r.width) * 1000)));
    const y = Math.max(0, Math.min(1000, Math.round(((clientY - r.top) / r.height) * 1000)));
    return [x, y];
  }

  stack.addEventListener("mousedown", (e) => {
    if (state.editingBubbleId === null || e.button !== 0) return;
    const stageEl = e.target.closest(".page-stage");
    if (!stageEl || Number(stageEl.dataset.page) !== state.currentPage) return;
    e.preventDefault();
    activeStage = stageEl;
    startPt = toNormCoords(activeStage, e.clientX, e.clientY);
    previewRect?.remove();
    previewRect = document.createElementNS(svgNS, "rect");
    previewRect.id = "draw-preview-rect";
    previewRect.setAttribute("class", "draw-preview-rect");
    previewRect.setAttribute("rx", "10");
    activeStage.querySelector(".bubble-overlay")?.appendChild(previewRect);
  });

  window.addEventListener("mousemove", (e) => {
    if (!startPt || !previewRect || !activeStage) return;
    const [cx, cy] = toNormCoords(activeStage, e.clientX, e.clientY);
    const x1 = Math.min(startPt[0], cx);
    const y1 = Math.min(startPt[1], cy);
    const x2 = Math.max(startPt[0], cx);
    const y2 = Math.max(startPt[1], cy);
    previewRect.setAttribute("x", String(x1));
    previewRect.setAttribute("y", String(y1));
    previewRect.setAttribute("width", String(Math.max(4, x2 - x1)));
    previewRect.setAttribute("height", String(Math.max(4, y2 - y1)));
  });

  window.addEventListener("mouseup", async (e) => {
    if (!startPt || !activeStage) return;
    const [cx, cy] = toNormCoords(activeStage, e.clientX, e.clientY);
    const box = [
      Math.min(startPt[1], cy),
      Math.min(startPt[0], cx),
      Math.max(startPt[1], cy),
      Math.max(startPt[0], cx),
    ];
    startPt = null;
    activeStage = null;
    previewRect?.remove();
    previewRect = null;

    const targetId = state.editingBubbleId;
    const pageNum = state.currentPage;
    if (!targetId || !state.book || !state.analysis) {
      cancelBoxAdjust();
      return;
    }
    if (box[2] - box[0] < 12 || box[3] - box[1] < 12) {
      showToast("框選範圍過小，請重新拖曳或按 Esc 取消", "error");
      return;
    }

    try {
      const jlpt = state.settings?.jlpt_level || "N3";
      await apiFetch(
        `/api/books/${state.book.book_hash}/page/${pageNum}/bubbles/${targetId}/box`,
        {
          method: "POST",
          body: JSON.stringify({ jlpt_level: jlpt, box_2d: box }),
        }
      );
      const b = (state.analysis.bubbles || []).find((item) => item.id === targetId);
      if (b) b.box_2d = box;
      cancelBoxAdjust();
      renderOverlaysForPage(pageNum, state.analysis);
      setActiveBubble(targetId, { scrollCard: false, lock: true, pageNumber: pageNum });
      showToast(`已更新第 #${targetId} 句的氣泡位置`, "success");
    } catch (err) {
      cancelBoxAdjust();
      showToast(`更新框位失敗：${err.message}`, "error");
    }
  });
}

// ---- Vocabulary & Grammar Notebook ----

async function saveItemToNotebook(kind, bubbleId, itemIdx, btn) {
  if (!state.analysis || !state.book) return;
  const bubble = (state.analysis.bubbles || []).find((b) => b.id === bubbleId);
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
    book_hash: state.book.book_hash,
    book_title: state.book.title,
    page_number: state.currentPage,
    bubble_id: bubble.id,
    box_2d: bubble.box_2d || [],
  });

  try {
    btn.disabled = true;
    await apiFetch("/api/notebook", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    const key = makeNotebookKey(
      payload.item_type,
      payload.expression,
      payload.book_hash,
      payload.page_number,
      payload.bubble_id
    );
    state.notebookKeySet.add(key);
    btn.classList.add("saved");
    btn.textContent = "★ 已收藏";
    showToast(`已加入生字本（含氣泡截圖）：${payload.expression}`, "success");
    await syncNotebookBadge();
  } catch (err) {
    showToast(`收藏失敗：${err.message}`, "error");
  } finally {
    btn.disabled = false;
  }
}

async function syncNotebookBadge() {
  try {
    const data = await apiFetch("/api/notebook");
    const items = data.items || [];
    $("#notebook-badge").textContent = String(items.length);
    state.notebookKeySet = new Set(
      items.map((it) =>
        makeNotebookKey(it.item_type, it.expression, it.book_hash, it.page_number, it.bubble_id)
      )
    );
    // Populate book filter dropdown
    const bookSelect = $("#notebook-filter-book");
    const prevVal = bookSelect.value;
    const books = new Map();
    for (const it of items) {
      if (it.book_hash && !books.has(it.book_hash)) {
        books.set(it.book_hash, it.book_title || it.book_hash);
      }
    }
    bookSelect.innerHTML =
      `<option value="">全部漫畫</option>` +
      Array.from(books.entries())
        .map(([h, title]) => `<option value="${escapeHtml(h)}">${escapeHtml(title)}</option>`)
        .join("");
    bookSelect.value = prevVal;
  } catch {
    // ignore
  }
}

async function loadNotebook() {
  const q = $("#notebook-search").value.trim();
  const itemType = state.notebookFilterType;
  const jlpt = $("#notebook-filter-jlpt").value;
  const bookHash = $("#notebook-filter-book").value;

  const params = new URLSearchParams();
  if (q) params.set("q", q);
  if (itemType) params.set("item_type", itemType);
  if (jlpt) params.set("jlpt", jlpt);
  if (bookHash) params.set("book_hash", bookHash);

  const data = await apiFetch(`/api/notebook?${params.toString()}`);
  state.notebookItems = data.items || [];
  renderNotebookList();
}

function renderNotebookList() {
  const container = $("#notebook-list");
  if (state.notebookItems.length === 0) {
    container.innerHTML = `<div class="empty-hint">目前沒有符合條件的收藏項目。在閱讀解說卡片時點擊「☆ 加入生字本」即可收藏單字或文法！</div>`;
    return;
  }

  container.innerHTML = state.notebookItems
    .map((it) => {
      const typeLabel = it.item_type === "grammar" ? "文法" : "單字";
      const cropHtml = it.crop_filename
        ? `<div class="nb-crop-wrap">
             <img class="nb-crop" src="/crops/${encodeURIComponent(it.crop_filename)}" alt="氣泡截圖" loading="lazy" />
           </div>`
        : "";
      return `
        <article class="nb-card" data-id="${it.id}">
          <div class="nb-card-body">
            <div class="nb-main">
              <div>
                <span class="item-expr">${escapeHtml(it.expression)}</span>
                ${it.reading ? `<span class="item-reading">[${escapeHtml(it.reading)}]</span>` : ""}
                <span class="pill-tag pill-pos">${typeLabel}</span>
                ${it.jlpt_level ? `<span class="pill-tag pill-jlpt">${escapeHtml(it.jlpt_level)}</span>` : ""}
              </div>
              ${it.meaning_zh ? `<div class="item-desc"><strong>${escapeHtml(it.meaning_zh)}</strong></div>` : ""}
              ${it.explanation_zh ? `<div class="item-desc">${escapeHtml(it.explanation_zh)}</div>` : ""}
              ${
                it.context_ja
                  ? `<div class="nb-context">
                       <div class="nb-context-ja">${renderRubyHtml(it.context_ruby, it.context_ja)}</div>
                       <div class="nb-context-zh">${escapeHtml(it.context_zh)}</div>
                     </div>`
                  : ""
              }
            </div>
            ${cropHtml}
          </div>
          <div class="nb-footer">
            <span>出處：${escapeHtml(it.book_title || "未命名")} · 第 ${it.page_number} 頁</span>
            <button class="btn-link btn-delete-nb" data-id="${it.id}">刪除</button>
          </div>
        </article>`;
    })
    .join("");

  container.querySelectorAll(".nb-crop").forEach((img) => {
    img.addEventListener("click", () => {
      $("#lightbox-img").src = img.src;
      $("#lightbox").classList.remove("hidden");
    });
  });

  container.querySelectorAll(".btn-delete-nb").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = Number(btn.dataset.id);
      await apiFetch(`/api/notebook/${id}`, { method: "DELETE" });
      showToast("已從生字本移除");
      await syncNotebookBadge();
      await loadNotebook();
      if (state.analysis) renderStudyCards(state.analysis, true);
    });
  });
}

async function handleExport(format) {
  const bookHash = $("#notebook-filter-book").value;
  const itemType = state.notebookFilterType;

  if (hasDesktopBridge()) {
    try {
      const res = await window.pywebview.api.save_export_file(format, bookHash, itemType);
      if (res?.saved) {
        showToast(`已匯出 ${res.count} 筆至：${res.path}`, "success");
      }
    } catch (err) {
      showToast(`匯出失敗：${err.message}`, "error");
    }
    return;
  }

  const params = new URLSearchParams({ format });
  if (bookHash) params.set("book_hash", bookHash);
  if (itemType) params.set("item_type", itemType);
  window.location.href = `/api/notebook/export?${params.toString()}`;
}

// ---- Zoom & Split Gutter ----

function applyZoom() {
  const stack = $("#pages-stack");
  stack.classList.remove("fit-height", "fit-width", "custom-zoom");
  $("#btn-fit-height").classList.toggle("active", state.zoomMode === "fit-height");
  $("#btn-fit-width").classList.toggle("active", state.zoomMode === "fit-width");

  if (state.zoomMode === "fit-height") {
    stack.classList.add("fit-height");
    $("#zoom-label").textContent = "適高";
  } else if (state.zoomMode === "fit-width") {
    stack.classList.add("fit-width");
    $("#zoom-label").textContent = "適寬";
  } else {
    stack.classList.add("custom-zoom");
    const baseWidth = Math.max(300, $("#left-pane").clientWidth - 48);
    stack.style.setProperty(
      "--custom-page-width",
      `${Math.round((baseWidth * state.zoomPercent) / 100)}px`
    );
    $("#zoom-label").textContent = `${state.zoomPercent}%`;
  }
}

function initSplitGutter() {
  const gutter = $("#split-gutter");
  const rightPane = $("#right-pane");
  const workspace = $(".workspace");
  let dragging = false;

  gutter.addEventListener("mousedown", (e) => {
    e.preventDefault();
    dragging = true;
    gutter.classList.add("dragging");
  });

  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    const rect = workspace.getBoundingClientRect();
    const rightWidth = rect.right - e.clientX;
    const pct = Math.max(26, Math.min(66, (rightWidth / rect.width) * 100));
    rightPane.style.width = `${pct}%`;
  });

  window.addEventListener("mouseup", () => {
    if (dragging) {
      dragging = false;
      gutter.classList.remove("dragging");
    }
  });
}

// ---- Bind Events & Keyboard Shortcuts ----

function bindEvents() {
  $("#btn-ocr-cancel").addEventListener("click", async () => {
    const job = state.activeOcrJob;
    closeOcrJobModal();
    if (job?.job_id) {
      await apiFetch(`/api/ocr-jobs/${job.job_id}/cancel`, { method: "POST" }).catch(() => {});
      showToast("已取消 MangaOCR 轉換");
    }
  });

  $("#btn-ocr-skip-open").addEventListener("click", async () => {
    const job = state.activeOcrJob;
    const rawPath = job?.source_path;
    closeOcrJobModal();
    if (job?.job_id) {
      await apiFetch(`/api/ocr-jobs/${job.job_id}/cancel`, { method: "POST" }).catch(() => {});
    }
    if (rawPath) {
      await openBookByPath(rawPath, { skipAutoOcr: true });
    }
  });

  $("#btn-open-library").addEventListener("click", openLibraryModal);
  $("#library-close").addEventListener("click", closeLibraryModal);
  $("#library-backdrop").addEventListener("click", closeLibraryModal);

  $("#btn-toggle-cache-only").addEventListener("click", async () => {
    const next = !state.settings?.cache_only_mode;
    await patchSettings({ cache_only_mode: next });
    showToast(
      next
        ? "已開啟「僅讀快取」：翻頁只讀已存結果，不會呼叫 AI"
        : "已關閉「僅讀快取」：未存頁面將自動以 AI 解析"
    );
  });

  $("#btn-toggle-batch").addEventListener("click", () => {
    state.batchExpanded = !state.batchExpanded;
    $("#batch-panel").classList.toggle("hidden", !state.batchExpanded);
  });

  $("#btn-batch-start").addEventListener("click", async () => {
    if (!state.book) return;
    const s = Number($("#batch-start").value) || 1;
    const e = Number($("#batch-end").value) || state.book.page_count;
    try {
      const st = await apiFetch(`/api/books/${state.book.book_hash}/batch-analyze`, {
        method: "POST",
        body: JSON.stringify({
          start_page: s,
          end_page: e,
          jlpt_level: state.settings?.jlpt_level || "N3",
        }),
      });
      updateBatchStateUI(st);
      showToast(`開始背景預存第 ${s}–${e} 頁（已存過的頁面會自動跳過）`, "success");
    } catch (err) {
      showToast(`無法啟動預存：${err.message}`, "error");
    }
  });

  $("#btn-batch-stop").addEventListener("click", async () => {
    if (!state.book) return;
    const st = await apiFetch(`/api/books/${state.book.book_hash}/batch-stop`, {
      method: "POST",
    });
    updateBatchStateUI(st);
    showToast("已暫停背景預存");
  });

  $("#btn-sync-sidecar").addEventListener("click", async () => {
    if (!state.book) return;
    try {
      const res = await apiFetch(`/api/books/${state.book.book_hash}/sync-sidecar`, {
        method: "POST",
      });
      showToast(`已同步 ${res.cached_pages} 頁快取至：${res.path}`, "success");
      loadRecentBooks();
    } catch (err) {
      showToast(`同步失敗：${err.message}`, "error");
    }
  });

  $("#btn-open-file").addEventListener("click", triggerPickFile);
  $("#welcome-open-file").addEventListener("click", triggerPickFile);
  $("#btn-open-folder").addEventListener("click", triggerPickFolder);
  $("#welcome-open-folder").addEventListener("click", triggerPickFolder);

  $("#btn-open-path").addEventListener("click", () => {
    const val = $("#input-direct-path").value.trim();
    if (val) openBookByPath(val);
  });
  $("#input-direct-path").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      const val = e.target.value.trim();
      if (val) openBookByPath(val);
    }
  });

  // Page navigation arrows follow scroll mode or reading direction
  $("#btn-prev-visual").addEventListener("click", () => {
    if (isVerticalMode()) {
      stepPage(-1);
    } else {
      const rtl = state.settings?.reading_direction === "rtl";
      stepPage(rtl ? 1 : -1);
    }
  });
  $("#btn-next-visual").addEventListener("click", () => {
    if (isVerticalMode()) {
      stepPage(1);
    } else {
      const rtl = state.settings?.reading_direction === "rtl";
      stepPage(rtl ? -1 : 1);
    }
  });
  $("#input-page").addEventListener("change", (e) => goToPage(e.target.value));

  $("#btn-scroll-mode").addEventListener("click", async () => {
    const next = isVerticalMode() ? "paged" : "vertical";
    await patchSettings({ scroll_mode: next });
    if (state.book) {
      buildPagesStack();
      await goToPage(state.currentPage, { saveProgress: false, instantScroll: true });
    }
  });

  $("#btn-direction").addEventListener("click", () => {
    const next = state.settings?.reading_direction === "rtl" ? "ltr" : "rtl";
    patchSettings({ reading_direction: next });
  });

  $("#btn-toggle-markers").addEventListener("click", () => {
    patchSettings({ show_markers: !state.settings?.show_markers });
  });

  $("#btn-toggle-furigana").addEventListener("click", () => {
    patchSettings({ show_furigana: !state.settings?.show_furigana });
  });

  $("#select-jlpt").addEventListener("change", async (e) => {
    await patchSettings({ jlpt_level: e.target.value });
    if (state.book) {
      await refreshCachedPages();
      goToPage(state.currentPage, { saveProgress: false });
    }
  });

  $("#btn-reanalyze").addEventListener("click", () => {
    if (state.book) goToPage(state.currentPage, { force: true, saveProgress: false });
  });

  $$(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  $("#btn-goto-settings").addEventListener("click", () => switchTab("settings"));

  // Story Bible controls
  $("#btn-toggle-bible").addEventListener("click", () => {
    state.bibleExpanded = !state.bibleExpanded;
    updateScanStateUI(state.scanState);
  });
  $("#btn-rescan-bible").addEventListener("click", async () => {
    if (!state.book) return;
    try {
      const scanState = await apiFetch(
        `/api/books/${state.book.book_hash}/rescan?start_page=${state.currentPage}`,
        { method: "POST" }
      );
      updateScanStateUI(scanState);
      if (scanState.status === "scanning") {
        subscribeScanEvents(state.book.book_hash);
      }
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  // Zoom controls
  $("#btn-fit-height").addEventListener("click", () => {
    state.zoomMode = "fit-height";
    applyZoom();
  });
  $("#btn-fit-width").addEventListener("click", () => {
    state.zoomMode = "fit-width";
    applyZoom();
  });
  $("#btn-zoom-in").addEventListener("click", () => {
    state.zoomMode = "custom";
    state.zoomPercent = Math.min(240, state.zoomPercent + 15);
    applyZoom();
  });
  $("#btn-zoom-out").addEventListener("click", () => {
    state.zoomMode = "custom";
    state.zoomPercent = Math.max(50, state.zoomPercent - 15);
    applyZoom();
  });

  // Notebook filters & export
  $("#notebook-search").addEventListener("input", () => loadNotebook());
  $("#notebook-filter-jlpt").addEventListener("change", () => loadNotebook());
  $("#notebook-filter-book").addEventListener("change", () => loadNotebook());
  $$(".filter-pill").forEach((pill) => {
    pill.addEventListener("click", () => {
      state.notebookFilterType = pill.dataset.type || "";
      $$(".filter-pill").forEach((p) => p.classList.toggle("active", p === pill));
      loadNotebook();
    });
  });
  $$("[data-export]").forEach((btn) => {
    btn.addEventListener("click", () => handleExport(btn.dataset.export));
  });

  // Settings form
  $("#setting-provider")?.addEventListener("change", (e) => {
    toggleProviderFieldsUI(e.target.value);
  });

  $$("[data-local-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const preset = btn.dataset.localPreset;
      if (preset && $("#setting-local-base")) {
        $("#setting-local-base").value = preset;
      }
    });
  });

  $("#setting-local-model-select")?.addEventListener("change", (e) => {
    if ($("#setting-local-model")) {
      $("#setting-local-model").value = e.target.value;
    }
  });

  $("#btn-refresh-models").addEventListener("click", () => refreshAvailableModels({ silent: false }));
  $("#btn-refresh-local-models")?.addEventListener("click", () => refreshLocalModels({ silent: false }));

  $("#btn-toggle-key-vis").addEventListener("click", () => {
    const inp = $("#setting-api-key");
    const isPw = inp.type === "password";
    inp.type = isPw ? "text" : "password";
    $("#btn-toggle-key-vis").textContent = isPw ? "隱藏" : "顯示";
  });

  $("#btn-toggle-local-key-vis")?.addEventListener("click", () => {
    const inp = $("#setting-local-key");
    if (!inp) return;
    const isPw = inp.type === "password";
    inp.type = isPw ? "text" : "password";
    $("#btn-toggle-local-key-vis").textContent = isPw ? "隱藏" : "顯示";
  });

  $("#btn-save-settings").addEventListener("click", async () => {
    const keyVal = $("#setting-api-key").value.trim();
    const localKeyVal = ($("#setting-local-key")?.value || "").trim();
    const localBaseVal = ($("#setting-local-base")?.value || "").trim();
    const localModelVal =
      ($("#setting-local-model")?.value || "").trim() ||
      ($("#setting-local-model-select")?.value || "").trim() ||
      "qwen4-35b-a3b";

    const patch = {
      ai_provider: $("#setting-provider")?.value || "gemini",
      model: $("#setting-model").value,
      local_api_base: localBaseVal || "http://100.88.71.67:8080/v1",
      local_model: localModelVal,
      local_enable_thinking: ($("#setting-local-thinking")?.value || "false") === "true",
      jlpt_level: $("#setting-jlpt").value,
      prefetch_count: Number($("#setting-prefetch").value),
      scroll_mode: $("#setting-scroll-mode").value,
      reading_direction: $("#setting-direction").value,
      theme: $("#setting-theme").value,
      auto_sidecar_cache: $("#setting-sidecar").value === "true",
      cache_only_mode: $("#setting-cache-only").value === "true",
      prefer_embedded_ocr: $("#setting-prefer-ocr").value === "true",
      auto_run_manga_ocr: $("#setting-auto-manga-ocr").value === "true",
    };
    if (keyVal) patch.api_key = keyVal;
    if (localKeyVal) patch.local_api_key = localKeyVal;

    try {
      await patchSettings(patch);
      $("#setting-api-key").value = "";
      if ($("#setting-local-key")) $("#setting-local-key").value = "";
      showToast("設定已儲存", "success");
      if (state.settings.ai_provider === "local") {
        refreshLocalModels({ silent: true });
      } else if (state.settings.has_gemini_api_key) {
        refreshAvailableModels({ silent: true });
      }

      // If a book is open and was waiting for AI config or previously failed scan, trigger scan & page analysis
      if (
        state.book &&
        state.settings.has_api_key &&
        ["needs_key", "error"].includes(state.scanState?.status)
      ) {
        const res = await apiFetch(
          `/api/books/${state.book.book_hash}/rescan?start_page=${state.currentPage}`,
          { method: "POST" }
        );
        updateScanStateUI(res);
        if (res.status === "scanning") subscribeScanEvents(state.book.book_hash);
        switchTab("study");
        goToPage(state.currentPage, { force: true, saveProgress: false });
      }
    } catch (err) {
      showToast(`儲存失敗：${err.message}`, "error");
    }
  });

  $("#btn-clear-key").addEventListener("click", async () => {
    await patchSettings({ api_key: "", clear_api_key: true });
    showToast("已清除設定檔中的 Gemini API Key");
  });

  $("#btn-clear-local-key")?.addEventListener("click", async () => {
    await patchSettings({ local_api_key: "", clear_local_api_key: true });
    showToast("已清除設定檔中的本地伺服器 API Key");
  });

  // Immediate live updates for preference dropdowns
  $("#setting-theme").addEventListener("change", (e) => patchSettings({ theme: e.target.value }));
  $("#setting-scroll-mode").addEventListener("change", async (e) => {
    await patchSettings({ scroll_mode: e.target.value });
    if (state.book) {
      buildPagesStack();
      await goToPage(state.currentPage, { saveProgress: false, instantScroll: true });
    }
  });
  $("#setting-direction").addEventListener("change", (e) =>
    patchSettings({ reading_direction: e.target.value })
  );
  $("#setting-jlpt").addEventListener("change", (e) => patchSettings({ jlpt_level: e.target.value }));
  $("#setting-prefetch").addEventListener("change", (e) =>
    patchSettings({ prefetch_count: Number(e.target.value) })
  );
  $("#setting-sidecar").addEventListener("change", (e) =>
    patchSettings({ auto_sidecar_cache: e.target.value === "true" })
  );
  $("#setting-cache-only").addEventListener("change", (e) =>
    patchSettings({ cache_only_mode: e.target.value === "true" })
  );
  $("#setting-prefer-ocr").addEventListener("change", (e) =>
    patchSettings({ prefer_embedded_ocr: e.target.value === "true" })
  );
  $("#setting-auto-manga-ocr").addEventListener("change", (e) =>
    patchSettings({ auto_run_manga_ocr: e.target.value === "true" })
  );

  // Lightbox close
  $("#lightbox-close").addEventListener("click", () => $("#lightbox").classList.add("hidden"));
  $(".lightbox-backdrop").addEventListener("click", () => $("#lightbox").classList.add("hidden"));

  // Global keyboard shortcuts
  window.addEventListener("keydown", (e) => {
    const tag = (e.target?.tagName || "").toLowerCase();
    if (tag === "input" || tag === "textarea" || tag === "select") return;

    if (e.key === "Escape") {
      if (state.editingBubbleId !== null) {
        cancelBoxAdjust();
        return;
      }
      closeLibraryModal();
      $("#lightbox").classList.add("hidden");
      state.activeBubbleId = null;
      clearHoverHighlight();
      return;
    }
    if (!state.book) return;

    const rtl = state.settings?.reading_direction === "rtl";
    if (e.key === "ArrowLeft") {
      e.preventDefault();
      stepPage(rtl ? 1 : -1);
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      stepPage(rtl ? -1 : 1);
    } else if (e.key === "h" || e.key === "H") {
      e.preventDefault();
      patchSettings({ show_markers: !state.settings?.show_markers });
    } else if (e.key === "r" || e.key === "R") {
      e.preventDefault();
      patchSettings({ show_furigana: !state.settings?.show_furigana });
    } else if (e.key === "+" || e.key === "=") {
      state.zoomMode = "custom";
      state.zoomPercent = Math.min(240, state.zoomPercent + 15);
      applyZoom();
    } else if (e.key === "-") {
      state.zoomMode = "custom";
      state.zoomPercent = Math.max(50, state.zoomPercent - 15);
      applyZoom();
    } else if (e.key === "0") {
      state.zoomMode = isVerticalMode() ? "fit-width" : "fit-height";
      applyZoom();
    }
  });
}

// ---- Boot ----

async function init() {
  initSplitGutter();
  initBoxDrawHandlers();
  initScrollSync();
  bindEvents();
  await loadSettings();
  await syncNotebookBadge();
  await loadRecentBooks();

  // Support --open <path> query parameter on launch
  const params = new URLSearchParams(window.location.search);
  const autoOpen = params.get("open");
  if (autoOpen) {
    await openBookByPath(autoOpen);
  }
}

init();
