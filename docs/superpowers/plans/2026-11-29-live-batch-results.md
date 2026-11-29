# Live Batch Results (Part A) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** In a Playwright spreadsheet run, each verified capture is stored and shown on `/sites` as soon as it is found, while the same single shared search per website continues.

**Architecture:** `PlacementSearch` gains an `on_found` hook fired the moment a target verifies. `capture_placements` stores that target in a background task right away and reports it to its caller. `spreadsheet_capture.run()` finishes the matching rows immediately. The page polls batch status every second while the blocking run request is pending.

**Tech Stack:** Python 3 / FastAPI / async Playwright, `unittest`; Next.js 16 / React 19 / TypeScript.

**Spec:** `docs/superpowers/specs/2026-11-29-live-batch-results-design.md`

## Global Constraints

- Still one shared search per website (Home → Articles → Categories); no per-row searches.
- A capture is shown only after it is verified **and** stored.
- Single manual search (`/api/ad-screenshots`) and extension batches are unchanged.
- A storage failure or callback failure affects only its own row; the search continues.
- No SSE/WebSocket and no background server jobs; the run request stays blocking.
- Poll interval 1 s while the run request is pending.
- Backend tests (from `backend/`): `.venv/Scripts/python.exe -m unittest <module> -v`. Frontend checks (from repo root): `npx tsc --noEmit` and `npx eslint .`.

## Review Focus

- A target stored by the callback is stored again at the end → it must be stored exactly once. Pinned in Task 2 (`test_found_target_stored_once`).
- The run request finishes before a background store task → the run must await outstanding store tasks before returning. Pinned in Task 2 (`test_run_waits_for_pending_store`).
- Client disconnect after an early capture → the row stays `completed` with its files. Pinned in Task 2 (`test_disconnect_keeps_live_completed_row`).
- A poll request fails while the run is pending → the page keeps waiting and shows the final batch when the run settles. Covered in Task 3 Step 2 (a try/catch around the poll; verified in review).
- Duplicate rows for the same pair → both rows complete on the first find. Pinned in Task 2 (`test_live_find_completes_duplicate_rows`).

---

### Task 1: Search fires `on_found` when a target verifies

**Files:**
- Modify: `backend/app/services/ad_search_service.py` (`PlacementSearch.__init__` ~91; success block ~981-987; near `outcomes` ~331)
- Test: `backend/tests/test_ad_search.py` (`MultiPlacementFixtureTests`)

**Interfaces:**
- Produces:
  - `PlacementSearch.on_found: Callable[[int, dict, bytes | None], None] | None`, default `None`. It is a plain attribute, set after `AdSearchService.create(request)`.
  - It is called synchronously, exactly once per target, right after `target.found = True`. Arguments: the target's index in request order, plus `self.found_outcome(target)`.
  - `PlacementSearch.found_outcome(target) -> tuple[dict, bytes | None]`: a deep-copied, finished result for that found target (`finish_target`, plus shared keys copied as in `results()`, `_video_bytes` included) and its image.
  - Exceptions raised by `on_found` are caught and logged (`self.log("found_callback_failed", ...)`). The target gets the warning "This capture could not be published immediately; it will be saved when the search ends." The search continues.

- [ ] **Step 1: Write failing tests**:
  - `test_on_found_fires_before_search_ends`: two targets, (24,167,IMAGE) on home and (24,168,IMAGE) on `/a1`. Build via `service.create(request)`, set `search.on_found` to record `(index, result["status"], len(search.pending_targets()))`, then `await search.run()` inside the same patches `search_many_run` uses. Expect exactly two records, the first `(0, "found", 1)`, the second index 1 with status `"found"`.
  - `test_on_found_error_does_not_stop_search`: `on_found` raises `RuntimeError` on its first call. Both targets end `found`, and target 0's warnings contain the warning text above.
  - `test_single_target_has_no_callback_effect`: `self.search()` on `document(IMAGE)` still returns `(dict, bytes)` with `status == "found"`. `on_found` stays `None`.
- [ ] **Step 2: Run** `-m unittest tests.test_ad_search.MultiPlacementFixtureTests -v` → the new tests FAIL.
- [ ] **Step 3: Implement** the attribute, `found_outcome`, and the guarded call in the success block.
- [ ] **Step 4: Run** `-m unittest tests.test_ad_search -v` → all PASS.
- [ ] **Step 5: Commit** `feat(search): report each verified placement as it is found`.

### Task 2: Store on find and complete batch rows live

