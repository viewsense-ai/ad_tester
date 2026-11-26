# ViewSense Capture Fallback

Site Checks has two independent buttons: **Search with Playwright** and
**Search with Chrome Extension**. Choose the extension
button to search directly in your existing Chrome session. No earlier failed
capture is required, and no other method starts automatically.

## Install once in your usual Chrome

1. Open `chrome://extensions` and enable **Developer mode**.
2. Click **Load unpacked** and select:
   `E:\AI projects\ad_tester-main\ad_tester-main\extension\viewsense-capture`
3. Refresh `http://localhost:3000/sites`.
4. Enter the Website URL, Publisher ID and Slot ID and press **Search with Chrome Extension**.

After code updates, click **Reload** on the extension card and refresh Site Checks.
Version 1.2.1 avoids waiting for a heavy publisher page to finish loading every ad.
It tracks committed documents from navigation events, inspects them immediately,
and bounds frame operations so one stalled frame cannot freeze the search. Exact
placement/network verification and homepage, article, category ordering are preserved.
Remove any older ViewSense experiment so only this version handles local app
requests. Incognito is not supported.

The extension opens its own normal publisher tab beside the project, in the same
Chrome profile. It uses the URL and exact Publisher ID / Slot ID submitted when
its button was pressed. No publisher is hardcoded.
Keep its publisher tab active and its window focused during capture. It returns
to the app when done and leaves the publisher tab available for inspection.

Version 1.1.0 keeps the publisher tab beside the current project tab
in the same regular Chrome window, including if that tab was moved.
Attached Chrome search has been removed; the extension still uses your existing window.

## Eight-second recording

Select **Screen record (8s)** under the upload box, with or without **Screenshot**,
then use the same extension search button. Reload the extension after this update;
version 1.3.1 supports eight-second MP4 output and specific page verification outcomes. Approve the `debugger` permission once in Chrome
and refresh Site Checks. No toolbar click or screen-sharing picker is needed for
each recording.

The extension attaches only to the publisher tab it created for this search and
captures timed viewport frames. Chrome's normal debugging indicator remains visible;
canceling it stops recording. Close DevTools on that tab before starting. The silent
recording scrolls gently and returns, while checking that the same ad stays visible.
Keep Chrome focused and the publisher tab active throughout.

FastAPI validates the bounded JPEG frames and encodes an eight-second MP4 using the
pinned imageio-ffmpeg encoder before saving privately to MinIO. It uses your
current Chrome session without copying profiles or opening a remote debugging port.
It does not capture the desktop, other tabs, microphone or audio.
If recording is interrupted or cannot be verified, any independently
verified screenshot is retained. Recording-only searches never substitute a PNG.
The app supports individual video downloads and ZIPs of successful batch captures.

## Search and capture

- Searches homepage, then discovered articles, then categories using the project's
  deterministic ranking and configured page limits.
- Observes network metadata only in its owned tab, starting before navigation.
  Frame, document, and visit IDs must match. Old homepage responses cannot verify
  an article or an unrelated frame.
- Uses the current detector functions, bundled statically for Chrome's content
  security policy. Exact placement identity, loaded visible creative, and a
  successful attributable ViewSense request are all required.
- Inspects nested frames individually and verifies ancestor visibility.
  Inaccessible frames cannot be replaced by generic banner or root-frame evidence.
- Captures the publisher viewport with `captureVisibleTab`, checking active tab,
  navigation, target identity, geometry and creative stability. It never uses the
  PC's mouse or captures another desktop application.
- Uploads the complete PNG through FastAPI to private MinIO. Dimensions come from
  the image. The app retains its 800px preview and download button. Playwright is
  not needed to take this screenshot.

A challenge or denial is not ad evidence. The extension does not solve challenges,
click ads, choose consent options, log into accounts, or guarantee access. Rate
limits and repeated denial stop visits within the search. Search is bounded to 180 seconds,
the configured page/scroll limits, and 30 inspected frames per document.

## Permissions and boundaries

Chrome requires `activeTab` or `<all_urls>` for `captureVisibleTab`. This workflow
opens its own tab from the app rather than a toolbar click, so the manifest uses
`<all_urls>`. Scripting and read-only webRequest metadata support exact detection.
Code observes only the tab it created, never unrelated tabs or personal cookies.
It does not collect request headers, authorization, or response bodies. The
extension has no Gemini key.

Only the local `/sites` screen on port 3000 can start it. Each direct request
issues a single-use capability expiring after 20 minutes. Its token goes
in an authorization header to the fixed local API, never in a URL, Chrome storage,
or publisher page. A backend restart invalidates unfinished extension jobs.

The original backend URL guard and DNS-pinning proxy remain unchanged. Extension
navigation is separately checked by FastAPI for public DNS and the submitted
publisher. Tab-scoped Chrome rules restrict top-level redirects and block obvious
private/local URLs. Native Chrome does not expose the backend proxy's per-socket
DNS pinning to this extension; these network paths are not identical.

Evidence is marked `source: chrome_extension`. FastAPI checks IDs, association,
PNG structure and size before storage. It cannot independently reconstruct events
inside the user's Chrome session; this is evidence reported by the local extension.

## Development checks

From the project root:

```powershell
$env:PYTHONPATH = 'backend'
& .\backend\.venv\Scripts\python.exe backend/scripts/build_extension_detector.py
node --test extension/tests/verification.test.mjs
```

Rebuild and reload the extension after changing the detector JS sources. From
`backend`, the real extension integration check is:

```powershell
& .\.venv\Scripts\python.exe -m tests.extension_integration_check
```

It uses a new test profile, temporary API on 8002, controlled publisher HTML and
real MinIO. It never installs into personal Chrome or changes the main API.

References: [Chrome debugger API](https://developer.chrome.com/docs/extensions/reference/api/debugger),
[Chrome screenshot API](https://developer.chrome.com/docs/extensions/reference/api/tabs#method-captureVisibleTab),
[script execution](https://developer.chrome.com/docs/extensions/reference/api/scripting),
and [request observation](https://developer.chrome.com/docs/extensions/reference/api/webRequest).
