import asyncio
import time
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

from pydantic import SecretStr
from playwright.async_api import Page

from app.config import Settings
from app.errors import ApiError
from app.recovery_schemas import AccessAdvice, AccessObservation
from app.schemas import AdScreenshotRequest
from app.services.access_detector import classify_document
from app.services.ad_search_service import AdSearchService
from app.services.recovery_controller import RecoveryController, retry_after_seconds
from tests.test_ad_search import HOST, IMAGE, LOADER, SearchFixture, document

CHALLENGE = '<html><head><title>Verification</title></head><body><h1>Verify you are human</h1><form id="challenge-form">Checking your browser before continuing.</form></body></html>'


class AccessClassificationTests(unittest.TestCase):
    def data(self, **changes):
        data = {"title": "Publisher news", "text": "Publisher news with useful editorial content.",
                "heading": "Publisher news", "publisher": True, "publisher_content": True}
        return {**data, **changes}

    def test_explicit_challenge_header_overrides_usable_document(self):
        observation = classify_document(self.data(), 200, {"cf-mitigated": "challenge", "cf-ray": "test-ray"}, HOST)
        self.assertEqual(observation.state, "challenge")
        self.assertEqual(observation.provider, "cloudflare")
        self.assertFalse(observation.permits_inspection())

    def test_403_challenge_header_precedes_generic_denial(self):
        observation = classify_document(self.data(), 403, {"cf-mitigated": "challenge"})
        self.assertEqual(observation.state, "challenge")
        self.assertFalse(observation.permits_inspection())

    def test_403_challenge_markup_precedes_generic_denial(self):
        data = self.data(text="Verify you are human. Checking your browser before continuing.",
                         heading="Verify you are human", challenge=True, publisher_content=False)
        observation = classify_document(data, 403)
        self.assertEqual(observation.state, "challenge")
        self.assertIsNone(observation.provider)

    def test_cloudflare_explicit_403_denial_is_not_a_challenge(self):
        data = self.data(title="Attention Required! | Cloudflare", heading="Sorry, you have been blocked",
                         text="Sorry, you have been blocked. You are unable to access this website.",
                         publisher_content=False)
        observation = classify_document(data, 403, {"server": "cloudflare", "cf-ray": "denial-ray"})
        self.assertEqual(observation.state, "access_denied")
        self.assertFalse(observation.permits_inspection())

    def test_cloudflare_headers_alone_are_not_a_block(self):
        observation = classify_document(self.data(), 200, {"server": "cloudflare", "cf-ray": "test-ray"}, HOST)
        self.assertEqual(observation.state, "accessible")

    def test_title_alone_is_not_blocking_evidence(self):
        self.assertEqual(classify_document(self.data(title="Just a moment"), 200).state, "accessible")

    def test_generic_403_has_no_invented_provider(self):
        observation = classify_document(self.data(), 403, {"server": "nginx"})
        self.assertEqual(observation.state, "access_denied")
        self.assertIsNone(observation.provider)

    def test_consent_is_separate_and_usable_content_can_continue(self):
        observation = classify_document(self.data(consent=True), 200)
        self.assertEqual(observation.state, "consent_required")
        self.assertTrue(observation.permits_inspection())

    def test_authentication_and_transient_error(self):
        self.assertEqual(classify_document(self.data(), 401).state, "authentication_required")
        self.assertEqual(classify_document(self.data(), 503).state, "transient_error")

    def test_empty_document_is_unknown(self):
        self.assertEqual(classify_document({}, 200).state, "unknown")

    def test_only_relevant_headers_are_returned(self):
        observation = classify_document(self.data(), 200, {"set-cookie": "private", "authorization": "private", "cf-ray": "safe-ray"})
        self.assertEqual(observation.headers, {"cf-ray": "safe-ray"})
        self.assertNotIn("excerpt", observation.model_dump())

    def test_retry_after_seconds_and_date(self):
        now = datetime(2026, 11, 16, tzinfo=timezone.utc)
        self.assertEqual(retry_after_seconds("12", now), 12)
        self.assertEqual(retry_after_seconds(format_datetime(now + timedelta(seconds=15)), now), 15)
        self.assertIsNone(retry_after_seconds("invalid", now))




class RecoveryPolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = Settings(_env_file=None, gemini_enabled=False)
        self.assistant = SimpleNamespace(classify_access=AsyncMock())
        self.controller = RecoveryController(self.settings, self.assistant)
        self.opened = {"page": object(), "navigator": SimpleNamespace(redirect=None, check_current_page=lambda: None)}
        self.reload = AsyncMock()
        self.rotate = lambda: None

    async def recover(self, observation, remaining=10):
        return await self.controller.recover(self.opened, observation, lambda: remaining, self.reload, self.rotate)


    async def test_accessible_returns_without_recovery_or_ai(self):
        observation = AccessObservation(state="accessible", reason="Publisher content", usable_document=True)
        result, report = await self.recover(observation)
        self.assertTrue(result.permits_inspection())
        self.assertFalse(report["attempted"])
        self.reload.assert_not_awaited()
        self.assistant.classify_access.assert_not_awaited()

    async def test_rate_limit_never_retries_before_required_delay(self):
        observation = AccessObservation(state="rate_limited", reason="429", headers={"retry-after": "60"})
        result, report = await self.recover(observation, remaining=5)
        self.assertEqual(result.state, "rate_limited")
        self.assertEqual(report["retry_after_seconds"], 60)
        self.assertTrue(self.controller.stop_host)
        self.reload.assert_not_awaited()

    async def test_retry_after_delay_is_not_clamped_down(self):
        observation = AccessObservation(state="rate_limited", reason="429", headers={"retry-after": "2"})
        restored = AccessObservation(state="accessible", reason="Restored", usable_document=True)
        self.controller.detector.inspect = AsyncMock(return_value=restored)
        with patch("app.services.recovery_controller.asyncio.sleep", AsyncMock()) as sleep:
            result, report = await self.recover(observation)
        sleep.assert_awaited_once_with(2)
        self.reload.assert_awaited_once()
        self.assertTrue(report["resolved"])

    async def test_disabled_or_invalid_ai_never_defaults_to_accessible(self):
        observation = AccessObservation(state="unknown", reason="Insufficient evidence")
        result, report = await self.recover(observation)
        self.assertEqual(result.state, "unknown")
        self.settings.gemini_enabled = True
        self.settings.gemini_api_key = SecretStr("test-only-not-a-real-key")
        self.controller.detector.inspect = AsyncMock(return_value=observation)
        self.assistant.classify_access.return_value = {"classification": "accessible", "recommended_action": "continue", "reason": "looks fine"}
        result, report = await self.recover(observation)
        self.assertFalse(result.permits_inspection())
        self.assistant.classify_access.return_value = {"classification": "made_up", "recommended_action": "run_python"}
        result, report = await self.recover(observation)
        self.assertEqual(result.state, "unknown")

    async def test_ai_timeout_remains_uncertain(self):
        self.settings.gemini_enabled = True
        self.settings.gemini_api_key = SecretStr("test-only-not-a-real-key")
        self.settings.recovery_ai_timeout_seconds = 0.02

        async def slow(*args):
            await asyncio.sleep(2)

        self.assistant.classify_access.side_effect = slow
        result, report = await self.recover(AccessObservation(state="unknown", reason="unknown"))
        self.assertEqual(result.state, "unknown")
        self.assertIn("warning", report)


    async def test_later_denial_is_not_reported_as_recovered(self):
        self.controller.summary["resolved"] = True
        observation = AccessObservation(state="access_denied", reason="403")
        result, report = await self.recover(observation)
        self.assertFalse(self.controller.summary["resolved"])
        await self.recover(observation)
        self.assertEqual(self.controller.denials, 1)

    async def test_retry_count_is_shared_across_checks_of_one_page(self):
        observation = AccessObservation(state="transient_error", reason="503", headers={"retry-after": "0"})
        restored = AccessObservation(state="accessible", reason="Restored", usable_document=True)
        self.controller.detector.inspect = AsyncMock(return_value=restored)
        await self.recover(observation)
        result, report = await self.recover(observation)
        self.reload.assert_awaited_once()
        self.assertFalse(report["resolved"])

class RecoveryFixture(SearchFixture):
    def setUp(self):
        super().setUp()
        self.settings.ad_page_timeout_seconds = 10
        self.settings.ad_search_timeout_seconds = 40
        self.responses = {}
        self.counts = {}
        self.block_target = False
        self.assistant.classify_access = AsyncMock()

    async def fixture_route(self, route):
        url = urlsplit(route.request.url)
        if url.hostname == "publisher.example" and url.path in self.responses:
            self.visits.append(url.path)
            count = self.counts.get(url.path, 0)
            self.counts[url.path] = count + 1
            options = self.responses[url.path]
            choice = options[min(count, len(options) - 1)]
            await route.fulfill(status=choice.get("status", 200), headers=choice.get("headers", {}),
                                content_type="text/html", body=choice["body"])
            return
        if url.hostname == "delivery.viewsense.ai" and url.path.startswith("/api/v1/request/") and self.block_target:
            await route.fulfill(status=403, headers={"cf-mitigated": "challenge"}, content_type="text/html", body=CHALLENGE)
            return
        if url.hostname == "analytics.viewsense.ai":
            await route.fulfill(status=403, headers={"cf-mitigated": "challenge"}, content_type="text/html", body=CHALLENGE)
            return
        await super().fixture_route(route)


