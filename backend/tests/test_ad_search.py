import asyncio
import json
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlsplit

from pydantic import SecretStr, ValidationError

from app.config import Settings
from app.errors import ApiError
from app.schemas import AdScreenshotRequest, MultiPlacementRequest, PlacementTarget
from app.services.ad_search_service import AdSearchService
from app.services.network_observer import NetworkObserver, redact_url
from app.services.page_discovery import homepage_url, normalize_url, rank_candidates
from app.services.public_proxy import PublicNetworkProxy
from app.services.screenshot_service import ScreenshotService

HOST = "https://publisher.example"
IMAGE = '<img width="728" height="90" src="data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 width=%22728%22 height=%2290%22%3E%3Crect width=%22728%22 height=%2290%22 fill=%22purple%22/%3E%3Ctext x=%2220%22 y=%2250%22 fill=%22white%22%3EFixture placement%3C/text%3E%3C/svg%3E">'
LOADER = """
const script = document.currentScript;
const pub = script.getAttribute('data-pub-id');
const slotId = script.getAttribute('data-slotid');
fetch('https://delivery.viewsense.ai/api/v1/request/?pub_id=' + pub + '&slotid=' + slotId + '&token=do-not-retain').then(() => {
    const container = document.getElementById('target');
    window.AdServe = {version:'5.0.0', _state:{config:{publisherId:pub}, slots:new Map([
        [slotId, {slotId, container, loaded:true, requestUid:'fixture-request'}]
    ])}};
});
"""
# Runs once per placement tag on a page: a function scope avoids redeclaring global consts.
MULTI_LOADER = """(() => {
const script = document.currentScript;
const pub = script.getAttribute('data-pub-id');
const slotId = script.getAttribute('data-slotid');
fetch('https://delivery.viewsense.ai/api/v1/request/?pub_id=' + pub + '&slotid=' + slotId + '&token=do-not-retain').then(() => {
    const container = document.querySelector('[data-pub-id="' + pub + '"][data-slotid="' + slotId + '"]');
    window.AdServe = window.AdServe || {version:'5.0.0', _state:{config:{publisherId:pub}, slots:new Map()}};
    window.AdServe._state.slots.set(slotId, {slotId, container, loaded:true, requestUid:'fixture-request'});
});
})();
"""


def multi_document(placements, links="", metadata="", spacer_px=0):
    parts = []
    for index, (publisher, slot, content) in enumerate(placements):
        if index and spacer_px:
            parts.append(f'<div style="height:{spacer_px}px"></div>')
        parts.append(f'<div data-pub-id="{publisher}" data-slotid="{slot}" style="width:728px;height:90px">{content}</div>'
                     f'<script src="https://delivery.viewsense.ai/js/adserve.min.js" data-pub-id="{publisher}" data-slotid="{slot}"></script>')
    return (f'<!doctype html><html><head><title>Publisher fixture</title>{metadata}</head>'
            f'<body><h1>Publisher news</h1>{links}{"".join(parts)}</body></html>')


def document(content="", publisher="24", slot="167", placement=True, metadata="", links="", extra="", wrapper_attributes=""):
    tag = f'<script src="https://delivery.viewsense.ai/js/adserve.min.js" data-pub-id="{publisher}" data-slotid="{slot}"></script>' if placement else ""
    return (f'<!doctype html><html><head><title>Publisher fixture</title>{metadata}</head>'
            f'<body><h1>Publisher news</h1>{links}<div id="target" {wrapper_attributes} style="width:728px;height:90px">'
            f'{content}</div>{tag}{extra}</body></html>')


class SearchFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runner = asyncio.Runner()
        cls.manager = ScreenshotService(Settings(_env_file=None))
        cls.runner.run(cls.manager.get_browser())

    @classmethod
    def tearDownClass(cls):
        cls.runner.run(cls.manager.close())
        cls.runner.close()

    def setUp(self):
        self.pages = {"/": document()}
        self.visits = []
        self.loader = LOADER
        self.settings = Settings(
            # Let fixture fetch callbacks and image decoding finish before inspection.
            _env_file=None, gemini_enabled=False, screenshot_render_delay_ms=100,
            ad_scroll_pause_ms=20, ad_max_scroll_steps=2,
            ad_page_timeout_seconds=5, ad_search_timeout_seconds=20,
        )
        self.assistant = SimpleNamespace(rank_candidates=AsyncMock())

    async def fixture_route(self, route):
        url = urlsplit(route.request.url)
        if url.hostname == "publisher.example":
            self.visits.append(url.path)
            await route.fulfill(status=200, content_type="text/html", body=self.pages.get(url.path, document(placement=False)))
        elif url.hostname == "delivery.viewsense.ai":
            if url.path.endswith(".js"):
                await route.fulfill(status=200, content_type="application/javascript", body=self.loader)
            else:
                await route.fulfill(status=200, content_type="application/json", body='{"request_uid":"fixture-request"}')
        else:
            await route.abort()

    async def search(self, url=HOST + "/path?query=1#section"):
        test = self

        async def install(navigator):
            # Test-only interception: no production local-host exception is introduced.
            await navigator.page.route("**/*", test.fixture_route)

        request = AdScreenshotRequest(url=url, publisher_id="24", slot_id="167")
        service = AdSearchService(self.settings, self.manager, self.assistant)
        with patch("app.services.ad_search_service.validate_public_url", AsyncMock()), \
             patch("app.services.safe_navigation.validate_public_url", AsyncMock()), \
             patch("app.services.safe_navigation.SafeNavigator.install", install):
            return await service.search(request)

    def run_search(self):
        return self.runner.run(self.search())

    def search_many_run(self, targets, **options):
        test = self
        self.loader = MULTI_LOADER

        async def install(navigator):
            await navigator.page.route("**/*", test.fixture_route)

        async def run():
            request = MultiPlacementRequest(url=HOST + "/", targets=[
                PlacementTarget(publisher_id=publisher, slot_id=slot) for publisher, slot in targets], **options)
            service = AdSearchService(self.settings, self.manager, self.assistant)
            with patch("app.services.ad_search_service.validate_public_url", AsyncMock()), \
                 patch("app.services.safe_navigation.validate_public_url", AsyncMock()), \
                 patch("app.services.safe_navigation.SafeNavigator.install", install):
                return await service.search_many(request)

        return self.runner.run(run())


