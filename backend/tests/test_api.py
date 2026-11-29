import asyncio
import socket
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import urllib3
from minio.error import S3Error

from app.config import Settings
from app.errors import ApiError
from app.main import create_app
from app.services.storage_service import StorageService
from app.services.url_safety import validate_public_url


class UrlSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_and_private_destinations(self):
        urls = [
            "example.com", "file:///C:/Windows/win.ini", "ftp://example.com",
            "https://user:password@example.com", "http://localhost",
            "http://127.0.0.1", "http://10.0.0.1", "http://192.168.1.1",
            "http://169.254.169.254", "http://[::1]", "http://[fc00::1]",
            "http://[::ffff:127.0.0.1]", "http://224.0.0.1", "http://example.local",
        ]
        for url in urls:
            with self.subTest(url=url), self.assertRaises(ApiError):
                await validate_public_url(url)

    async def test_private_dns_and_mixed_answers_are_blocked(self):
        addresses = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 443, 0, 0)),
        ]
        loop = asyncio.get_running_loop()
        with patch.object(loop, "getaddrinfo", AsyncMock(return_value=addresses)):
            with self.assertRaises(ApiError) as result:
                await validate_public_url("https://example.com")
        self.assertEqual(result.exception.code, "DESTINATION_BLOCKED")

    async def test_public_ipv4_and_ipv6_are_allowed(self):
        await validate_public_url("https://93.184.216.34")
        await validate_public_url("https://[2606:4700:4700::1111]")

    async def test_dns_failure_is_readable(self):
        loop = asyncio.get_running_loop()
        with patch.object(loop, "getaddrinfo", AsyncMock(side_effect=OSError())):
            with self.assertRaises(ApiError) as result:
                await validate_public_url("https://unresolvable.example")
        self.assertEqual(result.exception.code, "DNS_FAILED")


class FakeStorage:
    def __init__(self):
        self.names = []
        self.failure = None

    def ensure_bucket(self):
        if self.failure == "health":
            raise ApiError(503, "STORAGE_UNAVAILABLE", "Screenshot storage is unavailable.")

    def upload(self, name, image, captured_at):
        if self.failure == "upload":
            raise ApiError(503, "UPLOAD_FAILED", "Could not save the screenshot.")
        self.names.append(name)
        return "http://localhost:9000/preview", "http://localhost:9000/download"


