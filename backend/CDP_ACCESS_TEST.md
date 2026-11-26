# Isolated Chrome attachment test

Observed locally on 2026-11-19 with installed Chrome 157.0.8103.52.
The running application was not changed.

## Observations

Publisher: `https://www.kalerkantho.com/`

Article, taken from an earlier diagnostic:
`https://www.kalerkantho.com/online/country-news/2026/11/17/1768889`

| Browser operation | Homepage | Article |
| --- | --- | --- |
| Independently started Chrome, before Playwright attachment | 200 | 200 |
| Same original tabs, immediately after CDP attachment | 200 | 200 |
| Playwright reload of those original tabs | 200 | 200 |
| Separate normal headed Playwright Chrome launch | 200 | 403 |

The successful screenshots were visually inspected and show real publisher
content. The control article screenshot shows “Sorry, you have been blocked”
and its title is “Attention Required! | Cloudflare”. Its top-level response
is 403, with a Cloudflare Ray ID and no `cf-mitigated` header.
The CDP reloads returned top-level 200 responses, also without `cf-mitigated`.
Pre-attachment status comes from the document's Navigation Timing entry;
pre-attachment response headers were not captured retroactively.

## Experiment boundaries

- Independent Chrome used a fresh dedicated directory under ignored
  `.data/diagnostics/cdp-access-profile-*`, with remote debugging on loopback.
- No personal Chrome profile, login, copied cookies, stealth patches, custom
  user agent, modified security headers, proxy, or resource interception.
- Chrome initially opened the two URLs through its command line. A temporary
  raw CDP connection read the document and captured diagnostic screenshots
  before Playwright attached. This is not a completely debugger-free baseline.
- Playwright used `connect_over_cdp()` and the existing context and exact tab
  target IDs. It did not replace the session with a new context.
- No manual interaction or automatic challenge solving occurred.
- Each original tab was reloaded once after attachment. The control visited
  each URL once. No repeated denial retries were performed.
- All screenshots are local diagnostics, not verified ad evidence. Nothing
  was uploaded to MinIO or passed off as Publisher ID / Slot ID verification.
- Only the dedicated diagnostic Chrome was closed. Existing Chrome and the
  FastAPI, Next.js, and MinIO services were left alone.

This comparison supports further testing of independently launched Chrome
with CDP attachment. It does not isolate one causal flag: process launch,
context type, profile, navigation history, timing, and Playwright's normal
launch arguments differ between the two runs. It also does not establish
reliability across websites, categories, repeated runs, or browser restarts.

The application network safety layer was intentionally not part of this
separate access experiment. Before application integration, retain its public
URL checks and request protections and test whether access survives them.
Browser/context/proxy ownership also needs explicit handling so per-search
cleanup cannot close a shared working session or leave it with a dead proxy.

## Reproduction

From the project root in PowerShell:

```powershell
& .\backend\.venv\Scripts\python.exe backend/scripts/cdp_access_diagnostic.py https://www.kalerkantho.com/ --article-url https://www.kalerkantho.com/online/country-news/2026/11/17/1768889
```

Use `--launch-control` for the separate normal headed Playwright comparison.
The script accepts publisher and article URLs as arguments; no publisher is
hardcoded in its implementation. It is a local developer diagnostic, not a
backend endpoint or a replacement for the application's safe navigator.

Evidence under `.data/diagnostics/`:

- `cdp-access-report.json` and `cdp-launch-control-report.json`
- `cdp-home-before.png`, `cdp-article-before.png`
- `cdp-home-after.png`, `cdp-article-after.png`
- `cdp-control-home.png`, `cdp-control-article.png`

Validation: Python compilation and both live diagnostic runs completed.
No application source, configuration, detector, UI, or storage code changed.

References:
[Playwright CDP attachment](https://playwright.dev/python/docs/api/class-browsertype#browser-type-connect-over-cdp)
and [Chrome remote debugging requirements](https://developer.chrome.com/blog/remote-debugging-port).
