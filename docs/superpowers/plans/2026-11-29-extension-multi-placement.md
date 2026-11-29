# Extension Multi-placement Live Search (Part B) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A spreadsheet run with Search with Chrome Extension runs one extension search per website that captures every pair as it verifies, saves it immediately via a new `/found` endpoint, and shows it live, while the search continues.

**Architecture:** The backend extension ticket holds a list of targets: `/found` stores one pair at a time, `/finish` closes the job, and `GET` exposes per-target results. Batch grouping issues one ticket per website, and `synchronize` completes rows as their targets are found. The extension (v1.4.0) checks every pending pair per scroll step using `inspectMany` and per-pair network matching. The page reuses Part A's live polling for extension groups.

**Tech Stack:** Python/FastAPI (`unittest`); Chrome MV3 JS (`node --test`, vm-loaded `background.js`); Next.js/TypeScript.

**Spec:** `docs/superpowers/specs/2026-11-29-extension-multi-placement-design.md`

## Global Constraints

- One extension job per (website URL, capture options) group. Order Home → Articles → Categories unchanged.
- Per-pair verification identical to today, applied per pair. No evidence crosses pairs. A row is `completed` only after backend validation and storage.
- `/found` body limit 26 MB. Errors: 409 `EXTENSION_JOB_USED` (job not running or target not pending), 422 `UNVERIFIED_EXTENSION_CAPTURE` (bad evidence).
- Deadline extension per capture ≤ **45 s**, ceiling **330 s** from start. `/start` returns `capture_extension_seconds: 45`, `ceiling_seconds: 330`.
- `job.requests` cap = `160 + 40 × (targets − 1)`.
- Manifest version **1.4.0**. `ping` adds `multi_target: true`.
- Frontend extension-group poll cap **360 polls at 1 s**. Reload message, verbatim: "Reload the ViewSense extension in chrome://extensions (version 1.4.0) and refresh this page to search several placements at once."
- Single manual extension search unchanged: it reads `GET .../{id}` `result` (= target 0).
- Commands: backend from `backend/`: `.venv/Scripts/python.exe -m unittest <module> -v`. Extension: `node --test extension/tests/verification.test.mjs`. Frontend from root: `npx tsc --noEmit`, `npx eslint .`.

## Review Focus

- Two pairs whose candidates sit in the same frame → each verified only by its own network record. Pinned in Task 3 (`per-pair target ignores the other pair's request`).
- `/found` called after `/finish` or for an already-found target → 409, nothing stored twice. Pinned in Task 1 (`test_found_after_finish_or_twice_is_409`).
- The user closes the publisher tab after pair A was found → A's row stays completed; others fail on expiry. Pinned in Task 2 (`test_expiry_keeps_found_rows`).
- Old extension (1.3.1) with a multi-row website group → clear reload message, no silent single-pair search. Covered in Task 4 Step 1 (reviewed; no frontend test framework).
- A pair whose capture fails on the home page is still searched on later pages. Pinned in Task 3 (`a failed pair stays pending for later pages`).

---

### Task 1: Multi-target extension ticket and `/found`

**Files:**
- Modify: `backend/app/services/extension_capture.py` (`issue` 83-92, `register` routes 121-205, `complete` 207-332)
- Test: `backend/tests/test_extension_capture.py`

**Interfaces:**
- Consumes: `MultiPlacementRequest`, `MultiPlacementRequest.from_single` (`app/schemas.py`).
- Produces:
  - `ExtensionCaptures.issue(request: MultiPlacementRequest | AdScreenshotRequest) -> {"id", "token"}` (converts single requests). Job keys add `targets: list[dict]`; each target dict has `publisher_id`, `slot_id`, `state` (`pending|found|failed`), `result`, `object_name`, `recording_object_name`.
  - `/start` response adds `targets: [{"index", "publisher_id", "slot_id"}]`, `capture_extension_seconds: 45` and `ceiling_seconds: 330`.
  - `POST /api/extension-searches/{id}/found` with body = found body + `target_index` → `{"saved": True}`.
  - `/finish` closes the job and settles pending targets.
  - `GET` adds `results: list[dict | None]`.
  - Helper `ExtensionCaptures.target_result(job, index) -> dict | None`, used by Task 2.

