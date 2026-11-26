import time
import unittest
from types import SimpleNamespace

from app.config import Settings
from app.recovery_schemas import AccessObservation
from unittest.mock import AsyncMock, patch

from app.schemas import AdScreenshotRequest
from app.services.ad_search_service import AdSearchService, PlacementSearch
from app.services.recovery_controller import RecoveryController
from tests.test_ad_search import HOST, IMAGE, document
from tests.test_recovery import RecoveryFixture


class SharedPageRecoveryTests(RecoveryFixture):
    def pages_for_search(self):
        links = ('<article><h2><a href="/article">Article headline</a></h2></article>'
                 '<nav><a href="/category">Category</a></nav>')
        self.pages["/"] = document(placement=False, links=links)
        self.pages["/article"] = document(placement=False, metadata='<meta property="og:type" content="article">')
        self.pages["/category"] = document(IMAGE, metadata='<script type="application/ld+json">{"@type":"CollectionPage"}</script>')

    def verify_recovery_destination(self, stage, path):
        self.pages_for_search()
        restored = document(IMAGE, metadata='<meta property="og:type" content="article">') if stage == "article" else self.pages[path]
        if stage == "home":
            restored = document(IMAGE)
        self.responses[path] = [{"status": 503, "body": "Temporary server failure"}, {"body": restored}]
        calls = []
        shared = []
        original_recover = RecoveryController.recover
        original_flow = PlacementSearch.inspect_page_with_recovery

        async def recover(controller, opened, observation, remaining, reload_page, rotate_scope):
            calls.append((opened["attempt"]["page_type"], opened["page"].url, opened["page"].context))
            return await original_recover(controller, opened, observation, remaining, reload_page, rotate_scope)

        async def flow(search, opened, page_type):
            shared.append(page_type)
            return await original_flow(search, opened, page_type)

        with patch.object(RecoveryController, "recover", recover), patch.object(PlacementSearch, "inspect_page_with_recovery", flow):
            result, image = self.run_search()
        self.assertEqual(result["status"], "found", result)
        self.assertIsNotNone(image)
        self.assertEqual([(row[0], row[1]) for row in calls], [(stage, HOST + path)])
        self.assertIn(stage, shared)
        attempt = result["attempts"][-1]
        self.assertEqual(attempt["initial_access"]["http_status"], 503)
        self.assertEqual(attempt["access"]["http_status"], 200)
        self.assertTrue(attempt["recovery"]["resolved"])
        self.assertIn("inspection", attempt)
        self.assertEqual(len({a["context_id"] for a in result["attempts"]}), 1)

    def test_home_uses_shared_recovery_and_detector(self):
        self.verify_recovery_destination("home", "/")

    def test_article_recovers_article_url_and_runs_detector(self):
        self.verify_recovery_destination("article", "/article")

    def test_category_recovers_category_url_and_runs_detector(self):
        self.verify_recovery_destination("category", "/category")

    def test_failed_article_and_category_recovery_cannot_capture_denial(self):
        self.pages_for_search()
        for path in ("/article", "/category"):
            self.responses[path] = [{"status": 403, "body": "Access denied"}]
        result, image = self.run_search()
        self.assertIsNone(image)
        self.assertEqual(self.visits, ["/", "/article", "/category"])
        self.assertTrue(all(a["outcome"] == "blocked" for a in result["attempts"][1:]))
        self.assertTrue(all(a["recovery"]["skipped_reason"] for a in result["attempts"][1:]))






class RecoveryDestinationTests(unittest.IsolatedAsyncioTestCase):
    async def test_homepage_redirect_is_not_article_evidence(self):
        search = PlacementSearch(Settings(_env_file=None), object(), object(),
                                 AdScreenshotRequest(url=HOST, publisher_id="24", slot_id="167"))
        attempt = search.attempt(HOST + "/article", "article")
        page = SimpleNamespace(url=HOST + "/")
        opened = {"page": page, "attempt": attempt, "initial_final_url": HOST + "/article",
                  "navigator": SimpleNamespace(check_current_page=lambda: None)}
        search.ensure_access = AsyncMock(return_value=True)
        search.inspect = AsyncMock(side_effect=AssertionError("Homepage must not be inspected as article evidence"))
        await search.inspect_page_with_recovery(opened, "article")
        self.assertEqual(attempt["outcome"], "destination_mismatch")
        self.assertEqual(attempt["final_url"], HOST + "/")
        self.assertTrue(attempt["uninspectable"])
        search.inspect.assert_not_awaited()

    async def test_retry_uses_requested_article_after_denial_redirect(self):
        search = PlacementSearch(Settings(_env_file=None), object(), object(),
                                 AdScreenshotRequest(url=HOST, publisher_id="24", slot_id="167"))
        page = SimpleNamespace(url=HOST + "/denied")
        navigator = SimpleNamespace(navigate=AsyncMock())
        attempt = search.attempt(HOST + "/article", "article")
        opened = {"page": page, "navigator": navigator, "attempt": attempt,
                  "target_url": HOST + "/article", "access_generation": 0}
        search.rotate_scope = lambda opened: None
        blocked = AccessObservation(state="transient_error", reason="Temporary error", final_url=page.url, http_status=503)
        restored = AccessObservation(state="accessible", reason="Publisher article", usable_document=True,
                                     final_url=HOST + "/article", http_status=200)
        search.recovery.detector.inspect = AsyncMock(return_value=blocked)

        async def recover(opened, observation, remaining, reload_page, rotate_scope):
            await reload_page()
            page.url = HOST + "/article"
            return restored, {"attempted": True, "resolved": True, "actions": ["wait_and_retry"]}

        search.recovery.recover = recover
        self.assertTrue(await search.ensure_access(opened))
        navigator.navigate.assert_awaited_once_with(HOST + "/article")
