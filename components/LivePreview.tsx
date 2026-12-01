import { backendUrl } from "@/lib/screenshotApi";

export type PreviewFrame = { data: string; url: string };

export type PreviewView = {
  // idle: nothing to show. live: a Playwright search is streaming. paused: one website's search
  // finished but the stream is still open (batch runs continue with the next website). ended: stream closed, last frame kept.
  phase: "idle" | "live" | "paused" | "ended";
  frame: PreviewFrame | null;
  message: string;
  // Website being searched during a batch run, shown in the caption while live.
  site?: string;
};

export const IDLE_PREVIEW: PreviewView = { phase: "idle", frame: null, message: "" };

// 16 random bytes as 32 lowercase hex characters.
export function createPreviewId(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
}

type PreviewEvent =
  | { type: "frame"; data: string; url?: string }
  | { type: "status"; message: string }
  | { type: "done" };

export function openPreviewStream(
  previewId: string,
  handlers: {
    onFrame: (frame: PreviewFrame) => void;
    onStatus: (message: string) => void;
    onDone: () => void;
    onError: () => void;
  },
): EventSource {
  const source = new EventSource(`${backendUrl.replace(/\/$/, "")}/api/previews/${previewId}/stream`);

  source.onmessage = (event: MessageEvent<string>) => {
    let parsed: PreviewEvent | null = null;
    try {
      parsed = JSON.parse(event.data) as PreviewEvent | null;
    } catch {
      return;
    }
    if (!parsed) return;
    if (parsed.type === "frame" && typeof parsed.data === "string") {
      handlers.onFrame({ data: parsed.data, url: typeof parsed.url === "string" ? parsed.url : "" });
    } else if (parsed.type === "status" && typeof parsed.message === "string") {
      handlers.onStatus(parsed.message);
    } else if (parsed.type === "done") {
      handlers.onDone();
    }
  };

  source.onerror = () => handlers.onError();
  return source;
}

const IDLE_TEXT = "Live preview appears here while a Playwright search runs.";

export default function LivePreview({ view }: { view: PreviewView }) {
  const { phase, frame, message } = view;
  const live = phase === "live";
  const caption = live ? message || view.site || frame?.url || "" : "Last frame";

  return (
    <section className="live-preview" role="region" aria-label="Live preview">
      <div className="live-preview-header">
        <span className="live-preview-title">Live preview</span>
        {live && <span className="live-preview-live"><span className="live-preview-dot" aria-hidden="true" />LIVE</span>}
      </div>
      <div className="live-preview-screen">
        {frame ? (
          // eslint-disable-next-line @next/next/no-img-element -- base64 frames from the live stream, not static assets
          <img src={`data:image/jpeg;base64,${frame.data}`} alt="Live view of the page being searched" />
        ) : (
          <p className="live-preview-empty">{live ? message || "Starting the Playwright browser..." : IDLE_TEXT}</p>
        )}
      </div>
      {frame && (
        <p className="live-preview-caption" title={frame.url}>{caption}</p>
      )}
    </section>
  );
}
