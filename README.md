# ViewSense Ad Tag Taster

Two tools: **Ad Tag Taster** at `/` and **Placement Capture** at `/sites`.
The screenshot prototype uses Windows-hosted Next.js and FastAPI with MinIO in Docker.
See [Windows screenshot setup](../screen_capture_backend/README.md) for exact startup commands,
environment variables, tests and limitations. The original ad-tag workflow is preserved.

## Stack

- **Next.js 16** (App Router, TypeScript, Tailwind v4)
- **Playwright / Chromium** drives the Ad Tag Taster and legacy Site Checks through shared browser plumbing
  (`lib/browser.ts`) — `playwright-core` plus `@playwright/browser-chromium` locally
  (downloaded on install) and `@sparticuz/chromium` on Vercel / Lambda
- **History**: Redis via `node-redis` when `REDIS_URL` is set, else an in-process map
  (ephemeral). Generic store in `lib/store.ts`; `lib/db.ts` (runs) and `lib/siteDb.ts`
  (site-check batches) each bind their own key prefix.

## Run it

```bash
npm install
npm run dev
```

Open http://localhost:3000.

`npm run build && npm start` for production.

## How a test works

1. You paste a tag. It is classified as a script/HTML tag, raw HTML/JS snippet, a
   script `src` URL, or an iframe `src` URL (override with the **Interpret as** dropdown).
2. The server wraps it in a sandbox document served from `https://sandbox.ad-tester.local/`
   (an intercepted route — never a real DNS lookup) and loads it in a fresh, isolated
   browser context.
3. Every request/response/failure, console message, page error and cookie is recorded —
   including, per request, the **request + response headers, timing breakdown
   (DNS/connect/TLS/TTFB/download), redirect chain, which frame issued it, and a body
   preview** for text responses (toggle "Capture request/response headers & body
   previews" in Advanced options). Nested frames and popups are tracked too. After
   `load` + a network-idle wait + a fixed settle delay it screenshots the page and
   snapshots the ad container's DOM.
4. Heuristic checks run (HTTPS-only, payload < 1 MB, request count, load time, redirect
   hops, third-party cookies, `document.write`, clickTag/CLICK_URL macro, creative
   rendered, **passback / no-fill handled**).
5. **Passback detection**: when a tag can't fill and hands back another tag (or returns a
   no-fill / 204 / empty `seatbid`), the report flags the chain, lists the signals, and
   says whether a fallback creative still rendered — i.e. whether the sandbox followed
   the passback or broke. A per-request `passback` badge marks the offending responses.
6. The run is saved to the run store and shown in **History**, where two runs can be
   compared (the report shows deltas against the previous run).

## Placement Capture (`/sites`)

Enter Website URL, Publisher ID and Slot ID. The FastAPI controller searches the homepage,
then up to three articles, then two categories. It captures only an exact placement with
attributable ViewSense network evidence and a visibly rendered associated creative.
Clean 1440 x 900 PNGs are stored privately in MinIO with signed preview/download links.
Optional server-side Gemini link ranking falls back to deterministic discovery.

See [screen_capture_backend/README.md](../screen_capture_backend/README.md) for Windows startup commands, replacement
Gemini key setup, model selection, search limits, verification and known limitations.
The plain FastAPI `/api/screenshots` endpoint and Ad Tag Taster are preserved.
The same form accepts an XLSX in the upload box on the right. Gemini extracts its
placements; either existing search button runs them sequentially. Remove the file
to use the URL and placement fields on the left. Screenshots can be downloaded individually or
as a ZIP, even if other placements are missing. See the backend guide for limits.
The **Screenshot** and **Screen record (8s)** checkboxes select either output or both.
Recordings show the verified ad with gentle scrolling and are saved as silent MP4
files. Extension recording starts automatically after verification. Reload extension
version 1.3.0, approve its debugger permission once, and refresh Site Checks. Chrome's
debugging indicator remains visible; keep the publisher tab active during recording.
Legacy Next.js Site Checks routes/runners remain available; their historical notes below
apply to those routes rather than the current `/sites` workflow.
## Key files

