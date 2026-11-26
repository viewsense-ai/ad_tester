# Multi-placement search — design

**Date:** 2026-11-26 · **Owner:** project lead · **Size:** project (core search loop change)

## Intent and why

A spreadsheet often holds several ViewSense tags for the **same website** (e.g. 4 slots on one portal). Today the batch runs one full, independent search per tag (`backend/app/services/spreadsheet_capture.py:137-167` → `capture_placement` → `PlacementSearch`). For N tags on one site that means N homepage loads, N link discoveries, N passes over the same articles and categories. A tag that is **not** on the site is the worst case: it burns the whole search budget (180 s default) before returning `not_found`.

Goal: **one search per website that hunts for all of that website's tags at once**. While browsing, every ViewSense network record and DOM candidate is checked against *all* still-missing publisher/slot pairs. When a pair verifies, its screenshot and/or recording (whatever the user selected) is captured immediately, the pair is marked found, and the search **resumes from that point** for the remaining pairs. It ends when every pair is found or the search limits are reached. Pairs never found are simply `not_found` — the publisher placed fewer ads than listed, which is a normal outcome.

Page-work complexity goes from **O(N × P)** page visits (N tags, P pages) to **O(P)**, with per-scroll-step detection cost O(N).

## Goals

- One shared Playwright search per (website URL, capture options) group in a spreadsheet batch.
- Visit order unchanged: **Home page → Article pages → Category pages** (including deferred "article that is really a category" pages before pending categories).
- Each found pair gets its **own** capture (screenshot and/or recording) and its own result, in the same shape as today, so storage, ZIP, downloads and the UI keep working unchanged.
- The search stops early as soon as all pairs are found.
- Verification rules per pair are exactly today's: exact identity, same-frame attributable ViewSense 2xx request, visible + media + stable signature, before/after re-check, recording re-check.

## Non-goals

- No frontend changes. No extension changes (extension batch items keep running one ticket per row).
- No change to `/api/ad-screenshots` behaviour or response shape (it becomes a search with one target).
- No change to discovery, ranking, Gemini, safety, recovery or storage logic.
- No cross-website sharing (different URLs = different searches).

## Anti-goals

- A capture that is "verified" for pair A using evidence from pair B (identity, network, frame or signature mixing between targets).
- Stopping the page after the first found pair while other pairs are still missing.
- Regressing single-placement behaviour or its existing tests (`backend/tests/test_ad_search.py`).
- Recordings for several pairs starving the search of time so later pages are never visited.

## Constraints (from the current code)

- Frontend batch loop (`lib/useSpreadsheetCapture.ts:76-78`) re-reads each row's state from the server reply and skips non-`pending` rows. So the backend may complete several rows in one `/items/{i}/run` call and the UI simply moves on. Rows in the group other than `i` show `pending` until that call returns — acceptable.
- One capacity slot (`MAX_CONCURRENT_CAPTURES`, `main.py:180-182`) covers the whole shared search.
- Batch URLs are already normalized to `https://<domain>/` (`workbook_reader.py:108-111`), so grouping by exact URL string is reliable.
- Response/result shape consumed by `store_ad_result` (`main.py:133-170`), `spreadsheet_capture.finish` (`:40-43`), `lib/screenshotApi.ts` validation and `CaptureResult.tsx` must stay as today per row.

## Approaches considered

- **A. One search, many targets — chosen.** `PlacementSearch` tracks a set of pending targets; detection checks all of them each scroll step; capture per target on verification; continue until all found or budget ends. Largest saving; deepest change.
- B. Survey pass then capture pass — rejected: pages with ads load twice; rotating/lazy ads can differ on revisit, so captures fail after a successful survey.
- C. Separate searches with shared link discovery — rejected: saves only discovery, not page loads/scrolling, which dominate.

## Design

### 1. Targets

New request shape internal to the search (not a new public endpoint):

