import type { AdSearchResult, CaptureOptions } from "@/lib/screenshotApi";

export type BatchTicket = { id: string; token: string };
// Body of POST /items/{index}/run. preview_id is set only for Playwright runs with a live preview.
export type BatchRunRequest = CaptureOptions & { method: "extension" | "playwright"; preview_id?: string };
export type BatchItem = {
  index: number;
  url: string;
  publisher_id: string;
  slot_id: string;
  size: string;
  source: string;
  state: "pending" | "running" | "completed" | "failed" | "skipped";
  message: string;
  result: AdSearchResult | null;
};
export type SpreadsheetBatch = { filename: string; items: BatchItem[] };

const backend = (process.env.NEXT_PUBLIC_BACKEND_URL || "http://localhost:8000").replace(/\/$/, "");

async function responseData(response: Response) {
  const data = await response.json();
  if (!response.ok) throw new Error(data.error?.message || "The spreadsheet request failed.");
  return data;
}

export async function extractSpreadsheet(file: File): Promise<SpreadsheetBatch & BatchTicket> {
  return responseData(await fetch(`${backend}/api/spreadsheet-searches?filename=${encodeURIComponent(file.name)}`, {
    method: "POST", headers: { "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" },
    body: file, signal: AbortSignal.timeout(45000),
  }));
}

export async function batchRequest(ticket: BatchTicket, path = "", body?: object) {
  return responseData(await fetch(`${backend}/api/spreadsheet-searches/${ticket.id}${path}`, {
    method: body ? "POST" : "GET",
    headers: { "Authorization": `Bearer ${ticket.token}`, ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
    signal: AbortSignal.timeout(path.endsWith("/run") ? 360000 : 15000),
  }));
}

export async function downloadBatchFile(ticket: BatchTicket, path: string, filename: string) {
  const response = await fetch(`${backend}/api/spreadsheet-searches/${ticket.id}${path}`, {
    headers: { "Authorization": `Bearer ${ticket.token}` }, signal: AbortSignal.timeout(120000),
  });
  if (!response.ok) { await responseData(response); return; }
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 30000);
}
