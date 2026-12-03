"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { createExtensionSearch, findAndCaptureAd, getExtensionSearch, type AdSearchRequest, type AdSearchResult } from "@/lib/screenshotApi";
import LivePreview, { IDLE_PREVIEW, createPreviewId, openPreviewStream, type PreviewView } from "@/components/LivePreview";
import { contactCaptureExtension } from "@/lib/extensionCapture";
import { SpreadsheetResults, SpreadsheetUpload } from "@/components/SpreadsheetCapture";
import CaptureIcon from "@/components/CaptureIcon";
import CaptureResult from "@/components/CaptureResult";
import { useSpreadsheetCapture } from "@/lib/useSpreadsheetCapture";

// Letters, digits, dot, hyphen or underscore; 1 to 64 characters.
const KEYWORD_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

const methods = [
  {value: "playwright", label: "Search with Playwright"},
  {value: "extension", label: "Search with Chrome Extension"},
] as const;
export default function SiteChecker() {
  const [url, setUrl] = useState("");
  const [publisherId, setPublisherId] = useState("");
  const [slotId, setSlotId] = useState("");
  const [keyword, setKeyword] = useState("");
  const [running, setRunning] = useState(false);
  const [extensionRunning, setExtensionRunning] = useState(false);
  const [captureScreenshot, setCaptureScreenshot] = useState(true);
  const [captureRecording, setCaptureRecording] = useState(false);
  // Verification checks default to on and are not persisted; turning one off relaxes that check.
  const [verifyIdentity, setVerifyIdentity] = useState(true);
  const [verifyVisibility, setVerifyVisibility] = useState(true);
  const [verifyCreative, setVerifyCreative] = useState(true);
  const spreadsheet = useSpreadsheetCapture(running || extensionRunning);
  const batchRunning = spreadsheet.busy;
  const [extensionMessage, setExtensionMessage] = useState("");
  const [activeMethod, setActiveMethod] = useState<string | null>(null);
  const [result, setResult] = useState<AdSearchResult | null>(null);
  const [error, setError] = useState("");
  const submitting = useRef(false);
  const [preview, setPreview] = useState<PreviewView>(IDLE_PREVIEW);
  const previewSource = useRef<EventSource | null>(null);
  const inputClass = "capture-input";

  // Closes the live preview stream, if one is open, and keeps the last frame visible.
  function endPreview() {
    previewSource.current?.close();
    previewSource.current = null;
    setPreview(current => current.phase === "live" || current.phase === "paused"
      ? { ...current, phase: current.frame ? "ended" : "idle", message: "", site: undefined }
      : current);
  }

  function resetPreview() {
    previewSource.current?.close();
    previewSource.current = null;
    setPreview(IDLE_PREVIEW);
  }

  function startPreview(previewId: string) {
    previewSource.current?.close();
    // The stream opens before the search request so no early frames are missed.
    const source = openPreviewStream(previewId, {
      onFrame: frame => {
        if (previewSource.current !== source) return;
        setPreview(current => ({ ...current, phase: "live", frame, message: "" }));
      },
      onStatus: message => {
        if (previewSource.current !== source) return;
        setPreview(current => ({ ...current, phase: "live", message }));
      },
      // A done event ends one website's search only. The stream stays open: batch runs send
      // more websites over it, and the caller closes it when the whole run finishes.
      onDone: () => {
        if (previewSource.current !== source) return;
        setPreview(current => current.frame && current.phase === "live"
          ? { ...current, phase: "paused", message: "" }
          : current);
      },
      // Errors are silent: the search itself still runs and the last frame stays visible.
      onError: () => {
        if (previewSource.current !== source) return;
        endPreview();
      },
    });
    previewSource.current = source;
    setPreview({ phase: "live", frame: null, message: "Starting the Playwright browser..." });
  }

  useEffect(() => () => {
    previewSource.current?.close();
    previewSource.current = null;
  }, []);

  async function extensionCapture(input: AdSearchRequest) {
    setExtensionMessage("Connecting to the Chrome extension...");
    const extension = await contactCaptureExtension("ping");
    if (input.capture_recording && (!extension.automatic_recording || extension.recording_duration_seconds !== 8)) {
      throw new Error("Reload the ViewSense extension in chrome://extensions, and refresh this page to enable eight-second MP4 recording.");
    }
    const ticket = await createExtensionSearch(input);
    await contactCaptureExtension("start", ticket);
    for (let poll = 0; poll < 200; poll++) {
      const status = await getExtensionSearch(ticket);
      setExtensionMessage(status.message);
      if (status.state === "completed" && status.result) {
        setResult(status.result);
        return;
      }
      await new Promise(resolve => window.setTimeout(resolve, 1000));
    }
    throw new Error("The extension search timed out. Check its publisher tab before running another capture.");
  }

  async function capture(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting.current || batchRunning) return;
    const selected = (event.nativeEvent as SubmitEvent).submitter?.getAttribute("value") || "playwright";
    const method = selected === "extension" ? "extension" : "playwright";
    if (!captureScreenshot && !captureRecording) return;
    const options = {
      capture_screenshot: captureScreenshot,
      capture_recording: captureRecording,
      verify_identity: verifyIdentity,
      verify_visibility: verifyVisibility,
      verify_creative: verifyCreative,
    };
    resetPreview();

    if (spreadsheet.batch) {
      setError("");
      setResult(null);
      setActiveMethod(method);
      // Playwright batches share one preview stream for the whole run; extension batches get none.
      await spreadsheet.run(method, options, {
        start: () => {
          const previewId = createPreviewId();
          startPreview(previewId);
          return previewId;
        },
        site: siteUrl => setPreview(current => ({ ...current, site: siteUrl })),
        stop: endPreview,
      });
      return;
    }

    const publisher = publisherId.trim();
    const slot = slotId.trim();
    const searchKeyword = keyword.trim();
    const idsProvided = publisher !== "" || slot !== "";
    const placementMode = publisher !== "" && slot !== "";
    if (idsProvided && !placementMode) {
      setError("Enter both Publisher ID and Slot ID, or leave both blank to capture the URL only.");
      return;
    }
    if (placementMode && (!/^\d{1,32}$/.test(publisher) || !/^\d{1,32}$/.test(slot))) {
      setError("Publisher ID and Slot ID must each contain 1 to 32 digits.");
      return;
    }
    if (method === "extension" && !placementMode) {
      setError("Chrome extension search needs a Publisher ID and Slot ID.");
      return;
    }
    if (searchKeyword !== "" && !KEYWORD_PATTERN.test(searchKeyword)) {
      setError("Search keyword must be 1 to 64 letters, digits, dots, hyphens or underscores, starting with a letter or digit.");
      return;
    }

    try {
      const website = new URL(url.trim());
      if (!["http:", "https:"].includes(website.protocol) || website.username || website.password) {
        throw new Error("Invalid website URL");
      }
    } catch {
      setError("Enter an absolute http:// or https:// website URL without credentials.");
      return;
    }

    submitting.current = true;
    setActiveMethod(method);
    setRunning(method !== "extension");
    setExtensionRunning(method === "extension");
    setError("");
    setExtensionMessage("");
    setResult(null);

    try {
      // URL-only mode sends no publisher, slot or keyword fields.
      const input: AdSearchRequest = {url: url.trim(), ...options};
      if (placementMode) {
        input.publisher_id = publisher;
        input.slot_id = slot;
        // The extension flow does not take a keyword, so it is only sent to Playwright.
        if (method === "playwright" && searchKeyword !== "") input.keyword = searchKeyword;
      }
      if (method === "extension") {
        await extensionCapture(input);
      } else {
        const previewId = createPreviewId();
        input.preview_id = previewId;
        startPreview(previewId);
        setResult(await findAndCaptureAd({...input, method}));
      }
    } catch (error) {
      setError(error instanceof Error ? error.message : "Could not search for the placement.");
    } finally {
      endPreview();
      submitting.current = false;
      setRunning(false);
      setExtensionRunning(false);
    }
  }

  return (
    <div className="capture-workspace">
      <form aria-label="Manual placement search" onSubmit={capture} className="capture-form">
        <div className="capture-form-heading"><span className="capture-section-icon"><CaptureIcon name="search" /></span><div><h2>New capture</h2><p>Choose your placement. We will find the evidence.</p></div><span className="capture-badge">Manual or batch</span></div>
        <div className="capture-input-grid">
          <div className="capture-manual">
            <div className="capture-section-title"><h3>Placement details</h3><p>Search a specific ad on its publisher website.</p></div>
            <div className="capture-keyword">
              <label className="capture-field" htmlFor="capture-keyword"><span>Search keyword</span><input
                id="capture-keyword" type="text" maxLength={64} placeholder="viewsense" aria-describedby="capture-keyword-help"
                value={keyword} onChange={event => setKeyword(event.target.value)}
                disabled={running || extensionRunning || batchRunning || !!spreadsheet.batch} className={inputClass} /></label>
              <p id="capture-keyword-help" className="capture-helper">Text that identifies the ad vendor in ad scripts and network requests. Leave blank to use the default (viewsense).</p>
            </div>
            <label className="capture-field"><span>Website URL</span><span className="capture-input-icon"><CaptureIcon name="globe" /><input
              type="url" required maxLength={4096} placeholder="https://example.com"
              value={url} onChange={event => setUrl(event.target.value)}
              disabled={running || extensionRunning || batchRunning || !!spreadsheet.batch} className={inputClass} /></span></label>
            <div className="capture-id-inputs">
              <label className="capture-field"><span>Publisher ID (optional)</span><input type="text" inputMode="numeric" pattern="[0-9]{1,32}" maxLength={32}
                placeholder="24" value={publisherId} aria-describedby="capture-ids-help" onChange={event => setPublisherId(event.target.value.trim())}
                disabled={running || extensionRunning || batchRunning || !!spreadsheet.batch} className={inputClass} /></label>
              <label className="capture-field"><span>Slot ID (optional)</span><input type="text" inputMode="numeric" pattern="[0-9]{1,32}" maxLength={32}
                placeholder="167" value={slotId} aria-describedby="capture-ids-help" onChange={event => setSlotId(event.target.value.trim())}
                disabled={running || extensionRunning || batchRunning || !!spreadsheet.batch} className={inputClass} /></label>
            </div>
            <p id="capture-ids-help" className="capture-helper">Both are optional. Enter both to search for one ad placement, or leave both blank to capture the URL only.</p>
            <p className="capture-field-note"><CaptureIcon name="shield" />Placement captures are saved only after verification. URL-only captures skip ad matching.</p>
          </div>
          <div className="capture-upload-column">
            <SpreadsheetUpload capture={spreadsheet} disabled={running || extensionRunning} />
            <div className="capture-output-options">
              <label className="capture-output-choice"><CaptureIcon name="image" /><span><strong>Screenshot</strong><small>PNG image</small></span>
                <input type="checkbox" aria-label="Screenshot" checked={captureScreenshot} onChange={event => setCaptureScreenshot(event.target.checked)} disabled={running || extensionRunning || batchRunning} /></label>
              <label className="capture-output-choice"><CaptureIcon name="video" /><span><strong>Screen record (8s)</strong><small>MP4 video</small></span>
                <input type="checkbox" aria-label="Screen record (8s)" checked={captureRecording} onChange={event => setCaptureRecording(event.target.checked)} disabled={running || extensionRunning || batchRunning} /></label>
            </div>
            <div className="capture-verify-options">
              <p className="capture-verify-title">Verification checks</p>
              <label className="capture-verify-choice"><input type="checkbox" aria-label="Exact placement (Publisher/Slot ID)" checked={verifyIdentity} onChange={event => setVerifyIdentity(event.target.checked)} disabled={running || extensionRunning || batchRunning} /><span>Exact placement (Publisher/Slot ID)</span></label>
              <label className="capture-verify-choice"><input type="checkbox" aria-label="Visible on screen" checked={verifyVisibility} onChange={event => setVerifyVisibility(event.target.checked)} disabled={running || extensionRunning || batchRunning} /><span>Visible on screen</span></label>
              <label className="capture-verify-choice"><input type="checkbox" aria-label="Creative loaded" checked={verifyCreative} onChange={event => setVerifyCreative(event.target.checked)} disabled={running || extensionRunning || batchRunning} /><span>Creative loaded</span></label>
              <p className="capture-helper">Turn a check off only if it fails on a page where you can see the ad. Results captured with a check off are marked as not fully verified.</p>
            </div>
            {/* Only shown once a Playwright search has been started; extension searches never show it. */}
            {preview.phase !== "idle" && <LivePreview view={preview} />}
          </div>
        </div>
        <div className="capture-form-footer">
          <div className="capture-search-actions">{methods.map(method => (
            <button key={method.value} type="submit" name="method" value={method.value}
              disabled={running || extensionRunning || batchRunning || (!captureScreenshot && !captureRecording)}
              className={`capture-button ${method.value === "playwright" ? "primary" : "secondary"}`}>
              {(running || extensionRunning || spreadsheet.running) && activeMethod === method.value ? <span aria-hidden="true" className="capture-spinner" /> : <CaptureIcon name={method.value === "playwright" ? "search" : "browser"} />}
              {method.label}
            </button>
          ))}</div>
          <span className="capture-footer-note">One placement or a whole workbook.</span>
        </div>
        {(running || extensionRunning || spreadsheet.message || spreadsheet.error || captureRecording) && <div className="capture-form-status">
          {captureRecording && <p className="capture-muted">Records automatically with gentle scrolling. Keep the publisher tab active during extension capture.</p>}
          {spreadsheet.message && <p role="status">{spreadsheet.message}</p>}
          {spreadsheet.error && <p role="alert" className="text-fail">{spreadsheet.error}</p>}
          {running && <p role="status" className="capture-loading"><span aria-hidden="true" className="capture-spinner" />Searching homepage, articles, and categories...</p>}
          {extensionRunning && <p role="status">{extensionMessage}</p>}
        </div>}
        <details className="capture-extension-setup"><summary><CaptureIcon name="browser" />One-time extension setup<CaptureIcon name="chevron" /></summary>
          <ol><li>Open chrome://extensions and enable Developer mode.</li><li>Choose Load unpacked and select the <code>extension\viewsense-capture</code> folder in this project.</li><li>Refresh this page after installing or reloading the extension. Keep its publisher tab active during capture.</li></ol>
        </details>
      </form>
      <SpreadsheetResults capture={spreadsheet} />
      {error && <p role="alert" className="capture-error"><CaptureIcon name="alert" />{error}</p>}
      {result && <CaptureResult key={`${result.captured_at}-${result.slot_id}-${result.status}`} result={result} />}
    </div>
  );
}
