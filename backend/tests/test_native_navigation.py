import asyncio
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app.config import Settings
from app.errors import ApiError
from app.services.access_detector import AccessDetector
from app.services.safe_navigation import SafeNavigator
from app.services.screenshot_service import ScreenshotService
from app.services.url_safety import validate_public_url


class NativeGuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.navigator = SafeNavigator(object(), "https://publisher.example/")
        self.navigator.main_frame_id = "main"
        self.navigator.session = SimpleNamespace(send=AsyncMock())
        self.navigator.before_navigation = Mock()

    def event(self, target="https://publisher.example/", frame="main", kind="Document"):
        return {"requestId": "request-1", "request": {"url": target}, "frameId": frame, "resourceType": kind}

    async def test_native_continue_has_no_header_or_url_overrides(self):
        with patch("app.services.safe_navigation.validate_public_url", AsyncMock()):
            await self.navigator.guard(self.event())
        self.navigator.session.send.assert_awaited_once_with("Fetch.continueRequest", {"requestId": "request-1"})
        self.navigator.before_navigation.assert_called_once()

    async def test_each_redirect_hop_is_validated_and_starts_a_fresh_scope(self):
        validation = AsyncMock()
        with patch("app.services.safe_navigation.validate_public_url", validation):
            await self.navigator.guard(self.event())
            await self.navigator.guard(self.event("https://publisher.example/final"))
        self.assertEqual(validation.await_count, 2)
        self.assertEqual(self.navigator.before_navigation.call_count, 2)

    async def test_foreign_publisher_redirect_is_blocked_before_continue(self):
        with patch("app.services.safe_navigation.validate_public_url", AsyncMock()):
            await self.navigator.guard(self.event("https://other.example/"))
        self.assertEqual(self.navigator.error.code, "DESTINATION_BLOCKED")
        self.navigator.session.send.assert_awaited_once_with("Fetch.failRequest", {"requestId": "request-1", "errorReason": "BlockedByClient"})

    async def test_private_subresource_is_blocked_without_blocking_document(self):
        with patch("app.services.safe_navigation.validate_public_url", AsyncMock(side_effect=ApiError(400, "DESTINATION_BLOCKED", "Private destination"))):
            await self.navigator.guard(self.event("http://169.254.169.254/", kind="Image"))
        self.assertIsNone(self.navigator.error)
        self.assertEqual(self.navigator.session.send.await_args.args[0], "Fetch.failRequest")
        self.navigator.before_navigation.assert_not_called()

    async def test_public_subframe_does_not_rotate_main_document_evidence(self):
        with patch("app.services.safe_navigation.validate_public_url", AsyncMock()):
            await self.navigator.guard(self.event("https://ad.example/", frame="child"))
        self.assertIsNone(self.navigator.error)
        self.navigator.before_navigation.assert_not_called()
        self.assertEqual(self.navigator.session.send.await_args.args[0], "Fetch.continueRequest")


class FixtureHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.seen.append(self.path)
        redirects = {"/redirect": "/final", "/private-redirect": "http://169.254.169.254/metadata",
                     "/foreign-redirect": "http://1.1.1.1/", "/resource-redirect": "http://169.254.169.254/private"}
        if self.path in redirects:
            self.send_response(302)
            self.send_header("Location", redirects[self.path])
            self.end_headers()
            return
        body = b"<html><title>Publisher fixture</title><body><h1>Publisher news</h1><p>Usable editorial content.</p></body></html>"
        if self.path == "/with-resource":
            body = body.replace(b"</body>", b"<script>fetch('/resource-redirect').catch(()=>{}).finally(()=>window.finished=true)</script></body>")
        self.send_response(403 if self.path == "/challenge" else 200)
        if self.path == "/challenge":
            self.send_header("cf-mitigated", "challenge")
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class NativeNavigationBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        cls.server.seen = []
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.home = f"http://127.0.0.1:{cls.server.server_port}/"
        cls.runner = asyncio.Runner()
        cls.manager = ScreenshotService(Settings(_env_file=None))
        cls.runner.run(cls.manager.get_browser())

    @classmethod
    def tearDownClass(cls):
        cls.runner.run(cls.manager.close())
        cls.runner.close()
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    async def exercise(self, path, expected_error=None):
        context = await (await self.manager.get_browser()).new_context()
        self.server.seen.clear()
        try:
            page = await context.new_page()
            navigator = SafeNavigator(page, self.home)
            navigator.before_navigation = Mock()

            async def fixture_validation(url):
                # The test server is the only local exception, patched only inside this test.
                if url.startswith(self.home):
                    return
                await validate_public_url(url)

            with patch("app.services.safe_navigation.validate_public_url", fixture_validation):
                await navigator.install()
                if expected_error:
                    with self.assertRaises(ApiError) as result:
                        await navigator.navigate(self.home + path)
                    self.assertEqual(result.exception.code, expected_error)
                else:
                    await navigator.navigate(self.home + path)
                    if path == "with-resource":
                        await page.wait_for_function("window.finished === true")
                    navigator.check_current_page()
                    observation = await AccessDetector().inspect(page, navigator)
                    return observation, navigator.before_navigation.call_count
        finally:
            await context.close()

    def test_native_same_publisher_redirect_keeps_final_status_and_fresh_scope(self):
        observation, scopes = self.runner.run(self.exercise("redirect"))
        self.assertEqual(observation.state, "accessible")
        self.assertEqual(observation.http_status, 200)
        self.assertTrue(observation.final_url.endswith("/final"))
        self.assertGreaterEqual(scopes, 2)
        self.assertIn("/final", self.server.seen)

    def test_private_redirect_is_blocked_before_native_request(self):
        self.runner.run(self.exercise("private-redirect", "DESTINATION_BLOCKED"))

    def test_foreign_publisher_redirect_is_blocked_before_native_request(self):
        self.runner.run(self.exercise("foreign-redirect", "DESTINATION_BLOCKED"))

    def test_private_subresource_redirect_does_not_fail_usable_document(self):
        observation, scopes = self.runner.run(self.exercise("with-resource"))
        self.assertEqual(observation.state, "accessible")
        self.assertEqual(observation.http_status, 200)
        self.assertIn("/resource-redirect", self.server.seen)

    def test_native_403_challenge_is_still_blocking_evidence(self):
        observation, scopes = self.runner.run(self.exercise("challenge"))
        self.assertEqual(observation.http_status, 403)
        self.assertEqual(observation.state, "challenge")
        self.assertFalse(observation.permits_inspection())
