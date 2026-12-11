/* Chrome Content Script — Scroll-Anchored Bubble Overlay & Zero-Velocity Settle Detector */

if (!window.__AGY_MANGA_COMPANION_LOADED__) {
  window.__AGY_MANGA_COMPANION_LOADED__ = true;

  const overlayState = {
    enabled: true,
    autoFollow: true,
    settleMs: 750,
    lockedBubbleId: null,
    settleTimer: null,
  };

  let rootEl = null;
  let stageEl = null;
  let svgEl = null;
  let pinsEl = null;

  let activeScrollerEl = null;
  let anchorSeqCounter = 0;
  const anchorsBySeq = new Map();
  let pendingCaptureAnchor = null;
  let activeOverlayAnchor = null;
  let pageTurnEpoch = 0;
  let lastMotionTs = 0;
  let rafSyncPending = false;

  function ensureOverlayDOM() {
    if (rootEl && document.documentElement.contains(rootEl)) return;
    rootEl = document.createElement("div");
    rootEl.id = "agy-manga-overlay-root";
    if (!overlayState.enabled) rootEl.classList.add("agy-hidden");

    stageEl = document.createElement("div");
    stageEl.id = "agy-manga-overlay-stage";

    const svgNS = "http://www.w3.org/2000/svg";
    svgEl = document.createElementNS(svgNS, "svg");
    svgEl.id = "agy-manga-overlay-svg";
    svgEl.setAttribute("viewBox", "0 0 1000 1000");
    svgEl.setAttribute("preserveAspectRatio", "none");

    pinsEl = document.createElement("div");
    pinsEl.id = "agy-manga-overlay-pins";

    stageEl.appendChild(svgEl);
    stageEl.appendChild(pinsEl);
    rootEl.appendChild(stageEl);
    document.documentElement.appendChild(rootEl);
  }

  function isOwnOverlayNode(el) {
    return Boolean(el && el instanceof Element && el.closest("#agy-manga-overlay-root"));
  }

  function pickReferenceElement(vw, vh) {
    const samplePoints = [
      [0.5, 0.5],
      [0.5, 0.34],
      [0.5, 0.66],
      [0.35, 0.5],
      [0.65, 0.5],
    ];
    let fallbackCandidate = null;

    for (const [rx, ry] of samplePoints) {
      let hits = [];
      try {
        hits = document.elementsFromPoint(Math.round(vw * rx), Math.round(vh * ry)) || [];
      } catch {
        continue;
      }
      for (const el of hits) {
        if (!el || el === document.documentElement || el === document.body) continue;
        if (isOwnOverlayNode(el)) continue;
        const rect = el.getBoundingClientRect();
        if (rect.width < 60 || rect.height < 60) continue;
        const st = window.getComputedStyle(el);
        if (st.position === "fixed") continue;
        const isScrollWrapper =
          (st.overflowY === "auto" || st.overflowY === "scroll" || st.overflowY === "hidden") &&
          rect.height >= vh * 0.9 &&
          Math.abs(rect.top) < 16;
        if (isScrollWrapper) continue;

        const tag = el.tagName.toUpperCase();
        if (tag === "IMG" || tag === "CANVAS" || tag === "PICTURE" || tag === "SVG") {
          return { el, top: rect.top, left: rect.left };
        }
        if (!fallbackCandidate) {
          fallbackCandidate = { el, top: rect.top, left: rect.left };
        }
      }
    }
    return fallbackCandidate;
  }

  function snapshotCaptureAnchor(existingSeq = null) {
    const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
    const vh = window.innerHeight || document.documentElement.clientHeight || 800;
    const scroller = activeScrollerEl && activeScrollerEl.isConnected ? activeScrollerEl : null;
    const ref = pickReferenceElement(vw, vh);
    const seq = existingSeq !== null ? existingSeq : ++anchorSeqCounter;

    const anchor = {
      seq,
      url: location.href,
      vw,
      vh,
      winX: window.scrollX || 0,
      winY: window.scrollY || 0,
      scroller,
      elX: scroller ? scroller.scrollLeft : 0,
      elY: scroller ? scroller.scrollTop : 0,
      refEl: ref ? ref.el : null,
      refTop: ref ? ref.top : 0,
      refLeft: ref ? ref.left : 0,
      pageEpoch: pageTurnEpoch,
    };

    anchorsBySeq.set(seq, anchor);
    if (anchorsBySeq.size > 14) {
      anchorsBySeq.delete(anchorsBySeq.keys().next().value);
    }
    return anchor;
  }

  function getAnchorDelta(anchor) {
    if (!anchor) return { dx: 0, dy: 0, offscreen: false };
    if (anchor.url !== location.href) return { dx: 0, dy: anchor.vh * 2, offscreen: true };

    const scrollerOk = anchor.scroller && anchor.scroller.isConnected;
    const scrollDx = (window.scrollX - anchor.winX) + (scrollerOk ? anchor.scroller.scrollLeft - anchor.elX : 0);
    const scrollDy = (window.scrollY - anchor.winY) + (scrollerOk ? anchor.scroller.scrollTop - anchor.elY : 0);

    let dx = scrollDx;
    let dy = scrollDy;

    if (anchor.refEl) {
      if (anchor.refEl.isConnected) {
        const r = anchor.refEl.getBoundingClientRect();
        if (r.width > 20 && r.height > 20) {
          const refDx = anchor.refLeft - r.left;
          const refDy = anchor.refTop - r.top;
          dx = Math.abs(refDx) > 0.5 || Math.abs(scrollDx) <= 0.5 ? refDx : scrollDx;
          dy = Math.abs(refDy) > 0.5 || Math.abs(scrollDy) <= 0.5 ? refDy : scrollDy;
        }
      } else if (Math.abs(scrollDy) < 10 && Math.abs(scrollDx) < 10) {
        return { dx: 0, dy: anchor.vh * 2, offscreen: true };
      }
    }

    const offscreen = Math.abs(dy) > anchor.vh * 0.86 || Math.abs(dx) > anchor.vw * 0.86;
    return { dx, dy, offscreen };
  }

  function syncStageTransformNow() {
    rafSyncPending = false;
    if (!stageEl) return;

    if (!activeOverlayAnchor) {
      stageEl.style.opacity = "1";
      stageEl.style.pointerEvents = "";
      stageEl.style.width = "100%";
      stageEl.style.height = "100%";
      stageEl.style.transform = "translate3d(0px, 0px, 0)";
      return;
    }

    const { dx, dy, offscreen } = getAnchorDelta(activeOverlayAnchor);
    if (offscreen) {
      stageEl.style.opacity = "0";
      stageEl.style.pointerEvents = "none";
      return;
    }

    stageEl.style.opacity = "1";
    stageEl.style.pointerEvents = "";
    stageEl.style.width = `${activeOverlayAnchor.vw}px`;
    stageEl.style.height = `${activeOverlayAnchor.vh}px`;
    stageEl.style.transform = `translate3d(${(-dx).toFixed(1)}px, ${(-dy).toFixed(1)}px, 0)`;
  }

  function requestStageSync() {
    if (rafSyncPending) return;
    rafSyncPending = true;
    requestAnimationFrame(syncStageTransformNow);
  }

  function readMotionSignature() {
    const scrollerY = activeScrollerEl && activeScrollerEl.isConnected ? activeScrollerEl.scrollTop : 0;
    const scrollerX = activeScrollerEl && activeScrollerEl.isConnected ? activeScrollerEl.scrollLeft : 0;
    const ref = pickReferenceElement(window.innerWidth || 1280, window.innerHeight || 800);
    const refOffset = ref ? ref.top + ref.left : 0;
    return (window.scrollY || 0) + (window.scrollX || 0) + scrollerY + scrollerX - refOffset;
  }

  function clearOverlay() {
    ensureOverlayDOM();
    svgEl.innerHTML = "";
    pinsEl.innerHTML = "";
    overlayState.lockedBubbleId = null;
    activeOverlayAnchor = null;
    syncStageTransformNow();
  }

  function renderAnalysisOverlay(analysis, anchorSeq = null) {
    ensureOverlayDOM();
    const matchedAnchor = anchorSeq !== null ? anchorsBySeq.get(anchorSeq) : null;
    if (matchedAnchor) {
      const check = getAnchorDelta(matchedAnchor);
      if (check.offscreen) {
        return { rendered: false, staleSkipped: true, dy: check.dy };
      }
    }

    svgEl.innerHTML = "";
    pinsEl.innerHTML = "";
    overlayState.lockedBubbleId = null;
    activeOverlayAnchor = matchedAnchor || snapshotCaptureAnchor();
    syncStageTransformNow();

    if (!analysis) return { rendered: true, staleSkipped: false, dy: 0 };

    const svgNS = "http://www.w3.org/2000/svg";
    const placedPins = [];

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
      rect.setAttribute("class", "agy-bubble-box");
      rect.dataset.bubbleId = String(bubble.id);

      rect.addEventListener("mouseenter", () => {
        highlightLocalBubble(bubble.id, false);
        chrome.runtime.sendMessage({ type: "PAGE_BUBBLE_HOVER", bubbleId: bubble.id }).catch(() => {});
      });
      rect.addEventListener("mouseleave", () => {
        restoreHighlight();
        chrome.runtime.sendMessage({ type: "PAGE_BUBBLE_LEAVE" }).catch(() => {});
      });
      rect.addEventListener("click", (e) => {
        e.stopPropagation();
        e.preventDefault();
        highlightLocalBubble(bubble.id, true);
        chrome.runtime.sendMessage({ type: "PAGE_BUBBLE_CLICK", bubbleId: bubble.id }).catch(() => {});
      });
      svgEl.appendChild(rect);

      let px = Math.min(97, Math.max(3, xmax / 10));
      let py = Math.min(97, Math.max(3, ymin / 10));
      while (placedPins.some((p) => Math.hypot(p.x - px, p.y - py) < 3.2)) {
        py = Math.min(97, py + 4.0);
      }
      placedPins.push({ x: px, y: py });

      const pin = document.createElement("div");
      pin.className = "agy-bubble-pin";
      pin.textContent = String(bubble.id);
      pin.dataset.bubbleId = String(bubble.id);
      pin.style.left = `${px}%`;
      pin.style.top = `${py}%`;
      pin.title = `#${bubble.id} ${bubble.speaker || ""}：${bubble.translation_zh || ""}`;

      pin.addEventListener("mouseenter", () => {
        highlightLocalBubble(bubble.id, false);
        chrome.runtime.sendMessage({ type: "PAGE_BUBBLE_HOVER", bubbleId: bubble.id }).catch(() => {});
      });
      pin.addEventListener("mouseleave", () => {
        restoreHighlight();
        chrome.runtime.sendMessage({ type: "PAGE_BUBBLE_LEAVE" }).catch(() => {});
      });
      pin.addEventListener("click", (e) => {
        e.stopPropagation();
        e.preventDefault();
        highlightLocalBubble(bubble.id, true);
        chrome.runtime.sendMessage({ type: "PAGE_BUBBLE_CLICK", bubbleId: bubble.id }).catch(() => {});
      });
      pinsEl.appendChild(pin);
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
      rect.setAttribute("class", "agy-sfx-box");
      rect.dataset.sfxIdx = String(idx);
      svgEl.appendChild(rect);
    });

    const curDelta = getAnchorDelta(activeOverlayAnchor);
    return {
      rendered: true,
      staleSkipped: false,
      dy: curDelta.dy,
      dx: curDelta.dx,
      needsFollowUp: Math.hypot(curDelta.dx, curDelta.dy) > 105,
    };
  }

  function highlightLocalBubble(bubbleId, lock = false) {
    if (lock) overlayState.lockedBubbleId = bubbleId;
    const target = String(bubbleId);
    document.querySelectorAll(".agy-bubble-box, .agy-bubble-pin").forEach((el) => {
      el.classList.toggle("agy-active", el.dataset.bubbleId === target);
    });
  }

  function restoreHighlight() {
    if (overlayState.lockedBubbleId !== null) {
      highlightLocalBubble(overlayState.lockedBubbleId, false);
    } else {
      document.querySelectorAll(".agy-bubble-box, .agy-bubble-pin").forEach((el) => {
        el.classList.remove("agy-active");
      });
    }
  }

  function highlightLocalSfx(idx) {
    const target = String(idx);
    document.querySelectorAll(".agy-sfx-box").forEach((el) => {
      el.classList.toggle("agy-active", el.dataset.sfxIdx === target);
    });
  }

  function verifyZeroVelocityAndEmit() {
    if (!overlayState.autoFollow) return;
    const elapsed = performance.now() - lastMotionTs;
    if (elapsed < overlayState.settleMs - 25) {
      overlayState.settleTimer = setTimeout(
        verifyZeroVelocityAndEmit,
        Math.max(60, overlayState.settleMs - elapsed)
      );
      return;
    }

    const sig0 = readMotionSignature();
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        const sig1 = readMotionSignature();
        if (Math.abs(sig1 - sig0) > 0.6) {
          lastMotionTs = performance.now();
          overlayState.settleTimer = setTimeout(verifyZeroVelocityAndEmit, 180);
          return;
        }
        if (activeOverlayAnchor && activeOverlayAnchor.pageEpoch === pageTurnEpoch) {
          const d = getAnchorDelta(activeOverlayAnchor);
          if (!d.offscreen && Math.hypot(d.dx, d.dy) < 48) {
            return;
          }
        }
        chrome.runtime.sendMessage({ type: "CONTENT_AUTO_SETTLED" }).catch(() => {});
      });
    });
  }

  function scheduleAutoSettle(notifyScrolling = false) {
    if (!overlayState.autoFollow) return;
    lastMotionTs = performance.now();
    if (notifyScrolling) {
      chrome.runtime.sendMessage({ type: "CONTENT_SCROLLING_ACTIVE" }).catch(() => {});
    }
    if (overlayState.settleTimer) clearTimeout(overlayState.settleTimer);
    overlayState.settleTimer = setTimeout(verifyZeroVelocityAndEmit, overlayState.settleMs);
  }

  window.addEventListener(
    "scroll",
    (e) => {
      const target = e.target;
      if (target instanceof Element && target !== document.documentElement && target !== document.body) {
        if (isOwnOverlayNode(target)) return;
        const r = target.getBoundingClientRect();
        if (r.width >= window.innerWidth * 0.28 && r.height >= window.innerHeight * 0.28) {
          activeScrollerEl = target;
        }
      }
      requestStageSync();
      scheduleAutoSettle(true);
    },
    { capture: true, passive: true }
  );

  window.addEventListener(
    "wheel",
    (e) => {
      if (e.target instanceof Element && isOwnOverlayNode(e.target)) return;
      requestStageSync();
      scheduleAutoSettle(true);
    },
    { capture: true, passive: true }
  );

  window.addEventListener("resize", () => requestStageSync(), { passive: true });

  window.addEventListener(
    "mouseup",
    (e) => {
      if (e.target && e.target.closest && e.target.closest("#agy-manga-overlay-root")) {
        return;
      }
      pageTurnEpoch += 1;
      scheduleAutoSettle(false);
    },
    { passive: true }
  );

  window.addEventListener(
    "keyup",
    (e) => {
      if (["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "PageDown", "PageUp", " "].includes(e.key)) {
        pageTurnEpoch += 1;
        scheduleAutoSettle(false);
      }
    },
    { passive: true }
  );

  chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (!msg || !msg.type) return false;

    if (msg.type === "PING_OVERLAY") {
      ensureOverlayDOM();
      sendResponse({ ready: true });
      return false;
    }

    if (msg.type === "PREPARE_FOR_CAPTURE") {
      ensureOverlayDOM();
      const seq = ++anchorSeqCounter;
      rootEl.classList.add("agy-capturing");
      const sigStart = readMotionSignature();
      requestAnimationFrame(() => {
        requestAnimationFrame(() => {
          const sigEnd = readMotionSignature();
          pendingCaptureAnchor = snapshotCaptureAnchor(seq);
          sendResponse({
            hidden: true,
            anchorSeq: pendingCaptureAnchor.seq,
            preCaptureMotion: Math.abs(sigEnd - sigStart),
          });
        });
      });
      return true;
    }

    if (msg.type === "AFTER_CAPTURE") {
      ensureOverlayDOM();
      rootEl.classList.remove("agy-capturing");
      let movedDuringCapture = false;
      let anchorSeq = null;
      if (pendingCaptureAnchor) {
        anchorSeq = pendingCaptureAnchor.seq;
        const delta = getAnchorDelta(pendingCaptureAnchor);
        movedDuringCapture = Math.hypot(delta.dx, delta.dy) > 8;
      }
      sendResponse({ ok: true, anchorSeq, movedDuringCapture });
      return false;
    }

    if (msg.type === "RENDER_OVERLAY") {
      const res = renderAnalysisOverlay(msg.analysis, msg.anchorSeq ?? null);
      sendResponse(res);
      return false;
    }

    if (msg.type === "CLEAR_OVERLAY") {
      clearOverlay();
      sendResponse({ ok: true });
      return false;
    }

    if (msg.type === "HIGHLIGHT_BUBBLE") {
      if (msg.bubbleId === null || msg.bubbleId === undefined) {
        restoreHighlight();
      } else {
        highlightLocalBubble(msg.bubbleId, Boolean(msg.lock));
      }
      sendResponse({ ok: true });
      return false;
    }

    if (msg.type === "HIGHLIGHT_SFX") {
      highlightLocalSfx(msg.sfxIdx);
      sendResponse({ ok: true });
      return false;
    }

    if (msg.type === "UPDATE_OVERLAY_OPTIONS") {
      if (typeof msg.showMarkers === "boolean") {
        overlayState.enabled = msg.showMarkers;
        ensureOverlayDOM();
        rootEl.classList.toggle("agy-hidden", !overlayState.enabled);
      }
      if (typeof msg.autoFollow === "boolean") {
        overlayState.autoFollow = msg.autoFollow;
      }
      if (typeof msg.settleMs === "number") {
        overlayState.settleMs = Math.max(350, Math.min(2500, msg.settleMs));
      }
      sendResponse({ ok: true });
      return false;
    }

    return false;
  });

  ensureOverlayDOM();
}
