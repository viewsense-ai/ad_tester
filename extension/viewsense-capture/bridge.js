/* global chrome */
// Only the local project's Site Checks screen can start a capture.
if (["http://localhost:3000", "http://127.0.0.1:3000"].includes(location.origin) && location.pathname === "/sites") {
  window.addEventListener("message", async (event) => {
    const message = event.data;
    if (event.source !== window || event.origin !== location.origin || message?.channel !== "viewsense-app") return;
    if (!["ping", "start"].includes(message.action) || typeof message.id !== "string") return;
    try {
      const result = await chrome.runtime.sendMessage({action: message.action, job: message.job});
      window.postMessage({channel: "viewsense-extension", id: message.id, ...result}, location.origin);
    } catch {
      window.postMessage({channel: "viewsense-extension", id: message.id, ok: false,
        error: "Reload the extension and refresh this page."}, location.origin);
    }
  });
}
