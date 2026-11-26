import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from pydantic import SecretStr
from playwright.async_api import Error as PlaywrightError
from app.errors import ApiError

from app.config import Settings
from app.schemas import AdScreenshotRequest
from app.services.ad_search_service import AdSearchService, PlacementSearch
from app.services.gemini_assistant import gemini_failure_category
from app.services.search_trace import SearchTrace
from tests.test_ad_search import HOST, IMAGE, document
from tests.test_recovery import RecoveryFixture


class InspectionRegressionTests(RecoveryFixture):

    def test_home_inspection_timeout_keeps_discovered_links_for_article_stage(self):
        self.pages["/"] = document(placement=False, links='<article><h2><a href="/a1">Read this article</a></h2></article>')
        self.pages["/a1"] = document(IMAGE, metadata='<meta property="og:type" content="article">')
        inspect = PlacementSearch.inspect

        async def timeout_home(search, opened, stage):
            if stage == "home":
                raise TimeoutError()
            return await inspect(search, opened, stage)

        with patch.object(PlacementSearch, "inspect", timeout_home):
            result, image = self.run_search()
        self.assertEqual(self.visits, ["/", "/a1"])
        self.assertEqual(result["attempts"][0]["outcome"], "page_budget_exhausted")
        self.assertTrue(result["attempts"][0]["discovery_complete"])
        self.assertEqual(result["status"], "found")
        self.assertIsNotNone(image)

    def test_readable_consent_is_not_reported_as_failed_access_after_timeout(self):
        request = AdScreenshotRequest(url=HOST, publisher_id="24", slot_id="167")
        search = PlacementSearch(self.settings, self.manager, self.assistant, request)
        search.result.update(status="budget_exhausted", coverage_complete=False)
        search.result["attempts"] = [{"page_type": "home", "discovery_complete": True,
            "outcome": "page_budget_exhausted", "uninspectable": True,
            "access": {"state": "consent_required", "usable_document": True, "reason": "Fixture consent"}}]
        search.finalize_summary()
        self.assertFalse(any("access was not restored" in warning for warning in search.result["warnings"]))





    def test_smooth_scrolling_does_not_falsely_report_bottom_after_first_step(self):
        self.pages["/"] = document(placement=False, extra='<style>html{scroll-behavior:smooth}body{min-height:5000px}</style>')
        self.settings.ad_max_scroll_steps = 2
        result, image = self.run_search()
        metrics = result["attempts"][0]["inspection"]
        self.assertEqual(metrics["scroll_count"], 2)
        self.assertEqual(metrics["stop_reason"], "scroll_limit")
        self.assertEqual(result["status"], "not_found")

    def test_inspection_timeout_is_budget_exhausted_with_accessible_document(self):
        self.settings.ad_page_timeout_seconds = 0.03
        self.pages["/"] = document(placement=False)
        result, image = self.run_search()
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertEqual(result["access"]["state"], "accessible")
        self.assertEqual(result["attempts"][0]["inspection"]["stop_reason"], "page_timeout")
        self.assertIsNone(image)

    def test_overall_timeout_is_budget_exhausted_not_an_access_denial(self):
        self.settings.ad_search_timeout_seconds = 0.04
        self.pages["/"] = document(placement=False)
        result, image = self.run_search()
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertEqual(result["cleanup_reason"], "budget_exhausted")
        self.assertIsNone(image)

    def test_recovery_wait_does_not_consume_resumed_inspection_allowance(self):
        self.settings.ad_page_timeout_seconds = 0.8
        self.responses["/"] = [{"status":503, "body":document(placement=False)}, {"body":document(placement=False)}]
        result, image = self.run_search()
        self.assertEqual(result["status"], "not_found", result)
        self.assertTrue(result["recovery"]["resolved"])
        self.assertGreater(result["attempts"][0]["recovery"]["automatic_seconds"], 0.9)
        self.assertGreater(result["attempts"][0]["inspection"]["allowance_seconds"], 0.7)

    def test_gemini_failure_does_not_abort_inspection_or_become_access_denied(self):
        self.settings.gemini_enabled = True
        self.settings.gemini_api_key = SecretStr("fixture-only-key")
        error = Exception("private failure text")
        error.code = 401
        self.assistant.rank_candidates.side_effect = error
        self.pages["/"] = document(placement=False, links='<article><h2><a href="/a1">Read this article</a></h2></article>')
        self.pages["/a1"] = document(IMAGE, metadata='<meta property="og:type" content="article">')
        result, image = self.run_search()
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["gemini_ranking"]["error_category"], "authentication_failure")
        self.assertEqual(result["access"]["state"], "accessible")
        self.assertNotIn("private failure text", str(result))
        self.assertEqual(self.visits, ["/", "/a1"])