class AdSearchFixtureTests(SearchFixture):
    def test_home_match_stops_without_discovery_or_gemini(self):
        self.settings.gemini_enabled = True
        self.settings.gemini_api_key = SecretStr("test-only-placeholder")
        self.pages["/"] = document(IMAGE, links='<article><h2><a href="/story">News headline</a></h2></article><nav><a href="/section">Section</a></nav>')
        result, image = self.run_search()
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["homepage_url"], HOST + "/")
        self.assertEqual(self.visits, ["/"])
        self.assertEqual(struct.unpack(">II", image[16:24]), (1440, 900))
        self.assertTrue(result["evidence"]["rendered_element_verified"])
        self.assistant.rank_candidates.assert_not_awaited()
        self.assertNotIn("do-not-retain", json.dumps(result))

    def test_wrong_publisher(self):
        self.pages["/"] = document(IMAGE, publisher="25")
        result, image = self.run_search()
        self.assertNotEqual(result["status"], "found")
        self.assertIsNone(image)

    def test_wrong_slot(self):
        self.pages["/"] = document(IMAGE, slot="168")
        self.assertNotEqual(self.run_search()[0]["status"], "found")

    def test_numeric_substrings_do_not_match(self):
        self.pages["/"] = document(IMAGE, publisher="124", slot="1670")
        self.assertNotEqual(self.run_search()[0]["status"], "found")

    def test_network_without_identity_is_not_success(self):
        self.pages["/"] = document(IMAGE, placement=False, extra="<script>fetch('https://delivery.viewsense.ai/api/v1/request/?pub_id=24&slotid=167')</script>")
        self.assertNotEqual(self.run_search()[0]["status"], "found")

    def test_matching_script_without_creative_is_unverified(self):
        result, image = self.run_search()
        self.assertEqual(result["status"], "target_unverified")
        self.assertIsNone(image)

    def test_empty_iframe_is_not_rendered_creative(self):
        self.pages["/"] = document('<iframe width="728" height="90" srcdoc=""></iframe>')
        self.assertEqual(self.run_search()[0]["status"], "target_unverified")

    def test_unrelated_banner_does_not_verify_empty_target(self):
        self.pages["/"] = document(extra='<div id="unrelated">' + IMAGE + '</div>')
        self.assertNotEqual(self.run_search()[0]["status"], "found")

    def test_lazy_target_is_loaded_after_scrolling(self):
        self.pages["/"] = document().replace('<div id="target"', '<div style="height:1100px"></div><div id="target"')
        self.loader = LOADER.replace("loaded:true", "loaded:false") + """
            window.addEventListener('scroll', () => {
                const slot = window.AdServe?._state.slots.get('167');
                if (slot) { slot.container.innerHTML = IMAGE_HTML; slot.loaded = true; }
            }, {once:true});
        """.replace("IMAGE_HTML", json.dumps(IMAGE))
        self.assertEqual(self.run_search()[0]["status"], "found")
    def test_first_article_match_stops_before_categories(self):
        self.pages["/"] = document(placement=False, links='<article><h2><a href="/story">A সংবাদ headline</a></h2></article><nav><a href="/section">বিভাগ</a></nav>')
        self.pages["/story"] = document(IMAGE, metadata='<meta property="og:type" content="article">')
        result, image = self.run_search()
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["found_page_type"], "article")
        self.assertEqual(self.visits, ["/", "/story"])

    def test_articles_finish_before_category_match(self):
        # Five page loads test ordering; leave room for Windows browser/encoder load.
        self.settings.ad_search_timeout_seconds = 40
        self.pages["/"] = document(placement=False, links=''.join(f'<article><h2><a href="/a{i}">সংবাদ headline {i}</a></h2></article>' for i in range(1, 4)) + '<nav><a href="/section">বিভাগ</a></nav>')
        for i in range(1, 4):
            self.pages[f"/a{i}"] = document(placement=False, metadata='<meta property="og:type" content="article">')
        self.pages["/section"] = document(IMAGE, metadata='<script type="application/ld+json">{"@type":"CollectionPage"}</script>')
        result, image = self.run_search()
        self.assertEqual(result["status"], "found")
        self.assertEqual(self.visits, ["/", "/a1", "/a2", "/a3", "/section"])
        self.assertEqual(result["found_page_type"], "category")

    def test_no_match_is_bounded_and_honest(self):
        self.pages["/"] = document(placement=False)
        result, image = self.run_search()
        self.assertEqual(result["status"], "not_found")
        self.assertEqual(len(result["attempts"]), 1)
        self.assertIsNone(image)

    def test_nested_frame_target(self):
        frame = document(IMAGE).replace('"', '&quot;')
        self.pages["/"] = document(placement=False, extra=f'<iframe width="1000" height="400" srcdoc="{frame}"></iframe>')
        result, image = self.run_search()
        self.assertEqual(result["status"], "found")
        self.assertIn("visit_id", result["evidence"])

    def test_generic_exact_wrapper_with_loaded_media(self):
        self.pages["/"] = document(IMAGE, wrapper_attributes='data-pub-id="24" data-slotid="167"')
        self.loader = LOADER.split(".then(() =>")[0] + ";"
        self.assertEqual(self.run_search()[0]["status"], "found")

    def test_gemini_invalid_output_falls_back(self):
        self.settings.gemini_enabled = True
        self.settings.gemini_api_key = SecretStr("test-only-placeholder")
        self.assistant.rank_candidates.return_value = {"articles": [{"candidate_id": "invented", "reason": "invalid"}]}
        self.pages["/"] = document(placement=False, links='<article><h2><a href="/story">News headline</a></h2></article>')
        self.pages["/story"] = document(IMAGE, metadata='<meta property="og:type" content="article">')
        result, image = self.run_search()
        self.assertEqual(result["status"], "found")
        self.assertTrue(any("invalid" in warning for warning in result["warnings"]))

    def test_gemini_error_falls_back(self):
        self.settings.gemini_enabled = True
        self.settings.gemini_api_key = SecretStr("test-only-placeholder")
        self.assistant.rank_candidates.side_effect = RuntimeError("provider error")
        self.pages["/"] = document(placement=False, links='<article><h2><a href="/story">News headline</a></h2></article>')
        self.pages["/story"] = document(IMAGE, metadata='<meta property="og:type" content="article">')
        self.assertEqual(self.run_search()[0]["status"], "found")

    def test_occluded_target_is_not_verified(self):
        self.pages["/"] = document(IMAGE, extra='<div style="position:fixed;inset:0;z-index:99999;background:white">Consent overlay</div>')
        result, image = self.run_search()
        self.assertEqual(result["status"], "target_unverified")
        self.assertEqual(result["attempts"][0]["outcome"], "obstructed")
        self.assertIsNone(image)

    def test_disappearing_target_is_discarded(self):
        self.pages["/"] = document(IMAGE)
        from playwright.async_api import Page
        screenshot = Page.screenshot

        async def disappear(page, **kwargs):
            image = await screenshot(page, **kwargs)
            await page.evaluate("document.getElementById('target').remove()")
            return image

        with patch.object(Page, "screenshot", disappear):
            result, image = self.run_search()
        self.assertNotEqual(result["status"], "found")
        self.assertIsNone(image)


