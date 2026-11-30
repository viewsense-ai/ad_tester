# Site Checks — Placement Capture: Engineering Reference & Audit

> **Scope.** This document covers only the **Site Checks** tool (`/sites`, titled "Placement capture" in the UI). The Ad Tag Taster at `/` is out of scope except where code is shared.
> **Audience.** The project lead. Every claim points to a `file:line` in the current branch (`sadat-screenshot-record`, 2026-11-26).
> **Diagrams.** Each diagram is an SVG image in `docs/screen-capture/`, so it displays in any Markdown viewer. The editable Mermaid source sits in a collapsed block under each image.
> **Ground truth.** Where `README.md` / `AGENTS.md` disagree with code, this document follows the code and lists the drift in [§7 Audit](#7-audit-findings).

---

## Table of contents

1. [Overview](#1-overview)
2. [System architecture](#2-system-architecture)
3. [The `/sites` screen](#3-the-sites-screen)
4. [Features, end to end](#4-features-end-to-end)
   - 4.1 [Single search with Playwright](#41-single-search-with-playwright)
   - 4.2 [Search with the Chrome extension](#42-search-with-the-chrome-extension)
   - 4.3 [8-second screen recording](#43-8-second-screen-recording)
   - 4.4 [XLSX batch capture and ZIP download](#44-xlsx-batch-capture-and-zip-download)
   - 4.5 [Ad detection and verification](#45-ad-detection-and-verification)
   - 4.6 [Navigation, page discovery, Gemini ranking and access recovery](#46-navigation-page-discovery-gemini-ranking-and-access-recovery)
   - 4.7 [Storage and signed links (MinIO)](#47-storage-and-signed-links-minio)
   - 4.8 [Safety, limits and concurrency](#48-safety-limits-and-concurrency)
5. [API reference](#5-api-reference)
6. [Testing and diagnostics](#6-testing-and-diagnostics)
7. [Audit findings](#7-audit-findings)
8. [Appendix — legacy Next.js Site Checks stack](#8-appendix--legacy-nextjs-site-checks-stack)

---

## 1. Overview

Site Checks answers one question for an ad-tech operator: **"Is *our* ad, for this exact publisher ID and slot ID, actually rendering and visible on this publisher's site — and can I get proof?"**

Given a website URL, a **Publisher ID** and a **Slot ID**, the system:

1. Opens the publisher's **homepage**, then up to **3 articles**, then up to **2 categories** (`screen_capture_backend/app/services/ad_search_service.py:145-170`, `screen_capture_backend/app/config.py:40-41`).
2. On each page, looks for the ViewSense ad tag with the **exact** publisher/slot IDs, scrolls through the page, and checks that the creative is **visible, unobstructed and loaded**.
3. Requires **attributable network evidence**: a successful ViewSense ad request (`/api/v1/request/`) from the same frame with the same IDs (`screen_capture_backend/app/services/network_observer.py:77-85`).
4. Only then saves a **PNG screenshot** (1440×900 viewport on the Playwright path; the visible tab size, 100–10000 px per side, on the extension path — `extension_capture.py:46`, `:277-278`) and/or an **8-second MP4 recording** to MinIO and returns signed preview/download links (`screen_capture_backend/app/main.py:133-170`).

It can run in three ways — all from the same form:

| Mode | Where the browser runs | Entry |
|---|---|---|
| **Search with Playwright** | Headless Chrome on the backend machine | `POST /api/ad-screenshots` |
| **Search with Chrome Extension** | The user's own Chrome profile, in a new tab | `POST /api/extension-searches` + extension |
| **XLSX batch** | Either of the above, one placement at a time | `POST /api/spreadsheet-searches` |

### Glossary

| Term | Meaning in code |
|---|---|
| **Publisher ID / Slot ID** | Digit strings, 1–32 chars (`screen_capture_backend/app/schemas.py:38-51`, `components/SiteChecker.tsx:70-73`). Match ViewSense `data-pub-id` / `data-slotid` and the `pub_id` / `slotid` query params. |
| **Placement** | One (URL, publisher ID, slot ID) triple. |
| **Exact placement** | A DOM element bound to those IDs by one of three identity methods (§4.5). Identity, not position or size. |
| **Attributable network evidence** | Same-frame ViewSense `/api/v1/request/` response, 2xx, matching IDs, no failure, no Cloudflare challenge. |
| **Verified capture** | Identity + visible + media loaded + stable signature + network evidence, re-checked before and after the screenshot. Status `found`. |
| **Ticket** | `{id, token}` pair that authorises an extension search or a spreadsheet batch (Bearer token). |
| **Stage** | `home`, `article` or `category`. |

### Result statuses (shared by all modes)

| Status | Meaning | Set at |
|---|---|---|
| `found` | Verified capture saved | `screen_capture_backend/app/services/ad_search_service.py:750` |
| `not_found` | Search completed within limits, target never seen | default, `ad_search_service.py:72` |
| `target_unverified` | A candidate was seen but rendering could not be verified (obstructed, changed, 401/403/429 on ad request) | `ad_search_service.py:234-235` |
| `blocked` | Coverage incomplete and last access state was challenge / access_denied / rate_limited / authentication_required | `ad_search_service.py:231-233` |
| `budget_exhausted` | Overall or per-page time budget ran out | `ad_search_service.py:228-229` |
| `incomplete` | Coverage incomplete for another reason | `ad_search_service.py:231-233` |

UI copy for each status lives in `components/CaptureResult.tsx:8-15`. The extension path can only report `found`, `not_found`, `blocked`, `budget_exhausted` and `incomplete` — never `target_unverified` (`screen_capture_backend/app/services/extension_capture.py:210`).

---

## 2. System architecture

![System architecture](docs/screen-capture/01-architecture.svg)

<details>
<summary>Mermaid source (System architecture)</summary>

```mermaid
flowchart LR
  subgraph Browser["User's Chrome"]
    UI["Next.js /sites page<br/>SiteChecker.tsx"]
    EXT["ViewSense Capture Fallback<br/>extension v1.4.0"]
    PUBTAB["Publisher tab<br/>(extension-owned)"]
  end

  subgraph Backend["FastAPI backend :8000"]
    MAIN["main.py<br/>routes, capacity gate, errors"]
    ADS["ad_search_service.py<br/>PlacementSearch"]
    EXTC["extension_capture.py<br/>ticket store + evidence check"]
    SS["spreadsheet_capture.py<br/>batch jobs + ZIP"]
    WB["workbook_reader / extractor"]
    REC["recording_service.py<br/>screencast to MP4"]
    PROXY["public_proxy.py<br/>IP-pinned egress proxy"]
    STORE["storage_service.py"]
  end

  CHROME["Headless Chrome<br/>(Playwright)"]
  PUB["Publisher website<br/>+ ViewSense ad server"]
  MINIO[("MinIO :9000<br/>bucket: screenshots")]
  GEM["Google Gemini API"]

  UI -- "fetch JSON" --> MAIN
  UI -- "window.postMessage" --> EXT
  EXT -- "Bearer-token API calls" --> EXTC
  EXT --> PUBTAB --> PUB
  MAIN --> ADS --> CHROME --> PROXY --> PUB
  ADS --> REC
  MAIN --> SS --> WB --> GEM
  ADS -. "link ranking / access classification" .-> GEM
  SS --> MAIN
  SS --> EXTC
  MAIN --> STORE
  EXTC --> STORE
  STORE --> MINIO
  UI -- "signed preview/download URLs" --> MINIO
```

</details>

### Components

| Layer | Files | Role |
|---|---|---|
| Page shell | `app/sites/page.tsx`, `app/sites/layout.tsx` | Header, nav, title "Placement capture.", renders `<SiteChecker />` (`app/sites/page.tsx:4-16`). |
| Form & orchestration | `components/SiteChecker.tsx` | Manual form, method buttons, single-search flows. |
| Batch UI | `components/SpreadsheetCapture.tsx`, `lib/useSpreadsheetCapture.ts` | Upload box, batch runner hook, results list, ZIP. |
| Result card | `components/CaptureResult.tsx`, `components/CaptureIcon.tsx` | Status, media preview, downloads, attempt table. |
| API clients | `lib/screenshotApi.ts`, `lib/spreadsheetApi.ts`, `lib/extensionCapture.ts` | `fetch` wrappers, response validation, page↔extension bridge. |
| API | `screen_capture_backend/app/main.py` | App factory, CORS, error envelope, capacity gate, `/api/ad-screenshots`. |
| Search engine | `screen_capture_backend/app/services/ad_search_service.py` (+ `network_observer.py`, `viewsense_detector.py`, `placement_candidates.js`, `placement_state.js`, `access_detector.py`, `ad_overlay.py`) | Playwright search and verification. |
| Navigation | `page_discovery.py`, `navigation_assistant.py`, `gemini_assistant.py`, `safe_navigation.py`, `public_proxy.py`, `url_safety.py`, `recovery_controller.py` | Link discovery/ranking, guarded navigation, access recovery. |
| Recording | `recording_service.py` | Playwright screencast → ffmpeg (bundled via `imageio-ffmpeg`) → H.264 MP4. |
| Extension backend | `extension_capture.py` | Ticket store, `/start` `/check-url` `/access` `/plan` `/progress` `/finish`, evidence validation. |
| Batch backend | `spreadsheet_capture.py`, `workbook_reader.py`, `workbook_extractor.py` | XLSX parsing, Gemini tag→website mapping, sequential item runs, ZIP. |
| Storage | `storage_service.py` | MinIO bucket checks, uploads, presigned URLs, reads for ZIP. |
| Extension | `extension/viewsense-capture/` | MV3 extension: `bridge.js`, `background.js`, `recording.js`, `inspector.bundle.js`. |

### Run & configuration

| Service | Port | Start (from `screen_capture_backend/README.md`) |
|---|---|---|
| Next.js | 3000 | `npm run dev` |
| FastAPI | 8000 | `.venv/Scripts/python.exe -m uvicorn app.main:app --app-dir . --host 127.0.0.1 --port 8000` (`screen_capture_backend/README.md:159`) — **one worker only** (`screen_capture_backend/README.md:329`) |
| MinIO API / console | 9000 / 9001 | `docker compose --env-file .env.minio up -d --build minio` (`screen_capture_backend/README.md:151`); bound to `127.0.0.1` (`compose.yaml:8-10`) |

Frontend env: `NEXT_PUBLIC_BACKEND_URL` (default `http://localhost:8000`, `lib/screenshotApi.ts:15`).
The extension hard-codes `http://127.0.0.1:8000/api/extension-searches/` (`extension/viewsense-capture/background.js:2`).

Backend settings (`screen_capture_backend/app/config.py`, loaded from `screen_capture_backend/.env`; env var = upper-case name):

| Setting | Default | Range | Purpose |
|---|---|---|---|
| `CORS_ORIGINS` | `http://localhost:3000` | list | Allowed origins (`main.py:63-68`) |
| `MINIO_ENDPOINT` / `MINIO_BUCKET` / `MINIO_SECURE` | `localhost:9000` / `screenshots` / `false` | | Storage target |
| `STORAGE_TIMEOUT_SECONDS` | 5 | 1–30 | Per MinIO call attempt |
| `STORAGE_RETRY_SECONDS` | 20 | 0–60 | Retry window for bucket checks and uploads on timeouts, connection errors and MinIO 5xx |
| `BROWSER_CHANNEL` (or legacy `SCREENSHOT_BROWSER_CHANNEL`) | `chrome` | chrome / chromium / default | Playwright channel (`config.py:24-31`) |
| `BROWSER_HEADLESS` | true | | |
| `BROWSER_DIAGNOSTICS` | false | | Extra browser fingerprint logging |
| `SCREENSHOT_RENDER_DELAY_MS` | 2000 | 0–10000 | Settle delay before inspection |
| `SCREENSHOT_URL_EXPIRY_SECONDS` | 3600 | 60–86400 | Signed URL lifetime |
| `MAX_CONCURRENT_CAPTURES` | 1 | 1–4 | Global capture slots (per process) |
| `AD_SEARCH_TIMEOUT_SECONDS` | 180 | 5–300 | Whole search budget |
| `AD_PAGE_TIMEOUT_SECONDS` | 30 | 2–60 | Per page |
| `AD_MAX_ARTICLES` / `AD_MAX_CATEGORIES` | 3 / 2 | 0–10 | Stage limits |
| `AD_MAX_SCROLL_STEPS` / `AD_SCROLL_PAUSE_MS` | 12 / 1000 | | Scroll inspection |
| `AD_NETWORK_EVENT_LIMIT` | 120 | 10–300 | ViewSense request records kept |
| `GEMINI_API_KEY` / `GEMINI_MODEL` / `GEMINI_ENABLED` | — / `gemini-3.5-flash-lite` / true | | Gemini |
| `GEMINI_TIMEOUT_SECONDS` / `GEMINI_MAX_CALLS_PER_SEARCH` | 10 / 2 | | Link ranking only |
| `RECOVERY_*` | enabled, 1 retry/page, 20 s/page, 40 s/search, 2 AI calls, 8 s AI timeout | | Access recovery (`config.py:53-58`) |

Hard-coded limits not in settings: extension ticket TTL 1200 s and 32-job cap (`extension_capture.py:85-89`); batch TTL 7200 s and 16-batch cap (`spreadsheet_capture.py:112,124`); workbook 5 MB (`workbook_reader.py:14`); ZIP 160 MB (`spreadsheet_capture.py:93`); per-object read cap 16 MB (`storage_service.py:51`).

---

## 3. The `/sites` screen

```
+-----------------------------------------------------------------------------------+
| [logo] ViewSense  Capture studio                  [Ad Tag Taster] [Site Checks*]  |
|-----------------------------------------------------------------------------------|
| "Your placement. In view."                                   SCREENSHOTS & VIDEO  |
| Placement capture.                                                                |
| Find your ads. Capture the proof. Keep everything in one place.                   |
|                                                                                   |
| +-------------------------------------------------------------------------------+ |
| | New capture                                                 Manual or batch   | |
| |---------------------------------------+---------------------------------------| |
| | PLACEMENT DETAILS                     | OR UPLOAD A SPREADSHEET               | |
| | Website URL [https://example.com   ]  | +---------------------------------+   | |
| | Publisher ID [24 ]   Slot ID [167 ]   | | Drag and drop XLSX here         |   | |
| | (shield) Captures are saved only      | | or click to browse - up to 5 MB |   | |
| |   after placement verification.       | +---------------------------------+   | |
| |                                       | [file.xlsx] N placements ready  [x]   | |
| |                                       | [x] Screenshot  PNG image             | |
| |                                       | [ ] Screen record (8s)  MP4 video     | |
| |---------------------------------------+---------------------------------------| |
| | [Search with Playwright] [Search with Chrome Extension]   One placement or... | |
| | status lines / spinner / extension progress message                           | |
| | > One-time extension setup                                                    | |
| +-------------------------------------------------------------------------------+ |
|                                                                                   |
| Batch results (only after a workbook run): counts, progress bar, ZIP button,      |
|   one CaptureResult card per placement                                            |
| Error banner (role=alert)                                                         |
| Single CaptureResult: status, preview(s), details, expiry, "Search details"       |
+-----------------------------------------------------------------------------------+
```

At ≤760 px the two columns stack and buttons go full width (`app/globals.css:244-305`).

### Controls

| Control | Rules | Source |
|---|---|---|
| Website URL | `type=url`, required, max 4096. Client checks `http/https` and rejects `user:pass@`. | `components/SiteChecker.tsx:113-116`, `:76-83` |
| Publisher ID / Slot ID | Digits only `^\d{1,32}$`, trimmed. Error: "Publisher ID and Slot ID must each contain 1 to 32 digits." | `:118-123`, `:70-73` |
| Screenshot | Checkbox, default **on** | `:21`, `:130-131` |
| Screen record (8s) | Checkbox, default **off** | `:22`, `:132-133` |
| Search with Playwright | `submit`, `value=playwright` | `:138-145` |
| Search with Chrome Extension | `submit`, `value=extension` | `:138-145` |
| Upload box | `.xlsx` only, ≤ 5,000,000 bytes, drag-drop or click | `components/SpreadsheetCapture.tsx:16-24`, `lib/useSpreadsheetCapture.ts:32-36` |
| Remove spreadsheet | Clears batch; disabled while running | `components/SpreadsheetCapture.tsx:27-28` |

Behaviour rules:

- Both buttons are disabled while anything runs, or if **neither** output is selected (`SiteChecker.tsx:139-142`).
- **If a workbook is loaded, either button runs the batch** instead of the manual form (`SiteChecker.tsx:60-66`). Remove the file to use the manual fields.
- The method is read from the submit button that was pressed (`SiteChecker.tsx:55`).

### Result card (`components/CaptureResult.tsx`)

- Media is shown **only when `status === "found"`** (`:25-28`): `<img>` for PNG, `<video controls>` for MP4.
- Downloads: single mode uses the signed `download_url` directly (`:125`); batch mode fetches through the backend with the batch token (`:107`).
- "Download links expire at …" note (`:59`) — signed URLs expire, the files stay in MinIO.
- "Search details" `<details>`: summary, access notice (challenge/denied/rate-limit, retry delay, cf-ray), warnings, and an attempts table — page, type, outcome, seconds (`:63-87`).

---

## 4. Features, end to end

### 4.1 Single search with Playwright

**Purpose.** Run the full homepage → articles → categories search in a server-side headless Chrome and return a verified capture.

**Chain:** `SiteChecker.capture()` → `findAndCaptureAd()` (`lib/screenshotApi.ts:152-154`) → `requestPlacement("/api/ad-screenshots", input, 360000)` (`lib/screenshotApi.ts:156-176`) → `POST /api/ad-screenshots` (`screen_capture_backend/app/main.py:172-176`) → `capture_placement()` (`main.py:178-191`) → `AdSearchService.search()` → `PlacementSearch.run()` (`ad_search_service.py:31-33`, `:126`) → `store_ad_result()` (`main.py:133-170`) → MinIO.

![Single search with Playwright](docs/screen-capture/02-playwright-search.svg)

<details>
<summary>Mermaid source (Single search with Playwright)</summary>

```mermaid
sequenceDiagram
  autonumber
  actor U as User
  participant UI as SiteChecker.tsx
  participant API as FastAPI main.py
  participant S as PlacementSearch
  participant B as Headless Chrome
  participant P as Publisher + ViewSense
  participant M as MinIO

  U->>UI: Fill URL, IDs, press Search with Playwright
  UI->>UI: Validate digits and http(s) URL
  UI->>API: POST /api/ad-screenshots (360 s client timeout)
  API->>API: Capacity gate, else 429 CAPACITY_BUSY
  API->>API: validate_public_url, ensure_bucket
  API->>S: run_until_disconnect(search)
  S->>B: New 1440x900 context via IP-pinned proxy
  loop home, then up to 3 articles, then up to 2 categories
    B->>P: Guarded navigation (same publisher only)
    S->>B: Classify access, recover if needed
    S->>B: Scroll steps, find exact placement
    S->>S: Visible + media + network evidence?
    alt verified
      S->>B: Screenshot PNG (and optional recording)
      S->>S: Re-check state and signature
    end
  end
  S-->>API: result + PNG (+ MP4 bytes)
  API->>M: Upload PNG / MP4 (only if found)
  M-->>API: Presigned preview + download URLs
  API-->>UI: JSON result
  UI->>UI: Check evidence flags, render CaptureResult
```

</details>

**Client validation of the response** (`lib/screenshotApi.ts:178-195`): status must be one of the six values and `attempts` must be an array; when `found`, at least one media object plus `evidence.identity_match`, `viewsense_network_seen` and `rendered_element_verified` must all be true.

**Client errors** (`lib/screenshotApi.ts:171-181`): timeout → "The search took too long…"; network failure → "Could not reach the screenshot service… port 8000"; non-2xx → backend `error.message`.

**Server-side extension fallback offer (dead code).** `main.py:175` calls `extension_captures.offer(result)`, which would attach `result.extension_retry = {id, token}` when `result["browser_fallback"]["attempted"]` is true (`screen_capture_backend/app/services/extension_capture.py:62-77`). Nothing in `screen_capture_backend/app` ever sets `browser_fallback`, so `extension_retry` / `extension_unavailable_reason` are never returned, and the UI does not read them either.

**Disconnects.** `run_until_disconnect` polls every 0.5 s; if the client goes away it cancels the search, waits ≤10 s, and returns 499 `CLIENT_DISCONNECTED` (`main.py:27-42`).

---

### 4.2 Search with the Chrome extension

**Purpose.** Run the same search in the user's **own Chrome profile** (real cookies, real fingerprint), useful when publishers block headless browsers. The extension does the navigation and verification; the backend issues tickets, guards URLs, ranks links, validates evidence and stores files.

**Install (one time).** `chrome://extensions` → Developer mode → Load unpacked → `extension/viewsense-capture` → refresh `/sites` (`components/SiteChecker.tsx:155-157`, `extension/viewsense-capture/README.md`).

> **Note (v1.4.0).** The extension searches all of a website's placements in one pass and the batch page shows each row as it is found.

**Extension manifest** (`extension/viewsense-capture/manifest.json`): MV3, version **1.4.0** (`:4`), min Chrome 119, incognito not allowed. Permissions: `scripting, tabs, webRequest, webNavigation, declarativeNetRequest, debugger` (`:7`); host permissions `<all_urls>` (`:9`). Content script `bridge.js` on `http://localhost/*` and `http://127.0.0.1/*`, but it only acts on origin `:3000` path `/sites` (`bridge.js:3`).

#### Message protocol (page ↔ extension)

| Hop | Mechanism | Shape | Source |
|---|---|---|---|
| Page → bridge | `window.postMessage(msg, location.origin)` | `{channel:"viewsense-app", id:uuid, action:"ping"\|"start", job?:{id,token}}` | `lib/extensionCapture.ts:4-5`, `:26` |
| Bridge checks | `event.source===window`, same origin, channel | — | `extension/viewsense-capture/bridge.js:6` |
| Bridge → background | `chrome.runtime.sendMessage({action, job})` | — | `bridge.js:9` |
| Background → page | via bridge `postMessage` | `{channel:"viewsense-extension", id, ok, version, recording_supported, automatic_recording, recording_duration_seconds:8}` | `background.js:61-64`, `bridge.js:10` |
| Timeouts | ping re-sent every 1 s, 8 s total; start 4 s | | `lib/extensionCapture.ts:8-13` |

#### Flow

![Search with the Chrome extension](docs/screen-capture/03-extension-search.svg)

<details>
<summary>Mermaid source (Search with the Chrome extension)</summary>

```mermaid
sequenceDiagram
  autonumber
  participant UI as SiteChecker.tsx
  participant BR as bridge.js
  participant BG as background.js
  participant API as extension_capture.py
  participant T as Publisher tab
  participant M as MinIO

  UI->>BR: postMessage ping (every 1 s, 8 s max)
  BR->>BG: runtime.sendMessage ping
  BG-->>UI: ok, version, recording capability
  UI->>API: POST /api/extension-searches
  API-->>UI: id + token (TTL 20 min)
  UI->>BR: postMessage start with ticket
  BR->>BG: start
  BG-->>UI: ok (job accepted)
  BG->>API: POST /id/start (Bearer)
  API-->>BG: IDs, homepage_url, limits, timeout 180
  BG->>T: Create tab next to app tab, install DNR rules
  loop home, then articles, then categories
    BG->>API: POST /check-url
    BG->>T: Navigate, wait for DOMContentLoaded
    BG->>T: Inject inspector.bundle.js in each frame (max 30)
    BG->>API: POST /access (classify page)
    BG->>API: POST /plan (homepage links, ranked)
    BG->>T: Scroll steps, find target, scroll into view
    alt target verified
      BG->>T: captureVisibleTab PNG, re-verify
      opt recording requested
        BG->>API: POST /progress stage recording
        BG->>T: CDP screencast 8.4 s with scroll motion
      end
    end
  end
  BG->>API: POST /finish (status, evidence, PNG, frames)
  API->>API: Validate evidence + PNG, encode MP4
  API->>M: Upload, presign
  loop every 1 s, max 200 polls
    UI->>API: GET /api/extension-searches/id (Bearer)
    API-->>UI: state, message, result
  end
  UI->>UI: Render CaptureResult
```

</details>

#### Ticket lifecycle (backend, `extension_capture.py`)

![Extension ticket lifecycle](docs/screen-capture/04-extension-ticket-states.svg)

<details>
<summary>Mermaid source (Extension ticket lifecycle)</summary>

```mermaid
stateDiagram-v2
  [*] --> pending: issue() - POST /api/extension-searches or batch run
  pending --> starting: POST /start
  starting --> pending: page validation failed
  starting --> running: validate_page OK
  running --> running: check-url / access / plan / progress, or finish failed validation
  running --> completed: POST /finish OK
  completed --> [*]
  pending --> [*]: 1200 s deadline, pruned
  running --> [*]: 1200 s deadline, pruned
```

</details>

Key backend rules:

- **Tokens.** `uuid4` id + `secrets.token_urlsafe(32)` token, compared with `secrets.compare_digest`; unknown, expired or wrong → 404 `EXTENSION_JOB_EXPIRED` (`extension_capture.py:83-99`).
- **URL guard.** Every page the extension wants to visit goes through `/check-url`: same publisher host as the submitted URL, plus `validate_public_url` (`:115-118`, `:148-153`).
- **Navigation rules in the tab.** Session DNR rules scoped to the tab: block all main-frame HTTP (priority 1), allow publisher origin and its `www.` variant (priority 2), block private/local hosts (priority 50) (`background.js:154-166`).
- **Ranking.** `/plan` takes ≤300 links and returns ordered article/category URLs using the deterministic ranker — **no Gemini** on the extension path (`extension_capture.py:168-179`).
- **Evidence required to save** (`extension_capture.py:232-262`): network URL `https://*.viewsense.ai/api/v1/request/` with matching `pub_id`/`publisher_id` and `slotid`; 2xx; no challenge; `identity_match` and `rendered_element_verified` true; `frame_id`/`document_id`/`visit_id` match the network record; association method from an allow-list; bounding box ≥ 8×8. Otherwise 422 `UNVERIFIED_EXTENSION_CAPTURE`.
- **PNG checks.** ≤ 6 MB base64-decoded, valid signature/IHDR/CRCs/IDAT/IEND, 100–10000 px per side, area ≤ 24 M px (`extension_capture.py:26-53`, `:274-280`).
- **Body size limits.** check-url 10 KB, access 20 KB, plan 200 KB, progress 1 KB, finish 26 MB (`:151-200`).

#### Extension-side verification (`background.js`)

- **Frame inspection.** `webNavigation` tracks committed documents per frame (`background.js:124-137`); `collect()` injects `inspector.bundle.js` into up to 30 frames with a 4 s deadline (`background.js:169-231`). The bundle is generated from `inspector-template.js` by the `build_extension_detector.py` script in `screen_capture_backend/scripts`.
- **Network match.** `webRequest` records completed 2xx ViewSense requests in the same visit, frame and document (`background.js:249-260`).
- **Target.** Requires network match + ancestor visibility + identity, visible, unobstructed, media (`background.js:262-273`). Failure reasons are reported (`background.js:277-297`).
- **Capture.** `chrome.tabs.captureVisibleTab` PNG under a 5 s bound; tab must be active and window focused (`background.js:326-334`). Then re-verifies URL, generation, frame, document, signature and box (`background.js:337-346`).
- **Cleanup.** `finally` removes DNR rules, re-activates the app tab, clears `activeJob` (`background.js:82-88`). One job at a time (`background.js:65`).

**UI timing.** Polling is 200 × (1 s sleep + up to 10 s request) (`components/SiteChecker.tsx:40-48`, `lib/screenshotApi.ts:145`). Timeout message: "The extension search timed out. Check its publisher tab before running another capture."

---

### 4.3 8-second screen recording

**Purpose.** Produce a short silent MP4 that shows the verified ad in context with a gentle scroll, as stronger proof than a still image.

Selected with **Screen record (8s)**, alone or with Screenshot. Recording only happens **after** the placement is verified, and the result is discarded if the placement changes during recording.

| | Playwright path | Extension path |
|---|---|---|
| Capture | Playwright `page.screencast` → WebM, 25 fps, quality 85 (`screen_capture_backend/app/services/recording_service.py:194`) | CDP `Page.startScreencast` JPEG q65, max 1280×800, ~15 fps, ≤150 frames / 12 MB (`extension/viewsense-capture/recording.js:87-119`) |
| Length | ~8.2 s loop (`recording_service.py:200`) | 8.4 s (`recording.js:132-137`) |
| Motion | Hold 0–1 s, ease ≤70 px over 1–4 s, ease back 4–7 s (`recording_service.py:183-211`) | `executeScript` MAIN-world scroll animation (`recording.js:24-45`) |
| Live check | Identity/visibility/media/signature every tick; abort on change (`recording_service.py:212-218`) | Re-check every 250 ms (`recording.js:49-56`) |
| Encode | Backend ffmpeg from bundled `imageio-ffmpeg` (`recording_service.py:125-130`) | Frames sent in `/finish`, backend encodes (`extension_capture.py:293-294`) |
| Output | H.264 `libx264`, veryfast, crf 23, yuv420p, `-t 8`, no audio, faststart (`recording_service.py:117-161`) | same encoder |
| Validation | MP4 duration 7.96–8.08 s, ≤ 12 MB (`recording_service.py:16-27`) | backend accepts 8000–12000 ms of frames (`recording_service.py:65`) |
| Cleanup | `screencast.stop()` bounded 20 s, scroll restored | `stopScreencast`, `debugger.detach` in `finally` (`recording.js:141-152`) |

![8-second recording](docs/screen-capture/05-recording.svg)

<details>
<summary>Mermaid source (8-second recording)</summary>

```mermaid
sequenceDiagram
  autonumber
  participant S as PlacementSearch
  participant R as recording_service
  participant B as Page
  participant F as ffmpeg (imageio-ffmpeg)

  S->>S: Target verified, screenshot taken
  S->>S: Budget = min(40, remaining - 2) s, else RECORDING_BUDGET 408
  S->>R: record(page, target)
  R->>B: Start screencast (WebM, 25 fps)
  loop about 8.2 s
    R->>B: Eased scroll step
    R->>B: Read state and signature
    alt changed
      R-->>S: abort
    end
  end
  R->>B: Stop screencast, restore scroll
  R->>F: Encode H.264 MP4, 8 s (20 s timeout)
  F-->>R: MP4 bytes
  R->>R: Validate duration and size
  R-->>S: MP4
  S->>S: Final re-check else RECORDING_TARGET_CHANGED 422
```

</details>

**Failure handling** (`ad_search_service.py:735-747`): recording fails but a screenshot exists → status stays `found` with a warning; no screenshot → `target_unverified`. Storage partial failure → warning "One requested output could not be saved…" (`main.py:168-169`).

**Extension recording requirements.** The page refuses to start if the extension does not report `automatic_recording` and `recording_duration_seconds === 8` (`components/SiteChecker.tsx:35-37`). Chrome shows its debugging banner while the debugger is attached, and the publisher tab must stay active (`README.md:71-73`).

---

### 4.4 XLSX batch capture and ZIP download

**Purpose.** Capture many placements in one go from an operator's existing workbook (which contains ViewSense `<script>` tags and website names), without manual re-typing.

> **Note.** With the extension method, all pending rows of one website run as a single search (extension v1.4.0) and rows complete live on the page.

**Chain.** Upload → `extractSpreadsheet()` (`lib/spreadsheetApi.ts:25-30`) → `POST /api/spreadsheet-searches` (`spreadsheet_capture.py:107-131`) → `read_workbook()` (`workbook_reader.py:42-119`) → Gemini mapping (`workbook_extractor.py:78-123`) → batch job. Run → `useSpreadsheetCapture.run()` (`lib/useSpreadsheetCapture.ts`) → per-item `POST …/items/{i}/run` (`spreadsheet_capture.py:137-167`).

#### Workbook parsing (safe, deterministic)

- `.xlsx`, ≤ 5 MB, ≤ 250 zip parts, ≤ 20 MB uncompressed, ≤ 4 MB per part, no encryption (`workbook_reader.py:42-59`).
- XML with `<!DOCTYPE` or `<!ENTITY` is rejected (`:61-65`). Formula cells are ignored entirely (`:82-84`).
- ≤ 100,000 chars of text / 5000 non-empty cells (`:92-93`).
- **Tags:** only `<script src>` on `viewsense.ai` (or subdomain) with `data-pub-id` / `data-slotid` of 1–32 digits; duplicate attributes rejected (`:21-39`).
- **Websites:** domain regex over non-script cells and the filename; `viewsense.ai` excluded; normalised to `https://<domain>/` (`:96-111`).
- 1–40 tags and 1–50 websites, else 422 `INVALID_WORKBOOK` (`:113-116`).

#### Gemini mapping

Gemini receives the parsed cells, tags and websites (as data, with a system instruction that the content is untrusted) and returns a strict JSON `WorkbookMapping` of `{tag_id, website_id}` pairs (`workbook_extractor.py:87-103`). `validate_mapping` rejects unknown/repeated tags and requires every tag to be mapped (`:43-59`). Each resulting URL then passes `validate_public_url` (`:121-122`). There is **no deterministic fallback**: without a key the upload fails with 503 `GEMINI_NOT_CONFIGURED` (`:109-110`). Timeouts are hard-coded at 30 s per call and 35 s total with one retry on 5xx (`:66-76`, `:84`, `:114`).

#### Batch run

Playwright rows for the same website run as one shared search: the first run of a pending row also completes every other pending row with the same URL (one `capture_placements` call per website). Those rows complete live while the shared search continues: each is stored the moment its placement is found, and the page polls `GET /api/spreadsheet-searches/{id}` to show them.

![XLSX batch run](docs/screen-capture/06-batch-run.svg)

<details>
<summary>Mermaid source (XLSX batch run)</summary>

```mermaid
sequenceDiagram
  autonumber
  participant UI as useSpreadsheetCapture
  participant API as spreadsheet_capture.py
  participant G as Gemini
  participant CP as capture_placement (4.1)
  participant EX as Extension (4.2)
  participant M as MinIO

  UI->>API: POST /api/spreadsheet-searches?filename= (raw xlsx)
  API->>API: read_workbook (safe parse)
  API->>G: Map tags to websites (JSON schema)
  G-->>API: placements
  API-->>UI: id, token, items (pending), TTL 2 h
  loop each pending item, in order
    UI->>API: POST /items/i/run (method, outputs)
    alt method playwright
      API->>CP: run full search (blocks up to 360 s)
      CP->>M: upload if found
      API-->>UI: batch, extension_ticket null
    else method extension
      API-->>UI: batch, extension_ticket
      UI->>EX: start ticket (retry while already running)
      loop every 1 s, max 220
        UI->>API: GET batch (synchronize copies extension result)
      end
    end
  end
  UI->>API: GET /zip (Bearer)
  API->>M: read each PNG / MP4 (16 MB cap each)
  API-->>UI: placement-screenshots.zip (stored, streamed)
```

</details>

#### Item states

![Batch item states](docs/screen-capture/07-batch-item-states.svg)

<details>
<summary>Mermaid source (Batch item states)</summary>

```mermaid
stateDiagram-v2
  [*] --> pending
  pending --> running: POST run
  running --> completed: finished (any search status)
  running --> failed: API error / extension expired / abandoned
  running --> pending: 429 CAPACITY_BUSY
  pending --> skipped: same URL hit rate_limited or host_access_restriction
  completed --> [*]
  failed --> [*]
  skipped --> [*]
```

</details>

Notes:

- Only one item runs at a time across the batch (409 `BATCH_ITEM_BUSY`, `spreadsheet_capture.py:142-143`).
- **Host-wide stop.** If a finished item shows rate limiting or a host access restriction, pending items with the same URL become `skipped` (`:57-68`).
- **Abandon.** If the extension never acknowledges `start`, the UI calls `/abandon`; the server allows it only while the extension job is still `pending` (`:180-189`).
- **Downloads.** Per-item PNG/MP4 are proxied by the backend with `Content-Disposition: attachment` and `Cache-Control: no-store` (`:169-200`). The ZIP uses `ZIP_STORED`, spools to disk over 8 MB, and is capped at 160 MB (`:82-100`).
- **Expiry.** Batches live 2 h from the last run (`:124`, `:144`); after that every call returns 404 `BATCH_EXPIRED`. Object names are in memory only, so a backend restart orphans batch files.

---

### 4.5 Ad detection and verification

This is the core of Site Checks: **is this exact placement really rendered and visible?** The same rules are implemented twice — in Python + injected JS for Playwright (`viewsense_detector.py`, `placement_candidates.js`, `placement_state.js`) and in the extension's `inspector-template.js` / `background.js`.

![Ad detection and verification](docs/screen-capture/08-detection.svg)

<details>
<summary>Mermaid source (Ad detection and verification)</summary>

```mermaid
flowchart TD
  A["Page loaded, access permitted"] --> B["Dismiss known overlay<br/>(max 2 tries)"]
  B --> C["Find identity candidates in up to 30 frames"]
  C --> D{"Identity method?"}
  D -->|"v5 slot registry"| E
  D -->|"v5 claimed wrapper + slot badge"| E
  D -->|"exact data-pub-id + data-slotid on wrapper"| E
  D -->|"none"| N["Scroll 70% viewport<br/>(max 12 steps)"]
  E["Same frame has matching ViewSense<br/>/api/v1/request/ 2xx, no challenge?"] -->|no| N
  E -->|yes| F["Scroll into view, read state"]
  F --> G{"Box ≥ 8x8, ≥ 90% visible,<br/>4 of 5 hit points, opacity ≥ 0.1?"}
  G -->|no| O["outcome: obstructed"]
  G -->|yes| H{"Media loaded?<br/>img / video / svg / canvas / iframe content"}
  H -->|no| N
  H -->|yes| I{"Latest ad request 401/403/429<br/>or challenged?"}
  I -->|yes| TU["outcome: target_unverified"]
  I -->|no| J["State BEFORE, screenshot, state AFTER"]
  J --> K{"Signature unchanged?"}
  K -->|no| TC["outcome: target_changed"]
  K -->|yes| L["Optional recording + final re-check"]
  L --> FOUND["status: found + evidence"]
  N --> C
```

</details>

**Network recognition** (`screen_capture_backend/app/services/network_observer.py`):

- Records only URLs containing "viewsense" (case-insensitive), capped at `AD_NETWORK_EVENT_LIMIT` (`:33`).
- An ad request is a path starting `/api/v1/request/` (`:52`); IDs from `pub_id`/`publisher_id` and `slotid`, digits only (`:43-46`).
- `cf-mitigated: challenge` marks a record as challenged (`:61-69`).
- `matching(frame, pub, slot)` = same frame, ad request, same IDs, 2xx, no failure, no challenge (`:77-85`).

**Identity methods, strongest first** (`screen_capture_backend/app/services/placement_candidates.js`):

1. `viewsense_v5_slot_registry` — `window.AdServe` v5, `_state.config.publisherId` equals, slot loaded, `requestUid` set, container connected (`:13-22`).
2. `viewsense_v5_claimed_wrapper_and_slot_badge` — previous sibling `.adserve-slot`, script has `data-adserve-rendered=1`, badge `data-slot` equals, iframe titled "Advertisement" (`:27-40`).
3. `exact_attributes_on_rendered_wrapper` — any non-script element with both exact attributes, capped at 20 (`:43-49`).

Only loader v5 gets methods 1–2; other loader versions rely on method 3 plus the network check.

**Visibility and rendering** (`screen_capture_backend/app/services/placement_state.js`):

- Box ≥ 8×8, no hidden ancestor, cumulative opacity ≥ 0.1 (`:31-38`); ≥ 90 % inside viewport and overflow clips (`:39-46`); ≥ 4 of 5 hit-test points inside the node (`:47-52`).
- Media (`:57-70`): image complete with natural size ≥ 8; video `readyState ≥ 2`; SVG with a shape child; canvas with a non-transparent pixel. If the wrapper has no media, iframe content is checked up to depth 3 (`viewsense_detector.py:47-54`, `:95-105`), and each owner iframe must be fully inside the viewport (`viewsense_detector.py:27-33`).
- **Signature** = `requestUid` + loaded image/video `currentSrc`; must not change across before/after screenshot and recording (`placement_state.js:81-82`, `ad_search_service.py:691-707`).

**Evidence object returned** (`viewsense_detector.py:82-92`): `identity_match`, `viewsense_network_seen`, `rendered_element_verified`, `association_method`, `bounding_box`, `frame_url`, `visit_id`, `network`.

**Screenshots** are the raw 1440×900 viewport (`ad_search_service.py:695`). **No highlight box is drawn**: `ad_overlay.py` only dismisses one known publisher modal (`#welcomeModal.show`) under strict conditions (`ad_overlay.py:7-33`).

---

### 4.6 Navigation, page discovery, Gemini ranking and access recovery

![Navigation, discovery and recovery](docs/screen-capture/09-navigation.svg)

<details>
<summary>Mermaid source (Navigation, discovery and recovery)</summary>

```mermaid
flowchart TD
  H["Visit homepage"] --> AC{"Access permitted?<br/>accessible or consent_required"}
  AC -->|no| RC["RecoveryController.recover"]
  RC --> AC2{"Resolved?"}
  AC2 -->|no| STOP["Stage blocked, finish"]
  AC2 -->|yes| INS
  AC -->|yes| INS["Inspect placement (4.5)"]
  INS -->|found| DONE["Return found"]
  INS -->|not found| DL["DISCOVER_LINKS: first 500 anchors"]
  DL --> RK["rank_candidates: same-site, exclusions, scores<br/>max 30 articles, 20 categories, 10 unknown"]
  RK --> GM{"Gemini enabled, key, budget?"}
  GM -->|yes| GR["Gemini ranking (2 API calls)<br/>validated against candidate IDs"]
  GM -->|no / error| DET["Deterministic order"]
  GR --> ORD["ordered_candidates"]
  DET --> ORD
  ORD --> ART["Up to 3 articles"]
  ART -->|"article is really a category"| DEF["Deferred to categories"]
  ART --> CAT["Up to 2 categories (deferred first)"]
  CAT --> FIN["finish(): not_found / blocked / incomplete /<br/>target_unverified / budget_exhausted"]
```

</details>

**Discovery** (`screen_capture_backend/app/services/page_discovery.py`):

- Same publisher = http(s), no userinfo, host equal after stripping `www.`, same port. **Subdomains are different publishers** (`:46`).
- Excluded: login, signup, account, contact, about, privacy, terms, search, logout, subscribe (+2 Bengali words) by substring in path or text (`:60`), and file links (`:71`).
- Scores: nav link → category 6; article/headline/card → article 6/5/4; long path + text ≥ 20 chars → article 2; short text → category 1; else unknown 0 (`:75-85`). Cap 60 (`:92-97`).

**Gemini ranking** (`screen_capture_backend/app/services/gemini_assistant.py`):

- One `models.get` check + one `generate_content` with a strict JSON schema (`:48-51`); output ≤ 3000 tokens; prompt says page text is untrusted (`:55`).
- Sends candidate IDs, redacted URLs, anchor text (≤ 180 chars) and hints. No HTML, cookies or screenshots (`:34`).
- Gemini can reorder, but cannot move a score-6 category into articles or a score-≥4 article into categories (`navigation_assistant.py:43-44`). Unknown IDs are rejected (`navigation_assistant.py:24`).
- Any failure → deterministic order, recorded in `result.gemini_ranking` (`ad_search_service.py:399-428`).

**Guarded navigation** (Playwright path):

- `SafeNavigator` pauses **every** request with CDP `Fetch.enable` (`safe_navigation.py:28-58`): `validate_public_url` per request; a main-frame request off the publisher host → `DESTINATION_BLOCKED`. WebSockets closed, cache disabled. `goto(domcontentloaded)` with 15 s timeout (`:66-87`).
- `PublicNetworkProxy` — a per-search loopback HTTP/CONNECT proxy that resolves each destination, rejects non-global IPs, and **connects to the checked IP** (no second DNS lookup), which closes DNS rebinding for this path (`public_proxy.py:14-55`).

**Access classification** (`screen_capture_backend/app/services/access_detector.py:38-80`), first match wins: 429 → `rate_limited`; `cf-mitigated: challenge` or interstitial → `challenge`; 401 → `authentication_required`; 403 → `access_denied`; 5xx → `transient_error`; access-denied interstitial; password form → `authentication_required`; consent banner → `consent_required`; usable publisher content → `accessible`; else `unknown`. **Consent is never clicked** (`:78`).

**Recovery** (`screen_capture_backend/app/services/recovery_controller.py`):

| State | Action |
|---|---|
| `unknown` | Optional Gemini classification (≤ 2 per search, 8 s); an AI "accessible" is re-verified by a fresh inspection (`:68-88`) |
| `challenge` | Wait `min(2 s, allowance)`, re-inspect once (`:91`) |
| `transient_error`, `rate_limited` | Wait Retry-After (or 1 s), reload, re-inspect, ≤ 1 retry per page (`:97-110`) |
| `access_denied`, `authentication_required` | No retry; two denials per search, or any rate limit, stop the host (`:39-44`) |

Budgets: 20 s per page, 40 s per search (`config.py:55-56`); timeout → `budget_exhausted`.

---

### 4.7 Storage and signed links (MinIO)

![Storage and signed links](docs/screen-capture/10-storage.svg)

<details>
<summary>Mermaid source (Storage and signed links)</summary>

```mermaid
sequenceDiagram
  autonumber
  participant API as main.py / extension_capture.py
  participant ST as StorageService
  participant M as MinIO
  participant UI as Browser

  API->>ST: ensure_bucket()
  ST->>M: bucket_exists / make_bucket, get_bucket_policy
  Note over ST,M: Any bucket policy at all is rejected, 503 STORAGE_UNAVAILABLE
  API->>ST: upload_media(screenshots/YYYY/MM/DD/uuid.png|mp4)
  ST->>M: put_object (metadata captured-at)
  ST->>M: presign GET inline (preview)
  ST->>M: presign GET attachment website-uuid.ext (download)
  ST-->>API: preview_url, download_url
  API-->>UI: result with expires_at = captured_at + 3600 s
  UI->>M: GET preview / download (until expiry)
```

</details>

- Client: `Minio(endpoint, …, region="us-east-1")` with urllib3 total timeout `STORAGE_TIMEOUT_SECONDS` per attempt. `ensure_bucket` and the upload's `put_object` retry timeouts, connection errors and MinIO 5xx replies every 1 s within `STORAGE_RETRY_SECONDS` (default 20 s), so a brief MinIO stall does not fail a capture. Other errors, such as a public bucket policy, fail at once (`storage_service.py`, `_retry`).
- The bucket must be **private**: if any policy exists the service refuses (`:35-41`).
- Object key: `screenshots/{YYYY/MM/DD}/{uuid4}.png|.mp4` (`main.py:152`, `extension_capture.py:313`).
- Presigned **preview** (`inline`) and **download** (`attachment; filename="website-<uuid>.<ext>"`) URLs expire after `SCREENSHOT_URL_EXPIRY_SECONDS` (`storage_service.py:77-92`).
- `read_image()` (batch downloads/ZIP) caps each object at 16 MB → 413 `SCREENSHOT_TOO_LARGE` (`:51-53`).
- **Nothing is ever deleted** — there is no `remove_object` or lifecycle rule (see §7).
- `/health` returns `{"status":"ok","storage":"reachable"}` or 503 `degraded` (`main.py:94-100`).

---

### 4.8 Safety, limits and concurrency

![Safety and concurrency gate](docs/screen-capture/11-safety.svg)

<details>
<summary>Mermaid source (Safety and concurrency gate)</summary>

```mermaid
flowchart LR
  REQ["Incoming capture request"] --> CAP{"active_captures below<br/>MAX_CONCURRENT_CAPTURES?"}
  CAP -->|no| R429["429 CAPACITY_BUSY<br/>Retry-After 3"]
  CAP -->|yes| URL["validate_public_url<br/>scheme, host, DNS, every IP global"]
  URL -->|fail| R400["400 INVALID_URL /<br/>DESTINATION_BLOCKED, 502 DNS_FAILED"]
  URL --> BKT["ensure_bucket"]
  BKT --> RUN["run_until_disconnect(search)"]
  RUN --> PRX["Per-request: SafeNavigator + IP-pinned proxy"]
  RUN -->|"client gone"| R499["cancel, wait 10 s, 499"]
  RUN --> REL["finally: active_captures -= 1"]
```

</details>

**URL safety** (`screen_capture_backend/app/services/url_safety.py`): only http/https; host required; no userinfo, whitespace or backslash; `localhost`, `*.localhost`, `*.local`, `*.internal` blocked by name (`:23`); IPv4-mapped IPv6 unwrapped, any non-global or multicast address rejected (`:28`); hostnames resolved with `getaddrinfo` (5 s) and **every** address must pass (`:36-46`).

**Capacity.** A single integer counter, checked and incremented with no `await` in between (`main.py:180-182`). Default 1. It gates only server-side browser work (`/api/screenshots`, `/api/ad-screenshots`, Playwright batch items). **Extension searches bypass it** — they are limited only by the 32-ticket cap (`extension_capture.py:85`) and the extension's one-job-at-a-time rule (`background.js:65`), so an extension search and a Playwright search can run together. Spreadsheet uploads have their own single-flight flag (`spreadsheet_capture.py:109-131`). All job state is in process memory (`main.py:49`, `extension_capture.py:60`) — run one uvicorn worker.

**Error envelope.** Every handled error is `{"error": {"code", "message"}}` (`main.py:71-78`); validation errors are 422 `INVALID_REQUEST` (`:80-84`); anything else is 500 `INTERNAL_ERROR` (`:86-92`).

**Time budgets at a glance**

| Budget | Value | Source |
|---|---|---|
| Whole Playwright search | 180 s (max 300) | `config.py:38` |
| Per page | 30 s | `config.py:39` |
| Navigation `goto` | 15 s (hard-coded) | `safe_navigation.py:76` |
| Screenshot | 5 s | `ad_search_service.py:695` |
| Recording | ≤ 40 s total, 8.2 s loop, ffmpeg 20 s | `ad_search_service.py:718`, `recording_service.py:136-200` |
| Gemini ranking | 10 s | `config.py:47` |
| Recovery | 20 s/page, 40 s/search | `config.py:55-56` |
| Client: Playwright search | 360 s | `lib/screenshotApi.ts:153` |
| Client: batch run item | 360 s | `lib/spreadsheetApi.ts:37` |
| Extension ticket | 20 min | `extension_capture.py:89` |
| Batch | 2 h | `spreadsheet_capture.py:124` |

---

## 5. API reference

All routes are served by FastAPI on `:8000`. CORS allows only `CORS_ORIGINS`, methods `GET, POST`, headers `Content-Type, Authorization` (`main.py:63-68`). "Bearer" = `Authorization: Bearer <token>` from the matching ticket.

| Method | Path | Auth | Request | Response | Main errors | Source |
|---|---|---|---|---|---|---|
| GET | `/health` | — | — | `{status, storage}` | 503 degraded | `main.py:94-100` |
| POST | `/api/ad-screenshots` | — | `{url, publisher_id, slot_id, capture_screenshot=true, capture_recording=false, method="playwright"}` | Search result (§1 statuses) with `screenshot`, `recording`, `evidence`, `attempts`, `warnings`, `stage_summary`, optional `extension_retry` | 400 INVALID_URL / DESTINATION_BLOCKED, 422, 429 CAPACITY_BUSY, 499, 502 DNS_FAILED / BROWSER_FAILED / SCREENSHOT_FAILED / RECORDING_FAILED, 503 UPLOAD_FAILED / STORAGE_UNAVAILABLE / BROWSER_NOT_INSTALLED | `main.py:172-191`, `ad_search_service.py:188` |
| POST | `/api/screenshots` | — | `{url}` | Plain 1440×900 PNG (not used by `/sites`) | 429, 503 | `main.py:102-131` |
| POST | `/api/extension-searches` | — | same as ad-screenshots | `{id, token}` | 400, 429 (32 jobs), 503 | `extension_capture.py:121-125` |
| GET | `/api/extension-searches/{id}` | Bearer | — | `{state, message, result}` | 404 EXTENSION_JOB_EXPIRED | `:127-130` |
| POST | `/api/extension-searches/{id}/start` | Bearer | — | IDs, `homepage_url`, `max_articles`, `max_categories`, `max_scrolls`, `timeout_seconds:180` | 404, 409 EXTENSION_JOB_USED, 400 | `:132-146` |
| POST | `/api/extension-searches/{id}/check-url` | Bearer | `{url}` ≤ 10 KB | `{allowed:true}` | 400 DESTINATION_BLOCKED, 413, 422 | `:148-153` |
| POST | `/api/extension-searches/{id}/access` | Bearer | `{url, document, status?, challenge?}` ≤ 20 KB | `{allowed, state, reason}` | 400, 413, 422 | `:155-166` |
| POST | `/api/extension-searches/{id}/plan` | Bearer | `{links:[…]}` ≤ 300 links | `{articles, categories}` | 413, 422 | `:168-179` |
| POST | `/api/extension-searches/{id}/progress` | Bearer | `{stage:"recording"}` | `{ok:true}` | 409, 422 | `:195-205` |
| POST | `/api/extension-searches/{id}/finish` | Bearer | `{status, final_url, attempts, page_type, evidence, image, recording_frames, …}` ≤ 26 MB | `{saved}` | 409, 413, 422 UNVERIFIED_EXTENSION_CAPTURE / INVALID_SCREENSHOT / INVALID_RECORDING / RECORDING_NOT_COMPLETED | `:181-193`, `:207-332` |
| POST | `/api/spreadsheet-searches?filename=` | — | raw `.xlsx` ≤ 5 MB | `{id, token, filename, items}` | 413, 422 INVALID_WORKBOOK, 429, 502/503/504 GEMINI_* | `spreadsheet_capture.py:107-131` |
| GET | `/api/spreadsheet-searches/{id}` | Bearer | — | `{filename, items}` | 404 BATCH_EXPIRED | `:133-135` |
| POST | `/api/spreadsheet-searches/{id}/items/{i}/run` | Bearer | `{method:"playwright"\|"extension", capture_screenshot, capture_recording}` | `{batch, extension_ticket}` | 404, 409 BATCH_ITEM_BUSY, 429 | `:137-167` |
| POST | `/api/spreadsheet-searches/{id}/items/{i}/abandon` | Bearer | `{}` | batch view | 409 | `:180-189` |
| GET | `/api/spreadsheet-searches/{id}/items/{i}/image` | Bearer | — | `image/png` attachment | 404 NO_SCREENSHOT, 413, 503 | `:169-178` |
| GET | `/api/spreadsheet-searches/{id}/items/{i}/recording` | Bearer | — | `video/mp4` attachment | 404 NO_RECORDING, 413, 503 | `:191-200` |
| GET | `/api/spreadsheet-searches/{id}/zip` | Bearer | — | `placement-screenshots.zip` | 404 NO_SCREENSHOTS, 413 ZIP_TOO_LARGE | `:202-219` |

FastAPI's default `/docs`, `/redoc` and `/openapi.json` are also enabled (`main.py:62`).

### Frontend types (abridged, `lib/screenshotApi.ts:44-139`)

```ts
type AdSearchRequest = { url: string; publisher_id: string; slot_id: string;
  capture_screenshot?: boolean; capture_recording?: boolean; method?: "auto" | "playwright" };

type AdSearchResult = {
  status: "found" | "not_found" | "target_unverified" | "blocked" | "budget_exhausted" | "incomplete";
  requested_url: string; homepage_url: string; publisher_id: string; slot_id: string;
  found_page_type: "home" | "article" | "category" | "unknown" | null;
  final_url: string | null; captured_at: string | null;
  screenshot: { preview_url; download_url; expires_at; content_type; width; height; size_bytes } | null;
  recording?: { /* same */ duration_seconds: number; scroll_distance_pixels?: number } | null;
  evidence: { identity_match; viewsense_network_seen; rendered_element_verified;
              association_method; bounding_box; visit_id } | null;
  attempts: AdSearchAttempt[]; warnings: string[];
  access?: PageAccess | null; recovery?: PageRecovery; coverage_complete?: boolean;
  stage_summary?: { article: SearchStage; category: SearchStage };
  extension_retry?: { id: string; token: string }; extension_unavailable_reason?: string;
};
```

---

## 6. Testing and diagnostics

**Backend unit tests** — 15 modules, 202 test functions, run with `unittest` (no pytest):

```powershell
cd backend; .\.venv\Scripts\python.exe -m unittest discover -s tests -p 'test_*.py' -v
```

| Module | Covers |
|---|---|
| `test_ad_search.py` (36) | Exact placement vs wrong IDs, lazy targets, nested frames, occlusion, Gemini fallback, private proxy block, budgets |
| `test_recovery.py` (38) | Access classification and recovery decisions |
| `test_spreadsheet_capture.py` (18) | XLSX parsing limits, batch lifecycle, ZIP |
| `test_api.py` (16) | URL/DNS safety, CORS, storage failure, capacity |
| `test_extension_capture.py` (15) | Single-use tickets, expiry, destination checks, same-document evidence, PNG validation, recording-only |
| `test_navigation_stages.py` (13) | Stage order, Gemini schema |
| `test_browser_config.py`, `test_inspection_regressions.py` (12 each) | Browser channel; timeouts and cleanup |
| `test_native_navigation.py` (10) | Native navigation guards (needs Chrome) |
| `test_recording.py` (7) | Changed placement discards video, cancellation |
| `test_capture.py`, `test_chrome_search_session.py`, `test_shared_page_recovery.py` (6 each) | Redirects; temp profile cleanup; shared page recovery |
| `test_ad_overlay.py` (4), `test_cleanup.py` (3) | Overlay dismissal limits; close paths |

**Extension tests:** `node --test extension/tests/verification.test.mjs` (23 tests).

**Manual integration checks** (need live services): `tests/ad_integration_check.py`, `tests/extension_integration_check.py` (`--recording`, `--spreadsheet`), `tests/spreadsheet_playwright_check.py`, `tests/recording_ui_check.py`, `tests/ui_check.py`, `tests/integration_check.py`, `tests/extension_live_diagnostic.py`.

**Scripts** (`screen_capture_backend/scripts/`): `build_extension_detector.py` regenerates `inspector.bundle.js` — run it after editing `inspector-template.js` or `placement_*.js`. The `cdp_*`, `extension_screenshot_diagnostic.py`, `inspect_extension_job.py` and `publisher_ad_diagnostic.py` scripts are local experiments that open Chrome remote-debugging ports.

**Runtime diagnostics.** `SearchTrace` logs up to 200 redacted events per search to `uvicorn.error.placement` (`search_trace.py:13-37`); they are not returned to the client. `BROWSER_DIAGNOSTICS=true` logs browser version, UA and client hints (`browser_diagnostics.py:18-43`).

---

## 7. Audit findings

Severity is the effect on the operator **in the default deployment** (API on `127.0.0.1`, one worker). Findings that grow with exposure say so. Every row was checked against source.

### High

| # | Area | Location | Finding | Suggested fix |
|---|---|---|---|---|
| H1 | In-page verification | `extension/viewsense-capture/background.js:27`, `:194-198`, `:208`; `inspector-template.js:5-20`; `screen_capture_backend/app/services/viewsense_detector.py:44` | Detection runs in the page's **MAIN world** on both paths. On the extension path, `window.__viewSenseExtension` is a writable page global injected once per document, so publisher JS can replace `inspect()` outright, and any child frame can post a forged `viewsense-frame-map` message. The Playwright path evaluates `placement_state.js` and reads `window.AdServe` in the same page context. A hostile or buggy page that also fires a matching ViewSense request can make a fake or hidden element report "identity, visible, media loaded". Proof integrity is the product's main promise. | Run extension detection in the `ISOLATED` world. Use Playwright isolated worlds or CDP. Cross-check geometry with trusted sources (CDP `DOM.getBoxModel`, the screenshot itself). |
| H3 | Self-reported extension evidence | `screen_capture_backend/app/services/extension_capture.py:121-125`, `:232-270` | The backend accepts the extension's evidence as given. `/finish` checks only that the JSON is internally consistent, then sets `identity_match`, `viewsense_network_seen` and `rendered_element_verified` to `true` itself (`:266-270`). Anyone who can reach `:8000` can call `POST /api/extension-searches` (no auth), then `/start`, then `/finish` with a made-up network record and any valid PNG, and it is stored as a verified `found`. | Authenticate the extension: an extension-held key, or a ticket bound to the extension origin. Label extension captures as "client-attested" in the UI. |
| H2 | Documentation | `AGENTS.md:107-113` vs `components/SiteChecker.tsx:4-5` | AGENTS.md (the agent instructions file) still says the client calls `POST /api/sites/check` with concurrency 2 and auto-saves batches. The live UI never calls those routes. Any agent following it will edit the wrong stack. | Rewrite the Site Checks section of AGENTS.md around FastAPI, the extension and the batch flow, and mark the legacy stack as legacy. |

### Medium

| # | Area | Location | Finding | Suggested fix |
|---|---|---|---|---|
| M1 | Plain screenshot SSRF | `screen_capture_backend/app/services/screenshot_service.py:80-81` | `/api/screenshots` validates DNS, then `route.fetch` resolves again with no IP pinning, so DNS rebinding can reach internal hosts. Not used by `/sites`, but served by the same unauthenticated API. Becomes High if the API is exposed. | Send this path through `PublicNetworkProxy`, as the ad search does, or remove the endpoint. |
| M2 | Concurrency | `screen_capture_backend/app/main.py:36` with `:190-191` | After a client disconnect, the slot is released after a 10 s wait even if the cancelled search is still tearing down. A new search can start while the old browser context is alive, so `MAX_CONCURRENT_CAPTURES=1` is not strictly enforced. | Release the slot from the task's own `finally` (e.g. a done-callback) instead of after the wait. |
| M3 | Storage growth | `screen_capture_backend/app/services/storage_service.py:67-76` (no delete anywhere) | PNG/MP4 objects are never deleted and the bucket has no lifecycle rule, so the `minio_data` volume grows without bound. | Add a MinIO lifecycle expiry or a cleanup job. Document the retention period. |
| M4 | Storage credentials | `screen_capture_backend/.env.example:5-6`, `.env.minio.example:1-2` | The app's MinIO access key is the **root** user, so a leaked `screen_capture_backend/.env` grants full MinIO admin. | Create a scoped MinIO user with read/write on the `screenshots` bucket only. |
| M5 | No auth / rate limits | `main.py:102-104`, `:172`; `extension_capture.py:121-125`; `spreadsheet_capture.py:107` | Anything that can reach `:8000` can start searches, fill the 32-ticket or 16-batch caps, or spend Gemini quota. Fine on loopback, unsafe if `APP_HOST` changes. | Add a shared secret or session check, and rate limits per client. |
| M6 | State lost on restart | `extension_capture.py:57-60`, `spreadsheet_capture.py:30-31` | Tickets, batches and object names are in memory only. A backend restart loses batches, and their already-stored files become unreachable from the UI. | Persist job metadata (SQLite or Redis) or document the limitation clearly. |
| M7 | Coverage reporting | `screen_capture_backend/app/services/ad_search_service.py:220`, `:227` | `coverage_complete` is true even when candidates were cut by the 3-article / 2-category limits. A `not_found` with `coverage_complete: true` can hide a placement in article #5. `stage_summary` does carry `candidates_discovered` next to `attempt_count` (`:244-246`), but the top-level flag and the summary text read as "fully covered". | Set `coverage_complete=false` (or a separate `truncated` flag) when candidates exceed the limits, and say so in `summary`. |
| M10 | Extension UX | `components/SiteChecker.tsx:39`, `lib/extensionCapture.ts:13` | If the `start` acknowledgement takes over 4 s, the user sees "Install or reload the extension…" while the job may already be running. The first job's result is orphaned, because nothing polls it. A retry is rejected with "already running" (`background.js:65`) until the first job ends. The single path has no `/abandon` equivalent. | Poll the ticket once before showing the error, and surface the running job instead of an install error. |
| M12 | Polling ceiling | `components/SiteChecker.tsx:40-48`, `lib/useSpreadsheetCapture.ts` (`run()` polling loops) | The single-search loop is 200 × (1 s + up to 10 s GET), about 37 min. The batch loops are 220 × (1 s + up to 15 s GET, `lib/spreadsheetApi.ts:37`), about 59 min. None are cancelled on unmount. | Use a wall-clock deadline and an `AbortController` tied to component lifetime. |
| M13 | Extension permissions | `extension/viewsense-capture/manifest.json:7`, `:9` | `debugger` + `<all_urls>` + `webRequest` + `scripting` is a large blast radius if the extension or its update path is compromised. | Use `optional_permissions` and request `debugger` only when recording. Narrow host permissions where possible. |

### Low

| # | Area | Location | Finding |
|---|---|---|---|
| L1 | Token exposure | `lib/extensionCapture.ts:5`, `:26` | The job token travels in `window.postMessage`, so any script on `/sites` can read it. |
| L2 | Unenforced timeout | `extension_capture.py:143-146` | `timeout_seconds:180` is advertised but never enforced server-side. A stalled extension blocks a batch for up to 20 min. |
| L3 | ZIP failure mode | `storage_service.py:51-53`, `spreadsheet_capture.py:91` | Uploads are uncapped but reads are capped at 16 MB, so one oversize object fails the whole ZIP. |
| L4 | Config ignored | `workbook_extractor.py:84`, `:114` | Spreadsheet Gemini calls ignore `GEMINI_TIMEOUT_SECONDS` (hard-coded 30/35 s). |
| L5 | Gemini budget | `config.py:48`, `gemini_assistant.py:48-51`, `recovery_controller.py:68` | Ranking spends 2 calls (`models.get` + generate) and recovery has its own budget, so a search can make about 4 Gemini calls, not the "2 per search" the setting suggests. |
| L6 | Privacy | `gemini_assistant.py:34-35` | Raw anchor text goes to Gemini without the `safe_text` redaction used for recovery. |
| L7 | Logging | `main.py:86-92` | The comment says exception values are not logged, but Starlette re-raises after the handler, so tracebacks (which may contain signed URLs) reach the log. |
| L8 | 500 on bad header | `extension_capture.py:97`, `spreadsheet_capture.py:36` | `compare_digest` raises on a non-ASCII bearer token, giving 500 instead of 404. |
| L9 | Unhandled error | `url_safety.py:43-46`, `safe_navigation.py:49-54` | Only `OSError`/`TimeoutError` are caught, so a `UnicodeError` (label over 63 chars) can leave a paused CDP request hanging until the page timeout. |
| L10 | Discovery | `page_discovery.py:60` | Exclusion is substring-based, so "Bank account fraud…" or `/about-climate/…` articles are dropped. |
| L11 | Discovery | `navigation_assistant.py:35-47` | `unknown` candidates are never visited without Gemini. |
| L12 | Network cap | `network_observer.py:33` | The 120-record cap counts every "viewsense" URL (beacons included), so the actual ad request can be dropped on chatty pages. |
| L13 | Leaked contexts | `ad_search_service.py:205`, `cleanup.py:14-18` | If the 3 s context close times out it is abandoned, not force-closed. Contexts can accumulate in the shared browser. |
| L14 | Dead code | `safe_navigation.py:16`, `:21`; `recovery_controller.py:135-137`; `recovery_schemas.py:33`; `ad_search_service.py:236-237`; `chrome_search_session.py` | `redirect` never set; `navigation_error` write-only; `recommended_action` ignored; unreachable branch; attached-Chrome module only used by scripts. |
| L15 | Diagnostics scripts | `screen_capture_backend/scripts/cdp_access_diagnostic.py:90-91`, `screen_capture_backend/tests/extension_live_diagnostic.py:72-73` | They open unauthenticated Chrome remote-debugging ports, and one can reuse a persistent profile. |
| L16 | Error copy | `lib/screenshotApi.ts:28`, `:175`; `main.py:80-84` | "port 8000" is hard-coded despite `NEXT_PUBLIC_BACKEND_URL`. The 422 message always mentions URL and placement IDs, even for batch bodies. |
| L17 | Download names | `components/SpreadsheetCapture.tsx:40` | Duplicate workbook rows produce identical download filenames. |
| L18 | Unread response | `lib/spreadsheetApi.ts:20`, `lib/screenshotApi.ts:53-58`, `:147` | `response.json()` is unguarded, so a non-JSON 5xx shows "Unexpected token '<'". |
| L19 | Rendering check | `screen_capture_backend/app/services/placement_state.js:70` | Any SVG with a shape child counts as loaded media. Abusing this needs a 2xx matching ad request plus a visible SVG ≥ 8×8 other than the badge. No observed case; it is a weak signal to harden. |
| L20 | Tall nested ads | `screen_capture_backend/app/services/viewsense_detector.py:30`, `:73-75` vs `placement_state.js:46` | Nested owner iframes must be fully inside the 900 px viewport, while the wrapper rule is 90 %. Ads about 900–1000 px tall inside nested frames end up `obstructed`. Taller ads fail the wrapper rule anyway. |
| L21 | Redundant client check | `components/SiteChecker.tsx:43-44`, `lib/screenshotApi.ts:141-150` | Extension results skip the client evidence check used for Playwright. It adds no integrity, because the backend sets those flags itself (see H3), but it is inconsistent. |
| L22 | Dead fallback offer | `screen_capture_backend/app/services/extension_capture.py:62-77`, `main.py:175` | `offer()` depends on `browser_fallback`, which is never set, so the `extension_retry` / `extension_unavailable_reason` path is dead. |
| L23 | Attempt truncation | `screen_capture_backend/app/services/extension_capture.py:222` | Extension `/finish` keeps at most 6 attempts. That is enough for the default 1+3+2 pages, but raising `AD_MAX_*` silently drops attempt history. |

### Documentation drift

| Doc claim | Code reality |
|---|---|
| `README.md:71`, `screen_capture_backend/README.md:47`: "extension version 1.3.0" | `manifest.json:4` is **1.4.0** |
| `extension/viewsense-capture/README.md:82-84` lists permissions as activeTab/all_urls/scripting/webRequest | `manifest.json:7` also has `debugger, tabs, webNavigation, declarativeNetRequest` |
| `AGENTS.md:16-19`, `:107-113`: Site Checks = `lib/siteRunner.ts` + `/api/sites/*` | Live `/sites` uses FastAPI + extension (`components/SiteChecker.tsx:4-5`) |
| `screen_capture_backend/README.md:387`, `:430`: "59 backend tests passed" | 202 test functions in 15 modules |
| `screen_capture_backend/RECOVERY.md:14`: rate limiting stops navigation | `recovery_controller.py:97-110` reloads a 429 page once before stopping |
| Extension README: "eight-second MP4" | Extension records 8.4 s and the backend trims to 8 s; the backend accepts 8–12 s of frames (`recording_service.py:65`) |

---

## 8. Appendix — legacy Next.js Site Checks stack

Before the FastAPI rewrite, Site Checks ran entirely inside Next.js. That code is still in the repo and its routes still respond, but **the `/sites` page does not call it** (`components/SiteChecker.tsx:4-5` imports only `lib/screenshotApi`, `lib/extensionCapture` and the spreadsheet modules; no file outside `app/api` fetches `/api/sites`).

| File | What it does |
|---|---|
| `lib/siteRunner.ts` | `checkSitePage()` (`:177`): visits one URL with `playwright-core`, detects "our ad" by an `adMatch` URL substring, highlights ad elements in pink, takes a JPEG screenshot (q60) and optional video. URL filter is a hostname regex (`:13-17`), with no DNS check and no `169.254/16`. |
| `lib/siteDb.ts` | Redis-or-memory store, prefix `adtester:sitebatch:` (`:13`). Drops screenshots when a record is over 1 MB. Never stores video. |
| `app/api/sites/check/route.ts` | `POST`, one page per call, no persistence, lazy-imports the runner (`:41`). |
| `app/api/sites/batches/route.ts`, `[id]/route.ts` | List, save (≤ 300 pages) and delete batch history. No auth. |

![Legacy Next.js stack](docs/screen-capture/12-legacy.svg)

<details>
<summary>Mermaid source (Legacy Next.js stack)</summary>

```mermaid
flowchart LR
  X["(no caller in the live UI)"] -.-> C["POST /api/sites/check"] --> SR["lib/siteRunner.ts"] --> PW["playwright-core / @sparticuz/chromium"]
  X -.-> BT["/api/sites/batches"] --> DB["lib/siteDb.ts"] --> ST["lib/store.ts (Redis or memory)"]
```

</details>

**Recommendation:** either delete the legacy stack (`lib/siteRunner.ts`, `lib/siteDb.ts`, `app/api/sites/**`) and the matching AGENTS.md and README sections, or move it behind a clearly named legacy route. While it stays, its unauthenticated routes add SSRF surface on the Next.js server: a cross-origin `text/plain` POST is accepted, and `169.254.169.254` is not blocked.
