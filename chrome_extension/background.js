/* Background Service Worker — Coordinates Side Panel, Tab Capture, and Content Overlay */

chrome.sidePanel
  .setPanelBehavior({ openPanelOnActionClick: true })
  .catch((err) => console.warn("sidePanel.setPanelBehavior error:", err));

async function getActiveWebTab() {
  const tabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  let tab = tabs[0];
  if (!tab) {
    const fallback = await chrome.tabs.query({ active: true, currentWindow: true });
    tab = fallback[0];
  }
  if (!tab || !tab.id || !tab.url || (!tab.url.startsWith("http://") && !tab.url.startsWith("https://"))) {
    return null;
  }
  return tab;
}

async function ensureContentScript(tabId) {
  try {
    const ping = await chrome.tabs.sendMessage(tabId, { type: "PING_OVERLAY" });
    if (ping && ping.ready) return true;
  } catch {
    // Not injected yet
  }
  try {
    await chrome.scripting.insertCSS({ target: { tabId }, files: ["overlay.css"] });
    await chrome.scripting.executeScript({ target: { tabId }, files: ["content.js"] });
    return true;
  } catch (err) {
    console.warn("Could not inject content script:", err);
    return false;
  }
}

async function captureCleanActiveTab(autoTriggered = false) {
  const tab = await getActiveWebTab();
  if (!tab) {
    return { ok: false, error: "請先切換到線上漫畫網頁分頁（如 lulumiru.com）再進行解析。" };
  }

  const hasContent = await ensureContentScript(tab.id);
  let anchorSeq = null;
  let preCaptureMotion = 0;
  if (hasContent) {
    try {
      const prep = await chrome.tabs.sendMessage(tab.id, { type: "PREPARE_FOR_CAPTURE" });
      if (prep) {
        anchorSeq = prep.anchorSeq ?? null;
        preCaptureMotion = Number(prep.preCaptureMotion || 0);
      }
    } catch {
      // ignore
    }
  }

  try {
    const dataUrl = await chrome.tabs.captureVisibleTab(tab.windowId, {
      format: "jpeg",
      quality: 90,
    });
    let movedDuringCapture = false;
    if (hasContent) {
      try {
        const afterRes = await chrome.tabs.sendMessage(tab.id, { type: "AFTER_CAPTURE" });
        if (afterRes) {
          if (anchorSeq === null && afterRes.anchorSeq !== undefined) anchorSeq = afterRes.anchorSeq;
          movedDuringCapture = Boolean(afterRes.movedDuringCapture);
        }
      } catch {
        // ignore
      }
    }
    if (autoTriggered && (movedDuringCapture || preCaptureMotion > 6)) {
      return { ok: false, transientScroll: true };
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
      chrome.tabs.sendMessage(tab.id, { type: "AFTER_CAPTURE" }).catch(() => {});
    }
    return { ok: false, error: `畫面擷取失敗：${err.message || err}` };
  }
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || !msg.type) return false;

  if (msg.type === "REQUEST_TAB_CAPTURE") {
    captureCleanActiveTab(Boolean(msg.autoTriggered)).then(sendResponse);
    return true;
  }

  if (msg.type === "SEND_TO_ACTIVE_TAB") {
    getActiveWebTab().then(async (tab) => {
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
        const res = await chrome.tabs.sendMessage(tab.id, msg.payload);
        sendResponse({ ok: true, res });
      } catch {
        sendResponse({ ok: false });
      }
    });
    return true;
  }

  return false;
});

chrome.commands.onCommand.addListener((command) => {
  if (command === "capture-now") {
    chrome.runtime.sendMessage({ type: "SHORTCUT_CAPTURE_NOW" }).catch(() => {});
  } else if (command === "toggle-overlay") {
    chrome.runtime.sendMessage({ type: "SHORTCUT_TOGGLE_OVERLAY" }).catch(() => {});
  }
});
