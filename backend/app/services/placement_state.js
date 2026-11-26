/* eslint-disable @typescript-eslint/no-unused-expressions */
// Read-only function evaluated by Playwright from Python.
(element, { publisherId, slotId, method }) => {
  if (!element.isConnected) return { identity: false };
  let requestUid = "";
  if (method === "viewsense_v5_slot_registry") {
    const sdk = window.AdServe;
    const tags = Array.from(document.querySelectorAll("script[data-pub-id][data-slotid]"));
    const tag = tags.some(tag => tag.getAttribute("data-pub-id") === publisherId &&
      tag.getAttribute("data-slotid") === slotId && /viewsense/i.test(tag.src));
    const slot = sdk && sdk._state && sdk._state.slots.get(slotId);
    if (!tag || !slot || !slot.loaded || !slot.requestUid || slot.container !== element ||
        String(slot.slotId) !== slotId || String(sdk._state.config.publisherId) !== publisherId) return { identity: false };
    requestUid = String(slot.requestUid);
  } else if (method === "viewsense_v5_claimed_wrapper_and_slot_badge") {
    const sdk = window.AdServe;
    const tag = element.nextElementSibling;
    const badge = Array.from(element.children).some(child =>
      child.classList.contains("adserve-badge") && child.getAttribute("data-slot") === slotId);
    const iframe = Array.from(element.children).some(child => child.tagName === "IFRAME" && child.title === "Advertisement");
    if (!sdk || !/^5\./.test(sdk.version || "") || !tag || tag.tagName !== "SCRIPT" ||
        !/viewsense/i.test(tag.src) || tag.getAttribute("data-pub-id") !== publisherId ||
        tag.getAttribute("data-slotid") !== slotId || tag.getAttribute("data-adserve-rendered") !== "1" ||
        !element.classList.contains("adserve-slot") || !badge || !iframe) return {identity: false};
  } else if (element.getAttribute("data-pub-id") !== publisherId || element.getAttribute("data-slotid") !== slotId) {
    return { identity: false };
  }

  function visible(node) {
    const box = node.getBoundingClientRect();
    if (box.width < 8 || box.height < 8) return { visible: false };
    let left = Math.max(0, box.left), top = Math.max(0, box.top);
    let right = Math.min(innerWidth, box.right), bottom = Math.min(innerHeight, box.bottom);
    let opacity = 1;
    for (let parent = node; parent; parent = parent.parentElement) {
      const style = getComputedStyle(parent);
      opacity *= Number(style.opacity);
      if (style.display === "none" || style.visibility !== "visible" || opacity < 0.1) return { visible: false };
      if (parent !== node && /(hidden|clip|scroll|auto)/.test(style.overflow + style.overflowX + style.overflowY)) {
        const clip = parent.getBoundingClientRect();
        left = Math.max(left, clip.left); top = Math.max(top, clip.top);
        right = Math.min(right, clip.right); bottom = Math.min(bottom, clip.bottom);
      }
    }
    const fraction = Math.max(0, right - left) * Math.max(0, bottom - top) / (box.width * box.height);
    if (fraction < 0.9) return { visible: false, obstructed: true };
    const points = [[0.5, 0.5], [0.2, 0.2], [0.8, 0.2], [0.2, 0.8], [0.8, 0.8]];
    const clear = points.filter(([x, y]) => {
      const hit = document.elementFromPoint(left + (right - left) * x, top + (bottom - top) * y);
      return hit && (hit === node || node.contains(hit));
    }).length;
    return { visible: clear >= 4, obstructed: clear < 4,
      box: { x: box.x, y: box.y, width: box.width, height: box.height } };
  }

  const state = visible(element);
  const media = Array.from(element.querySelectorAll("img,video,svg,canvas")).slice(0, 40);
  if (element.matches("img,video,svg,canvas")) media.unshift(element);
  let loaded = false;
  const sources = [];
  for (const node of media) {
    // A disclosure logo is not the creative and must not verify an empty iframe.
    if (node.closest(".adserve-badge") || !visible(node).visible) continue;
    if (node.tagName === "IMG" && node.complete && node.naturalWidth >= 8 && node.naturalHeight >= 8) {
      loaded = true; sources.push(node.currentSrc);
    }
    if (node.tagName === "VIDEO" && node.readyState >= 2 && node.videoWidth >= 8) {
      loaded = true; sources.push(node.currentSrc);
    }
    if (node.tagName.toLowerCase() === "svg" && node.querySelector("path,rect,circle,text,image")) loaded = true;
    if (node.tagName === "CANVAS") {
      try {
        const ctx = node.getContext("2d");
        if (ctx) {
          const pixels = ctx.getImageData(0, 0, Math.min(node.width, 64), Math.min(node.height, 64)).data;
          for (let i = 3; i < pixels.length; i += 4) if (pixels[i]) { loaded = true; break; }
        }
      } catch { /* A tainted or WebGL canvas remains unverified. */ }
    }
  }
  return { identity: true, visible: state.visible, obstructed: !!state.obstructed,
    media: loaded, signature: requestUid + "|" + sources.join("|"), box: state.box };
}
