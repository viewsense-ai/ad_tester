# Final fix report

1. Per-pair page outcomes/status (backend only; background.js unchanged, so no node test change).
   - base_result: when attempt.targets["<pub>/<slot>"] is a dict, that entry's outcome/reason replace the page-level ones (same 40/240 limits).
   - close(): per-target status computed on the backend: if the job status is not_found and the target's own attempts include an "incomplete" entry, its status is "incomplete". blocked/budget_exhausted/incomplete job statuses and the single-target/legacy flow are unchanged (no targets key -> page-level values as before). Chosen over target_statuses in /finish as simpler, no protocol change.
   - Tests (backend/tests/test_extension_capture.py): test_finish_uses_each_pairs_own_page_outcome, test_finish_marks_pair_incomplete_from_its_own_entries. RED before fix ('found' != 'not_found'; 'not_found' != 'incomplete'), GREEN after.
2. SCREEN_CAPTURE.md: 1.3.1 -> 1.4.0 (architecture diagram, manifest line, drift table); removed stale line ranges for useSpreadsheetCapture.run().
3. lib/useSpreadsheetCapture.ts: old-extension check counts unique pending publisher_id/slot_id pairs per URL.

Suites: extension+spreadsheet 60 OK; full backend 270 OK; node 33/33 pass; tsc clean; eslint 0 errors, 1 pre-existing warning (extension/tests/verification.test.mjs:355 unused 'job').
