# Multi-placement Search Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One Playwright search per website finds all of that website's publisher/slot pairs in a single Home → Article → Category pass, capturing each pair as it verifies, instead of one full search per pair.

**Architecture:** `PlacementSearch` (in `ad_search_service.py`) gains a list of `SearchTarget`s and runs one `ViewSenseDetector` per still-pending target on every scroll step. It captures each verified target and continues until none are pending or the budget ends. `main.py` gets `capture_placements()` (store per target). `spreadsheet_capture.py` groups pending Playwright rows by URL into one call. `/api/ad-screenshots` becomes a one-target search with an unchanged response.

**Tech Stack:** Python 3, FastAPI, Playwright (async), Pydantic v2, `unittest` (no pytest).

**Spec:** `docs/superpowers/specs/2026-11-26-multi-placement-search-design.md`

## Global Constraints

- Visit order: Home → Articles (≤ `AD_MAX_ARTICLES`) → deferred categories → pending categories (≤ `AD_MAX_CATEGORIES`). Unchanged.
- Overall budget `AD_SEARCH_TIMEOUT_SECONDS` (180 s) per website. Each verified capture extends the overall and page deadlines by its actual duration, capped at **45 s** per capture. Hard ceiling **330 s** from `PlacementSearch` creation.
- Per-pair verification is exactly today's (identity, same-frame 2xx ViewSense request for *that* pair, visible + media, before/after signature, recording re-check). No evidence crosses targets.
- Per-target result dicts keep today's shape (`status`, `requested_url`, `homepage_url`, `publisher_id`, `slot_id`, `found_page_type`, `final_url`, `evidence`, `attempts`, `warnings`, `summary`, `stage_summary`, `access`, `recovery`, `coverage_complete`, `search_id`, `recording`, `_video_bytes`).
- A blocked ad request (`target_problem`) affects only its own target. Search-wide `incomplete` / `stop_host` come only from page access.
- `summary` is per target. Verified captures are never discarded by a later failure.
- No frontend or extension changes. Targets 1–40 per search, de-duplicated.
- Test command (from `backend/`): `.venv/Scripts/python.exe -m unittest <module> -v`.

## Review Focus

- Two pairs whose ads sit in the **same iframe** → each pair verified only by its own network record. Pinned in Task 2 (`test_same_frame_two_slots_no_cross_evidence`).
- A pair verified near the bottom of a page after another pair was captured mid-page → the scan position is restored, not skipped. Pinned in Task 2 (`test_scan_continues_after_capture`).
- Duplicate rows (same URL, pub and slot) in one batch → both rows complete with the same files. Pinned in Task 5 (`test_duplicate_rows_share_result`).
- A group of rows where the clicked row is not the first pending one → the group still includes earlier pending rows with that URL. Pinned in Task 5 (`test_group_includes_earlier_pending_rows`).
- The browser crashes after one capture → the found row is kept and the others are `incomplete`. Pinned in Task 3 (`test_browser_failure_keeps_found_targets`).

---

### Task 1: Multi-target request schema

**Files:**
- Modify: `backend/app/schemas.py` (after `AdScreenshotRequest`, ~line 51)
- Create: `backend/tests/test_multi_placement.py`

**Interfaces:**
- Produces: `PlacementTarget(BaseModel)` with `publisher_id: str`, `slot_id: str` (same digit validator as `AdScreenshotRequest.validate_id`, reused rather than copied); `MultiPlacementRequest(CaptureOptions)` with `url: str` (1–4096), `targets: list[PlacementTarget]` (1–40, de-duplicated in order by `(publisher_id, slot_id)` in an `after` validator); `MultiPlacementRequest.from_single(request: AdScreenshotRequest) -> MultiPlacementRequest`.

- [ ] **Step 1: Write failing tests** in `tests/test_multi_placement.py`, class `MultiPlacementRequestTests`:
  - `test_targets_are_deduplicated_in_order`: targets `[("24","167"),("24","168"),("24","167")]` → `[("24","167"),("24","168")]`.
  - `test_rejects_non_digit_and_empty_targets`: `slot_id="16a"` and `targets=[]` and 41 targets each raise `ValidationError`.
  - `test_from_single_keeps_options`: `from_single(AdScreenshotRequest(url=..., publisher_id="24", slot_id="167", capture_recording=True))` has one target and `capture_recording is True`.
