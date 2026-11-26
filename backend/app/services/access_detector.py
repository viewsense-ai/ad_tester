"""Read-only, bounded access observations; resource errors are not document blocks."""
import re

from app.recovery_schemas import AccessObservation
from playwright.async_api import Error as PlaywrightError
from app.services.network_observer import redact_url

SAFE_HEADERS = ("cf-mitigated", "cf-ray", "server", "retry-after", "content-type", "date")
OBSERVE_DOCUMENT = """() => {
    const text = (document.body?.innerText || '').slice(0, 2500);
    const consentSelector = '[role=dialog][aria-modal=true],#onetrust-banner-sdk,.qc-cmp2-container,[id*=consent-banner]';
    const outsideConsent = element => !element.closest(consentSelector);
    const heading = Array.from(document.querySelectorAll('h1,h2,[role=heading]')).find(outsideConsent);
    const challenge = !!document.querySelector('#challenge-form,#challenge-running,#challenge-stage,#cf-challenge-running');
    const consent = !!document.querySelector(consentSelector);
    const password = !!document.querySelector('input[type=password]');
    const links = Array.from(document.querySelectorAll('a[href]')).filter(outsideConsent).length;
    const paragraphs = Array.from(document.querySelectorAll('p')).filter(element => outsideConsent(element) && element.innerText.trim().length >= 30).length;
    const media = Array.from(document.querySelectorAll('article img,main img,video,main svg')).some(outsideConsent);
    const editorial = Array.from(document.querySelectorAll('article,main')).some(outsideConsent);
    const publisher_content = Array.from(document.querySelectorAll('article p,main article')).some(outsideConsent) && text.length >= 80;
    const headingText = (heading?.innerText || '').slice(0, 150);
    const processingOnly = text.length < 120 && /^(just a moment|checking your browser|please wait)/i.test(headingText);
    const publisher = text.trim().length >= 10 && !processingOnly && (!!heading || editorial || links >= 3 || media || (paragraphs >= 2 && links >= 1));
    return {title:document.title.slice(0,200),text,challenge,consent,password,publisher,publisher_content,heading:headingText};
}"""

def safe_text(text, limit):
    text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[redacted email]", text)
    text = re.sub(r"https?://[^\s<>]+", lambda match: redact_url(match.group()), text)
    return re.sub(r"[A-Za-z0-9_-]{40,}", "[redacted]", text)[:limit]


def safe_headers(headers):
    return {name: safe_text(str(headers[name]), 200) for name in SAFE_HEADERS if name in headers}


def classify_document(data, status=None, headers=None, url=""):
    headers = safe_headers(headers or {})
    text = data.get("text", "")
    lower = text.lower()
    heading = data.get("heading", "").lower()
    usable = bool(data.get("publisher"))
    provider = "cloudflare" if headers.get("cf-ray") or "cloudflare" in headers.get("server", "").lower() or headers.get("cf-mitigated") == "challenge" else None
    state, reason = "unknown", "Insufficient evidence of a usable publisher document."
    challenge_text = any(value in lower for value in (
        "verify you are human", "checking your browser", "performing security verification",
        "security verification", "enable javascript and cookies to continue", "verify that you are human",
    ))
    interstitial = challenge_text and (data.get("challenge") or not data.get("publisher_content") and
        (len(text) < 1800 and any(value in heading for value in ("just a moment", "verification", "verify", "checking"))))
    if status == 429:
        state, reason = "rate_limited", "The publisher returned HTTP 429 rate limiting."
        usable = False
    elif headers.get("cf-mitigated", "").lower() == "challenge":
        state, reason = "challenge", "The response explicitly identifies a Cloudflare Challenge Page."
        usable = False
    # A recognizable challenge can itself return 403; inspect it before generic denial.
    elif interstitial:
        state, reason = "challenge", "A human-verification interstitial replaces the publisher document."
        usable = False
    elif status == 401:
        state, reason = "authentication_required", "Publisher authentication is required (HTTP 401)."
        usable = False
    elif status == 403:
        state, reason = "access_denied", "The publisher denied document access (HTTP 403)."
        usable = False
    elif status is not None and status >= 500:
        state, reason = "transient_error", "The publisher returned a temporary server error."
        usable = False
    elif not data.get("publisher_content") and len(text) < 1800 and any(value in heading for value in ("access denied", "forbidden", "you have been blocked")) and any(value in lower for value in ("access denied", "forbidden", "you have been blocked")):
        state, reason = "access_denied", "An access-denial interstitial replaces the publisher document."
        usable = False
    elif data.get("password") and not data.get("publisher_content") and (len(text) < 1200 or not usable):
        state, reason = "authentication_required", "A sign-in form requires user intervention."
        usable = False
    elif data.get("consent"):
        state, reason = "consent_required", "A consent interface is present; no consent action was taken."
    elif usable:
        state, reason = "accessible", "Readable publisher content is available without a document-level block."
    return AccessObservation(state=state, reason=reason, http_status=status, headers=headers,
                             final_url=redact_url(url), page_title=safe_text(data.get("title", ""), 200),
                             provider=provider, usable_document=usable, excerpt=safe_text(text, 2000))


class AccessDetector:
    async def inspect(self, page, navigator):
        try:
            data = await page.evaluate(OBSERVE_DOCUMENT)
        except PlaywrightError:
            data = {}
        return classify_document(data, navigator.status, navigator.headers, page.url)
