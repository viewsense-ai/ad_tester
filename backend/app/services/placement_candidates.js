/* eslint-disable @typescript-eslint/no-unused-expressions */
// Read-only function evaluated by Playwright from Python.
({ publisherId, slotId }) => {
  const exact = (element) => element.getAttribute("data-pub-id") === publisherId &&
    element.getAttribute("data-slotid") === slotId;
  const tags = Array.from(document.querySelectorAll("script[data-pub-id][data-slotid]"))
    .filter(element => exact(element) && /viewsense/i.test(element.src));
  const result = [];
  const seen = new Set();

  // The inspected v5 loader exposes the actual container through its slot registry.
  // No sibling position, banner size, or generic ad class is used as identity proof.
  const sdk = window.AdServe;
  if (tags.length && sdk && /^5\./.test(sdk.version || "") && sdk._state &&
      String(sdk._state.config.publisherId) === publisherId) {
    const slot = sdk._state.slots.get(slotId);
    if (slot && String(slot.slotId) === slotId && slot.loaded && slot.requestUid &&
        slot.container instanceof Element && slot.container.isConnected) {
      result.push({ element: slot.container, method: "viewsense_v5_slot_registry", requestUid: String(slot.requestUid) });
      seen.add(slot.container);
    }
  }

  // The inspected v5 loader inserts this wrapper before the claimed tag and puts
  // the exact slot ID on its direct disclosure badge. This survives a later loader
  // replacing window.AdServe. Adjacency alone is never accepted as proof.
  if (sdk && /^5\./.test(sdk.version || "")) {
    for (const tag of tags) {
      const wrapper = tag.previousElementSibling;
      if (tag.getAttribute("data-adserve-rendered") !== "1" || !wrapper ||
          !wrapper.classList.contains("adserve-slot") || seen.has(wrapper)) continue;
      const badge = Array.from(wrapper.children).some(child =>
        child.classList.contains("adserve-badge") && child.getAttribute("data-slot") === slotId);
      const iframe = Array.from(wrapper.children).some(child => child.tagName === "IFRAME" && child.title === "Advertisement");
      if (badge && iframe) {
        result.push({element: wrapper, method: "viewsense_v5_claimed_wrapper_and_slot_badge", requestUid: ""});
        seen.add(wrapper);
      }
    }
  }
  // Generic support requires the rendered wrapper itself to carry both exact IDs.
  // Python additionally requires a successful same-frame ViewSense request for both IDs.
  for (const element of document.querySelectorAll("[data-pub-id][data-slotid]")) {
    if (result.length >= 20) break;
    if (!["SCRIPT", "HTML", "BODY"].includes(element.tagName) && exact(element) && !seen.has(element)) {
      result.push({ element, method: "exact_attributes_on_rendered_wrapper", requestUid: "" });
      seen.add(element);
    }
  }
  return result;
}