- [ ] **Step 2: Run** `.venv/Scripts/python.exe -m unittest tests.test_multi_placement -v` → FAIL (ImportError).
- [ ] **Step 3: Implement** the models in `app/schemas.py`. Move the digit check into a module-level helper used by both models.
- [ ] **Step 4: Run** the same command → PASS. Also run `-m unittest tests.test_api -v` → PASS.
- [ ] **Step 5: Commit** `feat(search): add multi-target placement request schema`.

### Task 2: Multi-target search core

**Files:**
- Modify: `backend/app/services/ad_search_service.py` (`AdSearchService` 26-33, `PlacementSearch.__init__` 38-78, `run` 126-173, `finish` 225-238, `finalize_stages` 240-271, `finalize_summary` 273-307, `inspect_placement` 634-795)
- Test: `backend/tests/test_ad_search.py` (new class `MultiPlacementFixtureTests(SearchFixture)` and helpers)

**Interfaces:**
- Consumes: `MultiPlacementRequest`, `PlacementTarget` (Task 1).
- Produces:
  - `class SearchTarget` in `ad_search_service.py`: attributes `publisher_id`, `slot_id`, `key` (`"<pub>/<slot>"`), `found: bool`, `incomplete: bool`, `result: dict` (today's shape, initialised as today's `self.result`), `image: bytes | None`, and per-page flags reset on each page: `detector: ViewSenseDetector`, `screenshots_tried: int`, `changed: bool`.
  - `PlacementSearch.__init__(settings, browser_service, assistant, request: MultiPlacementRequest)`; `PlacementSearch.targets: list[SearchTarget]`; `PlacementSearch.pending_targets() -> list[SearchTarget]`; `PlacementSearch.run() -> list[tuple[dict, bytes | None]]` (one per target, in request order; recording bytes stay in `result["_video_bytes"]` as today).
  - `AdSearchService.search_many(request: MultiPlacementRequest) -> list[tuple[dict, bytes | None]]`.
  - `AdSearchService.search(request: AdScreenshotRequest) -> tuple[dict, bytes | None]`, unchanged signature, implemented as `search_many(MultiPlacementRequest.from_single(request))[0]`.
  - Every `attempt` gains `targets: {key: {"outcome": str, "reason": str}}`. Page-level `attempt["outcome"]` = `"found"` if any target was found on that page, else the first non-`no_matching_tag` per-target outcome in the order target_unverified, target_changed, obstructed, else `no_matching_tag`.

Search-wide facts (`attempts`, `warnings`, `access`, `recovery`, `stage_summary`, `search_id`, `homepage_url`, `cleanup_reason`, `browser_mode`, `gemini_ranking`) live on the search and are copied into each target's result at the end of `run()`. `status`, `found_page_type`, `final_url`, `evidence`, `captured_at`, `recording`, `_video_bytes`, `summary`, `coverage_complete` are per target.

- [ ] **Step 1: Add fixture helpers** to `test_ad_search.py`:
  - `MULTI_LOADER`: like `LOADER`, but sets `container = document.querySelector('[data-pub-id="'+pub+'"][data-slotid="'+slotId+'"]')` and merges into an existing `window.AdServe._state.slots` map instead of replacing `window.AdServe`.
  - `multi_document(placements, links="", metadata="", spacer_px=0)`, where `placements` is a list of `(publisher, slot, content)`. For each entry it emits a `<div data-pub-id data-slotid style="width:728px;height:90px">content</div>` followed by its `<script src=".../adserve.min.js" data-pub-id data-slotid>`. `spacer_px` inserts a `<div style="height:{spacer_px}px">` between entries.
  - `SearchFixture.search_many_run(self, targets)`: same patches as `search()`, calls `service.search_many(MultiPlacementRequest(url=HOST + "/", targets=[...]))`, with `self.loader = MULTI_LOADER`.