class DiscoveryAndEvidenceTests(unittest.TestCase):
    def test_homepage_normalization_and_query_dedup(self):
        self.assertEqual(homepage_url("https://Example.com/news?a=1#x"), "https://example.com/")
        self.assertEqual(normalize_url("https://example.com/news?a=1#x"), "https://example.com/news?a=1")

    def test_bengali_nav_is_not_article_because_text_is_long(self):
        links = [{"url": HOST + "/জাতীয়", "text": "বাংলাদেশের সকল জাতীয় ও গুরুত্বপূর্ণ সর্বশেষ সংবাদ", "nav": True, "headline": True}]
        ranked = rank_candidates(links, HOST + "/")
        self.assertEqual(ranked[0]["kind"], "category")

    def test_disallowed_candidates_are_excluded(self):
        links = [{"url": url, "text": "link", "nav": True} for url in ["https://external.example/", HOST + "/privacy", "javascript:alert(1)", HOST + "/file.pdf"]]
        self.assertEqual(rank_candidates(links, HOST + "/"), [])

    def test_late_previous_visit_response_does_not_verify_next_page(self):
        page = SimpleNamespace(on=Mock(), remove_listener=Mock())
        frame = SimpleNamespace(url=HOST)
        request = Mock(url="https://delivery.viewsense.ai/api/v1/request/?pub_id=24&slotid=167", frame=frame, resource_type="fetch")
        previous = NetworkObserver(page, "old")
        current = NetworkObserver(page, "new")
        previous.request(request)
        response = SimpleNamespace(request=request, status=200, from_service_worker=False)
        current.response(response)
        self.assertEqual(current.matching(frame, "24", "167"), [])
        previous.response(response)
        self.assertEqual(previous.matching(frame, "24", "167")[0]["visit_id"], "old")

    def test_redaction(self):
        safe = redact_url("https://delivery.viewsense.ai/api?pub_id=24&slotid=167&token=private&uuid=private")
        self.assertNotIn("private", safe)
        self.assertIn("pub_id=24", safe)

    def test_id_validation(self):
        value = AdScreenshotRequest(url=HOST, publisher_id=" 24 ", slot_id="167")
        self.assertEqual(value.publisher_id, "24")
        for value in ["x24", "24.0", "১২", "-24", "1" * 33, ""]:
            with self.assertRaises(ValidationError):
                AdScreenshotRequest(url=HOST, publisher_id=value, slot_id="167")


class ProxyTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_connection_is_blocked_before_socket_connect(self):
        proxy = PublicNetworkProxy()
        with patch("asyncio.open_connection", AsyncMock()) as connect:
            with self.assertRaises(ApiError):
                await proxy.connect("http://127.0.0.1:8000")
        connect.assert_not_awaited()


