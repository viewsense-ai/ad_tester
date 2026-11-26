# SCREEN_CAPTURE.md — design (short)

**Date:** 2026-11-26 · **Reader:** project lead · **Size:** small change (one documentation file)

## Intent
A single root-level `SCREEN_CAPTURE.md` that lets the project lead understand, debug and
judge the **Site Checks** (`/sites`, "Placement capture") part of the project end to end,
plus an honest audit of it. Ad Tag Taster (`/`) is out of scope.

## Goals
- Explain every Site Checks feature and functionality, frontend and backend, with Mermaid diagrams.
- Audit: real risks, bugs and doc/code drift, each with `file:line` and severity (High / Medium / Low).
- Every claim is grounded in the current code, not in README/AGENTS.md prose.

## Non-goals
- No code changes, fixes or refactors (audit findings are reported, not fixed).
- No coverage of Ad Tag Taster beyond where it shares code with Site Checks.
- Not updating README.md / AGENTS.md (drift is reported in the audit only).

## Anti-goals
- A doc that describes the legacy Next.js runner (`lib/siteRunner.ts`) as if it were the live flow.
- Marketing-style prose, or claims not traceable to a file.

## Constraints
- Live flow: `components/SiteChecker.tsx` → `lib/screenshotApi.ts` / `lib/spreadsheetApi.ts` /
  `lib/extensionCapture.ts` → FastAPI (`backend/app/`) → MinIO; Chrome extension in
  `extension/viewsense-capture/`.
- Diagrams in Mermaid; ASCII only for the `/sites` screen layout sketch.
- Per CLAUDE.md: code reading/auditing per area is delegated to `worker` agents in parallel;
  the lead verifies their output and writes/reviews the final document.

## Approaches
- **A. By feature, end-to-end traces** — *picked.* Mirrors how the lead debugs a failing capture.
- B. By layer (frontend / API / services / extension / storage) — clean reference, but splits each flow across sections.
- C. Short root file + detailed docs under `docs/` — rejected: the request is one root file.

## Decided structure (Approach A)
1. Overview — what Site Checks does, glossary (publisher ID, slot ID, placement, verified capture).
2. System architecture — Mermaid component diagram (Next.js UI, FastAPI, Playwright/Chromium,
   Chrome extension, MinIO, Gemini) + run/config (env vars, ports, startup).
3. The `/sites` screen — ASCII layout sketch, inputs, validation, buttons, options.
4. Feature sections, each: purpose → UI entry → client lib → API route(s) → services →
   storage → response shape → states/errors, with a Mermaid sequence diagram:
   - 4.1 Single search with Playwright (homepage → articles → categories, verification, screenshot)
   - 4.2 Search with Chrome extension (ticket, ping/start bridge, polling, background/inspector)
   - 4.3 8-second recording (Playwright and extension paths, MP4)
   - 4.4 XLSX batch capture (Gemini workbook extraction, sequential runs, ZIP download)
   - 4.5 Ad detection & verification (network observer, placement candidates/state, overlay, access detector)
   - 4.6 Navigation & page discovery (safe navigation, page discovery, Gemini ranking + deterministic fallback, recovery)
   - 4.7 Storage & signed links (MinIO, expiry, object naming)
   - 4.8 Safety & limits (URL safety, public proxy, concurrency/CAPACITY_BUSY, timeouts, cleanup)
   Shared modules get one canonical description; other sections link to it.
5. API reference — every FastAPI endpoint used by Site Checks: method, path, request, response, errors.
6. Testing & diagnostics — backend tests, integration checks, scripts.
7. Audit findings — table (severity, area, `file:line`, finding, suggested fix), incl. doc drift.
8. Appendix — legacy Next.js Site Checks stack (`lib/siteRunner.ts`, `lib/siteDb.ts`, `/api/sites/*`): what it is, that `/sites` no longer calls it.

## Left to the builder
Exact headings/wording, diagram granularity, which tests to list individually, how findings are grouped.