- [ ] **Step 2: Write failing tests** in `MultiPlacementFixtureTests`:
  - `test_two_targets_on_homepage_one_visit`: home has (24,167,IMAGE) and (24,168,IMAGE) → both `status == "found"`, both images non-None, `self.visits == ["/"]`.
  - `test_home_and_article_then_stop`: home has (24,167,IMAGE) plus links to `/a1`, `/a2` and a nav `/section`; `/a2` has (24,168,IMAGE) with `og:type article` → statuses `found`/`found`, found page types `home`/`article`, `self.visits == ["/", "/a1", "/a2"]`.
  - `test_absent_target_is_not_found_single_pass`: home (24,167,IMAGE), no 168 anywhere, one article link → 167 `found`, 168 `not_found`, each path visited at most once.
  - `test_same_frame_two_slots_no_cross_evidence`: home has (24,167,IMAGE) and (24,168,IMAGE), but the fixture route returns 403 for `slotid=168` requests → 167 `found` and every `evidence["network"]` URL of 167 contains `slotid=167`; 168 is not `found`.
  - `test_scan_continues_after_capture`: `multi_document([(24,167,IMAGE),(24,168,IMAGE)], spacer_px=1400)`, `ad_max_scroll_steps=4` → both `found`, `self.visits == ["/"]`.
  - `test_per_target_summary_differs`: one found, one absent → the found summary is `"Verified placement captured."`, and the other summary is different and does not contain "captured".
  - `test_single_target_api_unchanged`: `self.search()` (existing helper) on `document(IMAGE)` returns a `(dict, bytes)` tuple with `status == "found"`.
- [ ] **Step 3: Run** `.venv/Scripts/python.exe -m unittest tests.test_ad_search.MultiPlacementFixtureTests -v` → FAIL (`AttributeError: search_many`).
- [ ] **Step 4: Implement**
  - `PlacementSearch.__init__` builds `self.targets` from `request.targets`; `self.request` stays for capture options and URL.
  - `run()`: replace each `if self.result["status"] == "found": return ...` with `if not self.pending_targets(): break` (same three places: after home, inside the article loop, inside the category loop). Final return builds the per-target list.
  - `inspect_placement()`: create `target.detector = ViewSenseDetector(t.publisher_id, t.slot_id)` and reset per-page flags for each pending target at page start. On each scroll step, after overlay and `check_current_page`, loop `for target in self.pending_targets()` and run today's candidate/verify/capture body with `target` in place of `self.request` ids and `self.result`.
  - On success, fill `target.result` / `target.image`, set `target.found = True`, record `attempt["targets"][key]`, then `await page.evaluate("y => scrollTo(0, y)", scan_y)` where `scan_y` is `scrollY` read at the start of the step, and continue with the next target. When `self.pending_targets()` is empty, return from `inspect_placement`.
  - The end-of-page outcome block (778-795) runs per pending target into `attempt["targets"]`, then sets the page-level outcome by the rule above.
  - `finish()` → `finish_target(target)` applying today's precedence with search-wide `self.incomplete` OR `target.incomplete`. `finalize_summary()` → per target with today's wording. In `finalize_stages()`, `target_already_found` applies only when `not self.pending_targets()`.
- [ ] **Step 5: Run** `.venv/Scripts/python.exe -m unittest tests.test_ad_search -v` → all PASS (old and new).
- [ ] **Step 6: Commit** `feat(search): search all pending placements in one pass per website`.

### Task 3: Per-target failure isolation and time budget

**Files:**
- Modify: `backend/app/services/ad_search_service.py` (`run` 126-191, `inspect_placement` capture block 673-747, `inspect` 607-632)
- Test: `backend/tests/test_ad_search.py` (`MultiPlacementFixtureTests`)

**Interfaces:**
- Consumes: Task 2's `SearchTarget`, `pending_targets()`.
- Produces: module constants `CAPTURE_EXTENSION_CAP_SECONDS = 45` and `SEARCH_CEILING_SECONDS = 330`; `PlacementSearch.extend_deadline(seconds: float) -> None` (extends `self.deadline` and the current page deadline by `min(seconds, 45)`, never past `self.started + 330`, and reschedules the overall `asyncio.timeout` handle kept as `self.overall_timer` plus `opened["inspection_timer"]`).

