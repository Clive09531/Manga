/* Safari Web Extension Background Worker — Tab Capture, Localhost API Proxy & Sidebar Toggle */

const ext = globalThis.browser || globalThis.chrome;
let lastKnownMangaTabId = null;

function isMangaCandidateTab(tab) {
  if (!tab || !tab.id || !tab.url) return false;
  const u = tab.url;
  if (!u.startsWith("http://") && !u.startsWith("https://")) return false;
  if (u.startsWith("http://127.0.0.1:18765") || u.startsWith("http://localhost:18765")) {
    return false;
  }
  return true;
}

if (ext.tabs?.onActivated) {
  ext.tabs.onActivated.addListener(async ({ tabId }) => {
    try {
      const tab = await ext.tabs.get(tabId);
      if (isMangaCandidateTab(tab)) {
        lastKnownMangaTabId = tab.id;
      }
    } catch {
      // ignore
    }
  });
}

if (ext.tabs?.onUpdated) {
  ext.tabs.onUpdated.addListener((tabId, _changeInfo, tab) => {
    if (isMangaCandidateTab(tab)) {
      lastKnownMangaTabId = tabId;
    }
  });
}

async function getActiveWebTab(senderTab = null) {
  if (isMangaCandidateTab(senderTab)) {
    lastKnownMangaTabId = senderTab.id;
    return senderTab;
  }

  try {
    const focused = await ext.tabs.query({ active: true, lastFocusedWindow: true });
    if (focused && focused[0] && isMangaCandidateTab(focused[0])) {
      lastKnownMangaTabId = focused[0].id;
      return focused[0];
    }
  } catch {
    // ignore
  }

  if (lastKnownMangaTabId) {
    try {
      const remembered = await ext.tabs.get(lastKnownMangaTabId);
      if (isMangaCandidateTab(remembered)) {
        return remembered;
      }
    } catch {
      lastKnownMangaTabId = null;
    }
  }

  try {
    const allActive = await ext.tabs.query({ active: true });
    const candidates = (allActive || []).filter(isMangaCandidateTab);
    const lulumiru = candidates.find((t) => (t.url || "").includes("lulumiru.com"));
    if (lulumiru) {
      lastKnownMangaTabId = lulumiru.id;
      return lulumiru;
    }
    if (candidates[0]) {
      lastKnownMangaTabId = candidates[0].id;
      return candidates[0];
    }
  } catch {
    // ignore
  }

  return null;
}

async function ensureContentScript(tabId) {
  try {
    const ping = await ext.tabs.sendMessage(tabId, { type: "PING_OVERLAY" });
    if (ping && ping.ready) return true;
  } catch {
    // Not injected yet
  }
  try {
    await ext.scripting.insertCSS({ target: { tabId }, files: ["overlay.css"] });
    await ext.scripting.executeScript({ target: { tabId }, files: ["content.js"] });
    return true;
  } catch (err) {
    console.warn("Could not inject Safari content script:", err);
    return false;
  }
}

async function captureCleanActiveTab(senderTab = null, autoTriggered = false) {
  const tab = await getActiveWebTab(senderTab);
  if (!tab) {
    return {
      ok: false,
      error: "請先在 Safari 切換到線上漫畫網頁分頁（如 lulumiru.com）再進行解析。",
    };
  }

  const hasContent = await ensureContentScript(tab.id);
  let anchorSeq = null;
  let preCaptureMotion = 0;
  if (hasContent) {
    try {
      const prep = await ext.tabs.sendMessage(tab.id, { type: "PREPARE_FOR_CAPTURE" });
      if (prep) {
        anchorSeq = prep.anchorSeq ?? null;
        preCaptureMotion = Number(prep.preCaptureMotion || 0);
      }
    } catch {
      // ignore
    }
  }

  try {
    let dataUrl;
    try {
      dataUrl = await ext.tabs.captureVisibleTab(tab.windowId, {
        format: "jpeg",
        quality: 90,
      });
    } catch {
      dataUrl = await ext.tabs.captureVisibleTab({
        format: "jpeg",
        quality: 90,
      });
    }

    let movedDuringCapture = false;
    if (hasContent) {
      try {
        const afterRes = await ext.tabs.sendMessage(tab.id, { type: "AFTER_CAPTURE" });
        if (afterRes) {
          if (anchorSeq === null && afterRes.anchorSeq !== undefined) {
            anchorSeq = afterRes.anchorSeq;
          }
          movedDuringCapture = Boolean(afterRes.movedDuringCapture);
        }
      } catch {
        // ignore
      }
    }

    if (autoTriggered && (movedDuringCapture || preCaptureMotion > 6)) {
      return {
        ok: false,
        transientScroll: true,
        error: "畫面仍在滑動中，待停穩後自動重新擷取。",
      };
    }

    return {
      ok: true,
      dataUrl,
      tabId: tab.id,
      url: tab.url || "",
      title: tab.title || "",
      anchorSeq,
    };
  } catch (err) {
    if (hasContent) {
      ext.tabs.sendMessage(tab.id, { type: "AFTER_CAPTURE" }).catch(() => {});
    }
    return {
      ok: false,
      error: `Safari 畫面擷取失敗（請確認已允許此網站的擴充功能權限）：${err?.message || err}`,
    };
  }
}

function arrayBufferToBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  const chunkSize = 0x8000;
  let binary = "";
  for (let i = 0; i < bytes.length; i += chunkSize) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize));
  }
  return btoa(binary);
}

