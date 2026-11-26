# Automatic access classification and recovery

The standard Playwright search validates public destinations, checks document
access, and inspects the exact placement only on accessible publisher content.
Homepage, article and category visits share the same bounded inspection flow.

Specific challenge signals are checked before generic HTTP 403 denial. Cloudflare
server/Ray headers alone never establish a challenge. Unrelated failed ad or
analytics resources do not become whole-document blocks.

Automatic recovery keeps the existing per-page and overall budgets. A challenge
may be observed briefly without interaction. Transient errors may receive a
bounded wait/retry. Explicit denial is not automatically retried. Rate limiting
and repeated unresolved host denial stop further navigation. Stage summaries
explain unvisited categories without inventing blocked attempts.

The URL checks, native Chrome request guard and public-network proxy remain.
Ad verification still requires exact IDs, rendered association, visible loaded
media and an attributable successful request. Failed access never becomes ad
evidence. Verified PNGs use the existing private MinIO storage and signed links.

The extension search, manual visible-browser retry, continuation tokens and
project mouse overlay were removed at the user's request. No alternate browser
mode is installed by this cleanup. Any future persistent Playwright workflow
will be evaluated separately.
