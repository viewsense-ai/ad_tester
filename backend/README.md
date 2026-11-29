# ViewSense placement capture: Windows setup

Automatic blocked-page recovery is documented in [RECOVERY.md](RECOVERY.md).
Site Checks offers two independent search buttons: Playwright and
[Chrome Extension](../extension/viewsense-capture/README.md), using the same three
inputs. Attached Chrome and its automatic fallback have been removed.
Legacy API requests with `method=auto` now run only Playwright.

Next.js and FastAPI run directly on Windows. MinIO runs in Docker Desktop with Linux
containers and a persistent named volume. Playwright uses installed Google Chrome,
as approved for this prototype. Keep the existing Chrome installation available.

The manual Site Checks form at `/sites` takes three inputs: Website URL,
Publisher ID, and Slot ID on the left. A spreadsheet upload box on the right automates
multiple placements using the same two search buttons underneath.
The separate Ad Tag Taster at `/` is preserved. The plain
`POST /api/screenshots` endpoint also remains available for compatibility.

## Screenshots and eight-second recordings

Under the spreadsheet box, select **Screenshot**, **Screen record (8s)**, or both.
These options also apply to manual URL/Publisher ID/Slot ID searches. The same two
search buttons are used; neither is enabled when no output is selected.

Recording starts only after exact placement, visible creative, and attributable
successful network evidence are verified. The page stays in the same browser session.
A small scroll down and back (or up and back near a page boundary) keeps the target
and its ancestor frames visible. The target is checked during recording. Pages with
no safe scroll room remain still and report that limitation. No ad is clicked.

Clips are silent H.264 MP4 files, encoded and checked to be eight seconds long using
the FFmpeg binary bundled by the pinned `imageio-ffmpeg` dependency. No system FFmpeg
installation is needed. Install the backend dependencies from the project root:

```powershell
& .\backend\.venv\Scripts\python.exe -m pip install -r backend/requirements.txt
```

The eight seconds describe the saved clip, not the total processing time. Real news
pages can take additional time to flush the browser encoder and save the file.
Playwright finalization is bounded to 20 seconds, and the complete capture phase to
40 seconds within the existing overall search deadline. Failures now identify the
recording stage/code instead of silently swallowing a save timeout. Any independently
verified screenshot is retained.

Both methods record automatically after verification. Reload extension version
1.3.0 in `chrome://extensions`, approve its `debugger` permission once, and
refresh Site Checks. No per-recording toolbar click or sharing picker is needed.
The extension attaches only to its created publisher tab and captures timed JPEG
frames; FastAPI validates their dimensions, timing and size, then encodes eight seconds
with the pinned imageio-ffmpeg encoder. Chrome's standard debugging indicator remains
visible. Canceling it stops recording. Keep the publisher tab and Chrome window active
and close DevTools on that tab. The extension uses your existing Chrome session;
it does not copy profiles or open a remote debugging port. It does not record the
desktop, other tabs, microphone or audio.

Verified PNGs and MP4s are stored privately in MinIO. Download either file
individually, or both in a spreadsheet ZIP. A failed/declined recording preserves
any verified screenshot; a failed screenshot preserves any verified recording.
Recording-only searches never return a PNG in place of a video. A changed or hidden
target invalidates the recording. Temporary recordings are cleaned up after encoding.

API options on `/api/ad-screenshots`, `/api/extension-searches`, and spreadsheet
`.../items/{index}/run`: `capture_screenshot` (default true), `capture_recording`
(default false). At least one must be true. Results add optional `recording` metadata,
signed preview/download URLs, measured duration, and size. MP4 uploads are capped
at 12 MB and extension result bodies at 26 MB. Spreadsheet recording downloads use
`.../items/{index}/recording`; ZIPs include every successful selected output.

Integration checks from `backend`: `python -m tests.spreadsheet_playwright_check --recording`
and `python -m tests.extension_integration_check --recording`. The latter verifies
automatic recording in an isolated Chrome profile without invoking a toolbar action.
Add `--spreadsheet` to check automatic multi-placement recording and ZIP downloads.

## Spreadsheet batch capture