async function proxyApiFetch({ serverUrl, path, method = "GET", body = null }) {
  const base = (serverUrl || "http://127.0.0.1:18765").replace(/\/+$/, "");
  const url = `${base}${path}`;
  try {
    const init = {
      method,
      headers: { "Content-Type": "application/json" },
    };
    if (body !== null && body !== undefined && method !== "GET" && method !== "HEAD") {
      init.body = typeof body === "string" ? body : JSON.stringify(body);
    }
    const resp = await fetch(url, init);
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      try {
        const errJson = await resp.json();
        if (errJson?.detail) detail = errJson.detail;
      } catch {
        // ignore
      }
      return { ok: false, status: resp.status, error: detail };
    }
    const data = await resp.json();
    return { ok: true, status: resp.status, data };
  } catch (err) {
    return { ok: false, status: 0, error: err?.message || String(err) };
  }
}

async function proxyCropImage({ serverUrl, cropFilename }) {
  const base = (serverUrl || "http://127.0.0.1:18765").replace(/\/+$/, "");
  const url = `${base}/crops/${encodeURIComponent(cropFilename)}`;
  try {
    const resp = await fetch(url);
    if (!resp.ok) return { ok: false };
    const mime = resp.headers.get("content-type") || "image/png";
    const buf = await resp.arrayBuffer();
    return { ok: true, dataUrl: `data:${mime};base64,${arrayBufferToBase64(buf)}` };
  } catch {
    return { ok: false };
  }
}

// Safari Toolbar Icon Click -> Toggle In-Page Docked Right Sidebar
if (ext.action?.onClicked) {
  ext.action.onClicked.addListener(async (tab) => {
    const target = isMangaCandidateTab(tab) ? tab : await getActiveWebTab();
    if (!target) return;
    const ready = await ensureContentScript(target.id);
    if (ready) {
      ext.tabs.sendMessage(target.id, { type: "TOGGLE_SAFARI_SIDEBAR" }).catch(() => {});
    }
  });
}

ext.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || !msg.type) return false;

  if (msg.type === "REQUEST_TAB_CAPTURE") {
    captureCleanActiveTab(sender?.tab || null, Boolean(msg.autoTriggered)).then(sendResponse);
    return true;
  }

  if (msg.type === "PROXY_API_FETCH") {
    proxyApiFetch(msg).then(sendResponse);
    return true;
  }

  if (msg.type === "PROXY_CROP_IMAGE") {
    proxyCropImage(msg).then(sendResponse);
    return true;
  }

  if (msg.type === "OPEN_EXPORT_URL") {
    ext.tabs.create({ url: msg.url }).then(
      () => sendResponse({ ok: true }),
      () => sendResponse({ ok: false })
    );
    return true;
  }

  if (msg.type === "OPEN_STANDALONE_WINDOW") {
    const panelUrl = ext.runtime.getURL("sidepanel.html?mode=standalone");
    (async () => {
      if (sender?.tab?.id) {
        lastKnownMangaTabId = sender.tab.id;
        ext.tabs.sendMessage(sender.tab.id, { type: "SET_SAFARI_SIDEBAR", open: false }).catch(() => {});
      }
      if (ext.windows?.create) {
        try {
          await ext.windows.create({
            url: panelUrl,
            type: "popup",
            width: 420,
            height: 900,
          });
          sendResponse({ ok: true });
          return;
        } catch {
          try {
            await ext.windows.create({
              url: panelUrl,
              width: 420,
              height: 900,
            });
            sendResponse({ ok: true });
            return;
          } catch {
            // fall through to tabs.create
          }
        }
      }
      await ext.tabs.create({ url: panelUrl });
      sendResponse({ ok: true });
    })();
    return true;
  }

  if (msg.type === "SEND_TO_ACTIVE_TAB") {
    getActiveWebTab(sender?.tab || null).then(async (tab) => {
      if (!tab) {
        sendResponse({ ok: false });
        return;
      }
      const ready = await ensureContentScript(tab.id);
      if (!ready) {
        sendResponse({ ok: false });
        return;
      }
      try {
        const res = await ext.tabs.sendMessage(tab.id, msg.payload);
        sendResponse({ ok: true, res });
      } catch {
        sendResponse({ ok: false });
      }
    });
    return true;
  }

  return false;
});

if (ext.commands?.onCommand) {
  ext.commands.onCommand.addListener(async (command) => {
    const tab = await getActiveWebTab();
    if (command === "toggle-sidebar" && tab) {
      const ready = await ensureContentScript(tab.id);
      if (ready) {
        ext.tabs.sendMessage(tab.id, { type: "TOGGLE_SAFARI_SIDEBAR" }).catch(() => {});
      }
    } else if (command === "capture-now") {
      if (tab) ext.tabs.sendMessage(tab.id, { type: "RELAY_TO_DRAWER", payload: { type: "SHORTCUT_CAPTURE_NOW" } }).catch(() => {});
      ext.runtime.sendMessage({ type: "SHORTCUT_CAPTURE_NOW" }).catch(() => {});
    } else if (command === "toggle-overlay") {
      if (tab) ext.tabs.sendMessage(tab.id, { type: "RELAY_TO_DRAWER", payload: { type: "SHORTCUT_TOGGLE_OVERLAY" } }).catch(() => {});
      ext.runtime.sendMessage({ type: "SHORTCUT_TOGGLE_OVERLAY" }).catch(() => {});
    }
  });
}
