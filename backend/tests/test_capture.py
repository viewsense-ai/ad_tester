import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

from app.config import Settings
from app.errors import ApiError
from app.services.screenshot_service import ScreenshotService


class CaptureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        settings = Settings(_env_file=None, screenshot_render_delay_ms=0)
        self.service = ScreenshotService(settings)
        self.page = AsyncMock()
        self.page.set_default_timeout = lambda timeout: None
        self.page.main_frame = object()
        self.page.url = "https://93.184.216.34/"
        self.page.screenshot.return_value = b"png"
        self.context = AsyncMock()
        self.context.new_page.return_value = self.page
        browser = AsyncMock()
        browser.new_context.return_value = self.context
        self.service.get_browser = AsyncMock(return_value=browser)
        self.handler = None

        async def save_handler(pattern, handler):
            self.handler = handler

        self.context.route.side_effect = save_handler

    def make_route(self, target, location=None, main_document=True):
        response = AsyncMock()
        response.status = 302 if location else 200
        response.headers = {"location": location} if location else {}
        route = AsyncMock()
        route.request = SimpleNamespace(
            url=target,
            frame=self.page.main_frame,
            is_navigation_request=lambda: main_document,
        )
        route.fetch.return_value = response
        return route

    async def test_private_redirect_is_blocked_before_fetching_private_host(self):
        route = self.make_route(self.page.url, "http://169.254.169.254/metadata")

        async def navigate(url, **kwargs):
            await self.handler(route)
            raise PlaywrightError("request aborted")

        self.page.goto.side_effect = navigate
        with self.assertRaises(ApiError) as result:
            await self.service.capture(self.page.url)
        self.assertEqual(result.exception.code, "DESTINATION_BLOCKED")
        self.assertEqual(route.fetch.await_count, 1)
        route.abort.assert_awaited_once()
        self.page.close.assert_awaited_once()
        self.context.close.assert_awaited_once()

    async def test_public_redirect_is_followed_as_a_new_validated_navigation(self):
        first = self.make_route(self.page.url, "https://1.1.1.1/final")
        second = self.make_route("https://1.1.1.1/final")

        async def navigate(url, **kwargs):
            if url == "https://93.184.216.34/":
                await self.handler(first)
                raise PlaywrightError("request aborted for validated redirect")
            self.page.url = url
            await self.handler(second)

        self.page.goto.side_effect = navigate
        image, final_url = await self.service.capture(self.page.url)
        self.assertEqual(final_url, "https://1.1.1.1/final")
        self.assertEqual(image, b"png")
        self.assertEqual(self.page.goto.await_count, 2)
        self.page.screenshot.assert_awaited_once_with(type="png", full_page=False, timeout=10000)

    async def test_private_subrequest_is_omitted(self):
        route = self.make_route("http://127.0.0.1/private", main_document=False)

        async def navigate(url, **kwargs):
            await self.handler(route)

        self.page.goto.side_effect = navigate
        await self.service.capture(self.page.url)
        route.fetch.assert_not_awaited()
        route.abort.assert_awaited_once()

    async def test_navigation_timeout_is_not_silent_success(self):
        self.page.goto.side_effect = PlaywrightTimeout("partial document")
        with self.assertRaises(ApiError) as result:
            await self.service.capture(self.page.url)
        self.assertEqual(result.exception.code, "CAPTURE_TIMEOUT")
        self.page.screenshot.assert_not_awaited()
        self.context.close.assert_awaited_once()


class BrowserLaunchTests(unittest.IsolatedAsyncioTestCase):
    async def test_installed_chrome_is_selected_and_reused(self):
        service = ScreenshotService(Settings(_env_file=None))
        browser = SimpleNamespace(is_connected=lambda: True)
        launch = AsyncMock(return_value=browser)
        service.playwright = SimpleNamespace(chromium=SimpleNamespace(launch=launch))
        self.assertIs(await service.get_browser(), browser)
        self.assertIs(await service.get_browser(), browser)
        launch.assert_awaited_once_with(channel="chrome", headless=True)

    async def test_managed_chromium_can_still_be_selected(self):
        settings = Settings(_env_file=None, screenshot_browser_channel="chromium")
        service = ScreenshotService(settings)
        launch = AsyncMock()
        service.playwright = SimpleNamespace(chromium=SimpleNamespace(launch=launch))
        await service.get_browser()
        launch.assert_awaited_once_with(channel="chromium", headless=True)