class ApiTestSetup(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.settings = Settings(_env_file=None, gemini_enabled=False)
        self.capture = AsyncMock()
        self.capture.capture.return_value = (b"png-data", "https://93.184.216.34/")
        self.storage = FakeStorage()
        self.app = create_app(self.settings, self.capture, self.storage)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()

    async def submit(self):
        return await self.client.post("/api/screenshots", json={"url": "https://93.184.216.34"})


class ApiTests(ApiTestSetup):
    async def test_success_without_gemini_and_unique_object_names(self):
        first = await self.submit()
        second = await self.submit()
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertNotEqual(first.json()["id"], second.json()["id"])
        self.assertNotEqual(self.storage.names[0], self.storage.names[1])
        self.assertTrue(self.storage.names[0].startswith("screenshots/"))
        self.assertEqual(first.json()["width"], 1440)
        self.assertEqual(first.json()["height"], 900)

    async def test_upload_failure_never_returns_success(self):
        self.storage.failure = "upload"
        response = await self.submit()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"]["code"], "UPLOAD_FAILED")
        self.assertNotIn("preview_url", response.json())

    async def test_storage_failure_and_health(self):
        self.storage.failure = "health"
        self.assertEqual((await self.client.get("/health")).status_code, 503)
        self.assertEqual((await self.submit()).status_code, 503)
        self.capture.capture.assert_not_awaited()
        self.storage.failure = None
        self.assertEqual((await self.client.get("/health")).json()["storage"], "reachable")

    async def test_bad_input_and_private_url(self):
        response = await self.client.post("/api/screenshots", json={"url": "http://127.0.0.1"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "DESTINATION_BLOCKED")
        response = await self.client.post("/api/screenshots", json={"url": 42})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "INVALID_REQUEST")

    async def test_capture_errors_release_capacity(self):
        for code, status in [("NAVIGATION_FAILED", 502), ("CAPTURE_TIMEOUT", 504), ("SCREENSHOT_FAILED", 502)]:
            self.capture.capture.side_effect = ApiError(status, code, "Capture failed.")
            response = await self.submit()
            self.assertEqual(response.status_code, status)
            self.assertEqual(response.json()["error"]["code"], code)
        self.capture.capture.side_effect = None
        self.assertEqual((await self.submit()).status_code, 201)

    async def test_capacity_busy_without_queue(self):
        started = asyncio.Event()
        finish = asyncio.Event()

        async def slow_capture(url):
            started.set()
            await finish.wait()
            return b"png-data", url

        self.capture.capture.side_effect = slow_capture
        first = asyncio.create_task(self.submit())
        await asyncio.wait_for(started.wait(), timeout=2)
        try:
            response = await self.submit()
            self.assertEqual(response.status_code, 429)
            self.assertEqual(response.headers["retry-after"], "3")
        finally:
            finish.set()
            await first

    async def test_cors_allows_only_configured_origin(self):
        allowed = await self.client.options("/api/screenshots", headers={
            "Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST",
        })
        denied = await self.client.options("/api/screenshots", headers={
            "Origin": "https://other.example", "Access-Control-Request-Method": "POST",
        })
        self.assertEqual(allowed.headers["access-control-allow-origin"], "http://localhost:3000")
        self.assertNotIn("access-control-allow-origin", denied.headers)


class StorageTests(unittest.TestCase):
    def test_sdk_upload_exception_is_sanitized(self):
        service = StorageService(Settings(_env_file=None))
        with patch.object(service.client, "put_object", side_effect=RuntimeError("private internal details")):
            with self.assertRaises(ApiError) as result:
                service.upload("screenshots/test.png", b"png", datetime.now())
        self.assertEqual(result.exception.code, "UPLOAD_FAILED")
        self.assertNotIn("private internal details", result.exception.message)

    @staticmethod
    def _timeout():
        return urllib3.exceptions.ReadTimeoutError(None, "/", "timed out")

    @staticmethod
    def _s3_error(code):
        return S3Error(None, code, "msg", "/", "req", "host")

    def test_ensure_bucket_rides_out_transient_stall(self):
        service = StorageService(Settings(_env_file=None))
        with patch("app.services.storage_service.time.sleep"), \
                patch.object(service.client, "bucket_exists", side_effect=[self._timeout(), True]) as exists, \
                patch.object(service.client, "get_bucket_policy", side_effect=self._s3_error("NoSuchBucketPolicy")):
            service.ensure_bucket()
        self.assertEqual(exists.call_count, 2)

    def test_ensure_bucket_gives_up_after_retry_window(self):
        service = StorageService(Settings(_env_file=None, storage_retry_seconds=3))
        clock = iter(range(0, 1000))
        with patch("app.services.storage_service.time.sleep"), \
                patch("app.services.storage_service.time.monotonic", side_effect=lambda: next(clock)), \
                patch.object(service.client, "bucket_exists", side_effect=self._timeout()) as exists:
            with self.assertRaises(ApiError) as result:
                service.ensure_bucket()
        self.assertEqual(result.exception.code, "STORAGE_UNAVAILABLE")
        self.assertLessEqual(exists.call_count, 4)
        self.assertGreaterEqual(exists.call_count, 2)

    def test_public_policy_is_not_retried(self):
        service = StorageService(Settings(_env_file=None))
        with patch("app.services.storage_service.time.sleep") as sleep, \
                patch.object(service.client, "bucket_exists", return_value=True), \
                patch.object(service.client, "get_bucket_policy", return_value="{}") as policy:
            with self.assertRaises(ApiError) as result:
                service.ensure_bucket()
        self.assertEqual(result.exception.message, "The screenshot bucket must have no public policy.")
        policy.assert_called_once()
        sleep.assert_not_called()

    def test_upload_rides_out_transient_stall(self):
        service = StorageService(Settings(_env_file=None))
        with patch("app.services.storage_service.time.sleep"), \
                patch.object(service.client, "put_object", side_effect=[self._timeout(), None]) as put, \
                patch.object(service.client, "presigned_get_object", return_value="http://localhost/x"):
            preview, download = service.upload("screenshots/test.png", b"png", datetime.now())
        self.assertEqual(put.call_count, 2)
        self.assertEqual((preview, download), ("http://localhost/x", "http://localhost/x"))


class AdApiTests(ApiTestSetup):
    async def test_ad_upload_failure_is_not_a_search_miss(self):
        search = SimpleNamespace(search=AsyncMock(return_value=({"status": "found"}, b"png")))
        app = create_app(self.settings, self.capture, self.storage, search)
        self.storage.failure = "upload"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/ad-screenshots", json={"url": "https://93.184.216.34", "publisher_id": "24", "slot_id": "167"})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["error"]["code"], "UPLOAD_FAILED")
        search.search.assert_awaited_once()

    async def test_ad_invalid_ids_are_rejected(self):
        response = await self.client.post("/api/ad-screenshots", json={"url": "https://93.184.216.34", "publisher_id": 24, "slot_id": "167"})
        self.assertEqual(response.status_code, 422)


class RecoveryApiTests(ApiTestSetup):
    async def test_removed_browser_experiments_have_no_routes(self):
        for route in ("/api/ad-screenshots/manual", "/api/chrome-searches/plan", "/api/chrome-searches/capture"):
            response = await self.client.post(route, json={})
            self.assertEqual(response.status_code, 404)




    async def test_disconnect_cancels_search_and_finishes_cleanup(self):
        from app.main import run_until_disconnect
        cleaned = asyncio.Event()

        async def operation():
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()

        request = SimpleNamespace(is_disconnected=AsyncMock(return_value=True))
        with self.assertRaises(ApiError) as result:
            await run_until_disconnect(request, operation())
        self.assertEqual(result.exception.code, "CLIENT_DISCONNECTED")
        self.assertTrue(cleaned.is_set())
