// The content-script bridge avoids asking users to copy an extension ID.
export function contactCaptureExtension(action: "ping" | "start", job?: { id: string; token: string }): Promise<{ recording_supported?: boolean; automatic_recording?: boolean; recording_duration_seconds?: number; multi_target?: boolean }> {
  return new Promise((resolve, reject) => {
    const id = crypto.randomUUID();
    const message = {channel: "viewsense-app", id, action, job};
    // Retry only the readiness probe while Chrome starts its content script/worker.
    // A capture start is always sent once, so this cannot create duplicate searches.
    const readiness = action === "ping" ? window.setInterval(() => window.postMessage(message, location.origin), 1000) : undefined;
    const timer = window.setTimeout(() => {
      window.clearInterval(readiness);
      window.removeEventListener("message", receive);
      reject(new Error("Install or reload the ViewSense Capture Fallback extension, refresh this page, and try again."));
    }, action === "ping" ? 8000 : 4000);

    function receive(event: MessageEvent) {
      if (event.source !== window || event.origin !== location.origin ||
          event.data?.channel !== "viewsense-extension" || event.data.id !== id) return;
      window.clearTimeout(timer);
      window.clearInterval(readiness);
      window.removeEventListener("message", receive);
      if (event.data.ok) resolve({ recording_supported: event.data.recording_supported === true, automatic_recording: event.data.automatic_recording === true, recording_duration_seconds: event.data.recording_duration_seconds, multi_target: event.data.multi_target === true });
      else reject(new Error(event.data.error || "The extension could not start."));
    }

    window.addEventListener("message", receive);
    window.postMessage(message, location.origin);
  });
}
