/* Safari Content Script — Scroll-Anchored Bubble Overlay + Docked Right Sidebar + Zero-Velocity Settle */

if (!window.__AGY_SAFARI_MANGA_COMPANION__) {
  window.__AGY_SAFARI_MANGA_COMPANION__ = true;

  const ext = globalThis.browser || globalThis.chrome;

  const overlayState = {
    enabled: true,
    autoFollow: true,
    settleMs: 750,
    lockedBubbleId: null,
    settleTimer: null,
    drawerOpen: false,
    drawerWidth: 390,
    pushLayout: true,
  };

  let rootEl = null;
  let stageEl = null;
  let svgEl = null;
  let pinsEl = null;
  let drawerEl = null;
  let iframeEl = null;
  let resizerEl = null;
  let edgeBtnEl = null;

  // Universal Push-Layout Engine State
  let wasPagePushed = false;
  let isSyntheticResize = false;
  let pushMutationObserver = null;
  let pushMutationTimer = null;

  // Scroll-Anchor & Motion Tracking State
  let activeScrollerEl = null;
  let anchorSeqCounter = 0;
  const anchorsBySeq = new Map();
  let pendingCaptureAnchor = null;
  let activeOverlayAnchor = null;
  let pageTurnEpoch = 0;
  let lastMotionTs = 0;
  let rafSyncPending = false;

  function ensureOverlayDOM() {
    if (!rootEl || !document.documentElement.contains(rootEl)) {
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

    if (!edgeBtnEl || !document.documentElement.contains(edgeBtnEl)) {
      edgeBtnEl = document.createElement("button");
      edgeBtnEl.id = "agy-safari-edge-toggle";
      edgeBtnEl.type = "button";
      edgeBtnEl.textContent = "漫伴讀";
      edgeBtnEl.title = "開啟日文漫畫即時文法伴讀側邊欄 (Option + S)";
      edgeBtnEl.addEventListener("click", (e) => {
        e.stopPropagation();
        e.preventDefault();
        setDrawerOpen(true);
      });
      document.documentElement.appendChild(edgeBtnEl);
      syncDrawerClasses();
    }
  }

  function ensureDrawerDOM() {
    ensureOverlayDOM();
    if (drawerEl && document.documentElement.contains(drawerEl)) return;

    drawerEl = document.createElement("aside");
    drawerEl.id = "agy-manga-safari-drawer";
    drawerEl.classList.add("agy-drawer-closed");

    resizerEl = document.createElement("div");
    resizerEl.id = "agy-manga-safari-resizer";
    resizerEl.title = "拖曳調整側邊欄寬度";
    bindDrawerResizer(resizerEl);

    iframeEl = document.createElement("iframe");
    iframeEl.id = "agy-manga-safari-iframe";
    iframeEl.src = ext.runtime.getURL("sidepanel.html?mode=drawer");
    iframeEl.allow = "clipboard-write";

    drawerEl.appendChild(resizerEl);
    drawerEl.appendChild(iframeEl);
    document.documentElement.appendChild(drawerEl);
    applyDrawerWidth(overlayState.drawerWidth);
    syncDrawerClasses();
  }

  const SKIP_PUSH_TAGS = new Set([
    "SCRIPT",
    "STYLE",
    "LINK",
    "META",
    "NOSCRIPT",
    "BR",
    "HR",
    "SPAN",
    "A",
    "STRONG",
    "EM",
    "SMALL",
    "RUBY",
    "RT",
    "RP",
    "PATH",
    "RECT",
    "CIRCLE",
    "G",
  ]);
  const MEDIA_TAGS = new Set(["IMG", "CANVAS", "VIDEO", "PICTURE", "SVG"]);

  function clearPushedMarkers() {
    document.querySelectorAll("[data-agy-pushed]").forEach((el) => {
      el.removeAttribute("data-agy-pushed");
      el.style.removeProperty("--agy-el-left");
    });
    document.querySelectorAll("[data-agy-zoomed]").forEach((el) => {
      el.style.zoom = "";
      el.removeAttribute("data-agy-zoomed");
    });
  }

  function dispatchSyntheticResize() {
    isSyntheticResize = true;
    try {
      window.dispatchEvent(new Event("resize"));
    } finally {
      isSyntheticResize = false;
    }
  }

  function scanAndPushElements(resetExisting = false) {
    if (!document.body) return false;
    if (resetExisting) {
      clearPushedMarkers();
    }

    const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
    const availW = Math.max(300, vw - overlayState.drawerWidth);
    let newlyTagged = false;

    const queue = [{ el: document.body, depth: 0 }];
    let visited = 0;

    while (queue.length > 0 && visited < 2200) {
      const { el, depth } = queue.shift();
      if (!el || !(el instanceof Element) || isOwnOverlayNode(el)) continue;

      const tag = el.tagName.toUpperCase();
      if (SKIP_PUSH_TAGS.has(tag)) continue;

      const st = window.getComputedStyle(el);
      if (st.display === "none") continue;
      visited += 1;

      if (el !== document.body && !el.hasAttribute("data-agy-pushed")) {
        const rect = el.getBoundingClientRect();
        if (rect.width > 0 && rect.height > 0) {
          const leftOffset = Math.max(0, Math.round(rect.left));
          if (st.position === "fixed") {
            const centerDist = Math.abs((rect.left + rect.right) * 0.5 - vw * 0.5);
            if (
              rect.left > 20 &&
              rect.width >= 180 &&
              rect.width <= vw * 1.05 &&
              centerDist < 32 &&
              st.transform &&
              st.transform !== "none"
            ) {
              el.setAttribute("data-agy-pushed", "fixed-center");
              newlyTagged = true;
            } else if (rect.right > availW + 5) {
              if (
                rect.left >= -8 &&
                rect.width <= vw * 1.08 &&
                rect.left < availW * 0.42 &&
                (rect.left <= 120 || rect.width >= availW * 0.55)
              ) {
                el.style.setProperty("--agy-el-left", `${leftOffset}px`);
                el.setAttribute("data-agy-pushed", "fixed-span");
                newlyTagged = true;
              } else if (rect.left >= availW * 0.42 && rect.width < vw * 0.55) {
                el.setAttribute("data-agy-pushed", "fixed-right");
                newlyTagged = true;
              }
            }
          } else if (
            !MEDIA_TAGS.has(tag) &&
            rect.left >= -8 &&
            rect.left < availW * 0.35 &&
            rect.right > availW + 6 &&
            rect.width <= vw * 1.08
          ) {
            el.style.setProperty("--agy-el-left", `${leftOffset}px`);
            el.setAttribute("data-agy-pushed", "flow-span");
            newlyTagged = true;
          }
        }
      }

      if (depth < 16 && !MEDIA_TAGS.has(tag)) {
        const children = el.children;
        for (let i = 0; i < children.length; i += 1) {
          queue.push({ el: children[i], depth: depth + 1 });
        }
      }
    }

    return newlyTagged;
  }

  function fitOverflowingMangaMedia() {
    if (!overlayState.drawerOpen || !overlayState.pushLayout || !document.body) return;
    const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
    const availW = Math.max(300, vw - overlayState.drawerWidth);

    document.querySelectorAll("canvas, img").forEach((el) => {
      if (isOwnOverlayNode(el)) return;
      if (el.hasAttribute("data-agy-zoomed") || el.hasAttribute("data-agy-pushed")) return;
      const st = window.getComputedStyle(el);
      if (st.display === "none" || st.visibility === "hidden") return;
      const rect = el.getBoundingClientRect();
      if (rect.width < 160 || rect.height < 120) return;
      if (rect.right <= availW + 6) return;

      const tag = el.tagName.toUpperCase();
      const inlineH = (el.style.height || "").trim();
      if (tag === "IMG" && (!inlineH || inlineH === "auto" || inlineH.endsWith("%"))) {
        el.setAttribute("data-agy-pushed", "media-fit");
      } else {
        const targetW = Math.max(240, availW - Math.max(0, rect.left) - 4);
        const scale = Math.min(1, targetW / Math.max(1, rect.width));
        if (scale < 0.992 && scale >= 0.4) {
          el.style.zoom = scale.toFixed(4);
          el.setAttribute("data-agy-zoomed", "1");
        }
      }
    });
  }

  function ensurePushMutationObserver(active) {
    if (!active) {
      if (pushMutationObserver) {
        pushMutationObserver.disconnect();
        pushMutationObserver = null;
      }
      if (pushMutationTimer) {
        clearTimeout(pushMutationTimer);
        pushMutationTimer = null;
      }
      return;
    }
    if (pushMutationObserver || !document.documentElement) return;
    pushMutationObserver = new MutationObserver((mutations) => {
      let relevant = false;
      for (const m of mutations) {
        if (m.target instanceof Element && !isOwnOverlayNode(m.target)) {
          relevant = true;
          break;
        }
      }
      if (!relevant) return;
      if (pushMutationTimer) clearTimeout(pushMutationTimer);
      pushMutationTimer = setTimeout(() => {
        if (!overlayState.drawerOpen || !overlayState.pushLayout) return;
        const added = scanAndPushElements(false);
        if (added) {
          dispatchSyntheticResize();
        }
        requestAnimationFrame(fitOverflowingMangaMedia);
      }, 140);
    });
    pushMutationObserver.observe(document.documentElement, {
      childList: true,
      subtree: true,
    });
  }

  function syncPushedPageLayout(forceFullRecalc = false) {
    const shouldPush = Boolean(overlayState.drawerOpen && overlayState.pushLayout);
    document.documentElement.style.setProperty("--agy-drawer-width", `${overlayState.drawerWidth}px`);

    if (!shouldPush) {
      document.documentElement.classList.remove("agy-safari-pushed");
      ensurePushMutationObserver(false);
      if (wasPagePushed) {
        wasPagePushed = false;
        clearPushedMarkers();
        dispatchSyntheticResize();
        if (activeOverlayAnchor) {
          clearOverlay();
        }
      }
      return;
    }

    const stateChanged = !wasPagePushed || forceFullRecalc;
    wasPagePushed = true;
    document.documentElement.classList.add("agy-safari-pushed");
    scanAndPushElements(stateChanged);

    if (stateChanged) {
      dispatchSyntheticResize();
      requestAnimationFrame(() => {
        scanAndPushElements(false);
        fitOverflowingMangaMedia();
      });
      if (activeOverlayAnchor) {
        clearOverlay();
        if (overlayState.autoFollow) {
          scheduleAutoSettle(false);
        }
      }
    }
    ensurePushMutationObserver(true);
  }

  function applyDrawerWidth(px, recalculatePush = false) {
    const maxAllowed = Math.max(340, Math.min(620, (window.innerWidth || 1280) - 340));
    const clamped = Math.max(310, Math.min(maxAllowed, Math.round(px)));
    overlayState.drawerWidth = clamped;
    document.documentElement.style.setProperty("--agy-drawer-width", `${clamped}px`);
    if (recalculatePush && overlayState.drawerOpen && overlayState.pushLayout) {
      syncPushedPageLayout(true);
    }
  }

  function syncDrawerClasses(forceFullRecalc = false) {
    if (drawerEl) {
      drawerEl.classList.toggle("agy-drawer-closed", !overlayState.drawerOpen);
    }
    if (edgeBtnEl) {
      edgeBtnEl.classList.toggle("agy-edge-hidden", overlayState.drawerOpen);
    }
    syncPushedPageLayout(forceFullRecalc);
  }

  function setDrawerOpen(open) {
    if (open) {
      ensureDrawerDOM();
    }
    const changed = overlayState.drawerOpen !== Boolean(open);
    overlayState.drawerOpen = Boolean(open);
    syncDrawerClasses(changed);
    postToDrawer({ type: "DRAWER_VISIBILITY_CHANGED", open: overlayState.drawerOpen });
    try {
      ext.storage?.local?.set({ safariDrawerOpen: overlayState.drawerOpen });
    } catch {
      // ignore
    }
  }

  function toggleDrawer() {
    setDrawerOpen(!overlayState.drawerOpen);
  }

  function bindDrawerResizer(handle) {
    let dragging = false;
    const onMove = (e) => {
      if (!dragging) return;
      const newWidth = window.innerWidth - e.clientX;
      applyDrawerWidth(newWidth, false);
    };
    const onUp = () => {
      if (!dragging) return;
      dragging = false;
      handle.classList.remove("agy-dragging");
      if (iframeEl) iframeEl.style.pointerEvents = "";
      window.removeEventListener("mousemove", onMove, true);
      window.removeEventListener("mouseup", onUp, true);
      applyDrawerWidth(overlayState.drawerWidth, true);
      try {
        ext.storage?.local?.set({ safariDrawerWidth: overlayState.drawerWidth });
      } catch {
        // ignore
      }
    };
    handle.addEventListener("mousedown", (e) => {
      e.preventDefault();
      e.stopPropagation();
      dragging = true;
      handle.classList.add("agy-dragging");
      if (iframeEl) iframeEl.style.pointerEvents = "none";
      window.addEventListener("mousemove", onMove, true);
      window.addEventListener("mouseup", onUp, true);
    });
  }

  function postToDrawer(payload) {
    if (iframeEl && iframeEl.contentWindow) {
      iframeEl.contentWindow.postMessage({ __agyMangaToDrawer: true, payload }, "*");
    }
  }

  function notifyCompanionUI(payload) {
    if (overlayState.drawerOpen) {
      postToDrawer(payload);
    }
    try {
      ext.runtime.sendMessage(payload).catch(() => {});
    } catch {
      // ignore
    }
  }

  // ---- Scroll-Anchor & Reference Element Displacement Engine ----

  function isOwnOverlayNode(el) {
    if (!el || !(el instanceof Element)) return true;
    return Boolean(
      el.closest("#agy-manga-overlay-root") ||
        el.closest("#agy-manga-safari-drawer") ||
        el.closest("#agy-safari-edge-toggle")
    );
  }

  function pickReferenceElement(vw, vh) {
    const usableRightRatio = overlayState.drawerOpen
      ? Math.max(0.38, (vw - overlayState.drawerWidth - 24) / Math.max(1, vw))
      : 0.78;
    const midX = usableRightRatio * 0.52;
    const samplePoints = [
      [midX, 0.5],
      [midX, 0.34],
      [midX, 0.66],
      [Math.max(0.15, midX * 0.68), 0.5],
      [Math.min(usableRightRatio, midX * 1.32), 0.5],
    ];

    let fallbackCandidate = null;

    for (const [rx, ry] of samplePoints) {
      const px = Math.round(vw * rx);
      const py = Math.round(vh * ry);
      let hits = [];
      try {
        hits = document.elementsFromPoint(px, py) || [];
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

        // Skip stationary 100vh outer scroll wrappers so we lock onto the moving inner content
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
      ts: performance.now(),
    };

    anchorsBySeq.set(seq, anchor);
    if (anchorsBySeq.size > 14) {
      const oldestKey = anchorsBySeq.keys().next().value;
      anchorsBySeq.delete(oldestKey);
    }
    return anchor;
  }

  function getAnchorDelta(anchor) {
    if (!anchor) {
      return { dx: 0, dy: 0, offscreen: false };
    }
    if (anchor.url !== location.href) {
      return { dx: 0, dy: anchor.vh * 2, offscreen: true };
    }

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
        // Virtualized reader unmounted the manga panel after scrolling far away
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
    const vw = window.innerWidth || 1280;
    const vh = window.innerHeight || 800;
    const ref = pickReferenceElement(vw, vh);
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
        // User already fast-scrolled completely past this captured frame; refuse to paint stale coordinates!
        return { rendered: false, staleSkipped: true, dy: check.dy };
      }
    }

    svgEl.innerHTML = "";
    pinsEl.innerHTML = "";
    overlayState.lockedBubbleId = null;
    activeOverlayAnchor = matchedAnchor || snapshotCaptureAnchor();
    syncStageTransformNow();

    if (!analysis) {
      return { rendered: true, staleSkipped: false, dy: 0 };
    }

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
        notifyCompanionUI({ type: "PAGE_BUBBLE_HOVER", bubbleId: bubble.id });
      });
      rect.addEventListener("mouseleave", () => {
        restoreHighlight();
        notifyCompanionUI({ type: "PAGE_BUBBLE_LEAVE" });
      });
      rect.addEventListener("click", (e) => {
        e.stopPropagation();
        e.preventDefault();
        highlightLocalBubble(bubble.id, true);
        notifyCompanionUI({ type: "PAGE_BUBBLE_CLICK", bubbleId: bubble.id });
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
        notifyCompanionUI({ type: "PAGE_BUBBLE_HOVER", bubbleId: bubble.id });
      });
      pin.addEventListener("mouseleave", () => {
        restoreHighlight();
        notifyCompanionUI({ type: "PAGE_BUBBLE_LEAVE" });
      });
      pin.addEventListener("click", (e) => {
        e.stopPropagation();
        e.preventDefault();
        highlightLocalBubble(bubble.id, true);
        notifyCompanionUI({ type: "PAGE_BUBBLE_CLICK", bubbleId: bubble.id });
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

  function handleOverlayCommand(msg) {
    if (!msg || !msg.type) return null;
    if (msg.type === "RENDER_OVERLAY") {
      return renderAnalysisOverlay(msg.analysis, msg.anchorSeq ?? null);
    } else if (msg.type === "CLEAR_OVERLAY") {
      clearOverlay();
    } else if (msg.type === "HIGHLIGHT_BUBBLE") {
      if (msg.bubbleId === null || msg.bubbleId === undefined) {
        restoreHighlight();
      } else {
        highlightLocalBubble(msg.bubbleId, Boolean(msg.lock));
      }
    } else if (msg.type === "HIGHLIGHT_SFX") {
      highlightLocalSfx(msg.sfxIdx);
    } else if (msg.type === "UPDATE_OVERLAY_OPTIONS") {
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
      if (typeof msg.pushLayout === "boolean") {
        const changed = overlayState.pushLayout !== msg.pushLayout;
        overlayState.pushLayout = msg.pushLayout;
        syncDrawerClasses(changed);
      }
    } else if (msg.type === "CLOSE_DRAWER") {
      setDrawerOpen(false);
    } else if (msg.type === "QUERY_DRAWER_STATE") {
      postToDrawer({ type: "DRAWER_VISIBILITY_CHANGED", open: overlayState.drawerOpen });
    }
    return { ok: true };
  }

  // ---- Zero-Velocity Safari Momentum Settle Detector ----

  function verifyZeroVelocityAndEmit() {
    if (!overlayState.autoFollow) return;
    const elapsed = performance.now() - lastMotionTs;
    if (elapsed < overlayState.settleMs - 25) {
      const remain = Math.max(60, overlayState.settleMs - elapsed);
      overlayState.settleTimer = setTimeout(verifyZeroVelocityAndEmit, remain);
      return;
    }

    const sig0 = readMotionSignature();
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        const sig1 = readMotionSignature();
        if (Math.abs(sig1 - sig0) > 0.6) {
          // Safari inertial momentum / rubber-band is STILL moving — wait until velocity reaches 0!
          lastMotionTs = performance.now();
          overlayState.settleTimer = setTimeout(verifyZeroVelocityAndEmit, 180);
          return;
        }

        // Skip redundant recapture if existing overlay is already aligned within a tiny <48px micro-nudge
        if (activeOverlayAnchor && activeOverlayAnchor.pageEpoch === pageTurnEpoch) {
          const d = getAnchorDelta(activeOverlayAnchor);
          if (!d.offscreen && Math.hypot(d.dx, d.dy) < 48) {
            return;
          }
        }

        notifyCompanionUI({ type: "CONTENT_AUTO_SETTLED" });
      });
    });
  }

  function scheduleAutoSettle(notifyScrolling = false) {
    if (!overlayState.autoFollow) return;
    lastMotionTs = performance.now();
    if (notifyScrolling) {
      notifyCompanionUI({ type: "CONTENT_SCROLLING_ACTIVE" });
    }
    if (overlayState.settleTimer) clearTimeout(overlayState.settleTimer);
    overlayState.settleTimer = setTimeout(verifyZeroVelocityAndEmit, overlayState.settleMs);
  }

  // Detect scrolling on window OR inner SMARTOON scrollable containers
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

  window.addEventListener(
    "resize",
    () => {
      if (isSyntheticResize) return;
      requestStageSync();
      if (overlayState.drawerOpen && overlayState.pushLayout) {
        syncPushedPageLayout(true);
      }
    },
    { passive: true }
  );

  // Detect paged manga Canvas viewer turns
  window.addEventListener(
    "mouseup",
    (e) => {
      if (e.target instanceof Element && isOwnOverlayNode(e.target)) {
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

  // Built-in Option+S / Option+M / Option+H shortcuts
  window.addEventListener(
    "keydown",
    (e) => {
      if (!e.altKey || e.metaKey || e.ctrlKey) return;
      const tag = (document.activeElement?.tagName || "").toUpperCase();
      if (tag === "INPUT" || tag === "TEXTAREA" || document.activeElement?.isContentEditable) return;

      if (e.code === "KeyS") {
        e.preventDefault();
        toggleDrawer();
      } else if (e.code === "KeyM") {
        e.preventDefault();
        if (!overlayState.drawerOpen) setDrawerOpen(true);
        notifyCompanionUI({ type: "SHORTCUT_CAPTURE_NOW" });
      } else if (e.code === "KeyH") {
        e.preventDefault();
        notifyCompanionUI({ type: "SHORTCUT_TOGGLE_OVERLAY" });
      }
    },
    true
  );

  // Listen to instant postMessage from the embedded Safari drawer iframe
  window.addEventListener("message", (event) => {
    if (!iframeEl || event.source !== iframeEl.contentWindow) return;
    const data = event.data;
    if (!data || typeof data !== "object") return;

    if (data.__agyMangaFromDrawer && data.payload) {
      const result = handleOverlayCommand(data.payload);
      if (data.replyId) {
        iframeEl?.contentWindow?.postMessage(
          { __agyDrawerCmdReplyId: data.replyId, result },
          "*"
        );
      }
      return;
    }

    if (data.__agyBridgeReqId && data.msg) {
      const reqId = data.__agyBridgeReqId;
      ext.runtime
        .sendMessage(data.msg)
        .then((response) => {
          iframeEl?.contentWindow?.postMessage(
            { __agyBridgeResId: reqId, ok: true, response },
            "*"
          );
        })
        .catch((err) => {
          iframeEl?.contentWindow?.postMessage(
            { __agyBridgeResId: reqId, ok: false, error: err?.message || String(err) },
            "*"
          );
        });
    }
  });

  // Listen to messages from background.js
  ext.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
    if (!msg || !msg.type) return false;

    if (msg.type === "PING_OVERLAY") {
      ensureOverlayDOM();
      sendResponse({ ready: true, drawerOpen: overlayState.drawerOpen });
      return false;
    }

    if (msg.type === "TOGGLE_SAFARI_SIDEBAR") {
      toggleDrawer();
      sendResponse({ ok: true, drawerOpen: overlayState.drawerOpen });
      return false;
    }

    if (msg.type === "SET_SAFARI_SIDEBAR") {
      setDrawerOpen(Boolean(msg.open));
      sendResponse({ ok: true, drawerOpen: overlayState.drawerOpen });
      return false;
    }

    if (msg.type === "RELAY_TO_DRAWER" && msg.payload) {
      postToDrawer(msg.payload);
      sendResponse({ ok: true });
      return false;
    }

    if (msg.type === "PREPARE_FOR_CAPTURE") {
      ensureOverlayDOM();
      const seq = ++anchorSeqCounter;
      rootEl.classList.add("agy-capturing");
      if (drawerEl) drawerEl.classList.add("agy-capturing");
      if (edgeBtnEl) edgeBtnEl.classList.add("agy-capturing");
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
      if (drawerEl) drawerEl.classList.remove("agy-capturing");
      if (edgeBtnEl) edgeBtnEl.classList.remove("agy-capturing");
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

    const res = handleOverlayCommand(msg);
    sendResponse(res || { ok: true });
    return false;
  });

  ensureOverlayDOM();

  // Restore saved drawer width & open state on lulumiru.com
  try {
    ext.storage?.local
      ?.get(["safariDrawerWidth", "safariDrawerOpen", "safariPushLayoutV2"])
      .then((stored) => {
        if (stored?.safariDrawerWidth) {
          applyDrawerWidth(Number(stored.safariDrawerWidth), false);
        }
        if (typeof stored?.safariPushLayoutV2 === "boolean") {
          overlayState.pushLayout = stored.safariPushLayoutV2;
        } else {
          overlayState.pushLayout = true;
        }
        if (stored?.safariDrawerOpen && location.hostname.includes("lulumiru.com")) {
          setDrawerOpen(true);
        }
      })
      .catch(() => {});
  } catch {
    // ignore
  }
}
