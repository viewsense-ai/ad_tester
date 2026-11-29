/* global sharedCandidates, sharedState, sharedFrameContent, sharedFrameVisible, sharedDiscovery, sharedDocument */
// The build script inserts the existing backend detector functions above this code.
(() => {
  const childFrames = new Map();
  window.addEventListener("message", event => {
    if (!event.isTrusted || event.data?.type !== "viewsense-frame-map") return;
    const frame = Array.from(document.querySelectorAll("iframe,frame")).find(node => node.contentWindow === event.source);
    if (frame) childFrames.set(frame, event.data);
  });

  function frames() {
    return Array.from(document.querySelectorAll("iframe,frame")).slice(0, 40).map(element => {
      const identity = childFrames.get(element);
      const box = element.getBoundingClientRect();
      return {frame_id: identity?.frame_id, document_id: identity?.document_id,
        visible: sharedFrameVisible(element), box: {x: box.x, y: box.y, width: box.width, height: box.height}};
    });
  }

  function describe(ids, pair) {
    return sharedCandidates(ids).map((candidate, index) => {
      const state = sharedState(candidate.element, {...ids, method: candidate.method});
      const children = Array.from(candidate.element.querySelectorAll("iframe,frame")).map(element => {
        const identity = childFrames.get(element);
        return {frame_id: identity?.frame_id, document_id: identity?.document_id, visible: sharedFrameVisible(element)};
      });
      return {pair, index, method: candidate.method, state, children};
    });
  }

  function page(candidates) {
    return {url: location.href, viewport: {width: innerWidth, height: innerHeight}, scroll_y: scrollY,
      document: sharedDocument(), media_loaded: sharedFrameContent(), candidates, frames: frames()};
  }

  window.__viewSenseExtension = {
    inspect(ids) { return page(describe(ids, 0)); },
    // One injection per frame inspects every pending pair; `pair` indexes idsList and
    // `index` stays the position within that pair's own candidates, as scroll() expects.
    inspectMany(idsList) {
      return page((Array.isArray(idsList) ? idsList : []).slice(0, 40).flatMap((ids, pair) => describe(ids, pair)));
    },
    scroll(ids, index) {
      const candidate = sharedCandidates(ids)[index];
      if (candidate) candidate.element.scrollIntoView({block: "center", inline: "center", behavior: "instant"});
    },
    scrollFrame(frameId) {
      for (const [frame, identity] of childFrames) {
        if (identity.frame_id === frameId) frame.scrollIntoView({block: "center", behavior: "instant"});
      }
    },
    links() { return sharedDiscovery().slice(0, 300); },
    advance() { window.scrollBy({top: Math.round(innerHeight * 0.65), behavior: "instant"}); }
  };
})();
