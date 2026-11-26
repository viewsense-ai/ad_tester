# Browser search methods

Site Checks offers two independent buttons:

- **Search with Playwright** runs the existing FastAPI browser search.
- **Search with Chrome Extension** searches in a normal tab beside the project in
  the user's current Chrome window. See [extension setup](../extension/viewsense-capture/README.md).

Both use the submitted Website URL, Publisher ID and Slot ID. Exact placement
verification, homepage -> articles -> categories ordering, screenshots, and
private MinIO storage remain in place.

Attached Chrome search and its automatic fallback have been removed from the
application. The API rejects `method=chrome_cdp`; omitted methods and legacy
`method=auto` requests use only Playwright. Obsolete `AD_BROWSER_MODE` and
`AD_CHROME_FALLBACK_*` settings are no longer used.

`BROWSER_CHANNEL` still selects the Playwright browser installation (`chrome`,
`chromium`, or `default`), overriding legacy `SCREENSHOT_BROWSER_CHANNEL`.
Installed Chrome can remain the Playwright engine; this does not attach to a
separately started browser. `BROWSER_HEADLESS` applies to Playwright launches.
Optional `BROWSER_DIAGNOSTICS` excludes cookies and credentials.

The original public-network proxy and navigation guards remain unchanged.
Playwright searches own their contexts and pages and close them after completion
or cancellation. The shared Playwright browser closes at backend shutdown.
The plain `/api/screenshots` endpoint is unchanged.

The extension remains at its verified 1.0.1 behavior. ITV's differing ad response
format is deferred for separate investigation. Diagnostic scripts and their
isolated Chrome launcher remain available for development only; no application
search invokes that attached-browser launcher.