- [ ] **Step 1: Write failing tests** in `ExtensionCaptureTests` (reuse the existing valid-evidence/PNG helpers in that file):
  - `test_found_stores_one_pair_while_running`: issue 2 targets, `/start`, `/found` for index 1 with evidence naming pair 1 → 200 `{"saved": true}`. `GET` → `state == "running"`, `results[1]["status"] == "found"` with a screenshot, `results[0] is None`.
  - `test_found_rejects_evidence_for_another_pair`: `/found` index 0 with evidence naming pair 1 → 422 `UNVERIFIED_EXTENSION_CAPTURE`; target 0 is still pending (a later valid `/found` for index 0 succeeds).
  - `test_found_after_finish_or_twice_is_409`: a second `/found` for the same index → 409, and `/found` after `/finish` → 409. Storage holds one object per found pair.
  - `test_finish_settles_pending_targets`: after `/found` index 0, `/finish {status:"not_found"}` → `results[0]` is `found`, `results[1]["status"] == "not_found"`, and `state == "completed"`.
  - `test_legacy_found_finish_still_works_single_target`: the existing single-target found-style `/finish` path saves and `GET.result` is `found` (an existing test may already cover this; keep it passing).
  - `test_start_lists_targets_and_limits`: `/start` contains `targets` (2 entries with indexes), `capture_extension_seconds == 45` and `ceiling_seconds == 330`, plus legacy `publisher_id`/`slot_id` = target 0.
- [ ] **Step 2: Run** `-m unittest tests.test_extension_capture -v` → the new tests FAIL.
- [ ] **Step 3: Implement.** Factor today's found-branch of `complete()` into `store_found(job, target_index, body) -> dict` (validation against that target's pair, PNG/recording decode, upload, result build), and use it from both `/found` and the legacy found-style `/finish`.
- [ ] **Step 4: Run** `-m unittest tests.test_extension_capture tests.test_api -v` → PASS.
- [ ] **Step 5: Commit** `feat(extension-api): accept several placements per ticket with live /found`.

### Task 2: One extension ticket per website in batches

**Files:**
- Modify: `backend/app/services/spreadsheet_capture.py` (`run` extension branch, `synchronize` 45-68, `abandon` 180-189)
- Test: `backend/tests/test_spreadsheet_capture.py`

**Interfaces:**
- Consumes: `ExtensionCaptures.issue(MultiPlacementRequest)`, job `targets`, `target_result(job, index)` (Task 1).
- Produces: rows carry `extension_job` and `extension_target` (stripped from `view`, like `extension_job` today).

- [ ] **Step 1: Write failing tests**:
  - `test_extension_run_issues_one_ticket_per_website`: 3 rows at the same URL plus 1 row elsewhere. `run_item(0, "extension")` → exactly one ticket with 3 targets, rows 0–2 `running`, row 3 `pending`, and `extension_ticket` returned.
  - `test_extension_row_completes_when_its_target_is_found`: after `run_item(0, "extension")`, mark the ticket's target 1 `found` (via the real `/found` endpoint with valid evidence, or by setting job state as other tests do). `GET` batch → row 1 `completed`, rows 0 and 2 `running`.
  - `test_expiry_keeps_found_rows`: target 0 found, then the ticket expires → row 0 stays `completed`, rows 1 and 2 `failed` with "The extension search expired without a result.".
  - `test_extension_abandon_fails_whole_group_while_pending`: `/abandon` before `/start` → all 3 rows `failed`, and the ticket is removed.
  - `test_extension_duplicate_rows_share_target`: two identical rows map to one target and both complete together.
- [ ] **Step 2: Run** `-m unittest tests.test_spreadsheet_capture -v` → the new tests FAIL.
- [ ] **Step 3: Implement** grouping (same rule as the Playwright branch), with per-row `extension_target`. `synchronize` settles rows from `target_result` (found → `finish` now; ticket completed → settle all; expired/missing → fail only rows still running). `abandon` fails the whole group.
- [ ] **Step 4: Run** `-m unittest tests.test_spreadsheet_capture tests.test_extension_capture -v` → PASS, then the full backend suite once.
- [ ] **Step 5: Commit** `feat(batch): one extension search per website with live rows`.

### Task 3: Extension searches all pending pairs in one pass

