"use client";

import { useState } from "react";
import type { AdSearchResult } from "@/lib/screenshotApi";
import CaptureIcon from "./CaptureIcon";

const pageLabels = { home: "Homepage", article: "Article", category: "Category", unknown: "Uncertain page type" };
const statusMessages = {
  found: "Verified placement captured and saved.",
  not_found: "No verified target observed within the configured search limits.",
  target_unverified: "A possible target was observed, but its rendering could not be verified.",
  blocked: "Publisher access or navigation was blocked. Search coverage was limited.",
  budget_exhausted: "The search reached a time limit. Search coverage was limited.",
  incomplete: "Search incomplete. Some pages could not be inspected safely.",
};

type Props = {
  result: AdSearchResult;
  batch?: boolean;
  downloading?: boolean;
  onDownload?: (kind: "screenshot" | "recording") => void;
};

export default function CaptureResult({ result, batch = false, downloading, onDownload }: Props) {
  const screenshot = result.status === "found" ? result.screenshot : null;
  const recording = result.status === "found" ? result.recording : null;
  const media = screenshot || recording;
  const hasMedia = !!(screenshot || recording);
  const showAccess = result.access && (result.access.state !== "accessible" || result.recovery?.attempted || result.coverage_complete === false);
  // URL-only captures have no publisher or slot, so the card shows the URL instead.
  const pageOnly = result.capture_mode === "page_only" && !batch;
  const subject = pageOnly ? "page" : `${result.publisher_id}/${result.slot_id}`;
  const headline = pageOnly && result.status === "found" ? "Page captured and saved." : statusMessages[result.status];
  const webBotAuth = result.web_bot_auth?.attempted ? result.web_bot_auth : null;
  // Blocked, but no signed retry happened (e.g. Web Bot Auth is not enabled): say so plainly.
  const webBotAuthSkipped = !webBotAuth && result.status !== "found" && result.web_bot_auth?.reason ? result.web_bot_auth.reason : null;
  const relaxedChecks = result.verification?.relaxed?.length ? result.verification.relaxed : [];

  return (
    <section aria-label={batch ? `Placement ${result.publisher_id}/${result.slot_id} result` : pageOnly ? "Page capture result" : "Placement search result"} className="capture-result">
      <header className="result-heading">
        <span className={`result-status-icon ${hasMedia ? "is-success" : "is-warning"}`}><CaptureIcon name={hasMedia ? "check" : "alert"} /></span>
        <div><p className="capture-eyebrow">{batch ? "Placement result" : pageOnly ? "Page capture result" : "Capture result"}</p>
          {batch ? <><h2>Slot {result.slot_id} <span className="placement-publisher-label">Publisher {result.publisher_id}</span></h2><p className="placement-result-status">{headline}</p></>
            : <h2>{headline}</h2>}
        </div>
        <span className={`capture-badge ${hasMedia ? "is-success" : "is-warning"}`}>{hasMedia ? "Captured" : "Needs attention"}</span>
      </header>
      {webBotAuthSkipped && <div role="status" className="capture-notice"><p>Web Bot Auth was not used: {webBotAuthSkipped}</p></div>}
      {webBotAuth && <div role="status" className="capture-notice">
        {webBotAuth.succeeded
          ? <p>Page was blocked for the standard browser; opened with verified bot identity (Web Bot Auth).</p>
          : <p>Page was blocked; a verified bot identity (Web Bot Auth) was also tried and did not get access: {webBotAuth.reason}</p>}
      </div>}
      {relaxedChecks.length > 0 && <div role="status" className="capture-notice">
        <p>Captured with these checks turned off: {relaxedChecks.join(", ")}. This result is not fully verified.</p>
      </div>}
      <div className={hasMedia ? "capture-result-grid" : "capture-result-empty"}>
        {hasMedia && <div className={`capture-media-list ${screenshot && recording ? "has-two" : ""}`}>
          {screenshot && <MediaPreview key={screenshot.preview_url} kind="screenshot" media={screenshot} subject={subject} pageOnly={pageOnly} batch={batch} downloading={downloading} onDownload={onDownload} />}
          {recording && <MediaPreview key={recording.preview_url} kind="recording" media={recording} subject={subject} pageOnly={pageOnly} batch={batch} downloading={downloading} onDownload={onDownload} />}
        </div>}

        <aside className="capture-info">
          <div className="capture-info-section">
            <p className="capture-eyebrow">{pageOnly ? "Capture details" : "Placement details"}</p>
            {pageOnly
              ? <dl className="placement-ids is-single"><div><dt>Capture mode</dt><dd>URL only (no ad matching)</dd></div></dl>
              : <dl className="placement-ids"><div><dt>Publisher ID</dt><dd>{result.publisher_id}</dd></div><div><dt>Slot ID</dt><dd>{result.slot_id}</dd></div></dl>}
            <dl className="placement-meta">
              <div><dt>{pageOnly ? "Page URL" : "Requested URL"}</dt><dd>{result.requested_url}</dd></div>
              {result.homepage_url && <div><dt>Homepage used</dt><dd>{result.homepage_url}</dd></div>}
              {result.found_page_type && <div><dt>Found on</dt><dd>{pageLabels[result.found_page_type]}</dd></div>}
              {result.final_url && <div><dt>Final page URL</dt><dd>{result.final_url}</dd></div>}
              {result.captured_at && <div><dt>Capture time</dt><dd>{new Date(result.captured_at).toLocaleString()}</dd></div>}
            </dl>
          </div>
          {media?.expires_at && <p className="capture-expiry"><CaptureIcon name="clock" /><span>Download links expire at {new Date(media.expires_at).toLocaleTimeString()}. Saved files remain in storage.</span></p>}
        </aside>
      </div>

      {(result.summary || result.warnings.length > 0 || result.extension_unavailable_reason || showAccess || result.attempts.length > 0 || result.stage_summary?.category.status === "skipped") &&
        <details className="capture-diagnostics" open={!hasMedia}>
          <summary><CaptureIcon name="search" /><span>Search details</span><span className="capture-muted">{result.attempts.length} pages checked{result.warnings.length > 0 && ` · ${result.warnings.length} notes`}</span><CaptureIcon name="chevron" /></summary>
          <div className="diagnostics-content">
            {result.summary && <p className="capture-muted">{result.summary}</p>}
            {result.extension_unavailable_reason && <p>{result.extension_unavailable_reason}</p>}
            {showAccess && result.access && <div aria-label="Access and recovery" className="capture-notice">
              <strong>{result.recovery?.resolved ? "Access restored" : result.access.state === "challenge" ? "Access challenge detected" : "Publisher access"}</strong>
              <p>{result.access.reason}</p>
              {result.recovery?.attempted && <p>{result.recovery.resolved ? "Recovery succeeded; placement verification continued." : "Recovery did not restore every page. See the page outcomes below."}</p>}
              {result.coverage_complete === false && <p>Some pages could not be inspected. Search coverage is incomplete.</p>}
              {result.access.state === "rate_limited" && result.recovery?.retry_after_seconds != null && <p>Publisher retry delay: {Math.ceil(result.recovery.retry_after_seconds)} seconds. No early retry was made.</p>}
              {result.access.state === "access_denied" && <p>This is an explicit access denial. Publisher-approved access may be required.</p>}
              {result.access.observed_at && <p>Observed: {new Date(result.access.observed_at).toLocaleString()}</p>}
              {result.access.headers["cf-ray"] && <p>Request/Ray ID: {result.access.headers["cf-ray"]}</p>}
            </div>}
            {result.stage_summary?.category.status === "skipped" && <p>Categories skipped: {result.stage_summary.category.reason}</p>}
            {result.warnings.length > 0 && <ul aria-label="Search limitations" className="capture-warnings">{result.warnings.map((warning, index) => <li key={index}>{warning}</li>)}</ul>}
            {result.attempts.length > 0 && <div className="capture-table-wrap"><table className="capture-table">
              <caption className="sr-only">Pages checked</caption><thead><tr><th>Page</th><th>Type</th><th>Outcome</th><th>Time</th></tr></thead>
              <tbody>{result.attempts.map((attempt, index) => <tr key={`${attempt.visit_id}-${index}`}>
                <td>{attempt.final_url || attempt.url}</td><td>{pageLabels[attempt.page_type]}{attempt.page_type !== "home" && attempt.classification === "unknown" && <small>Classification uncertain</small>}</td>
                <td>{attempt.reason}{attempt.recovery?.resolved && <small>Access restored after recovery.</small>}</td><td>{(attempt.duration_ms / 1000).toFixed(1)}s</td>
              </tr>)}</tbody>
            </table></div>}
          </div>
        </details>}
    </section>
  );
}


