# Live batch results (Part A) — short design

**Date:** 2026-11-29 · **Size:** small change · **Builds on:** `2026-11-26-multi-placement-search-design.md`

## Intent
In a spreadsheet run with **Search with Playwright**, each verified capture appears on the `/sites` page **as soon as it is found**, while the same single shared search keeps looking for the website's remaining placements. Today the shared search only reports when the whole website search ends (up to ~330 s), so early captures stay hidden.

## Goals
- Keep the optimization: still **one shared search per website** for all its tags (Home → Articles → Categories). No return to one-search-per-row.
- A found placement is stored in MinIO and its row becomes `completed` with its preview **immediately**.
- The page shows rows updating about once per second during the search.

## Non-goals
- Extension batches (that is Part B, next).
- Single manual search (`/api/ad-screenshots`) — unchanged.
- No new connection types (no SSE/WebSocket), no background server jobs.

## Anti-goals
- A capture shown before it is verified and stored.
- Losing a shown capture if the search later fails or the tab closes.

## Approaches
- **1. Keep the blocking run request, and poll batch status while it runs — chosen.** Smallest change. Disconnect handling and the capacity gate are unchanged. Closing the tab stops the search, but saved captures stay.
- 2. Background server job with polling only: rejected. It needs unattended job management, cancellation and busy-state handling.
- 3. Server push (SSE/WebSocket): rejected. A new transport for at most a 1 s gain.

## Design
1. **Search → callback.** `PlacementSearch` accepts an optional `on_found(target)` async callback, called right after a target is verified (screenshot/recording bytes ready, final re-check passed). The search then continues as today. A callback failure is logged as a warning on that target and never stops the search.
2. **Store on find.** `capture_placements(body, request, on_found=None)` passes a callback that runs `store_ad_result` for that target immediately and then calls the caller's `on_found(target_index, result, objects, error)`. At the end, targets already stored are not stored again.
3. **Batch rows update on find.** `spreadsheet_capture.run()` (Playwright, grouped) passes an `on_found` that calls `finish(row, result, objects)` for every row mapped to that pair (or marks it `failed` on a storage error). After the search, only rows still `running` are finished from the final outcomes.
4. **Page polls during the run.** In `lib/useSpreadsheetCapture.ts`, for the Playwright method:
   - Start the `/items/{i}/run` request without waiting on it.
   - While it is pending, call `GET /api/spreadsheet-searches/{id}` every 1 s and `setBatch(...)`.
   - When it resolves, set the final batch and continue to the next pending row.
   - The whole group shows "Searching…" (the server already marks it `running`).
   - Poll errors are ignored until the run request settles.
5. **UI.** No new components. Existing `SpreadsheetResults` cards render `completed` rows (preview + download) as they arrive. Counts, progress bar and the ZIP button update live.

## Tests
- **Backend:**
  - With two targets where A is found early, the `on_found` callback fires for A before `run()` returns. A's row is `completed` with its object name while B's row is still `running`, as read via a concurrent GET during a slowed search.
  - A storage failure inside the callback marks only that row `failed`, and the search continues.
  - A target stored in the callback is not stored twice.
- **Frontend:** `npx tsc --noEmit` and `npx eslint .` pass. Manual check: a 2-tag workbook shows the first capture before the search finishes.

## Left to the builder
Callback signature details, poll-loop structure, and how the "already stored" flag is tracked.
