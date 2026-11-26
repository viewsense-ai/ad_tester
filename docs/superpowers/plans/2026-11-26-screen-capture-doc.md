# SCREEN_CAPTURE.md Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Produce a root-level `SCREEN_CAPTURE.md` that explains every Site Checks feature end to end (frontend → backend → storage) with Mermaid diagrams, plus a code audit.

**Architecture:** Per `CLAUDE.md`: parallel `worker` agents each read one area of the code and write grounded research notes (facts with `file:line`, plus audit candidates) to the scratchpad. The lead verifies the notes against the code, then writes `SCREEN_CAPTURE.md` itself, then runs mechanical checks (references resolve, Mermaid parses).

**Tech Stack:** Markdown, Mermaid; sources are Next.js 16 / React 19 (TS), FastAPI + Playwright (Python), Chrome MV3 extension (JS), MinIO.

**Spec:** `docs/superpowers/specs/2026-11-26-screen-capture-doc-design.md`

## Global Constraints

- Scope is Site Checks (`/sites`) only; Ad Tag Taster only where code is shared.
- Live flow is `components/SiteChecker.tsx` → `lib/screenshotApi.ts` / `lib/spreadsheetApi.ts` / `lib/extensionCapture.ts` → FastAPI `backend/app/` → MinIO; extension in `extension/viewsense-capture/`.
- Legacy `lib/siteRunner.ts`, `lib/siteDb.ts`, `app/api/sites/*` appear only in the appendix, marked unused by `/sites`.
- Every factual claim traceable to a file; audit rows carry `file:line` and severity High / Medium / Low.
- Diagrams in Mermaid; ASCII only for the `/sites` screen sketch.
- No code changes; no edits to `README.md` / `AGENTS.md`.
- Research notes live in the session scratchpad (`<SCRATCH>/notes/`), not in the repo.

## Review Focus

- A described behavior that only exists in README/AGENTS.md prose, not in code → Task 3 Step 2 spot-checks claims against source.
- A `file:line` reference that is stale or out of range → Task 4 Step 1 script.
- A Mermaid block that fails to parse and renders as raw text → Task 4 Step 2.
- The legacy Next.js runner described as the live flow → Task 4 Step 3 grep.
- An audit finding that is speculative (no concrete failure scenario) → Task 3 Step 2 drops it.

---

### Task 1: Parallel area research (workers)

**Files:**
- Create: `<SCRATCH>/notes/01-frontend.md` … `<SCRATCH>/notes/05-tests-config.md`

**Interfaces:**
- Produces: five notes files, each with sections `## Facts` (bullets, each ending in `file:line`), `## Flows` (ordered call chains), `## API shapes` (request/response/error fields where relevant), `## Audit candidates` (severity, `file:line`, finding, concrete failure scenario).

- [ ] **Step 1: Dispatch five `worker` agents in parallel**, each told: read every listed file fully, write the notes file in the format above, no repo edits.
  - 01 frontend: `app/sites/*.tsx`, `components/SiteChecker.tsx`, `components/SpreadsheetCapture.tsx`, `components/CaptureResult.tsx`, `components/CaptureIcon.tsx`, `lib/screenshotApi.ts`, `lib/spreadsheetApi.ts`, `lib/extensionCapture.ts`, `lib/useSpreadsheetCapture.ts`, relevant `app/globals.css` classes.
  - 02 API & storage: `backend/app/main.py`, `config.py`, `errors.py`, `schemas.py`, `recovery_schemas.py`, `services/storage_service.py`, `services/extension_capture.py`, `services/spreadsheet_capture.py`, `services/workbook_extractor.py`, `services/workbook_reader.py`, `services/cleanup.py`, `backend/.env.example`, `.env.minio.example`, `compose.yaml`, `docker/minio/*`.
  - 03 search & detection: `services/ad_search_service.py`, `network_observer.py`, `placement_candidates.js`, `placement_state.js`, `ad_overlay.py`, `access_detector.py`, `viewsense_detector.py`, `screenshot_service.py`, `recording_service.py`, `search_trace.py`.
  - 04 navigation, AI, safety: `services/page_discovery.py`, `safe_navigation.py`, `navigation_assistant.py`, `gemini_assistant.py`, `recovery_controller.py`, `chrome_search_session.py`, `browser_diagnostics.py`, `url_safety.py`, `public_proxy.py`.
  - 05 extension, tests, legacy: `extension/viewsense-capture/*`, `extension/tests/*`, `backend/tests/*`, `backend/scripts/*`, `backend/*.md`, plus `lib/siteRunner.ts`, `lib/siteDb.ts`, `app/api/sites/**` (confirm nothing in the live UI imports them).

- [ ] **Step 2: Confirm all five notes exist and are non-empty**
  Run: `ls -la <SCRATCH>/notes/` — Expected: five files, each > 1 KB.

### Task 2: Verify notes (lead)

- [ ] **Step 1: Read all five notes; for each Flow and each High/Medium audit candidate, open the cited `file:line` and confirm.** Mark unconfirmed items; drop or correct them in the notes.
- [ ] **Step 2: Fill gaps** — any spec section 1–8 with no supporting facts gets a targeted follow-up worker or lead read.

### Task 3: Write `SCREEN_CAPTURE.md` (lead)

**Files:**
- Create: `SCREEN_CAPTURE.md`

- [ ] **Step 1: Write sections 1–8 exactly as listed in the spec's "Decided structure"**, each feature section in the order purpose → UI entry → client lib → API route(s) → services → storage → response shape → states/errors, with one Mermaid `sequenceDiagram`; section 2 gets a Mermaid `flowchart`; section 7 is a table `| Severity | Area | Location | Finding | Suggested fix |`.
- [ ] **Step 2: Spot-check** 10 random factual claims against source; keep only audit rows with a concrete failure scenario.

### Task 4: Mechanical checks

- [ ] **Step 1: Reference check** — script in `<SCRATCH>` extracts every `path:line` / `path` token from `SCREEN_CAPTURE.md`, asserts file exists and line ≤ file length.
  Expected: `0 broken references`.
- [ ] **Step 2: Mermaid check** — load each ```` ```mermaid ```` block into a scratch HTML page using `mermaid@11.4.1` from cdn.jsdelivr.net, call `mermaid.parse()` per block in the built-in browser.
  Expected: every block parses; count equals number of blocks (≥ 9).
- [ ] **Step 3: Legacy check** — `grep -n "siteRunner\|siteDb\|/api/sites" SCREEN_CAPTURE.md`.
  Expected: matches only in the appendix and audit (doc-drift rows).
- [ ] **Step 4: Hand to lead for reading; commit only on the user's OK**
  ```bash
  git add SCREEN_CAPTURE.md docs/superpowers/specs/2026-11-26-screen-capture-doc-design.md docs/superpowers/plans/2026-11-26-screen-capture-doc.md
  git commit -m "docs: add SCREEN_CAPTURE.md for Site Checks"
  ```