class RecoveryBrowserTests(RecoveryFixture):
    def test_normal_page_does_not_call_recovery_or_ai(self):
        self.pages["/"] = document(IMAGE)
        with patch.object(RecoveryController, "recover", AsyncMock(side_effect=AssertionError("unnecessary recovery"))):
            result, image = self.run_search()
        self.assertEqual(result["status"], "found")
        self.assistant.classify_access.assert_not_awaited()

    def test_readable_page_without_heading_or_main_is_accessible(self):
        self.pages["/"] = ("<html><head><title>Publisher information</title></head><body>"
                           "<p>This publisher shares useful information for its readers.</p>"
                           "<p>Read this second paragraph for more information and details.</p>"
                           '<a href="https://external.example/about">Learn more</a></body></html>')
        with patch("app.services.recovery_controller.RecoveryController.recover", side_effect=AssertionError("normal page must not recover")):
            result, image = self.run_search()
        self.assertEqual(result["access"]["state"], "accessible")
        self.assertEqual(result["status"], "not_found")
        self.assertTrue(result["coverage_complete"])
        self.assertIsNone(image)

    def test_challenge_header_cannot_be_captured_as_ad_evidence(self):
        self.responses["/"] = [{"body": document(IMAGE), "headers": {"cf-mitigated": "challenge", "cf-ray": "test-ray"}}]
        result, image = self.run_search()
        self.assertEqual(result["status"], "blocked")
        self.assertIsNone(image)
        self.assertFalse(result["coverage_complete"])
        self.assertEqual(self.visits, ["/"])

    def test_cloudflare_normal_page_and_turnstile_are_not_full_page_blocks(self):
        self.responses["/"] = [{"body": document(IMAGE, extra='<div class="cf-turnstile"></div><script src="/cdn-cgi/widget.js"></script>'),
                                "headers": {"server": "cloudflare", "cf-ray": "normal-ray"}}]
        result, image = self.run_search()
        self.assertEqual(result["status"], "found")
        self.assertFalse(result["recovery"]["attempted"])

    def test_transient_reload_recovers_with_new_evidence_scope(self):
        self.responses["/"] = [{"status": 503, "body": document(IMAGE)}, {"body": document(IMAGE)}]
        result, image = self.run_search()
        self.assertEqual(result["status"], "found")
        self.assertEqual(self.visits, ["/", "/"])
        self.assertTrue(result["recovery"]["resolved"])
        evidence = result["evidence"]
        attempt = result["attempts"][0]
        self.assertIn("previous_visit_ids", attempt)
        self.assertNotIn(evidence["visit_id"], attempt["previous_visit_ids"])
        self.assertTrue(all(row["visit_id"] == evidence["visit_id"] for row in evidence["network"]))

    def test_transient_retry_limit_is_enforced(self):
        self.responses["/"] = [{"status": 503, "body": document(placement=False)}]
        result, image = self.run_search()
        self.assertEqual(self.visits, ["/", "/"])
        self.assertEqual(result["status"], "incomplete")
        self.assertIsNone(image)

    def test_rate_limit_stops_all_further_host_navigation(self):
        self.responses["/"] = [{"status": 429, "headers": {"retry-after": "999"}, "body": document(placement=False, links='<article><a href="/story">Story</a></article>')}]
        result, image = self.run_search()
        self.assertEqual(self.visits, ["/"])
        self.assertEqual(result["access"]["state"], "rate_limited")
        self.assertFalse(result["coverage_complete"])

    def test_later_accessible_article_can_succeed_with_incomplete_warning(self):
        links = '<article><h2><a href="/a1">First story</a></h2></article><article><h2><a href="/a2">Second story</a></h2></article><nav><a href="/section">Section</a></nav>'
        self.pages["/"] = document(placement=False, links=links)
        self.responses["/a1"] = [{"status": 403, "body": "Access denied"}]
        self.pages["/a2"] = document(IMAGE, metadata='<meta property="og:type" content="article">')
        result, image = self.run_search()
        self.assertEqual(result["status"], "found")
        self.assertFalse(result["coverage_complete"])
        self.assertEqual(self.visits, ["/", "/a1", "/a2"])

    def test_repeated_host_denial_stops_before_categories(self):
        self.pages["/"] = document(placement=False, links='<article><h2><a href="/a1">First story</a></h2></article><article><h2><a href="/a2">Second story</a></h2></article><nav><a href="/section">Section</a></nav>')
        self.responses["/a1"] = self.responses["/a2"] = [{"status": 403, "body": "Access denied"}]
        result, image = self.run_search()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(self.visits, ["/", "/a1", "/a2"])

    def test_consent_banner_keeps_bot_classification_separate(self):
        self.pages["/"] = document(IMAGE, extra='<div role="dialog" aria-modal="true">Consent choices</div>')
        result, image = self.run_search()
        self.assertEqual(result["status"], "found")
        self.assertEqual(result["access"]["state"], "consent_required")

    def test_unrelated_analytics_failure_does_not_block_document(self):
        self.pages["/"] = document(IMAGE, extra="<script>fetch('https://analytics.example/track').catch(()=>{})</script>")
        self.assertEqual(self.run_search()[0]["status"], "found")

    def test_challenge_appearing_during_capture_discards_image(self):
        self.pages["/"] = document(IMAGE)
        original = Page.screenshot

        async def changed(page, **kwargs):
            image = await original(page, **kwargs)
            await page.set_content(CHALLENGE)
            return image

        with patch.object(Page, "screenshot", changed):
            result, image = self.run_search()
        self.assertNotEqual(result["status"], "found")
        self.assertIsNone(image)

    def test_403_challenge_markup_waits_without_reloading_or_ai(self):
        self.responses["/"] = [{"status": 403, "body": CHALLENGE}]
        result, image = self.run_search()
        self.assertEqual(result["access"]["state"], "challenge")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["recovery"]["actions"], ["wait"])
        self.assertEqual(self.visits, ["/"])
        self.assistant.classify_access.assert_not_awaited()
        self.assertIsNone(image)

    def test_403_challenge_header_waits_without_capturing_publisher_looking_body(self):
        self.responses["/"] = [{"status": 403, "headers": {"cf-mitigated": "challenge"}, "body": document(IMAGE)}]
        result, image = self.run_search()
        self.assertEqual(result["access"]["state"], "challenge")
        self.assertEqual(result["recovery"]["actions"], ["wait"])
        self.assertIsNone(image)

    def test_explicit_403_denial_does_not_wait_retry_or_call_ai(self):
        self.responses["/"] = [{"status": 403, "headers": {"server": "cloudflare", "cf-ray": "denial-ray"},
                                "body": '<html><title>Attention Required! | Cloudflare</title><body><h1>Sorry, you have been blocked</h1><p>You are unable to access this website.</p></body></html>'}]
        result, image = self.run_search()
        self.assertEqual(result["access"]["state"], "access_denied")
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(result["recovery"]["attempted"])
        self.assertEqual(result["recovery"]["actions"], [])
        self.assertNotIn("manual_handoff_available", result["recovery"])
        self.assertEqual(self.visits, ["/"])
        self.assistant.classify_access.assert_not_awaited()
        self.assertIsNone(image)