class SafeGeminiCategoryTests(unittest.TestCase):
    def test_known_failure_categories_do_not_return_raw_error_text(self):
        for code, message, expected in ((401,"private","authentication_failure"), (403,"private","authentication_failure"),
                                        (429,"private","rate_limit"), (404,"private","unsupported_model"),
                                        (400,"Unknown name in response_schema: private", "invalid_structured_request")):
            error = Exception(message)
            error.code = code
            self.assertEqual(gemini_failure_category(error), expected)
        self.assertEqual(gemini_failure_category(TimeoutError()), "timeout")
        self.assertEqual(gemini_failure_category(ValueError("private")), "invalid_structured_response")

    def test_trace_is_bounded_and_redacts_url_parameters(self):
        trace = SearchTrace("fixture-search", limit=2)
        for _ in range(5):
            trace.emit("navigation", requested_url="https://publisher.example/?token=do-not-log")
        self.assertEqual(len(trace.events), 2)
        self.assertNotIn("do-not-log", str(trace.events))
        reserved = SearchTrace("long-search", limit=8)
        for _ in range(20):
            reserved.emit("scroll_step")
        reserved.emit("cleanup_start", cleanup_reason="search_completed")
        reserved.emit("cleanup_end", cleanup_reason="search_completed")
        self.assertEqual(len(reserved.events), 8)
        self.assertEqual(reserved.events[-1]["event"], "cleanup_end")


class OwnershipCleanupTests(unittest.IsolatedAsyncioTestCase):
    def search(self):
        settings = Settings(_env_file=None)
        context = SimpleNamespace(on=Mock(), close=AsyncMock())
        browser = SimpleNamespace(on=Mock(), remove_listener=Mock(),
                                  new_context=AsyncMock(return_value=context), close=AsyncMock())
        manager = SimpleNamespace(get_browser=AsyncMock(return_value=browser))
        request = AdScreenshotRequest(url=HOST, publisher_id="24", slot_id="167")
        search = PlacementSearch(settings, manager, object(), request)
        search.proxy = SimpleNamespace(start=AsyncMock(return_value={"server":"http://127.0.0.1:9999"}), close=AsyncMock(), blocked=False)
        return search, browser, context

    async def test_client_disconnect_closes_owned_context_once(self):
        search, browser, context = self.search()
        entered = asyncio.Event()

        async def pending(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        search.visit = pending
        with patch("app.services.ad_search_service.validate_public_url", AsyncMock()):
            task = asyncio.create_task(search.run())
            await entered.wait()
            task.cancel("client_disconnected")
            with self.assertRaises(asyncio.CancelledError):
                await task
        context.close.assert_awaited_once()
        browser.close.assert_not_awaited()
        self.assertEqual(search.cleanup_reason, "client_disconnected")
        self.assertEqual(search.trace.events[-1]["event"], "cleanup_end")

    async def test_normal_search_does_not_close_shared_browser(self):
        search, browser, context = self.search()
        search.visit = AsyncMock(return_value=None)
        with patch("app.services.ad_search_service.validate_public_url", AsyncMock()):
            await search.run()
        context.close.assert_awaited_once()
        browser.close.assert_not_awaited()

    async def test_external_close_and_page_crash_have_distinct_cleanup_reasons(self):
        for reason in ("user_or_external_close", "page_crashed"):
            search, browser, context = self.search()

            async def failed(*args, **kwargs):
                search.unexpected_close = reason
                raise PlaywrightError("private error text")

            search.visit = failed
            with patch("app.services.ad_search_service.validate_public_url", AsyncMock()):
                with self.assertRaises(ApiError):
                    await search.run()
            self.assertEqual(search.cleanup_reason, reason)
            context.close.assert_awaited_once()
            browser.close.assert_not_awaited()
            self.assertNotIn("private error text", str(search.trace.events))