class AdditionalSearchTests(SearchFixture):
    def test_category_misclassified_as_article_is_deferred(self):
        self.pages["/"] = document(placement=False, links='<article><h2><a href="/listing">A section linked in a headline</a></h2></article><article><h2><a href="/story">A real article headline</a></h2></article>')
        self.pages["/listing"] = document(IMAGE, metadata='<script type="application/ld+json">{"@type":"CollectionPage"}</script>')
        self.pages["/story"] = document(placement=False, metadata='<meta property="og:type" content="article">')
        result, image = self.run_search()
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["found_page_type"], "category")
        self.assertEqual(self.visits, ["/", "/listing", "/story"])
        self.assertEqual([a["page_type"] for a in result["attempts"]], ["home", "article", "article", "category"])

    def test_gemini_timeout_falls_back(self):
        self.settings.gemini_enabled = True
        self.settings.gemini_api_key = SecretStr("test-only-placeholder")
        self.settings.gemini_timeout_seconds = 1

        async def slow_rank(*args):
            await asyncio.sleep(3)

        self.assistant.rank_candidates.side_effect = slow_rank
        self.pages["/"] = document(placement=False, links='<article><h2><a href="/story">News headline</a></h2></article>')
        self.pages["/story"] = document(IMAGE, metadata='<meta property="og:type" content="article">')
        self.assertEqual(self.run_search()[0]["status"], "found")

    def test_missing_gemini_key_falls_back(self):
        self.settings.gemini_enabled = True
        self.pages["/"] = document(placement=False, links='<article><h2><a href="/story">News headline</a></h2></article>')
        self.pages["/story"] = document(IMAGE, metadata='<meta property="og:type" content="article">')
        result, image = self.run_search()
        self.assertEqual(result["status"], "found")
        self.assistant.rank_candidates.assert_not_awaited()

    def test_overall_budget_is_enforced(self):
        self.settings.ad_search_timeout_seconds = 0.1
        async def slow_browser():
            await asyncio.sleep(1)

        with patch.object(self.manager, "get_browser", AsyncMock(side_effect=slow_browser)):
            result, image = self.run_search()
        self.assertEqual(result["status"], "budget_exhausted")
        self.assertIsNone(image)

    def test_blocked_homepage_does_not_claim_discovery_coverage(self):
        self.pages["/"] = '<html><title>Verification</title><body><h1>Verify you are human</h1><form id="challenge-form">Checking your browser</form></body></html>'
        result, image = self.run_search()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(self.visits, ["/"])
        self.assertTrue(any("coverage was not completed" in warning for warning in result["warnings"]))

    def test_parent_overlay_covers_nested_target(self):
        frame = document(IMAGE).replace('"', '&quot;')
        self.pages["/"] = document(placement=False, extra=f'<iframe width="1000" height="650" srcdoc="{frame}"></iframe><div style="position:fixed;top:100px;left:0;width:1000px;height:250px;z-index:99999;background:white">Overlay</div>')
        result, image = self.run_search()
        self.assertNotEqual(result["status"], "found")
        self.assertIsNone(image)

    def set_multiloader_fixture(self, badge_slot="167", creative=True):
        image = IMAGE if creative else ""
        framed = ('<html><body style="margin:0">' + image + '</body></html>').replace('"', '&quot;')
        wrapper = (f'<div class="adserve-slot" style="position:relative;width:728px;height:90px">'
                   f'<iframe title="Advertisement" width="728" height="90" style="border:0;display:block" srcdoc="{framed}"></iframe>'
                   f'<div class="adserve-badge" data-slot="{badge_slot}" style="position:absolute;right:0;top:0">'
                   '<svg width="14" height="14"><rect width="14" height="14" fill="blue"/></svg></div></div>')
        tag = '<script data-pub-id="24" data-slotid="167" data-adserve-rendered="1" src="https://delivery.viewsense.ai/js/adserve.min.js"></script>'
        self.pages["/"] = document(placement=False, extra=wrapper + tag)
        # Simulates the later loader replacing the public registry for an earlier slot.
        self.loader = """window.AdServe={version:'5.0.0',_state:{config:{publisherId:'24'},slots:new Map()}};
            fetch('https://delivery.viewsense.ai/api/v1/request/?pub_id=24&slotid=167');"""

    def test_multiple_loaders_verified_wrapper_and_badge(self):
        self.set_multiloader_fixture()
        result, image = self.run_search()
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["evidence"]["association_method"], "viewsense_v5_claimed_wrapper_and_slot_badge")
        self.assertIsNotNone(image)

    def test_wrong_badge_does_not_verify_adjacent_iframe(self):
        self.set_multiloader_fixture(badge_slot="168")
        self.assertNotEqual(self.run_search()[0]["status"], "found")

    def test_disclosure_logo_does_not_verify_empty_creative(self):
        self.set_multiloader_fixture(creative=False)
        self.assertNotEqual(self.run_search()[0]["status"], "found")

    def test_headline_wrapped_in_anchor_is_discovered(self):
        self.pages["/"] = document(placement=False, links='<a href="/story"><h2>????? headline</h2></a>')
        self.pages["/story"] = document(IMAGE, metadata='<meta property="og:type" content="article">')
        result, image = self.run_search()
        self.assertEqual(result["found_page_type"], "article")
        self.assertEqual(self.visits, ["/", "/story"])


ARTICLE_META = '<meta property="og:type" content="article">'
TARGETS = [("24", "167"), ("24", "168")]


