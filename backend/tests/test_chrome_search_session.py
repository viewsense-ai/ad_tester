import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic import ValidationError
from app.config import Settings
from app.schemas import AdScreenshotRequest
from app.services.ad_search_service import AdSearchService
from app.services.chrome_search_session import ChromeSearchSession, PROFILE, SESSION_ROOT


class ChromeProfileCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_owned_temporary_profile_is_removed(self):
        session = ChromeSearchSession()
        session.profile = SESSION_ROOT / "search-owned-test"
        with patch("app.services.chrome_search_session.shutil.rmtree") as remove:
            await session.close()
        remove.assert_called_once_with((SESSION_ROOT / "search-owned-test").resolve())
        self.assertIsNone(session.profile)

    async def test_previous_retained_profile_is_never_removed(self):
        session = ChromeSearchSession()
        session.profile = PROFILE
        with patch("app.services.chrome_search_session.shutil.rmtree") as remove:
            await session.close()
        remove.assert_not_called()

    async def test_unrelated_directory_inside_session_root_is_not_removed(self):
        session = ChromeSearchSession()
        session.profile = SESSION_ROOT / "unrelated"
        with patch("app.services.chrome_search_session.shutil.rmtree") as remove:
            await session.close()
        remove.assert_not_called()


class PlaywrightSearchOnlyTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_and_legacy_auto_never_start_a_second_browser(self):
        for method in ("playwright", "auto"):
            settings = Settings(_env_file=None, ad_chrome_fallback_enabled=True)
            service = AdSearchService(settings, object(), assistant=object())
            request = AdScreenshotRequest(url="https://example.com/", publisher_id="3", slot_id="213", method=method)
            search = SimpleNamespace(run=AsyncMock(return_value=({"status": "not_found"}, None)))
            with patch("app.services.ad_search_service.PlacementSearch", return_value=search) as create, \
                 patch.object(ChromeSearchSession, "start", AsyncMock()) as attach:
                await service.search(request)
            create.assert_called_once()
            search.run.assert_awaited_once()
            attach.assert_not_awaited()

    def test_attached_chrome_is_not_an_api_method(self):
        with self.assertRaises(ValidationError):
            AdScreenshotRequest(url="https://example.com/", publisher_id="3", slot_id="213", method="chrome_cdp")

    def test_default_request_uses_playwright(self):
        request = AdScreenshotRequest(url="https://example.com/", publisher_id="3", slot_id="213")
        self.assertEqual(request.method, "playwright")
