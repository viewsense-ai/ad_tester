"use client";

import { useRef, useState } from "react";
import { contactCaptureExtension } from "@/lib/extensionCapture";
import type { CaptureOptions } from "@/lib/screenshotApi";
import {
  batchRequest, downloadBatchFile, extractSpreadsheet,
  type BatchRunRequest, type BatchTicket, type SpreadsheetBatch,
} from "@/lib/spreadsheetApi";

const pause = (milliseconds: number) => new Promise(resolve => window.setTimeout(resolve, milliseconds));

// Live preview hooks supplied by the page. start() opens one stream for the whole run and returns its id.
export type BatchPreview = { start: () => string; site: (url: string) => void; stop: () => void };

export function useSpreadsheetCapture(disabled: boolean) {
  const [batch, setBatch] = useState<SpreadsheetBatch | null>(null);
  const [ticket, setTicket] = useState<BatchTicket | null>(null);
  const [busy, setBusy] = useState(false);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [downloading, setDownloading] = useState(false);
  const locked = useRef(false);
  const captured = batch?.items.filter(item => item.result?.status === "found" && (item.result.screenshot || item.result.recording)).length || 0;
  const finished = batch?.items.filter(item => !["pending", "running"].includes(item.state)).length || 0;
  const pending = batch?.items.some(item => item.state === "pending");

  function setWorking(value: boolean) {
    locked.current = value;
    setBusy(value);
  }

  async function upload(file?: File) {
    if (!file || disabled || locked.current) return;
    if (!file.name.toLowerCase().endsWith(".xlsx") || file.size > 5_000_000) {
      setError("Choose an .xlsx workbook up to 5 MB.");
      return;
    }
    setWorking(true);
    setError("");
    setBatch(null);
    setTicket(null);
    setMessage("Reading spreadsheet...");
    try {
      const data = await extractSpreadsheet(file);
      setBatch(data);
      setTicket({ id: data.id, token: data.token });
      setMessage(`${data.items.length} placements ready. Choose either search button below.`);
    } catch (error) {
      setMessage("");
      setError(error instanceof Error ? error.message : "Could not read the spreadsheet.");
    } finally {
      setWorking(false);
    }
  }

  async function run(method: "extension" | "playwright", options: CaptureOptions, preview?: BatchPreview) {
    if (!ticket || !batch || disabled || locked.current) return;
    setWorking(true);
    setRunning(true);
    setError("");
    let previewId: string | undefined;
    try {
      let extensionMultiTarget = false;
      if (method === "extension") {
        const extension = await contactCaptureExtension("ping");
        extensionMultiTarget = extension.multi_target === true;
        if (options.capture_recording && (!extension.automatic_recording || extension.recording_duration_seconds !== 8)) throw new Error("Reload the ViewSense extension in chrome://extensions, and refresh this page to enable eight-second MP4 recording.");
      }
      // One preview id for the whole Playwright run, opened before the first item is sent.
      if (method === "playwright") previewId = preview?.start();
      const runBody: BatchRunRequest = { method, ...options, ...(previewId ? { preview_id: previewId } : {}) };
      let current: SpreadsheetBatch = await batchRequest(ticket);
      // A lost HTTP acknowledgement must not start a second search for the same placement.
      for (let poll = 0; current.items.some(item => item.state === "running") && poll < 220; poll++) {
        setMessage("Waiting for the existing placement search to finish...");
        await pause(1000);
        current = await batchRequest(ticket);
        setBatch(current);
      }
      if (current.items.some(item => item.state === "running")) {
        throw new Error("The previous search is still running. Saved screenshots remain downloadable; wait for that search before continuing.");
      }
      for (const placement of current.items) {
        // A prior result can stop unvisited placements when a host-wide restriction is evidenced.
        if (current.items[placement.index].state !== "pending") continue;
        setMessage(`Searching placement ${placement.index + 1} of ${current.items.length}...`);
        // One search covers every pending row for the same website, so show them all searching.
        const inGroup = (item: SpreadsheetBatch["items"][number]) => item.index === placement.index
          || (item.state === "pending" && item.url === placement.url);
        // The ticket holds one target per unique publisher/slot pair, so count pairs, not rows.
        const pendingPairs = new Set(current.items.filter(item => item.state === "pending" && item.url === placement.url)
          .map(item => `${item.publisher_id}/${item.slot_id}`));
        if (method === "extension" && !extensionMultiTarget && pendingPairs.size > 1) {
          throw new Error("Reload the ViewSense extension in chrome://extensions (version 1.4.0) and refresh this page to search several placements at once.");
        }
        setBatch({ ...current, items: current.items.map(item => inGroup(item) ? {
          ...item, state: "running", message: "Searching homepage, articles, then categories...",
        } : item) });
        if (previewId) preview?.site(placement.url);
        const runPromise = batchRequest(ticket, `/items/${placement.index}/run`, runBody);
        if (method === "playwright") {
          // The request blocks until the shared search ends; show rows as the server completes them.
          let settled = false;
          const whenSettled = runPromise.then(() => { settled = true; }, () => { settled = true; });
          while (!settled) {
            await Promise.race([pause(1000), whenSettled]);
            if (settled) break;
            try {
              current = await batchRequest(ticket);
              setBatch(current);
            } catch { /* Keep waiting for the run request. */ }
          }
        }
        const started = await runPromise;
        current = started.batch;
        setBatch(current);
        if (started.extension_ticket) {
          try {
            // The preceding worker may still be returning focus and releasing its tab.
            for (let attempt = 0; ; attempt++) {
              try {
                await contactCaptureExtension("start", started.extension_ticket);
                break;
              } catch (error) {
                if (attempt >= 12 || !(error instanceof Error) || !error.message.includes("already running")) throw error;
                await pause(500);
              }
            }
          } catch {
            // Only abandon a job that never started. An uncertain acknowledgement must not cause duplicate searches.
            try { current = await batchRequest(ticket, `/items/${placement.index}/abandon`, {}); } catch { /* Poll the existing job. */ }
          }
          // The server completes each found row live; wait until no row of this website is still running.
          const groupRunning = (batch: SpreadsheetBatch) => batch.items.some(item => item.url === placement.url && item.state === "running");
          for (let poll = 0; groupRunning(current) && poll < 360; poll++) {
            await pause(1000);
            current = await batchRequest(ticket);
            setBatch(current);
          }
          if (groupRunning(current)) {
            throw new Error("The extension has not finished. Other screenshots are saved; check its publisher tab before starting again.");
          }
          await pause(500);
        }
        setBatch(current);
      }
      setMessage("Search finished. Verified captures are ready to download.");
    } catch (error) {
      setMessage("");
      setError(error instanceof Error ? error.message : "The batch could not continue.");
      try { setBatch(await batchRequest(ticket)); } catch { /* Keep the successful results already displayed. */ }
    } finally {
      if (previewId) preview?.stop();
      setWorking(false);
      setRunning(false);
    }
  }

  async function download(path: string, filename: string) {
    if (!ticket || downloading) return;
    setDownloading(true);
    setError("");
    try { await downloadBatchFile(ticket, path, filename); }
    catch (error) { setError(error instanceof Error ? error.message : "Download failed. Try again."); }
    finally { setDownloading(false); }
  }

  function clear() {
    if (locked.current || disabled) return;
    setBatch(null);
    setTicket(null);
    setMessage("");
    setError("");
  }

  return { batch, busy, running, error, message, downloading, captured, finished, pending, upload, run, download, clear };
}

export type SpreadsheetCaptureState = ReturnType<typeof useSpreadsheetCapture>;