1. Open `/sites`. Use the fields on the left or the spreadsheet box on the right.
2. Drop an `.xlsx` file or click the box to browse. Gemini maps the publisher
   domain to the ViewSense tags, and the server verifies every returned source ID
   against the workbook. The publisher domain must appear in a text cell or filename.
   Supported tags contain `data-pub-id` and `data-slotid` on a ViewSense script.
3. The box shows the filename and placement count. Duplicate URL/Publisher ID/Slot ID
   combinations are searched once. Remove the file with its × button to use manual input.
4. Click **Search with Chrome Extension** or **Search with Playwright** underneath. The
   extension uses its existing setup; keep its publisher tab active during capture.
   The app runs placements sequentially, retaining the existing homepage → articles →
   categories order and exact placement/visible creative/network checks. Keep the app
   open while searching.
5. Download any verified PNG/WebM or **Download all captures (ZIP)**. A missing or
   unverified ad has no capture and does not discard other successful captures.
   Evidenced rate limits or host-wide restrictions stop unvisited placements for that
   publisher, with a specific reason.

Limits: 5 MB compressed workbook, bounded XML/text, 40 ad codes. Batches expire two hours
after upload or the most recent placement start (also on backend restart).
Gemini must be enabled with an accessible model and
server-side key; extraction failure is reported explicitly. Temporary Gemini server
errors receive one retry within a 35-second total limit. Service unavailability (503),
quota/rate limits (429), credentials, and invalid mappings have separate error messages.
Workbook text is untrusted
data; formulas, macros, scripts, and external links are not executed. XLSX parsing uses
Python's standard library; no new dependency or Excel installation is needed.

Batch status/capabilities are held in memory. PNGs remain private in MinIO after the
batch expires. ZIP and individual batch downloads use backend-owned object references,
not URLs submitted by the client. Individual images are limited to 16 MB, ZIPs to 160 MB.
Preview links use the existing signed URL expiry.

API: upload the raw XLSX body to `POST /api/spreadsheet-searches?filename=ads.xlsx`.
Subsequent requests require the returned capability as an Authorization bearer token:
`GET /api/spreadsheet-searches/{id}`, `POST .../items/{index}/run` with
`{"method":"playwright"}` or `{"method":"extension"}`, `GET .../items/{index}/image`,
and `GET .../zip`. The browser client handles extension start and status polling.

Checks: `python -m unittest tests.test_spreadsheet_capture` from `backend`, and
`python -m tests.extension_integration_check --spreadsheet` for the isolated Chrome
extension + real MinIO + Next.js batch integration. Publisher responses in the latter
are controlled fixtures, not a claim that every live publisher placement is served.
`python -m tests.spreadsheet_playwright_check` checks sequential real Playwright capture,
private MinIO storage, partial success, and ZIP/individual downloads with fixtures.

## Install once (PowerShell, project root)

```powershell
cd "E:\AI projects\ad_tester-main\ad_tester-main"
docker version
docker compose version
py -m venv backend/.venv
& backend/.venv/Scripts/python.exe -m pip install -r backend/requirements.txt
npm ci
if (!(Test-Path backend/.env)) { Copy-Item backend/.env.example backend/.env }
if (!(Test-Path .env.minio)) { Copy-Item .env.minio.example .env.minio }
if (!(Test-Path .env.local)) { Set-Content .env.local 'NEXT_PUBLIC_BACKEND_URL=http://localhost:8000' }
```

Choose a long local MinIO password in root `.env.minio`. Match its user/password in
`backend/.env` using `MINIO_ACCESS_KEY` and `MINIO_SECRET_KEY`. Existing credentials
and storage volumes were preserved. Actual environment files are ignored by `.gitignore`;
only the example files are intended for source control. This folder currently has no
`.git` directory, so Git status/check-ignore cannot verify an index here.

## Start three services

Run each host server in a separate PowerShell terminal from the project root.
If a server is already running, use it or stop it with Ctrl+C before starting another.
Port-in-use errors mean there is already a listener; do not start duplicate servers.

MinIO (Docker):

