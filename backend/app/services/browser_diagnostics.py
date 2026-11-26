"""Optional bounded browser metadata. No URLs, cookies, headers or page text are logged."""
import asyncio
import json
import logging
from importlib.metadata import version
from types import SimpleNamespace

from app.services.access_detector import AccessDetector, safe_text

logger = logging.getLogger(__name__)

NATIVE_UA = """() => ({
    user_agent: navigator.userAgent,
    client_hints: navigator.userAgentData ? navigator.userAgentData.toJSON() : null
})"""


async def browser_details(settings, page, headless):
    native = await page.evaluate(NATIVE_UA)
    hints = native.get("client_hints") or {}
    brands = hints.get("brands") or []
    return {
        "playwright_version": version("playwright"),
        "channel": settings.selected_browser_channel,
        "browser_version": safe_text(page.context.browser.version, 80),
        "headless": headless,
        "user_agent": safe_text(str(native.get("user_agent", "")), 400),
        "client_hints": {
            "brands": [{"brand": safe_text(str(item.get("brand", "")), 60),
                        "version": safe_text(str(item.get("version", "")), 30)}
                       for item in brands[:5] if isinstance(item, dict)],
            "mobile": hints.get("mobile") is True,
            "platform": safe_text(str(hints.get("platform", "")), 60),
        } if native.get("client_hints") else None,
    }


async def log_page_diagnostics(settings, page, headless, observation=None, status=None, headers=None):
    if not settings.browser_diagnostics:
        return
    try:
        # Diagnostics must not hang or change the result of a working capture.
        async with asyncio.timeout(1):
            details = await browser_details(settings, page, headless)
            if observation is None:
                observation = await AccessDetector().inspect(page, SimpleNamespace(status=status, headers=headers or {}))
            details.update(main_document_status=observation.http_status,
                           challenge_header=observation.headers.get("cf-mitigated", "").lower() == "challenge",
                           access_state=observation.state)
            logger.info("Browser diagnostics: %s", json.dumps(details, ensure_ascii=True))
    except Exception:
        logger.info("Browser diagnostics unavailable; capture continues.")