class AdditionalRecoveryBrowserTests(RecoveryFixture):
    def test_target_resource_challenge_is_not_a_whole_publisher_block(self):
        self.pages["/"] = document(IMAGE)
        self.block_target = True
        result, image = self.run_search()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["access"]["state"], "accessible")
        self.assertEqual(result["attempts"][0]["target_access"]["state"], "challenge")
        self.assertIsNone(image)

    def test_challenged_analytics_resource_does_not_block_page(self):
        self.pages["/"] = document(IMAGE, extra="<script>fetch('https://analytics.viewsense.ai/track').catch(()=>{})</script>")
        self.assertEqual(self.run_search()[0]["status"], "found")

    def test_full_page_consent_requires_intervention_without_accepting(self):
        self.pages["/"] = '<html><title>Privacy choices</title><body><div role="dialog" aria-modal="true"><h2>Consent choices</h2><a href="#">Accept</a><a href="#">Options</a><a href="#">Privacy</a></div></body></html>'
        result, image = self.run_search()
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["access"]["state"], "consent_required")
        self.assertFalse(result["recovery"]["attempted"])
        self.assertIsNone(image)

    def test_ordinary_challenge_processing_can_restore_access(self):
        processing = CHALLENGE.replace('</body>', '<script>setTimeout(()=>location.reload(),300)</script></body>')
        self.responses["/"] = [{"body": processing}, {"body": document(IMAGE)}]
        result, image = self.run_search()
        self.assertEqual(result["status"], "found", result["attempts"])
        self.assertIn("wait", result["recovery"]["actions"])
        self.assertTrue(result["recovery"]["resolved"])