- `MultiPlacementRequest`: `url`, `targets: list[(publisher_id, slot_id)]` (1–40, de-duplicated), `capture_screenshot`, `capture_recording`.
- `/api/ad-screenshots` builds it with one target. The batch builds it with the group's targets.
- Inside `PlacementSearch`, each target holds: ids, `status` (`pending`/`found`), per-target `result` dict (today's shape), `image`, `video`/recording metadata, `screenshots_tried` per page, `changed`/`obstructed`/`identity_seen` flags per page, and per-target `target_problem`.

### 2. Search loop (`ad_search_service.py:126-173`)

Same stages and order. Replace every `if self.result["status"] == "found": return` with **`if not self.pending_targets(): break/return`**. Article loop, deferred categories, pending categories and their budgets are unchanged. Link discovery on the homepage happens as today (it is needed if any target is still pending after the homepage).

### 3. Per-page inspection (`inspect_placement`, `:634-795`)

Per scroll step:

1. Overlay handling and `check_current_page` as today (once per step, not per target).
2. **One detection pass for all pending targets.** The detector takes the list of pending pairs, scans frames once, and returns candidates tagged with their pair. Network matching (`observer.matching(frame, pub, slot)`) stays per pair.
3. For each pending target's candidates, run today's verification and capture sequence unchanged (scroll into view, state, `target_problem` for that pair, access check, before → screenshot → after, evidence, optional recording, final re-check).
4. On success: fill that target's result (`found`, `found_page_type`, `final_url`, `evidence`), store its image/video, mark it found, and **continue** with the next target / next scroll step. Do not return.
5. After a capture, restore the scroll position to where the scan was before the capture (captures scroll the target into view) so the downward scan does not skip or repeat sections.
6. When no target is pending, end the page early.

After the scroll loop, per still-pending target, compute today's per-page outcome (`target_unverified` / `target_changed` / `obstructed` / `no_matching_tag`) from that target's own flags.

`attempts` stay one entry per visited page (shared), with a new `targets` map `{"<pub>/<slot>": {outcome, reason}}`. The page-level `outcome` becomes `found` if any target was found there, else the most severe per-target outcome.

### 4. Time budgets

- Overall search budget stays `AD_SEARCH_TIMEOUT_SECONDS` (180 s) **for the whole website**, not per target.
- Capture time must not starve the search: each verified capture extends the overall deadline and the current page deadline by the time that capture actually took (screenshot + verification + recording), capped at 45 s per capture.
- **Hard ceiling (lead's call):** the whole shared search, including all extensions, never runs past **330 s** from its start, measured from `PlacementSearch` creation. The frontend gives up on `/items/{i}/run` after 360 s (`lib/spreadsheetApi.ts:37`), and the frontend is out of scope, so the backend must always answer first. When the ceiling is reached, captures already made are kept and the remaining targets end as `budget_exhausted`. With many recorded targets on one site, not every target may get captured. That is accepted.
- Recording keeps its rule `min(40, remaining - 2)` against the (extended, ceiling-capped) remaining time.

### 5. Final status per target (`finish`, `:225-238`)

Each target gets its own `status` using today's rules, evaluated with search-level facts (budget exhausted, incomplete/blocked access, stop_host) plus that target's per-page outcomes:

- found → `found`.
- Otherwise today's precedence: `budget_exhausted` → `blocked`/`incomplete` → `target_unverified` (any of its per-page outcomes is target_unverified/obstructed/target_changed) → `not_found`.

**Per-target vs shared facts (lead's calls):**

- **Blocked ad resource is per target.** `target_problem` (401/403/429 or a challenge on *that pair's* ad request) marks only that target: its page outcome becomes `target_unverified`, it stops being checked on that page, and its own `incomplete` flag is set. It does **not** set the search-wide `self.incomplete`, does not stop inspection of other targets, and does not change other targets' status. Search-wide `incomplete` and `stop_host` stay driven only by page access (document blocked, challenge, rate limit) as today.
- **`summary` is built per target** with today's wording rules applied to that target's own status, because `spreadsheet_capture.finish` shows it as the row message. A found target reads "Verified placement captured."; a missing one reads "…target not observed." etc.
- `stage_summary`, `warnings`, `access`, `recovery`, `search_id` are shared search facts copied into every target's result. `coverage_complete` is the search-wide value AND the target's own `incomplete` flag. `stage_summary` "skipped" reason `target_already_found` applies only when **all** targets were found before that stage.

### 6. Return value and storage

`search()` returns `list[(result, image, video)]`, one per target in request order. `/api/ad-screenshots` takes the single element (unchanged response). `capture_placement` stores each found target's outputs via `store_ad_result` and returns `[(result, objects)]`.

### 7. Batch grouping (`spreadsheet_capture.py:137-167`)

On `POST /items/{i}/run` with `method=playwright`:

- Group = item `i` plus every other `pending` item with the same `url` (same capture options come from this request body).
- Mark all group items `running`, run one shared search, then `finish()` each item with its own result. Duplicate (publisher, slot) rows in the group map to the same target and receive the same result/object names.
- **Verified captures always survive (lead's call).** Failures are handled per target, not per group:
  - A screenshot failure for one target (today's `SCREENSHOT_FAILED` raise, `ad_search_service.py:697-700`) becomes that target's failure (`target_unverified` with the warning), not a search-wide raise. The search continues for the other targets.
  - On a browser crash, cancellation or ceiling timeout mid-search, `search()` still returns every target: found targets with their bytes, the rest with `budget_exhausted` / `incomplete`.
  - Storage runs per target. If one target's upload fails, only that row is `failed`. The other rows still get their files.
- Errors before any search work (`CAPACITY_BUSY`) → whole group back to `pending`. A client disconnect (499) → found targets are still stored and finished, and the rest are `failed` with the interruption message.
- Host-wide stop (`synchronize`, `:57-68`) is unchanged.
- `method=extension` is unchanged (one row per run).

### 8. Tests (backend, `unittest`)

- All existing `test_ad_search.py` / `test_spreadsheet_capture.py` tests pass unchanged (single target).
- Two targets on the homepage → both found, two screenshots, one homepage visit.
- Target A on homepage, target B on article 2 → A found on home, B found on article, search stops after article 2 (no categories).
- Target B absent → A found, B `not_found`, search ends at normal limits; no extra page visits beyond one pass.
- Two targets with same publisher, different slots in nested frames → no cross-target evidence (B's network record cannot verify A).
- Target A verifies, then target B lower on the same page is still found (scan continues after capture).
- Batch: 3 rows same URL + 1 row other URL → 2 searches; all 4 rows completed; ZIP contains each found file.
- Recording for 2 targets completes without the search running out of budget before the article stage.
- Ceiling: with captures forced slow, the shared search returns before 330 s, and found targets are kept.
- Target A's ad request returns 403. A is `target_unverified`, and B on the same page is still found with status `found`.
- A screenshot failure for A does not stop B from being found.
- Per-target `summary`: the found row and the missing row get different messages.

## Left to the builder

- Exact class/function names and where the target bookkeeping lives.
- Whether the multi-pair detection is one JS evaluate taking all pairs or a loop over pairs inside one frame pass.
- How `screenshots_tried` caps are reset per page/target.
- Log/trace event names for multi-target events.

## Calls made by the lead (check while reading)

- Budget is 180 s per website, plus per-capture extensions of up to 45 s each, under a hard 330 s ceiling so the backend always answers before the frontend's 360 s timeout (§4).
- Verified captures are kept whatever happens later. Errors are per target (§7).
- A blocked ad request affects only its own target (§5).
- `summary` is per target, because it becomes the row message (§5).
- Grouping key is exact URL + the run request's capture options; other pending rows in the group adopt this run's options.
- Rows other than the clicked one show `pending` in the UI until the shared search returns (no UI change).
- Page-level `attempt.outcome` aggregates targets; per-target detail goes in `attempt.targets`.