- [ ] **Step 1: Write failing tests**:
  - `test_blocked_ad_request_is_per_target`: the route returns 403 for `slotid=167` ad requests; home has both → 167 `status == "target_unverified"`, 168 `found`, and 168's `coverage_complete` is `True`.
  - `test_screenshot_failure_isolated`: patch `Page.screenshot` to raise `PlaywrightError` on its first call only → the first-verified target is `target_unverified` with a warning, and the other is `found` with an image.
  - `test_browser_failure_keeps_found_targets`: after the first target is found (patch `ViewSenseDetector.candidates` to raise `PlaywrightError` on the call after a capture) → `search_many` returns, not raises; the found target is `found`, the other is `incomplete`.
  - `test_capture_extends_budget_with_ceiling`: unit-test `extend_deadline`. With `started = t0`, `deadline = t0 + 180`, `extend_deadline(60)` gives `t0 + 225`. Repeated calls never exceed `t0 + 330`.
  - `test_two_recordings_reach_article_stage`: `capture_recording=True`, (24,167) on home and (24,168) on `/a1` with `ad_search_timeout_seconds=40` → both `found`, both have `recording` metadata, `"/a1" in self.visits`.
- [ ] **Step 2: Run** `-m unittest tests.test_ad_search.MultiPlacementFixtureTests -v` → the new tests FAIL.
- [ ] **Step 3: Implement**
  - `target_problem` sets `target.incomplete = True` and that target's page outcome. It does not set `self.incomplete` and does not `return` from the page.
  - The screenshot `PlaywrightError` without recording marks only that target and continues. Measure each capture (`time.monotonic()` before the screenshot, after the final re-check) and call `extend_deadline(elapsed)`.
  - In `run()`, store the outer `asyncio.timeout` as `self.overall_timer`. On `PlaywrightError`, if any target is found, mark the pending ones `incomplete` and return the list; otherwise raise `BROWSER_FAILED` as today. On `TimeoutError`, return the list with pending targets `budget_exhausted`.
- [ ] **Step 4: Run** `-m unittest tests.test_ad_search tests.test_recording tests.test_inspection_regressions -v` → PASS.
- [ ] **Step 5: Commit** `feat(search): isolate per-target failures and bound capture time`.

### Task 4: Multi-target capture endpoint plumbing

**Files:**
- Modify: `backend/app/main.py` (`capture_placement` 178-191, `ad_screenshot` 172-176, `SpreadsheetCaptures(...)` 193-196)
- Test: `backend/tests/test_multi_placement.py` (class `CapturePlacementsTests`, httpx ASGI harness copied from `test_spreadsheet_capture.SpreadsheetApiTests.asyncSetUp` using `MemoryStorage`)

**Interfaces:**
- Consumes: `AdSearchService.search_many` (Task 2).
- Produces: `async def capture_placements(body: MultiPlacementRequest, request) -> list[dict]` inside `create_app`. Each element is `{"result": dict, "objects": dict, "error": ApiError | None}` in target order. `SpreadsheetCaptures.__init__(extractor, storage, extension, capture, capture_many)`, where `capture_many` is `capture_placements`. `capture_placement(body, request)` keeps its signature and returns `(result, objects)` by calling `capture_placements(MultiPlacementRequest.from_single(body), request)[0]`, raising its `error` if set.

- [ ] **Step 1: Write failing tests** (fake `ad_search_service = SimpleNamespace(search_many=AsyncMock(...))`):
  - `test_each_found_target_stored_separately`: two found targets → `MemoryStorage` holds two PNG objects with different object names.
  - `test_upload_failure_affects_one_target`: storage `upload` raises `ApiError(503,"UPLOAD_FAILED",...)` for the first call only → element 0 `error.code == "UPLOAD_FAILED"`, element 1 stored with `error is None`.
  - `test_single_endpoint_response_unchanged`: `POST /api/ad-screenshots` with one found target → 200, body has `status == "found"` and a `screenshot.preview_url`, no `targets` key.
  - `test_disconnect_stores_found_then_marks_rest`: `search_many` side effect waits on an event. Simulate disconnect with `run_until_disconnect` patched to raise `ApiError(499,...)` after the search object reports one found target via `PlacementSearch.outcomes()` → found target stored, other element `error.code == "CLIENT_DISCONNECTED"`. If `outcomes()` access is impractical here, assert only that the found target is stored, and record a ruling.