```powershell
docker compose --env-file .env.minio up -d --build minio
docker compose --env-file .env.minio ps
(Invoke-WebRequest -Uri 'http://localhost:9000/minio/health/live').StatusCode
```

FastAPI (Windows, one worker, without reload):

```powershell
& backend/.venv/Scripts/python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000
```

Next.js (Windows):

```powershell
npm run dev -- --port 3000
```

Open http://localhost:3000/sites. MinIO console: http://localhost:9001.
MinIO storage API: http://localhost:9000. Backend health: http://localhost:8000/health.
FastAPI creates the private `screenshots` bucket if missing. A public bucket policy is
refused. Health returns 503 when storage is unavailable, and can recover after MinIO starts.

The existing Dockerfile builds MinIO `RELEASE.2025-09-07T16-13-09Z` from source using Go
1.24. The first build can take more than ten minutes. This historical local prototype
build is not a production recommendation. Upstream: https://github.com/minio/minio .
Prefer the root Compose configuration; the nested entry point includes that same setup.

## Replacement Gemini key: server only

Revoke any key previously pasted into chat. Enter a newly generated replacement directly
in `backend/.env`, never in chat, frontend code, examples, or `NEXT_PUBLIC_` variables:

```ini
GEMINI_API_KEY=YOUR_NEW_LOCAL_KEY
GEMINI_MODEL=gemini-3.5-flash-lite
GEMINI_ENABLED=true
GEMINI_TIMEOUT_SECONDS=10
GEMINI_MAX_CALLS_PER_SEARCH=2
```

No exposed chat key was copied into the repository or used for testing. Existing local
secret values were not read into logs or overwritten. Restart FastAPI after editing `.env`.

