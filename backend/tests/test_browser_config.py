import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError
from playwright.async_api import Error as PlaywrightError

from app.config import Settings
from app.errors import ApiError
from app.recovery_schemas import AccessObservation
from app.services.browser_diagnostics import browser_details, log_page_diagnostics
from app.services.screenshot_service import ScreenshotService


class BrowserConfigurationTests(unittest.TestCase):
    def test_old_channel_setting_still_works(self):
        settings = Settings(_env_file=None, screenshot_browser_channel="chromium")
        self.assertEqual(settings.selected_browser_channel, "chromium")
        self.assertTrue(settings.browser_headless)
        self.assertFalse(settings.browser_diagnostics)

    def test_new_setting_takes_precedence(self):
        settings = Settings(_env_file=None, browser_channel="default", screenshot_browser_channel="chrome")
        self.assertEqual(settings.selected_browser_channel, "default")

    def test_environment_booleans_are_parsed(self):
        with patch.dict(os.environ, {"BROWSER_CHANNEL": "chrome", "BROWSER_HEADLESS": "false", "BROWSER_DIAGNOSTICS": "true"}):
            settings = Settings(_env_file=None)
        self.assertFalse(settings.browser_headless)
        self.assertTrue(settings.browser_diagnostics)

    def test_invalid_channel_is_rejected(self):
        with self.assertRaises(ValidationError):
            Settings(_env_file=None, browser_channel="custom-executable")


class BrowserLaunchConfigurationTests(unittest.IsolatedAsyncioTestCase):
    def service(self, **changes):
        service = ScreenshotService(Settings(_env_file=None, **changes))
        launch = AsyncMock(return_value=SimpleNamespace(is_connected=lambda: True))
        service.playwright = SimpleNamespace(chromium=SimpleNamespace(launch=launch))
        return service, launch

    async def test_normal_launch_uses_selected_channel(self):
        for channel in ("chrome", "chromium", "default"):
            service, launch = self.service(browser_channel=channel)
            await service.get_browser()
            expected = {"headless": True}
            if channel != "default":
                expected["channel"] = channel
            launch.assert_awaited_once_with(**expected)

    async def test_normal_capture_honors_headed_setting(self):
        service, launch = self.service(browser_headless=False)
        await service.get_browser()
        launch.assert_awaited_once_with(channel="chrome", headless=False)

    async def test_missing_chrome_is_actionable_and_never_falls_back(self):
        service, launch = self.service(browser_channel="chrome")
        launch.side_effect = PlaywrightError("Chromium distribution 'chrome' is not found")
        with self.assertRaises(ApiError) as result:
            await service.get_browser()
        self.assertEqual(result.exception.code, "BROWSER_NOT_INSTALLED")
        self.assertIn("machine running FastAPI", result.exception.message)
        self.assertIn("BROWSER_CHANNEL=default", result.exception.message)
        self.assertEqual(launch.await_count, 1)

    async def test_other_launch_errors_are_not_called_missing_chrome(self):
        service, launch = self.service()
        launch.side_effect = PlaywrightError("blocked by local policy")
        with self.assertRaises(ApiError) as result:
            await service.get_browser()
        self.assertEqual(result.exception.code, "BROWSER_FAILED")
        self.assertEqual(launch.await_count, 1)


class BrowserDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    def page(self):
        return SimpleNamespace(
            context=SimpleNamespace(browser=SimpleNamespace(version="152.0.1.2")),
            evaluate=AsyncMock(return_value={"user_agent": "native UA " + "x " * 400,
                                            "client_hints": {"brands": [{"brand": "Google Chrome", "version": "152"}],
                                                             "mobile": False, "platform": "Windows"},
                                            "cookie": "do-not-log", "authorization": "do-not-log"}))

    async def test_diagnostics_are_disabled_by_default(self):
        page = self.page()
        await log_page_diagnostics(Settings(_env_file=None), page, True)
        page.evaluate.assert_not_awaited()

    async def test_native_details_are_bounded(self):
        details = await browser_details(Settings(_env_file=None), self.page(), True)
        self.assertLessEqual(len(details["user_agent"]), 400)
        self.assertEqual(details["browser_version"], "152.0.1.2")
        self.assertEqual(details["client_hints"]["platform"], "Windows")
        self.assertNotIn("cookie", details)

    async def test_log_contains_only_allowed_metadata(self):
        settings = Settings(_env_file=None, browser_diagnostics=True)
        observation = AccessObservation(state="challenge", reason="private page text", http_status=403,
                                        headers={"cf-mitigated": "challenge"}, final_url="https://example.com/?token=secret")
        with self.assertLogs("app.services.browser_diagnostics", level="INFO") as logs:
            await log_page_diagnostics(settings, self.page(), True, observation)
        output = " ".join(logs.output)
        self.assertIn('"main_document_status": 403', output)
        self.assertIn('"challenge_header": true', output)
        for secret in ("private page text", "token=secret", "do-not-log", "authorization"):
            self.assertNotIn(secret, output)

    async def test_diagnostic_failure_does_not_fail_capture_or_log_error_values(self):
        page = self.page()
        page.evaluate.side_effect = PlaywrightError("private-error-value")
        with self.assertLogs("app.services.browser_diagnostics", level="INFO") as logs:
            await log_page_diagnostics(Settings(_env_file=None, browser_diagnostics=True), page, True)
        self.assertNotIn("private-error-value", " ".join(logs.output))
