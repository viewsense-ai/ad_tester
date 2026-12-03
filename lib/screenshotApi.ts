export type ScreenshotResult = {
  id: string;
  requested_url: string;
  final_url: string;
  captured_at: string;
  content_type: string;
  width: number;
  height: number;
  size_bytes: number;
  preview_url: string;
  download_url: string;
  expires_at: string;
};

export const backendUrl = process.env.NEXT_PUBLIC_BACKEND_URL || "http://localhost:8000";

export async function captureScreenshot(url: string): Promise<ScreenshotResult> {
  let response: Response;

  try {
    response = await fetch(`${backendUrl.replace(/\/$/, "")}/api/screenshots`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
      signal: AbortSignal.timeout(180000),
    });
  } catch {
    throw new Error("Could not reach the screenshot service. Check that FastAPI is running on port 8000.");
  }

  const body = await response.json().catch(() => null);

  if (!response.ok) {
    throw new Error(body?.error?.message || "Screenshot capture failed. Please retry.");
  }

  if (!body?.preview_url || !body?.download_url) {
    throw new Error("The screenshot service returned an incomplete response.");
  }

  return body as ScreenshotResult;
}

// Verification checks. Each defaults to on in the UI; a check is turned off only for exceptional failures.
export type VerifyOptions = {
  verify_identity?: boolean;
  verify_visibility?: boolean;
  verify_creative?: boolean;
};

export type CaptureOptions = { capture_screenshot: boolean; capture_recording: boolean } & VerifyOptions;

// Publisher ID and Slot ID are optional as a pair. When both are omitted the
// backend captures the URL only (capture_mode "page_only"), with no ad matching.
export type AdSearchRequest = Partial<CaptureOptions> & {
  url: string;
  publisher_id?: string;
  slot_id?: string;
  keyword?: string;
  method?: "auto" | "playwright";
  // 32 hex characters. Lets the page follow the Playwright browser over the preview stream.
  preview_id?: string;
};

export async function createExtensionSearch(input: AdSearchRequest): Promise<{ id: string; token: string }> {
  const response = await fetch(`${backendUrl.replace(/\/$/, "")}/api/extension-searches`, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input), signal: AbortSignal.timeout(15000),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error?.message || "Could not create the extension search.");
  if (typeof result.id !== "string" || typeof result.token !== "string") throw new Error("The extension search response is incomplete.");
  return result;
}

export type PageAccess = {
  state: "accessible" | "challenge" | "access_denied" | "rate_limited" | "transient_error" |
    "consent_required" | "authentication_required" | "unknown";
  reason: string;
  http_status: number | null;
  final_url: string;
  page_title: string;
  provider: string | null;
  ai_used: boolean;
  observed_at?: string;
  headers: Record<string, string>;
};

export type PageRecovery = {
  attempted: boolean;
  resolved: boolean;
  actions: string[];
  retryable?: boolean;
  retry_after_seconds?: number | null;
};
export type AdSearchAttempt = {
  url: string;
  final_url: string | null;
  page_type: "home" | "article" | "category";
  classification: "home" | "article" | "category" | "unknown";
  outcome: string;
  reason: string;
  duration_ms: number;
  visit_id: string;
  access?: PageAccess;
  recovery?: PageRecovery;
};

export type SearchStage = {
  status: "attempted" | "skipped";
  attempt_count: number;
  candidates_discovered: number | null;
  reason: string | null;
  reason_code: string | null;
};

export type AdSearchResult = {
  recording?: {
    preview_url: string; download_url: string; expires_at: string;
    content_type: string; width: number; height: number; size_bytes: number;
    duration_seconds: number; scroll_distance_pixels?: number;
  } | null;
  extension_retry?: { id: string; token: string };
  extension_unavailable_reason?: string;
  stage_summary?: { article: SearchStage; category: SearchStage };
  search_id?: string;
  summary?: string;
  cleanup_reason?: string;
  status: "found" | "not_found" | "target_unverified" | "blocked" | "budget_exhausted" | "incomplete";
  // "page_only" for URL-only captures, which have no publisher, slot or placement evidence.
  capture_mode?: "placement" | "page_only";
  // Present on Playwright results. Reports whether a verified bot identity (Web Bot Auth) was tried.
  web_bot_auth?: { attempted: boolean; succeeded: boolean; reason: string };
  // Which verification checks ran, and the names of any checks the user turned off.
  verification?: { identity: boolean; visible: boolean; creative: boolean; relaxed: string[] };
  requested_url: string;
  homepage_url: string | null;
  publisher_id: string | null;
  slot_id: string | null;
  found_page_type: "home" | "article" | "category" | "unknown" | null;
  final_url: string | null;
  captured_at: string | null;
  screenshot: Omit<ScreenshotResult, "id" | "requested_url" | "final_url" | "captured_at"> | null;
  evidence: {
    identity_match: boolean;
    viewsense_network_seen: boolean;
    rendered_element_verified: boolean;
    association_method: string;
    bounding_box: { x: number; y: number; width: number; height: number };
    visit_id: string;
  } | null;
  attempts: AdSearchAttempt[];
  warnings: string[];
  access?: PageAccess | null;
  recovery?: PageRecovery;
  coverage_complete?: boolean;
};

export async function getExtensionSearch(ticket: { id: string; token: string }): Promise<{
  state: string; message: string; result: AdSearchResult | null;
}> {
  const response = await fetch(`${backendUrl.replace(/\/$/, "")}/api/extension-searches/${ticket.id}`, {
    headers: { Authorization: `Bearer ${ticket.token}` }, signal: AbortSignal.timeout(10000),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error?.message || "Could not read the extension result.");
  return result;
}

export async function findAndCaptureAd(input: AdSearchRequest): Promise<AdSearchResult> {
  return requestPlacement("/api/ad-screenshots", input, 360000);
}

async function requestPlacement(
  path: string,
  input: AdSearchRequest,
  timeout: number,
): Promise<AdSearchResult> {
  let response: Response;

  try {
    response = await fetch(`${backendUrl.replace(/\/$/, "")}${path}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(input),
      // Covers the maximum 300-second server search plus upload and cleanup time.
      signal: AbortSignal.timeout(timeout),
    });
  } catch (error) {
    if (error instanceof Error && error.name === "TimeoutError") {
      throw new Error("The search took too long. Check the backend before retrying.");
    }
    throw new Error("Could not reach the screenshot service. Check that FastAPI is running on port 8000.");
  }

  const body = await response.json().catch(() => null);

  if (!response.ok) {
    throw new Error(body?.error?.message || "The placement search failed. Please retry.");
  }

  const statuses = ["found", "not_found", "target_unverified", "blocked", "budget_exhausted", "incomplete"];
  if (!statuses.includes(body?.status) || !Array.isArray(body?.attempts)) {
    throw new Error("The screenshot service returned an incomplete search response.");
  }

  const hasMedia = (body.screenshot?.preview_url && body.screenshot?.download_url) ||
    (body.recording?.preview_url && body.recording?.download_url);
  // URL-only (page_only) captures have no placement evidence by design.
  const pageOnly = body.capture_mode === "page_only";
  if (body.status === "found" && (!hasMedia || (!pageOnly &&
      (!body.evidence?.identity_match || !body.evidence?.viewsense_network_seen ||
      !body.evidence?.rendered_element_verified)))) {
    throw new Error("The service did not return verified placement evidence.");
  }

  return body as AdSearchResult;
}