- [ ] **Step 2: Run** `-m unittest tests.test_multi_placement -v` → FAIL.
- [ ] **Step 3: Implement** `capture_placements`. It keeps the same capacity gate, `validate_public_url` and `ensure_bucket` as `capture_placement`, runs `search_many` under `run_until_disconnect`, and calls `store_ad_result` per target inside `try/except ApiError`. Expose `PlacementSearch.outcomes()` (the current per-target list, safe to call mid-search) and `AdSearchService.create(request) -> PlacementSearch` so `capture_placements` can read found targets after a 499.
- [ ] **Step 4: Run** `-m unittest tests.test_multi_placement tests.test_api -v` → PASS.
- [ ] **Step 5: Commit** `feat(api): store multi-target search results per placement`.

### Task 5: Batch grouping by website

**Files:**
- Modify: `backend/app/services/spreadsheet_capture.py` (`__init__` 24-31, `run` 137-167)
- Modify: `backend/tests/test_spreadsheet_capture.py` (harness `asyncSetUp` 144-157 and `test_partial_success_zip_single_download_and_no_repeat` 172-190)
- Modify: `SCREEN_CAPTURE.md` §4.4 "Batch run" notes (one line: Playwright rows for the same website run as one shared search)

**Interfaces:**
- Consumes: `capture_many` (Task 4).
- Produces: none for later tasks.

- [ ] **Step 1: Update the harness and write failing tests**:
  - Harness: give `SimpleNamespace` both `search` (existing) and `search_many=AsyncMock(side_effect=lambda req: [self.capture(AdScreenshotRequest(url=req.url, publisher_id=t.publisher_id, slot_id=t.slot_id)) for t in req.targets])` (the per-target `capture` coroutines are awaited inside the helper).
  - Change `test_partial_success_zip_single_download_and_no_repeat` to call `run_item(0)` once → all 4 items completed, statuses `["found","found","not_found","found"]`, `search_many.await_count == 1`, and `run_item(1)` → 409. ZIP and download asserts unchanged.
  - `test_two_websites_two_searches`: placements 0-2 at `https://93.184.216.34/` and 3 at `https://93.184.216.35/` → `run_item(0)` completes 0-2 only, `run_item(3)` completes 3, `search_many.await_count == 2`.
  - `test_duplicate_rows_share_result`: two rows with the same URL, pub and slot → one target in the request (`len(req.targets) == 1`), both rows `completed` with the same `result["status"]`, and both downloadable.
  - `test_group_includes_earlier_pending_rows`: `run_item(2)` first → rows 0, 1, 2, 3 (same URL) all completed.
  - `test_capacity_busy_returns_group_to_pending`: `search_many` raises `ApiError(429,"CAPACITY_BUSY",...)` → 429 and all four rows `pending`.
  - `test_extension_method_still_one_row`: `run_item(0, "extension")` → only row 0 `running`, with `extension_ticket` set.
- [ ] **Step 2: Run** `-m unittest tests.test_spreadsheet_capture -v` → the new and changed tests FAIL.
- [ ] **Step 3: Implement** in `run()` for `method == "playwright"`:
  - Group = all `pending` items with `item["url"] == clicked["url"]`, plus the clicked item.
  - Mark the group `running`, build `MultiPlacementRequest` from the unique `(publisher_id, slot_id)` pairs, and call `self.capture_many`.
  - For each item, map its pair's element: `error` → item `failed` with `error.message`, else `self.finish(item, result, objects)`.
  - `CAPACITY_BUSY` (raised before any search) → whole group `pending` and re-raise. `CancelledError` / other exceptions → group `failed` as today. The extension branch is unchanged.
- [ ] **Step 4: Run the full backend suite** `.venv/Scripts/python.exe -m unittest discover -s tests -p "test_*.py" -v` → PASS. Also run `node --test ../extension/tests/verification.test.mjs` → 23 pass.
- [ ] **Step 5: Commit** `feat(batch): run one shared search per website`.

## Rulings recorded at planning time

- The spec says existing `test_spreadsheet_capture.py` tests pass unchanged. `test_partial_success_zip_single_download_and_no_repeat` runs 4 same-URL rows one by one and asserts 4 searches, which is exactly the behavior the spec removes. It is updated in Task 5 to assert the grouped behavior; all other existing tests stay as they are.
- The spec leaves multi-pair detection to the builder. This plan uses one `ViewSenseDetector` per pending target, which keeps per-target flags (`identity_seen`, `obstructed`) isolated for free. Page loads, the dominant cost, stay O(P).