| Path | Purpose |
| --- | --- |
| `lib/browser.ts` | shared browser singleton + stealth (used by both tools) |
| `lib/store.ts` | generic Redis-or-memory keyed-record store |
| `lib/input.ts` | ad-tag input classification + sandbox HTML builder |
| `lib/runner.ts` | ad-tag sandbox execution + capture (server-only) |
| `lib/heuristics.ts` | request categorization + checks |
| `lib/db.ts` | ad-tag run store (built on `lib/store.ts`) |
| `lib/siteRunner.ts` | site-check navigation + screenshot/video (server-only) |
| `lib/siteDb.ts` | site-check batch store (built on `lib/store.ts`) |
| `app/api/runs/route.ts` | `GET` list, `POST` run (ad tag) |
| `app/api/runs/[id]/route.ts` | `GET` one, `DELETE` (ad tag) |
| `app/api/sites/check/route.ts` | `POST` — check one page, no persistence |
| `app/api/sites/batches/route.ts` | `GET` list, `POST` save a finished batch |
| `app/api/sites/batches/[id]/route.ts` | `GET` one, `DELETE` |
| `components/AdTester.tsx` / `ResultView.tsx` | ad-tag UI (client) |
| `components/SiteChecker.tsx` | site-check UI (client) |
| `components/BrandHeader.tsx` | shared header + nav between the two tools |

## Notes & limits

- Tags run in an isolated browser context with **no access to the host machine**, but
  they *do* make real outbound network requests. Only run tags you understand.
- Response sizes come from Playwright's `request.sizes()`; a few resource types report 0.
- Body previews are capped (~12 KB each, ~350 KB / 60 responses per run) and only read
  for document/script/xhr/fetch responses. If the stored run JSON still exceeds ~1 MB,
  `lib/db.ts` drops the screenshot, then the bodies.
- Response-body reads, `page.evaluate`, and the settle phase all have their own timeouts,
  so a runaway passback loop can't hang the run — it finishes with whatever was captured.
- Popups a tag opens are recorded and closed; their own sub-requests aren't traced.
- `blockThirdParty` (advanced options) aborts every non-sandbox request — useful for an
  isolation / offline-behavior test.
- `stealth` (advanced options) masks the headless tells an ad server's invalid-traffic
  (IVT) filter keys on: `navigator.webdriver`, the UA / `Sec-CH-UA` / `userAgentData`
  brands, `navigator.plugins`/`mimeTypes`, `window.chrome`, WebGL vendor/renderer,
  `outerWidth/Height`, locale + timezone. Applied per browser context (no extra
  browser launch). Note it can't change the **egress IP** — ad servers commonly drop
  fills from datacenter ranges (Vercel included) regardless of the browser fingerprint,
  so a masked run may still get a no-fill when deployed.
- Site Checks navigates to **real, arbitrary URLs** — `lib/siteRunner.ts` blocks
  non-http(s) schemes and obvious local/private hosts (`localhost`, `127.*`, `10.*`,
  `172.16-31.*`, `192.168.*`, `*.local`) as a basic safety net, but this is a string
  check, not DNS-rebinding protection. Only point it at pages you're allowed to check.
- Video capture is capped at ~8 MB inline and, when enabled, the settle wait is capped
  at 8 s to bound the recording length; going over the cap reports `videoBytes` without
  the data. Video is written to a per-check `os.tmpdir()` folder and deleted after
  reading — never left on disk.
## Deploying to Vercel

The `/api/runs` function launches a real browser, so it needs the serverless
build of Chromium and an off-disk store:

1. **Chromium** — handled in code. `lib/runner.ts` uses `@sparticuz/chromium`
   when `VERCEL` / `AWS_LAMBDA_FUNCTION_NAME` is set; `next.config.ts`
   (`outputFileTracingIncludes`) bundles its binary into the function;
   `vercel.json` gives the function 1024 MB and a 60 s `maxDuration`.
2. **Run history** — Storage tab → create/connect a **Redis** store to the
   project (Production + Preview). Vercel injects `REDIS_URL`; `lib/db.ts`
   connects with `node-redis` automatically. Without it the app still runs, but
   history is per-instance and disappears on cold starts.
3. Redeploy (env vars only take effect on new deployments).

Caveats: cold starts add ~2–4 s (Chromium extraction to `/tmp`); heavy tags can
still hit the 60 s Hobby ceiling — raise `maxDuration`/`memory` in `vercel.json`
on Pro. `screenshot` JPEG quality is 55 and each run record is capped at ~1 MB
(screenshot then body previews are dropped past that).

### Other hosts

Any Node host or a container on `mcr.microsoft.com/playwright` also works — there
`isServerless` is false and the locally-downloaded Chromium is used. Set
`REDIS_URL` to any Redis connection string, or leave it unset for in-memory.
