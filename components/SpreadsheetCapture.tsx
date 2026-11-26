"use client";

import { useState } from "react";
import type { SpreadsheetCaptureState } from "@/lib/useSpreadsheetCapture";
import CaptureIcon from "./CaptureIcon";
import CaptureResult from "./CaptureResult";

type Props = { capture: SpreadsheetCaptureState; disabled?: boolean };

export function SpreadsheetUpload({ capture, disabled = false }: Props) {
  const [dragging, setDragging] = useState(false);
  const locked = disabled || capture.busy;

  return <div aria-label="Spreadsheet upload" className="capture-upload">
    <div className="capture-section-title"><h3>Or upload a spreadsheet</h3><p>Capture multiple placements in one go.</p></div>
    <div onDragOver={event => { event.preventDefault(); if (!locked) setDragging(true); }}
      onDragLeave={() => setDragging(false)}
      onDrop={event => { event.preventDefault(); setDragging(false); if (!locked) void capture.upload(event.dataTransfer.files[0]); }}
      className={`capture-dropzone ${dragging ? "is-dragging" : ""} ${locked ? "is-disabled" : ""}`}>
      <label><input type="file" accept=".xlsx" aria-label="Upload placement spreadsheet" className="sr-only" disabled={locked}
        onChange={event => { void capture.upload(event.target.files?.[0]); event.target.value = ""; }} />
        <span className="dropzone-icon"><CaptureIcon name="upload" /></span>
        <strong>Drag and drop XLSX here</strong><span className="capture-muted">or <span className="dropzone-browse">click to browse</span></span>
        <small>.xlsx files · Up to 5 MB</small>
      </label>
    </div>
    {capture.batch && <div className="capture-uploaded-file"><CaptureIcon name="file" /><span><strong>{capture.batch.filename}</strong><small>{capture.batch.items.length} placements ready</small></span>
      <button type="button" aria-label="Remove spreadsheet" disabled={locked} onClick={capture.clear}><CaptureIcon name="close" /></button></div>}
  </div>;
}

export function SpreadsheetResults({ capture }: Props) {
  const { batch, captured, finished, downloading } = capture;
  if (!batch || batch.items.every(item => item.state === "pending")) return null;
  const items = batch.items.filter(item => item.state !== "pending");

  function download(index: number, publisher: string, slot: string, kind: "screenshot" | "recording") {
    const suffix = kind === "screenshot" ? "image" : "recording";
    const extension = kind === "screenshot" ? "png" : "mp4";
    void capture.download(`/items/${index}/${suffix}`, `publisher-${publisher}-slot-${slot}.${extension}`);
  }

  return <section aria-label="Spreadsheet capture results" className="capture-batch">
    <header className="batch-heading"><div><p className="capture-eyebrow">Batch results</p><h2>Your capture collection</h2><p className="capture-muted">{captured}/{batch.items.length} captured · {finished}/{batch.items.length} finished</p></div>
      {captured > 0 && <button type="button" className="capture-button primary" disabled={downloading} onClick={() => void capture.download("/zip", "placement-captures.zip")}><CaptureIcon name="download" />{downloading ? "Preparing download..." : "Download all captures (ZIP)"}</button>}
    </header>
    <progress className="batch-progress" aria-label="Batch progress" value={finished} max={batch.items.length} />
    <div className="batch-results-list">{items.map(item => (
      <article key={item.index} aria-label={`Spreadsheet placement ${item.publisher_id}/${item.slot_id}`} className="batch-result-item">
        {item.result ? <CaptureResult batch result={item.result} downloading={downloading}
          onDownload={kind => download(item.index, item.publisher_id, item.slot_id, kind)} />
          : <div className="batch-pending-result">{item.state === "running" ? <span aria-hidden="true" className="capture-spinner" /> : <CaptureIcon name="alert" />}<div><strong>Slot {item.slot_id} / Publisher {item.publisher_id}</strong><p>{item.message}</p></div></div>}
      </article>
    ))}</div>
  </section>;
}
