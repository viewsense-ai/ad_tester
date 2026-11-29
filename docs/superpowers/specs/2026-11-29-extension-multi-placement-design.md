# Extension multi-placement live search (Part B) — design

**Date:** 2026-11-29 · **Size:** project · **Builds on:** `2026-11-26-multi-placement-search-design.md` (Playwright shared search), `2026-11-29-live-batch-results-design.md` (Part A, live rows)

## Intent and why
A spreadsheet run with **Search with Chrome Extension** should behave like the Playwright run now does: **one search per website** in the user's Chrome tab that looks for all of that website's publisher/slot pairs at once (Home → Articles → Categories). Each pair is captured the moment it verifies (screenshot and/or recording, as selected), is **saved and shown on `/sites` immediately**, and the same search continues for the remaining pairs until all are found or the limits are reached. Pairs never found are simply `not_found`.

Why: today the extension handles one pair per job. A batch starts one full browser search per row (`spreadsheet_capture.py` extension branch), so N tags on one site means N complete passes, and a missing tag costs a whole search. Results are accepted only at the end (`/finish`).

## Goals
- One extension job per (website URL, capture options) group in a batch; order Home → Articles → Categories unchanged.
- Per-pair verification identical to today (`background.js` `matchingNetwork`, `target`, `capture` re-verification; backend evidence checks in `extension_capture.complete`), applied per pair. No evidence crosses pairs.
- Each verified pair is sent to the backend immediately (new `/found`), stored in MinIO, and its batch row(s) become `completed` while the search continues.
- The batch page shows extension rows updating live (reuse Part A's polling).
- Early stop when every pair in the job is found.

## Non-goals
- Playwright paths (done).
- Changing the security model of extension evidence (backend still trusts extension-reported evidence; known audit item H3). Out of scope.
- Automatic fallback between methods.

## Anti-goals
- A row shown `completed` before its capture passed backend evidence validation and was stored.
- One pair's network record or DOM candidate verifying another pair.
- Losing an already-stored capture if the search later fails, times out, or the tab is closed.
- Breaking the single manual extension search.

## Constraints
- Extension: Chrome MV3, `extension/viewsense-capture/` (manifest 1.3.1 → **1.4.0**). The inspector runs from `inspector.bundle.js`, generated from `inspector-template.js` by `backend/scripts/build_extension_detector.py`. The bundle must be regenerated after a template change.
- The publisher tab must stay active and focused for `captureVisibleTab` and recording (unchanged).
- Backend ticket store is in-memory (`ExtensionCaptures.jobs`, TTL 1200 s, cap 32).
- Frontend extension batch loop (`lib/useSpreadsheetCapture.ts`) polls `GET /api/spreadsheet-searches/{id}` once a second. Its current cap is 220 polls.
- Single manual extension search (`components/SiteChecker.tsx` → `POST /api/extension-searches` → poll `GET /api/extension-searches/{id}`) must keep working with the same `result` shape.

## Approaches
- **A. One extension job per website, many targets, live `/found` — chosen.** Mirrors the Playwright design. One pass per site, captures appear live.
- B. Keep one-pair jobs, reuse the tab and discovered links across jobs — rejected. Pages are still loaded and scrolled N times.
- C. Extension only reports which pairs it saw, then the backend re-captures with Playwright — rejected. It defeats the purpose of using the user's own browser (publisher blocks on headless).

## Design

### 1. Backend ticket model (`backend/app/services/extension_capture.py`)
- `issue(request)` accepts a `MultiPlacementRequest` (url, targets, capture options). The existing `AdScreenshotRequest` callers convert with `MultiPlacementRequest.from_single`.
- Each job gets `targets: [{publisher_id, slot_id, state: "pending"|"found"|"failed", result, object_name, recording_object_name}]`.
- `/start` response adds `targets: [{index, publisher_id, slot_id}]`. It keeps today's `publisher_id`/`slot_id` fields (= target 0) for compatibility.
- **New `POST /api/extension-searches/{id}/found`** (Bearer). Body: today's `/finish` found body (`final_url`, `page_type`, `evidence`, `image`, `recording_frames`, `recording_error`, `recording_scroll_distance`) plus `target_index`.
  - The job must be `running` and the target `pending`; otherwise 409 `EXTENSION_JOB_USED`.
  - It runs today's found-branch validation and storage (`complete()` logic) **for that target's pair only**, so evidence must name that target's publisher/slot.
  - On success the target becomes `found` with its result and object names, and the response is `{saved: true}`.
  - On an `ApiError` the target stays `pending` and the error is returned, so the extension may treat that pair as failed for this page and continue.
  - Body limit 26 MB, as for `/finish`.
- `/finish` now closes the job: body `{status, attempts}`. Every target still `pending` gets a result with that status (`not_found`, `blocked`, `budget_exhausted`, `incomplete`). Found targets keep theirs. A found-style `/finish` body (status `found` plus capture) is still accepted and treated as `/found` for target 0 followed by close, for compatibility.
- `GET /api/extension-searches/{id}` keeps `{state, message, result}`, where `result` is target 0's result (the single manual search uses this). It adds `results: [...]`, one per target, `null` while pending.
- The search-time limit stays `timeout_seconds` from `/start`, but the extension extends its own deadline after each capture by the capture's duration (≤ 45 s each, ceiling 330 s from start). `/start` returns `capture_extension_seconds: 45` and `ceiling_seconds: 330`.

### 2. Batch grouping (`backend/app/services/spreadsheet_capture.py`)
- The extension branch of `run()` groups rows like the Playwright branch: the clicked row plus every `pending` row with the same `url`, with unique pairs in order. It issues **one** ticket with all pairs, marks the group `running`, and stores on each row `extension_job` and `extension_target` (its pair index). It returns `{batch, extension_ticket}` as today.
- `synchronize(job)`: for each running extension row, read its ticket's `targets[extension_target]`. `found` → `finish(row, result, objects)` immediately (this gives the live update). Ticket `completed` → settle the remaining rows with their target result. Ticket expired or missing → `failed` (as today).
- `/abandon` abandons the whole group's ticket while it is still `pending`.

### 3. Extension (`extension/viewsense-capture/`)
- `run(job)`:
  - `job.targets` comes from `/start` (fallback: one target from `publisher_id`/`slot_id`).
  - `job.pending` is the set of target indexes not yet found.
  - It stops early when `job.pending` is empty.
  - `/finish` is sent at the end with the overall status for the rest.
- **Inspector:**
  - `inspector-template.js` gains `inspectMany(idsList)`, which returns, per frame, candidates tagged with the pair index. It uses one `executeScript` per frame, not one per pair.
  - `scroll(ids, index)` stays per pair.
  - `collect(job)` calls `inspectMany` with the pending pairs.
  - Regenerate `inspector.bundle.js` with the build script.
- `matchingNetwork(job, frame, ids)`, `target(job, frames, ids)` and `verificationReason(job, frames, ids)` take the pair explicitly. `job.requests` is recorded once and matched per pair.
- **Visit loop:** on each step, for each pending pair (in order):
  - `target(...)` finds a verified candidate → short settle → re-collect → `capture(job, fresh, ids)` (today's re-verification per pair) → `POST /found` with that pair's evidence.
  - On success, remove the pair from `job.pending`, extend the deadline, and continue with the next pair.
  - A capture or `/found` error marks that pair done **for this page only** and continues. A `TARGET_CHANGED` retry stays at one per pair per page.
  - After handling pairs, restore the scan position (a scroll cursor kept by the loop) before the page scroll step, so lower lazy-loaded slots are not skipped.
  - `scrollTarget` scrolls to the first pending pair's identity candidate if one exists, as today, otherwise scrolls the page.
  - The page ends early when no pending pair remains.
- **Recording:** `requestRecording(job, checked)` runs per pair, one at a time (unchanged mechanics).
- `attempts[]` entries gain `targets: {"<pub>/<slot>": {outcome, reason}}`. The page-level outcome is `found` if any pair was found on that page.
- **Manifest version 1.4.0.** The `ping` response adds `multi_target: true`.

### 4. Frontend (`lib/useSpreadsheetCapture.ts`, `lib/screenshotApi.ts` types only)
- Extension batch runs mark the whole same-URL group `running` locally (as Playwright does now).
- After `start`, poll until **every row in the group** is no longer `running`, not just the clicked row. Raise the poll cap to cover the 330 s ceiling plus margin: **360 polls at 1 s**.
- If `ping` lacks `multi_target: true` while the batch has more than one row for that website, show: "Reload the ViewSense extension in chrome://extensions (version 1.4.0) and refresh this page to search several placements at once."
- Single manual extension search: unchanged code path. It reads `status.result` as before.

## Tests
- **Backend (`unittest`):**
  - `/found` stores one pair and returns `{saved: true}`. The target becomes `found`, and `GET` shows `results[i]` while the job is still `running`.
  - Evidence naming a different pair is rejected with 422 `UNVERIFIED_EXTENSION_CAPTURE`, and the target stays `pending`.
  - A second `/found` for the same target returns 409.
  - `/finish` settles the remaining targets with its status, and the found targets keep their results.
  - A legacy found-style `/finish` for a single target still works (the single manual search).
  - Batch grouping issues one ticket for same-URL rows. A row completes on `GET` as soon as its target is `found`, while siblings stay `running`. Expiry fails only unsettled rows.
- **Extension (`node --test extension/tests/verification.test.mjs`):**
  - The per-pair `matchingNetwork` / `target` select only their own pair when two pairs share a frame.
  - The visit loop sends `/found` for pair A and keeps searching for pair B (fake chrome APIs, following the existing test style).
- **Frontend:** `npx tsc --noEmit`, `npx eslint .`.
- **Manual:** reload extension 1.4.0. A 2-tag workbook with Search with Chrome Extension shows the first capture before the search ends.

## Calls made by the lead (from the builder check)
- `/found` returning 409 means "this pair is already stored": the extension drops it from `job.pending` and does not re-capture it. A `/found` timeout or other error marks the pair failed for this page only, and it stays pending for later pages.
- The frontend identifies the extension group by the same `url` and the `running` state, the same rule as the Playwright branch. The batch view does not expose `extension_job`.
- `job.recordingFailure` is reset per pair, so one pair's recording failure doesn't change another pair's attempt reason.
- The `job.requests` record cap (today 160) scales with the number of pairs (`160 + 40 × (targets − 1)`), so request records are not dropped for large groups.
- `matchingNetwork` / `target` / `verificationReason` fall back to `job.ids` when no pair is passed, so existing callers and tests keep working.

## Left to the builder
Exact helper names in `background.js`, how `inspectMany` shares code with `inspect`, poll-loop structure, log/trace wording.