class MultiPlacementFixtureTests(SearchFixture):
    def run_with_callback(self, callback):
        self.settings.ad_search_timeout_seconds = 40
        self.loader = MULTI_LOADER
        test = self
        links = '<article><h2><a href="/a1">সংবাদ headline 1</a></h2></article>'
        self.pages["/"] = multi_document([("24", "167", IMAGE)], links=links)
        self.pages["/a1"] = multi_document([("24", "168", IMAGE)], metadata=ARTICLE_META)

        async def install(navigator):
            await navigator.page.route("**/*", test.fixture_route)

        async def run():
            request = MultiPlacementRequest(url=HOST + "/", targets=[
                PlacementTarget(publisher_id=p, slot_id=s) for p, s in TARGETS])
            search = AdSearchService(self.settings, self.manager, self.assistant).create(request)
            search.on_found = callback(search)
            with patch("app.services.ad_search_service.validate_public_url", AsyncMock()),                  patch("app.services.safe_navigation.validate_public_url", AsyncMock()),                  patch("app.services.safe_navigation.SafeNavigator.install", install):
                return await search.run()

        return self.runner.run(run())

    def test_on_found_fires_before_search_ends(self):
        records = []
        self.run_with_callback(lambda search: lambda index, result, image: records.append(
            (index, result["status"], len(search.pending_targets()))))
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0], (0, "found", 1))
        self.assertEqual(records[1][:2], (1, "found"))

    def test_on_found_error_does_not_stop_search(self):
        calls = []

        def callback(search):
            def fail_first(index, result, image):
                calls.append(index)
                if len(calls) == 1:
                    raise RuntimeError("boom")
            return fail_first

        results = self.run_with_callback(callback)
        self.assertEqual([r["status"] for r, _ in results], ["found", "found"])
        self.assertIn("This capture could not be published immediately; it will be saved when the search ends.",
                      results[0][0]["warnings"])
        self.assertNotIn("could not be published immediately", " ".join(results[1][0]["warnings"]))

    def test_single_target_has_no_callback_effect(self):
        self.pages["/"] = document(IMAGE)
        result, image = self.run_search()
        self.assertEqual(result["status"], "found")
        self.assertIsInstance(image, bytes)
        request = MultiPlacementRequest(url=HOST + "/", targets=[PlacementTarget(publisher_id="24", slot_id="167")])
        self.assertIsNone(AdSearchService(self.settings, self.manager, self.assistant).create(request).on_found)

    def test_two_targets_on_homepage_one_visit(self):
        self.pages["/"] = multi_document([("24", "167", IMAGE), ("24", "168", IMAGE)])
        results = self.search_many_run(TARGETS)
        self.assertEqual([r["status"] for r, _ in results], ["found", "found"])
        self.assertEqual([(r["publisher_id"], r["slot_id"]) for r, _ in results], TARGETS)
        self.assertTrue(all(image is not None for _, image in results))
        self.assertEqual(self.visits, ["/"])
        self.assertEqual(results[0][0]["attempts"][0]["outcome"], "found")
        self.assertEqual(set(results[0][0]["attempts"][0]["targets"]), {"24/167", "24/168"})

    def test_home_and_article_then_stop(self):
        self.settings.ad_search_timeout_seconds = 40
        links = ('<article><h2><a href="/a1">\u09b8\u0982\u09ac\u09be\u09a6 headline 1</a></h2></article>'
                 '<article><h2><a href="/a2">\u09b8\u0982\u09ac\u09be\u09a6 headline 2</a></h2></article>'
                 '<nav><a href="/section">Section</a></nav>')
        self.pages["/"] = multi_document([("24", "167", IMAGE)], links=links)
        self.pages["/a2"] = multi_document([("24", "168", IMAGE)], metadata=ARTICLE_META)
        results = self.search_many_run(TARGETS)
        self.assertEqual([r["status"] for r, _ in results], ["found", "found"])
        self.assertEqual([r["found_page_type"] for r, _ in results], ["home", "article"])
        self.assertEqual(self.visits, ["/", "/a1", "/a2"])

    def test_absent_target_is_not_found_single_pass(self):
        self.pages["/"] = multi_document([("24", "167", IMAGE)], links='<article><h2><a href="/story">News headline</a></h2></article>')
        results = self.search_many_run(TARGETS)
        self.assertEqual(results[0][0]["status"], "found")
        self.assertEqual(results[1][0]["status"], "not_found")
        self.assertIsNone(results[1][1])
        self.assertEqual(len(self.visits), len(set(self.visits)))
        self.assertIn("/story", self.visits)

    def test_same_frame_two_slots_no_cross_evidence(self):
        self.pages["/"] = multi_document([("24", "167", IMAGE), ("24", "168", IMAGE)])
        original = self.fixture_route

        async def deny_168(route):
            url = urlsplit(route.request.url)
            if url.hostname == "delivery.viewsense.ai" and "slotid=168" in url.query:
                await route.fulfill(status=403, content_type="application/json", body="{}")
            else:
                await original(route)

        self.fixture_route = deny_168
        results = self.search_many_run(TARGETS)
        found, other = results[0][0], results[1][0]
        self.assertEqual(found["status"], "found")
        self.assertTrue(found["evidence"]["network"])
        self.assertTrue(all("slotid=167" in record["url"] for record in found["evidence"]["network"]))
        self.assertNotEqual(other["status"], "found")
        self.assertIsNone(results[1][1])

    def test_same_frame_two_slots_both_succeed_no_cross_evidence(self):
        self.pages["/"] = multi_document([("24", "167", IMAGE), ("24", "168", IMAGE)])
        results = self.search_many_run(TARGETS)
        self.assertEqual([r["status"] for r, _ in results], ["found", "found"])
        for result, _ in results:
            own, other = result["slot_id"], "168" if result["slot_id"] == "167" else "167"
            urls = [record["url"] for record in result["evidence"]["network"]]
            self.assertTrue(urls)
            self.assertTrue(all(f"slotid={own}" in url for url in urls), urls)
            self.assertFalse(any(f"slotid={other}" in url for url in urls), urls)

    def test_never_ready_target_does_not_skip_lazy_target_above_it(self):
        # A (167) is far down the page and never gets a creative, so every step scrolls its
        # candidate into view without capturing. B (168) sits between the page top and A and
        # only gets its tag and creative once it enters the viewport. A's scroll must not carry
        # into the downward scan, or B is never reached.
        self.settings.ad_max_scroll_steps = 4
        self.settings.ad_scroll_pause_ms = 300
        self.settings.ad_page_timeout_seconds = 15
        self.settings.ad_search_timeout_seconds = 40
        lazy = """<script>
            new IntersectionObserver((entries, observer) => {
                if (!entries.some(entry => entry.isIntersecting)) return;
                observer.disconnect();
                const box = document.getElementById('lazyB');
                box.setAttribute('data-pub-id', '24'); box.setAttribute('data-slotid', '168');
                box.innerHTML = IMAGE_HTML;
                const tag = document.createElement('script');
                tag.src = 'https://delivery.viewsense.ai/js/adserve.min.js';
                tag.setAttribute('data-pub-id', '24'); tag.setAttribute('data-slotid', '168');
                box.after(tag);
            }).observe(document.getElementById('lazyB'));
        </script>""".replace("IMAGE_HTML", json.dumps(IMAGE))
        page = multi_document([("24", "167", "")])
        self.pages["/"] = page.replace("<h1>Publisher news</h1>",
                                       '<h1>Publisher news</h1><div id="lazyB" style="margin-top:1200px;width:728px;height:90px"></div>'
                                       '<div style="height:4000px"></div>').replace("</body>", '<div style="height:2000px"></div>' + lazy + "</body>")
        results = self.search_many_run(TARGETS)
        statuses = {r["slot_id"]: r["status"] for r, _ in results}
        self.assertEqual(statuses["168"], "found")
        self.assertNotEqual(statuses["167"], "found")
        self.assertEqual(self.visits, ["/"])

    def test_scan_continues_after_capture(self):
        self.settings.ad_max_scroll_steps = 4
        self.pages["/"] = multi_document([("24", "167", IMAGE), ("24", "168", IMAGE)], spacer_px=1400)
        results = self.search_many_run(TARGETS)
        self.assertEqual([r["status"] for r, _ in results], ["found", "found"])
        self.assertEqual(self.visits, ["/"])

    def test_per_target_summary_differs(self):
        self.pages["/"] = multi_document([("24", "167", IMAGE)])
        results = self.search_many_run(TARGETS)
        found, other = results[0][0], results[1][0]
        self.assertEqual(found["summary"], "Verified placement captured.")
        self.assertNotEqual(other["summary"], found["summary"])
        self.assertNotIn("captured", other["summary"])

    def test_staggered_retries_keep_full_scroll_coverage(self):
        # Three targets each change once during capture, in successive steps, so each costs one
        # no-scroll retry step. A fourth target is injected only once the scan reaches the last
        # scroll step; retries must not consume the steps that get it there.
        self.settings.ad_max_scroll_steps = 2
        self.settings.ad_scroll_pause_ms = 300
        self.settings.ad_page_timeout_seconds = 15
        self.settings.ad_search_timeout_seconds = 40
        lazy = """<script>
            addEventListener('scroll', function inject() {
                if (scrollY < 1200) return;
                removeEventListener('scroll', inject);
                const box = document.createElement('div');
                box.setAttribute('data-pub-id', '24'); box.setAttribute('data-slotid', '170');
                box.style.cssText = 'width:728px;height:90px';
                box.innerHTML = IMAGE_HTML;
                const tag = document.createElement('script');
                tag.src = 'https://delivery.viewsense.ai/js/adserve.min.js';
                tag.setAttribute('data-pub-id', '24'); tag.setAttribute('data-slotid', '170');
                document.getElementById('lazy').append(box, tag);
            });
        </script>""".replace("IMAGE_HTML", json.dumps(IMAGE))
        page = multi_document([("24", "167", IMAGE), ("24", "168", ""), ("24", "169", "")])
        self.pages["/"] = page.replace("</body>", '<div id="lazy" style="margin-top:1800px"></div>'
                                       '<div style="height:3000px"></div>' + lazy + "</body>")
        from playwright.async_api import Page
        screenshot = Page.screenshot
        calls = []
        # Call 1 is 167's first capture, call 2 is 168's, call 4 is 169's. Each changes its own
        # creative (signature change -> retry) and reveals the next target's creative.
        steps = {1: ("167", "168"), 2: ("168", "169"), 4: ("169", None)}
        alternate = IMAGE.replace("purple", "teal")

        async def changing(page, **kwargs):
            image = await screenshot(page, **kwargs)
            calls.append(1)
            change = steps.get(len(calls))
            if change:
                changed, reveal = change
                await page.evaluate("""([changed, reveal, alternate, original]) => {
                    document.querySelector('[data-slotid="' + changed + '"]').innerHTML = alternate;
                    if (reveal) document.querySelector('[data-slotid="' + reveal + '"]').innerHTML = original;
                }""", [changed, reveal, alternate, IMAGE])
            return image

        with patch.object(Page, "screenshot", changing):
            results = self.search_many_run([("24", "169"), ("24", "168"), ("24", "167"), ("24", "170")])
        statuses = {r["slot_id"]: r["status"] for r, _ in results}
        self.assertEqual(statuses, {"167": "found", "168": "found", "169": "found", "170": "found"})
        home = results[0][0]["attempts"][0]
        self.assertEqual(home["inspection"]["scroll_count"], 2)
        self.assertEqual(self.visits, ["/"])

    def test_stop_reason_set_when_steps_run_out(self):
        self.pages["/"] = multi_document([("24", "167", ""), ("24", "168", "")])
        results = self.search_many_run(TARGETS)
        inspection = results[0][0]["attempts"][0]["inspection"]
        self.assertIn(inspection["stop_reason"], ("scroll_limit", "bottom_reached"))

    def test_single_target_api_unchanged(self):
        self.pages["/"] = document(IMAGE)
        value = self.run_search()
        self.assertIsInstance(value, tuple)
        result, image = value
        self.assertIsInstance(result, dict)
        self.assertIsInstance(image, bytes)
        self.assertEqual(result["status"], "found")


    def test_blocked_ad_request_is_per_target(self):
        self.pages["/"] = multi_document([("24", "167", IMAGE), ("24", "168", IMAGE)])
        original = self.fixture_route

        async def deny_167(route):
            url = urlsplit(route.request.url)
            if url.hostname == "delivery.viewsense.ai" and "slotid=167" in url.query:
                await route.fulfill(status=403, content_type="application/json", body="{}")
            else:
                await original(route)

        self.fixture_route = deny_167
        results = self.search_many_run(TARGETS)
        blocked, found = results[0][0], results[1][0]
        self.assertEqual(blocked["status"], "target_unverified")
        self.assertIsNone(results[0][1])
        self.assertFalse(blocked["coverage_complete"])
        self.assertEqual(found["status"], "found")
        self.assertIsNotNone(results[1][1])
        self.assertTrue(found["coverage_complete"])

    def test_screenshot_failure_isolated(self):
        self.pages["/"] = multi_document([("24", "167", IMAGE), ("24", "168", IMAGE)])
        from playwright.async_api import Error as PlaywrightError, Page
        screenshot = Page.screenshot
        calls = []

        async def failing_once(page, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise PlaywrightError("fixture screenshot failure")
            return await screenshot(page, **kwargs)

        with patch.object(Page, "screenshot", failing_once):
            results = self.search_many_run(TARGETS)
        first, second = results
        self.assertEqual(first[0]["status"], "target_unverified")
        self.assertIsNone(first[1])
        self.assertTrue(any("Screenshot capture failed" in warning for warning in first[0]["warnings"]))
        self.assertEqual(second[0]["status"], "found")
        self.assertIsNotNone(second[1])

    def test_browser_failure_keeps_found_targets(self):
        self.pages["/"] = multi_document([("24", "167", IMAGE), ("24", "168", IMAGE)])
        from playwright.async_api import Error as PlaywrightError, Page
        from app.services.viewsense_detector import ViewSenseDetector
        screenshot = Page.screenshot
        candidates = ViewSenseDetector.candidates
        captured = []

        async def capture(page, **kwargs):
            captured.append(1)
            return await screenshot(page, **kwargs)

        async def failing_candidates(detector, *args, **kwargs):
            if captured:
                raise PlaywrightError("fixture browser failure")
            return await candidates(detector, *args, **kwargs)

        with patch.object(Page, "screenshot", capture), \
             patch.object(ViewSenseDetector, "candidates", failing_candidates):
            results = self.search_many_run(TARGETS)
        self.assertEqual(results[0][0]["status"], "found")
        self.assertIsNotNone(results[0][1])
        self.assertEqual(results[1][0]["status"], "incomplete")
        self.assertIsNone(results[1][1])

    def test_browser_failure_between_stages_keeps_found_targets(self):
        # A failure outside page inspection reaches run() itself, not visit().
        from playwright.async_api import Error as PlaywrightError
        from app.services.ad_search_service import PlacementSearch
        self.pages["/"] = multi_document([("24", "167", IMAGE)], links='<article><h2><a href="/story">News headline</a></h2></article>')
        with patch.object(PlacementSearch, "prepare_candidates", AsyncMock(side_effect=PlaywrightError("fixture browser failure"))):
            results = self.search_many_run(TARGETS)
        self.assertEqual(results[0][0]["status"], "found")
        self.assertIsNotNone(results[0][1])
        self.assertEqual(results[1][0]["status"], "incomplete")
        self.assertEqual(results[0][0]["cleanup_reason"], "browser_failed")

    def test_browser_failure_before_any_capture_still_raises(self):
        from playwright.async_api import Error as PlaywrightError
        from app.services.ad_search_service import PlacementSearch
        self.pages["/"] = multi_document([], links='<article><h2><a href="/story">News headline</a></h2></article>')
        with patch.object(PlacementSearch, "prepare_candidates", AsyncMock(side_effect=PlaywrightError("fixture browser failure"))):
            with self.assertRaises(ApiError) as raised:
                self.search_many_run(TARGETS)
        self.assertEqual(raised.exception.code, "BROWSER_FAILED")

    def test_single_target_screenshot_failure_still_raises(self):
        self.pages["/"] = document(IMAGE)
        from playwright.async_api import Error as PlaywrightError, Page

        async def failing(page, **kwargs):
            raise PlaywrightError("fixture screenshot failure")

        with patch.object(Page, "screenshot", failing):
            with self.assertRaises(ApiError) as raised:
                self.run_search()
        self.assertEqual(raised.exception.code, "SCREENSHOT_FAILED")

    def test_single_target_found_keeps_pre_feature_coverage_flag(self):
        # Pre-feature (6d8f588), a found single result returned the search-wide coverage flag as it
        # stood at capture time. Access restoration on the found page recomputes it from earlier
        # uninspectable attempts, so the earlier failed article makes it False here.
        links = ('<article><h2><a href="/a1">সংবাদ headline 1</a></h2></article>'
                 '<article><h2><a href="/a2">সংবাদ headline 2</a></h2></article>')
        self.pages["/"] = document(placement=False, links=links)
        self.pages["/a2"] = document(IMAGE, metadata=ARTICLE_META)
        original = self.fixture_route

        async def abort_a1(route):
            if urlsplit(route.request.url).path == "/a1":
                await route.abort()
            else:
                await original(route)

        self.fixture_route = abort_a1
        result, image = self.run_search()
        self.assertEqual(result["status"], "found")
        self.assertIsNotNone(image)
        first = [a for a in result["attempts"] if a["page_type"] == "article"][0]
        self.assertTrue(first["uninspectable"])
        self.assertFalse(result["coverage_complete"])

    def test_single_target_found_reports_search_coverage_flag(self):
        # Found single results report the search-wide flag as it stood, never a recomputation.
        from app.services.ad_search_service import PlacementSearch
        request = MultiPlacementRequest(url=HOST + "/", targets=[PlacementTarget(publisher_id="24", slot_id="167")])
        search = PlacementSearch(self.settings, self.manager, self.assistant, request)
        target = search.targets[0]
        target.found = True
        search.incomplete = True
        search.result["coverage_complete"] = True
        self.assertTrue(search.finish_target(target)["coverage_complete"])
        search.result["coverage_complete"] = False
        self.assertFalse(search.finish_target(target)["coverage_complete"])

    def test_single_target_blocked_article_keeps_summary(self):
        self.pages["/"] = document(placement=False, links='<article><h2><a href="/story">News headline</a></h2></article>')
        self.pages["/story"] = document(IMAGE, metadata=ARTICLE_META)
        original = self.fixture_route

        async def deny_ad(route):
            url = urlsplit(route.request.url)
            if url.hostname == "delivery.viewsense.ai" and not url.path.endswith(".js"):
                await route.fulfill(status=403, content_type="application/json", body="{}")
            else:
                await original(route)

        self.fixture_route = deny_ad
        result, image = self.run_search()
        self.assertIsNone(image)
        self.assertEqual(result["status"], "incomplete")
        article = [a for a in result["attempts"] if a["page_type"] == "article"][0]
        self.assertTrue(article["uninspectable"])
        self.assertIn("Article access blocked.", result["summary"])

    def test_all_targets_blocked_ends_page_early(self):
        self.settings.ad_max_scroll_steps = 4
        self.pages["/"] = multi_document([("24", "167", IMAGE), ("24", "168", IMAGE)])
        original = self.fixture_route

        async def deny_ads(route):
            url = urlsplit(route.request.url)
            if url.hostname == "delivery.viewsense.ai" and not url.path.endswith(".js"):
                await route.fulfill(status=403, content_type="application/json", body="{}")
            else:
                await original(route)

        self.fixture_route = deny_ads
        results = self.search_many_run(TARGETS)
        self.assertEqual([r["status"] for r, _ in results], ["target_unverified", "target_unverified"])
        inspection = results[0][0]["attempts"][0]["inspection"]
        self.assertEqual(inspection["scroll_count"], 0)
        self.assertEqual(inspection["stop_reason"], "targets_settled")

    def test_capture_extends_budget_with_ceiling(self):
        from app.services.ad_search_service import PlacementSearch
        request = MultiPlacementRequest(url=HOST + "/", targets=[PlacementTarget(publisher_id="24", slot_id="167")])
        search = PlacementSearch(self.settings, self.manager, self.assistant, request)
        t0 = 1000.0
        search.started = t0
        search.deadline = t0 + 180
        search.extend_deadline(60)
        self.assertEqual(search.deadline, t0 + 225)
        for _ in range(10):
            search.extend_deadline(60)
            self.assertLessEqual(search.deadline, t0 + 330)
        self.assertEqual(search.deadline, t0 + 330)

    def test_two_recordings_reach_article_stage(self):
        self.settings.ad_search_timeout_seconds = 40
        links = '<article><h2><a href="/a1">\u09b8\u0982\u09ac\u09be\u09a6 headline 1</a></h2></article>'
        self.pages["/"] = multi_document([("24", "167", IMAGE)], links=links)
        self.pages["/a1"] = multi_document([("24", "168", IMAGE)], metadata=ARTICLE_META)
        results = self.search_many_run(TARGETS, capture_recording=True)
        self.assertEqual([r["status"] for r, _ in results], ["found", "found"])
        self.assertTrue(all(r.get("recording") for r, _ in results))
        self.assertIn("/a1", self.visits)

class DiscoveryLimitRegressionTests(unittest.TestCase):
    def test_large_menu_does_not_hide_later_articles(self):
        links = [{"url": HOST + f"/section{i}", "text": f"Section {i}", "nav": True} for i in range(80)]
        links.append({"url": HOST + "/story", "text": "A real article headline", "headline": True})
        candidates = rank_candidates(links, HOST + "/")
        self.assertLessEqual(len(candidates), 60)
        self.assertTrue(any(c["kind"] == "article" and c["url"].endswith("/story") for c in candidates))