**Files:**
- Modify: `extension/viewsense-capture/inspector-template.js` (add `inspectMany`), then regenerate `extension/viewsense-capture/inspector.bundle.js` via `backend/.venv/Scripts/python.exe backend/scripts/build_extension_detector.py`
- Modify: `extension/viewsense-capture/background.js` (`collect` 169-231, `matchingNetwork` 249, `target` 262, `verificationReason` 277, `scrollTarget` 299, `capture` 325, `visit` 367-447, `run` 449-481, ping response 61-64, request cap)
- Modify: `extension/viewsense-capture/manifest.json` (version `1.4.0`)
- Test: `extension/tests/verification.test.mjs`; `backend/tests/test_extension_capture.py::test_bundle_matches_current_detector_and_manifest_is_generic` must still pass.

**Interfaces:**
- Consumes: `/start` `targets`, `capture_extension_seconds`, `ceiling_seconds`; `POST /found` (Task 1).
- Produces:
  - `window.__viewSenseExtension.inspectMany(idsList)` → per-frame candidates, each with `pair` (index into `idsList`), plus today's candidate fields.
  - `matchingNetwork(job, frame, ids = job.ids)`, `target(job, frames, ids = job.ids)`, `verificationReason(job, frames, ids = job.ids)`.
  - `capture(job, found, ids = job.ids)`.
  - `job.targets: [{index, publisherId, slotId}]`, `job.pending: Set<number>`.

- [ ] **Step 1: Write failing node tests** in `verification.test.mjs` (same vm/fake-chrome style as the existing tests):
  - `per-pair target ignores the other pair's request`: one frame with candidates for pairs A and B and only A's ViewSense request → `target(job, frames, A)` returns A's candidate, `target(job, frames, B)` returns `null`.
  - `visit sends /found for pair A and keeps searching for pair B`: stub `api` to record paths, and stub `collect` to return A verified at step 0 and B verified at step 1 → the recorded calls contain two `/found` calls (target_index 0, then 1) and the visit continues after the first.
  - `a failed pair stays pending for later pages`: `/found` for A rejects once on the home visit → `job.pending` still contains A after the visit, and B's `/found` is still sent.
  - `ping reports multi_target and version 1.4.0`.
- [ ] **Step 2: Run** `node --test extension/tests/verification.test.mjs` → the new tests FAIL, and the existing 23 still pass.
- [ ] **Step 3: Implement** per spec §3 and the "Calls made by the lead" section:
  - 409 from `/found` → drop the pair from `job.pending`.
  - Other `/found` or capture errors → the pair is done for this page only.
  - `recordingFailure` is reset per pair.
  - Request cap `160 + 40 × (targets − 1)`.
  - Scroll cursor restored after handling pairs.
  - Deadline extended per capture ≤ 45 s, never past `start + 330 s`.
  - Early page and job stop when `job.pending` is empty.
  - Then regenerate the bundle.
- [ ] **Step 4: Run** `node --test extension/tests/verification.test.mjs` → all pass. Then `-m unittest tests.test_extension_capture -v` (from `backend/`) → the bundle test passes.
- [ ] **Step 5: Commit** `feat(extension): search all placements of a website in one pass (v1.4.0)`.

### Task 4: Page shows extension groups live

**Files:**
- Modify: `lib/useSpreadsheetCapture.ts` (extension branch of `run`)
- Modify: `lib/extensionCapture.ts` (return type gains `multi_target?: boolean`)
- Modify: `SCREEN_CAPTURE.md` §4.2/§4.4 notes (one line each: extension v1.4.0 searches all of a website's placements in one pass and shows rows live)

**Interfaces:**
- Consumes: backend Tasks 1–2 (rows complete live during an extension group).

- [ ] **Step 1: Capability check.** After `ping`, if `!extension.multi_target` and the clicked row's URL has more than one pending row, throw the reload message from Global Constraints.
- [ ] **Step 2: Group marking and polling.** Mark the whole same-URL pending group `running` locally (as the Playwright branch does). After `start`, poll `batchRequest(ticket)` every 1 s and `setBatch`, until no row with that URL is `running`, or 360 polls. Keep today's timeout error text for the cap. The extension retry/abandon logic is unchanged.
- [ ] **Step 3: Verify** `npx tsc --noEmit` → no errors; `npx eslint .` → no new errors.
- [ ] **Step 4: Commit** `feat(sites): show extension batch captures live`.
