import asyncio
import logging
from contextlib import suppress
from urllib.parse import urljoin

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout
from playwright.async_api import async_playwright

from app.errors import ApiError
from app.services.url_safety import validate_public_url
from app.services.browser_diagnostics import log_page_diagnostics

logger = logging.getLogger(__name__)


class ScreenshotService:
    def __init__(self, settings):
        self.settings = settings
        self.playwright = None
        self.browser = None
        self.browser_lock = asyncio.Lock()

    async def get_browser(self):
        async with self.browser_lock:
            if self.playwright is None:
                self.playwright = await async_playwright().start()
            if self.browser is None or not self.browser.is_connected():
                self.browser = await self.launch_browser(self.settings.browser_headless)
            return self.browser

    async def launch_browser(self, headless):
        # Native Playwright browser launch. No UA overrides.
        channel = self.settings.selected_browser_channel
        options = {"headless": headless}
        if channel != "default":
            options["channel"] = channel
        try:
            return await self.playwright.chromium.launch(**options)
        except PlaywrightError as error:
            message = str(error).lower()
            missing = any(value in message for value in ("not found", "doesn't exist", "not installed", "failed to find"))
            if channel == "chrome" and missing:
                raise ApiError(503, "BROWSER_NOT_INSTALLED",
                               "Google Chrome was not found on the machine running FastAPI. Install Chrome there, "
                               "or select BROWSER_CHANNEL=chromium or BROWSER_CHANNEL=default and install the matching Playwright browser. "
                               "No fallback browser was launched.") from None
            raise ApiError(502, "BROWSER_FAILED",
                           "Could not launch the selected browser. Check its installation and local browser policies.") from None

    async def close(self):
        if self.browser:
            await self.browser.close()
        if self.playwright:
            await self.playwright.stop()

    async def capture(self, url):
        context = None
        page = None
        try:
            async with asyncio.timeout(self.settings.screenshot_timeout_seconds):
                await validate_public_url(url)
                browser = await self.get_browser()
                context = await browser.new_context(
                    viewport={"width": 1440, "height": 900},
                    service_workers="block",
                    accept_downloads=False,
                )
                page = await context.new_page()
                page.set_default_timeout(10000)
                navigation = {"redirect": None, "error": None, "status": None, "headers": {}}

                async def guard_request(route):
                    request = route.request
                    target = request.url
                    main_document = request.is_navigation_request() and request.frame == page.main_frame
                    try:
                        # Fetch one hop at a time: route.continue_ would allow unchecked redirects.
                        for _ in range(11):
                            await validate_public_url(target)
                            response = await route.fetch(url=target, max_redirects=0, timeout=10000)
                            location = response.headers.get("location")
                            if response.status in (301, 302, 303, 307, 308) and location:
                                target = urljoin(target, location)
                                with suppress(PlaywrightError):
                                    await response.dispose()
                                await validate_public_url(target)
                                if main_document:
                                    navigation["redirect"] = target
                                    with suppress(PlaywrightError):
                                        await route.abort()
                                    return
                                continue
                            if main_document:
                                navigation["status"] = response.status
                                navigation["headers"] = {"cf-mitigated": response.headers.get("cf-mitigated", "")}
                            await route.fulfill(response=response)
                            with suppress(PlaywrightError):
                                await response.dispose()
                            return
                        raise ApiError(502, "NAVIGATION_FAILED", "The website redirected too many times.")
                    except ApiError as error:
                        if main_document:
                            navigation["error"] = error
                        else:
                            logger.info("Blocked website subrequest: %s", error.code)
                        with suppress(PlaywrightError):
                            await route.abort()
                    except PlaywrightError:
                        if main_document:
                            navigation["error"] = ApiError(502, "NAVIGATION_FAILED", "Could not open the website.")
                        with suppress(PlaywrightError):
                            await route.abort()

                await context.route("**/*", guard_request)
                # WebSockets are not needed for a static capture and bypass HTTP routing.
                await context.route_web_socket("**/*", lambda socket: socket.close())
                target = url
                for _ in range(11):
                    navigation["redirect"] = None
                    navigation["error"] = None
                    try:
                        await page.goto(target, wait_until="domcontentloaded", timeout=20000)
                    except PlaywrightTimeout:
                        # A partially loaded document is deliberately rejected in this milestone.
                        raise ApiError(504, "CAPTURE_TIMEOUT", "The website did not become ready in time.") from None
                    except PlaywrightError:
                        if navigation["error"]:
                            raise navigation["error"]
                        if not navigation["redirect"]:
                            raise ApiError(502, "NAVIGATION_FAILED", "Could not open the website.") from None
                    if navigation["redirect"]:
                        target = navigation["redirect"]
                        continue
                    break
                else:
                    raise ApiError(502, "NAVIGATION_FAILED", "The website redirected too many times.")

                await asyncio.sleep(self.settings.screenshot_render_delay_ms / 1000)
                if navigation["error"]:
                    raise navigation["error"]
                await validate_public_url(page.url)
                await log_page_diagnostics(self.settings, page, self.settings.browser_headless,
                                           status=navigation["status"], headers=navigation["headers"])
                try:
                    image = await page.screenshot(type="png", full_page=False, timeout=10000)
                except PlaywrightError:
                    raise ApiError(502, "SCREENSHOT_FAILED", "Could not capture the rendered page.") from None
                return image, page.url
        except TimeoutError:
            raise ApiError(504, "CAPTURE_TIMEOUT", "Screenshot capture exceeded its time limit.") from None
        except PlaywrightError:
            raise ApiError(502, "BROWSER_FAILED", "Could not start or use Chromium. Check the backend setup.") from None
        finally:
            # Cleanup has its own short deadline, even if the browser has crashed.
            if page:
                with suppress(Exception):
                    await asyncio.wait_for(page.close(), timeout=3)
            if context:
                with suppress(Exception):
                    await asyncio.wait_for(context.close(), timeout=3)