// Each saved file is visible immediately and has its own preview error state.
function MediaPreview({ kind, media, subject, pageOnly, batch, downloading, onDownload }: {
  kind: "screenshot" | "recording";
  media: NonNullable<AdSearchResult["screenshot"]> | NonNullable<AdSearchResult["recording"]>;
  subject: string;
  pageOnly: boolean;
  batch: boolean;
  downloading?: boolean;
  onDownload?: Props["onDownload"];
}) {
  const [failed, setFailed] = useState(false);
  const image = kind === "screenshot";
  const downloadLabel = image ? batch ? "Download PNG" : "Download Screenshot" : "Download Recording";
  return <div className="capture-preview" aria-label={`${image ? "Screenshot" : "Recording"} preview for ${subject}`}>
    <div className="preview-toolbar">
      <span className="preview-file-label"><CaptureIcon name={image ? "image" : "video"} />{image ? "Screenshot" : "Recording"}
        {!image && "duration_seconds" in media && <span className="preview-duration">{media.duration_seconds}s</span>}
      </span>
    </div>
    <div className="capture-media-stage">
      {failed ? <div role="alert" className="preview-placeholder"><CaptureIcon name="alert" /><p>The preview could not load.</p><p className="capture-muted">Try the download, or search again if the link expired.</p></div>
        : image ? (
          // Display the original signed storage URL without changing the captured file.
          // eslint-disable-next-line @next/next/no-img-element
          <img src={media.preview_url} width={media.width} height={media.height} alt={pageOnly ? "Captured page screenshot" : `Verified ViewSense placement ${subject}`} onError={() => setFailed(true)} />
        ) : <video width={media.width} height={media.height} controls playsInline preload="auto" src={media.preview_url} aria-label={pageOnly ? "Captured page recording" : `Verified placement recording ${subject}`} onError={() => setFailed(true)} />}
    </div>
    <div className="preview-caption"><span>{image ? "PNG image" : "MP4 video"} / {media.width} x {media.height}</span><span>Original capture</span></div>
    <div className="preview-download">
      {onDownload ? <button type="button" className={`capture-button ${image ? "primary" : "secondary"}`} disabled={downloading} onClick={() => onDownload(kind)}><CaptureIcon name="download" />{downloadLabel}<span aria-hidden="true" className="file-type">{image ? "PNG" : "MP4"}</span></button>
        : <a href={media.download_url} className={`capture-button ${image ? "primary" : "secondary"}`}><CaptureIcon name="download" />{downloadLabel}<span aria-hidden="true" className="file-type">{image ? "PNG" : "MP4"}</span></a>}
    </div>
  </div>;
}