**Files:**
- Modify: `backend/app/main.py` (`capture_placements` ~193-230)
- Modify: `backend/app/services/spreadsheet_capture.py` (`run` grouped Playwright branch ~146-200)
- Test: `backend/tests/test_multi_placement.py` (`CapturePlacementsTests`), `backend/tests/test_spreadsheet_capture.py` (`SpreadsheetApiTests`)

**Interfaces:**
- Consumes: `PlacementSearch.on_found`, `found_outcome` (Task 1); `AdSearchService.create`.
- Produces:
  - `capture_placements(body, request, on_found=None)`. When the service has `create`, it sets `search.on_found` to a handler that starts `asyncio.create_task(store_one(index, result, image))`.
  - `store_one` runs `store_ad_result`, records `{"result", "objects", "error"}` in `stored[index]`, then awaits `on_found(index, outcome)` if one was given. Exceptions from the caller's `on_found` are caught.
  - Before returning, and also on the disconnect path, it awaits every outstanding store task. Indexes already in `stored` are not stored again: their recorded outcome is used. Return shape is unchanged: one dict per target.
  - In `spreadsheet_capture.run()` (grouped Playwright), the `on_found(index, outcome)` handler maps `index` → pair → rows. Each row still `running` becomes `finish(row, result, objects)`, or `failed` with `error.message`. After `capture_many` returns, only rows still `running` are settled, as today.

- [ ] **Step 1: Write failing tests** (fakes are `SimpleNamespace` services providing `create`, which returns a fake search with an `on_found` attribute and a `run()` coroutine that calls `self.on_found(0, found_result, png())`, then waits on an `asyncio.Event`, then returns both targets):
  - `test_found_target_stored_once` (test_multi_placement): after `run` finishes, the `MemoryStorage` object count for target 0 is exactly 1.
  - `test_run_waits_for_pending_store` (test_multi_placement): with storage `upload` slowed by an `asyncio.Event` released after `run()` returns, `capture_placements` does not return before the upload completes. Element 0 has non-empty `objects`.
  - `test_row_completes_before_group_finishes` (test_spreadsheet_capture): start `run_item(0)` as a task. Once the fake search has called `on_found(0, ...)`, `GET` the batch: row for pair 0 is `completed` with a `result.screenshot`, other same-URL rows are `running`. Release the event; all rows settle.
  - `test_live_find_completes_duplicate_rows` (test_spreadsheet_capture): two rows with the same pair both become `completed` on the first `on_found`.
  - `test_disconnect_keeps_live_completed_row` (test_multi_placement): after `on_found(0, ...)`, simulate disconnect (`request.is_disconnected` → True). Element 0 has `error is None` with objects; the others have `CLIENT_DISCONNECTED`.
- [ ] **Step 2: Run** `-m unittest tests.test_multi_placement tests.test_spreadsheet_capture -v` → the new tests FAIL.
- [ ] **Step 3: Implement** per the Interfaces block.
- [ ] **Step 4: Run** the same modules, then the full suite once: `-m unittest discover -s tests -p "test_*.py"` → PASS.
- [ ] **Step 5: Commit** `feat(batch): store and complete rows as soon as each placement is found`.

### Task 3: Page shows rows updating during the run

**Files:**
- Modify: `lib/useSpreadsheetCapture.ts` (`run`, Playwright branch ~76-112)
- Modify: `SCREEN_CAPTURE.md` §4.4 notes (one line: Playwright batch rows complete live while the shared search continues)

**Interfaces:**
- Consumes: the backend from Task 2. `GET /api/spreadsheet-searches/{id}` returns rows completed mid-run.

- [ ] **Step 1: Mark the whole group searching locally.** Before calling `/items/{i}/run`, set every `pending` row with the same `url` as the clicked row to `running` in local state, not just the clicked row. Use the existing message "Searching homepage, articles, then categories...". Extension runs keep marking one row.
- [ ] **Step 2: Poll while the run is pending (Playwright only).**
  - Start `batchRequest(ticket, `/items/${index}/run`, {...})` without awaiting it, and track when it settles.
  - Until it settles: `await pause(1000)`, then `current = await batchRequest(ticket)` inside `try/catch` (ignore errors), then `setBatch(current)`.
  - Then `const started = await runPromise; current = started.batch; setBatch(current);`. Errors from `runPromise` propagate exactly as today.
- [ ] **Step 3: Verify** from the repo root: `npx tsc --noEmit` → no errors; `npx eslint .` → no new errors in `lib/useSpreadsheetCapture.ts`.
- [ ] **Step 4: Commit** `feat(sites): show batch captures live during the shared search`.