The selected model is configurable in one settings field. It was verified against
[Google's current model documentation](https://aistudio.google.com/docs/models/gemini-3.5-flash-lite),
not against this account using an exposed key. The official
[Google Gen AI Python SDK](https://googleapis.github.io/python-genai/) is pinned in requirements.
Before generating, the provider calls `models.get` to verify account access. The second
call ranks candidate IDs. Retries are disabled and the combined operation has a ten-second
budget. Fewer than two allowed calls skips Gemini. Missing key/model, permission errors,
rate limits, timeouts, duplicate/unknown IDs, or malformed output use deterministic ranking
with a warning. No Gemini call occurs when the homepage already has a verified target.

Only bounded candidate IDs, redacted same-site URLs, link text, structural hints, and
limited metadata are sent. Page content is treated as untrusted data. Cookies, headers,
full HTML, and network bodies are not sent. Gemini cannot execute browser code, invent
navigation URLs, change search order/target IDs, or verify whether a placement rendered.
Provider-specific SDK code lives only in `gemini_assistant.py`.

## Search and verification behavior

1. Validate the input, then normalize it to its root homepage. Validated www/non-www
   redirects are allowed; other publisher hosts are not navigation candidates.
2. Inspect the homepage. Collect links before leaving and after scrolling.
3. Inspect up to three articles, then up to two categories, without interleaving stages.
   A discovered article that proves to be a category is deferred on its existing page
   until article inspection finishes. Final URL deduplication prevents repeated visits.
4. Inspect the initial viewport, then scroll by 70% of the 900-pixel height with overlap.
   Each page has a 30-second budget and at most 12 scroll steps, with one-second pauses.
   The complete browser search, including Gemini, has a 180-second budget.
5. Stop at the first verified target. Recheck identity, media, viewport clipping, and
   obstruction before and after the screenshot. Discard an unstable screenshot and
   make at most one capture retry within the remaining budget. Never reload for capture.
6. Upload the clean 1440 x 900 PNG to private MinIO before returning success. Storage
   failure returns a storage error and never triggers browsing more pages.

IDs remain trimmed ASCII digit strings, 1-32 digits. Matching is exact:
`data-pub-id` and `data-slotid` must refer to the same placement. IDs identify placements,
not a specific campaign or creative. No video, watermark, outline, consent interaction,
ad click, stealth patch, scheduling, queue, or database was added.

The public loader at https://delivery.viewsense.ai/js/adserve.min.js was inspected.
Its v5 registry exposes the slot's actual `container`, `loaded` flag, and `requestUid`.
The detector requires an exact ViewSense script tag, the SDK publisher setting, the exact
slot entry, and that container reference. It never guesses from adjacent iframes or banner
sizes. A generic supported case is a rendered wrapper that itself carries both
exact attributes. All supported cases additionally require a successful same-frame ViewSense
request exposing the verified loader parameters `pub_id`/`publisher_id` and `slotid`.
A script response alone, unrelated banner, or blank iframe never proves rendering.

Loaded images, video frames, nonempty SVG, and readable nonblank 2D canvases are supported.
Media inside accessible nested frames is checked through Playwright frame APIs. Text-only
iframe creatives, tainted/WebGL canvases, inaccessible closed shadow roots, altered loader
interfaces, missing network identifiers, and ambiguous renderer relationships remain
unverified. Media/iframe clipping and bounded occlusion samples are conservative; 90% of
a target's rectangle must fit the viewport and clipping ancestors. An overlay can prevent
verification. Animation does not need to stop and page content is not restyled.

Deterministic discovery uses article/headline/card and navigation structure, including
Bengali text. Destination metadata/structure checks can still be uncertain; the response
records that classification instead of claiming certainty. Discovery is bounded rather
than a whole-site crawl. A blocked homepage reports that article/category discovery was
not completed. Live verification now includes ekhon.tv for publisher 24 and slot 168; other publisher renderers may differ.

## API and evidence

```powershell
Invoke-RestMethod -Method Post -Uri 'http://localhost:8000/api/ad-screenshots' -ContentType 'application/json' -Body '{"url":"https://example.com","publisher_id":"24","slot_id":"167"}'
```

Example IDs are not hardcoded targets. Completed searches return HTTP 200 with `found`,
`not_found`, `target_unverified`, `blocked`, or `budget_exhausted`. `not_found` means no
verified target was observed within the configured limits, not absence from the website.
Every inspected/deferred page has a visit ID, stage/type, final URL, outcome, reason,
duration, and bounded redacted network evidence. Found results include verification
flags, association method, frame URL, bounding box, and signed screenshot links.

Malformed inputs return 400/422, busy capacity 429 with Retry-After, browser/capture
service errors 502/504, and storage/upload failure 503. Error bodies use
`{"error":{"code":"...","message":"..."}}` without exception values or secrets.
The original plain screenshot route retains its separate behavior, without ad discovery
or Gemini. Both routes share the one-capture capacity limit.

Objects use `screenshots/YYYY/MM/DD/<uuid>.png`. Signed preview and attachment download
URLs expire after one hour; objects persist. The signed host is `localhost:9000`, reachable
by both host services and the browser, and is not rewritten after signing. Download uses
signed Content-Disposition, not a cross-origin HTML download attribute.

Network observers are registered before navigation and isolated by fresh page/visit.
At most 120 ViewSense requests per page are recorded; only 12 redacted records per attempt
or verified evidence are returned. No response bodies, cookies, headers, or HAR are stored.
Service workers remain enabled. HTTP routing disables ordinary browser cache; worker/cache
responses without attributable placement evidence remain unverified, not proof of absence.

The search-only loopback HTTP/CONNECT proxy checks every resolved IPv4/IPv6 address and
connects to the checked IP, covering proxied worker traffic and redirect connections.
Publisher-navigation checks also validate every main-document redirect. Third-party ad
resources may load when destinations are public. Local/private/reserved/metadata addresses
and embedded credentials are rejected. WebSocket traffic is blocked for this static search.
This is prototype protection, not complete network isolation: non-HTTP browser protocols,
WebRTC/UDP, browser behavior outside the configured proxy, and unusual platform networking
need an OS-level egress policy for stronger guarantees. The compatibility plain screenshot
endpoint retains its previous DNS-check/connection race. Keep this unauthenticated API local.

## Environment variables

Frontend: `NEXT_PUBLIC_BACKEND_URL=http://localhost:8000` in root `.env.local`.
Restart Next.js after changing it. Frontend search requests allow six minutes to cover
server configurations up to 300 seconds, storage, and cleanup; no fake progress is shown.

Backend reads `backend/.env` independently of the working directory:

| Variable | Default / purpose |
| --- | --- |
| APP_HOST / APP_PORT | 127.0.0.1 / 8000; pass matching Uvicorn arguments |
| CORS_ORIGINS | http://localhost:3000; exact comma-separated origins |
| MINIO_ENDPOINT | localhost:9000, without scheme |
| MINIO_ACCESS_KEY / MINIO_SECRET_KEY | Match root MinIO credentials |
| MINIO_BUCKET / MINIO_SECURE | screenshots / false for local HTTP |
| STORAGE_TIMEOUT_SECONDS | 5 per SDK HTTP attempt |
| STORAGE_RETRY_SECONDS | 20; bucket checks and uploads retry timeouts, connection errors and MinIO 5xx replies every 1 s within this window (0 disables) |
| SCREENSHOT_BROWSER_CHANNEL | chrome; chromium selects Playwright-managed Chromium |
| SCREENSHOT_TIMEOUT_SECONDS | 45, plain screenshot browser deadline |
| SCREENSHOT_RENDER_DELAY_MS | 2000 before page inspection |
| SCREENSHOT_URL_EXPIRY_SECONDS | 3600 |
| MAX_CONCURRENT_CAPTURES | 1, shared across both endpoints, per process |
| AD_SEARCH_TIMEOUT_SECONDS | 180 total browser/search seconds, maximum 300 |
| AD_PAGE_TIMEOUT_SECONDS | 30 active seconds per page |
| AD_MAX_ARTICLES / AD_MAX_CATEGORIES | 3 / 2 |
| AD_MAX_SCROLL_STEPS / AD_SCROLL_PAUSE_MS | 12 / 1000 |
| AD_NETWORK_EVENT_LIMIT | 120 per page |
| GEMINI_API_KEY | Empty until a new local key is supplied |
| GEMINI_MODEL | gemini-3.5-flash-lite |
| GEMINI_ENABLED | true; missing access falls back safely |
| GEMINI_TIMEOUT_SECONDS | 10 combined model check and ranking |
| GEMINI_MAX_CALLS_PER_SEARCH | 2, including model access check |

Storage operations run off the event loop with bounded HTTP timeouts. Cleanup allows
up to three seconds for the context. Deferred category pages stay within the overall
budget and are closed with the search context. Use one Uvicorn worker for a global
capacity of one. All browser contexts and proxy connections close on completion/failure.

## Verification

```powershell
npx tsc --noEmit
npx eslint .
npm run build
Push-Location backend
& .venv/Scripts/python.exe -m pip check
& .venv/Scripts/python.exe -m unittest discover -s tests -p 'test_*.py' -v
# With MinIO and Next.js running: controlled publisher, actual search/API/PNG/storage.
& .venv/Scripts/python.exe -m tests.ad_integration_check
# With all three services running: real UI no-target search and error states.
& .venv/Scripts/python.exe -m tests.ui_check
# Plain screenshot compatibility, two real example.com captures and MinIO downloads.
& .venv/Scripts/python.exe -m tests.integration_check
Pop-Location
```

The placement integration uses intercepted controlled publisher fixtures, not a claimed
live publisher. It executes the real controller and new API handler, uploads to real MinIO,
and checks the UI using that verified result. Tests do not add local-network exceptions to
production. They cover exact/substring/wrong IDs, empty iframes, unrelated ads, true lazy
loading, ordered/deferred stages, nested frames, obstruction, changing targets, isolated
network evidence, Gemini fallback, and upload failure. Account-backed Gemini generation
requires the user's replacement key and was not tested with the exposed chat key.

## Stop without deleting data

Use Ctrl+C in FastAPI and Next.js terminals. Stop MinIO with:

```powershell
docker compose --env-file .env.minio stop minio
# Restart without rebuilding:
docker compose --env-file .env.minio up -d minio
```

Do not use `docker compose down -v` unless you intend to delete screenshot storage.

## Implementation files

- `app/main.py`, `config.py`, `schemas.py`: API, shared capacity, settings and exact IDs.
- `services/ad_search_service.py`: ordered bounded Python controller.
- `services/page_discovery.py`: deterministic discovery and destination classification.
- `services/navigation_assistant.py`, `gemini_assistant.py`: validated provider boundary.
- `services/network_observer.py`: bounded, redacted, per-visit network records.
- `services/viewsense_detector.py`, `placement_candidates.js`, `placement_state.js`: identity, media and visibility checks.
- `services/safe_navigation.py`, `public_proxy.py`: publisher redirects and connection safety.
- Existing screenshot/storage services are reused; expected route-close races are handled.
- `components/SiteChecker.tsx`, `lib/screenshotApi.ts`, `app/sites/page.tsx`, `app/sites/layout.tsx`: three-input UI and API client.
- Backend requirements, environment example, tests and root README were updated.
- Legacy Next.js Site Checks routes/runners, shared Ad Tag Taster libraries, MinIO
  Compose configuration, credentials and volumes remain available and unchanged by this milestone.

### Results from this implementation

- 59 backend tests passed, including real Chrome controlled-publisher fixtures.
- TypeScript, full application ESLint, production build, and `pip check` passed.
- `tests.ui_check` passed against running Next.js/FastAPI/MinIO: three inputs, loading,
  readable storage/offline errors, actual bounded example.com no-target search,
  attempt summary, and existing Ad Tag Taster page/history.
- `tests.integration_check` passed: the unchanged plain endpoint captured two real
  example.com PNGs, with different objects, private MinIO access, signed previews,
  attachment downloads and 1440 x 900 dimensions.
- `tests.ad_integration_check` passed: controlled placement fixture through the actual
  controller/new API handler, Chrome screenshot, real MinIO, UI preview and PNG download.
- The current public v5 loader was inspected for association and parameter names.
  Live ekhon.tv publisher 24 / slot 168 capture, MinIO storage, preview and download were verified.
- The model identifier was checked in current official documentation. Account access
  and live Gemini generation were not tested with an exposed key. Runtime validation
  and deterministic fallback are implemented and provider failures are covered by tests.

### Live publisher fix: multiple loader instances

On ekhon.tv, separate loader instances serve slots 168 and 167, but the later instance
replaces `window.AdServe`. The registry alone therefore cannot identify the earlier slot.
The inspected v5 loader also inserts an `.adserve-slot` wrapper immediately before its
claimed script (`data-adserve-rendered="1"`), with a direct disclosure badge whose
`data-slot` equals that script's exact slot ID. This combined, confirmed insertion pattern
is now supported when a successful same-frame placement request is also present.
Adjacency alone, a wrong badge ID, or a disclosure logo beside an empty iframe cannot
verify the target. Disclosure graphics are excluded from creative-media checks.

The 60-candidate discovery limit is now applied after inspecting/ranking the observed
links, with room reserved for articles, categories and uncertain links. Large menus no
longer hide later article candidates. Headline elements inside links are also recognized.

A live UI capture for https://ekhon.tv/ with Publisher ID 24 and Slot ID 168 returned
`found` on the homepage and produced a stored 1440 x 900 PNG with working preview and
attachment download. Ad availability can vary by visit; this does not guarantee future fill.
Gemini remains optional; the current local configuration has no API key. Add a replacement
key directly in backend/.env and restart FastAPI to enable model-backed link ranking.
The same live target was also verified at viewport coordinates x=1160, y=158,
width=240, height=200: the visible right-sidebar placement. A PNG proof is saved
locally at `.data/ekhon-24-168.png` (ignored by Git).

An intermittent busy-state problem was traced to proxy shutdown waiting for active
connections before closing them. Shutdown now closes client sockets and cancels handlers
before awaiting server closure, with bounded page/context/proxy cleanup. Regression tests
cover cancellation-resistant cleanup and a real idle proxy connection. All 59 tests passed
in the final clean run; detector JavaScript lint and backend health also passed. Two
consecutive public-page searches completed successfully and released capacity.
Browser selection, native-UA audit, diagnostics and comparison results: [BROWSER.md](BROWSER.md).
