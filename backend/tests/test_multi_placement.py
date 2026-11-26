import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from pydantic import ValidationError

from app.config import Settings
from app.errors import ApiError
from app.main import create_app
from app.schemas import AdScreenshotRequest, MultiPlacementRequest, PlacementTarget
from tests.test_extension_capture import png
from tests.test_spreadsheet_capture import MemoryStorage


class MultiPlacementRequestTests(unittest.TestCase):
    def test_targets_are_deduplicated_in_order(self):
        request = MultiPlacementRequest(
            url="https://example.com",
            targets=[
                PlacementTarget(publisher_id="24", slot_id="167"),
                PlacementTarget(publisher_id="24", slot_id="168"),
                PlacementTarget(publisher_id="24", slot_id="167"),
            ],
        )
        self.assertEqual(
            [(t.publisher_id, t.slot_id) for t in request.targets],
            [("24", "167"), ("24", "168")],
        )

    def test_rejects_non_digit_and_empty_targets(self):
        with self.assertRaises(ValidationError):
            PlacementTarget(publisher_id="24", slot_id="16a")
        with self.assertRaises(ValidationError):
            MultiPlacementRequest(url="https://example.com", targets=[])
        too_many = [
            PlacementTarget(publisher_id="24", slot_id=str(100 + i)) for i in range(41)
        ]
        with self.assertRaises(ValidationError):
            MultiPlacementRequest(url="https://example.com", targets=too_many)

    def test_from_single_keeps_options(self):
        single = AdScreenshotRequest(
            url="https://example.com",
            publisher_id="24",
            slot_id="167",
            capture_recording=True,
        )
        request = MultiPlacementRequest.from_single(single)
        self.assertEqual(len(request.targets), 1)
        self.assertEqual(
            (request.targets[0].publisher_id, request.targets[0].slot_id),
            ("24", "167"),
        )
        self.assertIs(request.capture_recording, True)


def found_result(slot):
    return {"status": "found", "publisher_id": "24", "slot_id": slot, "requested_url": "https://93.184.216.34/",
            "homepage_url": "https://93.184.216.34/", "attempts": [], "warnings": [],
            "evidence": {"identity_match": True}, "screenshot": None}


def missing_result(slot):
    return {**found_result(slot), "status": "not_found", "evidence": None}


class FailOnceStorage(MemoryStorage):
    def __init__(self):
        super().__init__()
        self.calls = 0

    def upload(self, name, image, captured_at):
        self.calls += 1
        if self.calls == 1:
            raise ApiError(503, "UPLOAD_FAILED", "Storage is unavailable.")
        return super().upload(name, image, captured_at)


def two_targets():
    return MultiPlacementRequest(
        url="https://93.184.216.34/",
        targets=[PlacementTarget(publisher_id="24", slot_id="167"), PlacementTarget(publisher_id="24", slot_id="168")],
    )


class CapturePlacementsTests(unittest.IsolatedAsyncioTestCase):
    def build(self, search_service, storage=None):
        self.storage = storage or MemoryStorage()
        app = create_app(Settings(_env_file=None, gemini_enabled=False), AsyncMock(), self.storage, search_service,
                         SimpleNamespace(extract=AsyncMock()))
        self.capture_placements = app.state.capture_placements
        self.request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
        return app

    async def test_each_found_target_stored_separately(self):
        service = SimpleNamespace(search_many=AsyncMock(return_value=[(found_result("167"), png()), (found_result("168"), png())]))
        self.build(service)
        outcomes = await self.capture_placements(two_targets(), self.request)
        self.assertEqual([o["error"] for o in outcomes], [None, None])
        self.assertEqual(len(self.storage.images), 2)
        names = [o["objects"]["screenshot"] for o in outcomes]
        self.assertNotEqual(names[0], names[1])
        self.assertTrue(all(name.endswith(".png") for name in names))

    async def test_upload_failure_affects_one_target(self):
        service = SimpleNamespace(search_many=AsyncMock(return_value=[(found_result("167"), png()), (found_result("168"), png())]))
        self.build(service, FailOnceStorage())
        outcomes = await self.capture_placements(two_targets(), self.request)
        self.assertEqual(outcomes[0]["error"].code, "UPLOAD_FAILED")
        self.assertIsNone(outcomes[1]["error"])
        self.assertEqual(outcomes[1]["result"]["screenshot"]["preview_url"], "http://localhost:9000/preview")
        self.assertEqual(len(self.storage.images), 1)

    async def test_single_endpoint_response_unchanged(self):
        service = SimpleNamespace(search=AsyncMock(return_value=(found_result("167"), png())))
        app = self.build(service)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/ad-screenshots", json={
                "url": "https://93.184.216.34/", "publisher_id": "24", "slot_id": "167"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "found")
        self.assertTrue(body["screenshot"]["preview_url"])
        self.assertNotIn("targets", body)

    async def test_disconnect_stores_found_then_marks_rest(self):
        class Search:
            def __init__(self):
                self.release = asyncio.Event()

            async def run(self):
                await self.release.wait()

            def outcomes(self):
                return [(found_result("167"), png()), (missing_result("168"), None)]

        search = Search()
        service = SimpleNamespace(create=lambda body: search)
        self.build(service)
        self.request.is_disconnected = AsyncMock(return_value=True)
        outcomes = await self.capture_placements(two_targets(), self.request)
        self.assertIsNone(outcomes[0]["error"])
        self.assertEqual(outcomes[0]["result"]["status"], "found")
        self.assertEqual(len(self.storage.images), 1)
        self.assertEqual(outcomes[1]["error"].code, "CLIENT_DISCONNECTED")


if __name__ == "__main__":
    unittest.main()
