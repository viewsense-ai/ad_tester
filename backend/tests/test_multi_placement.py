import asyncio
import threading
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


class LiveSearch:
    """Fake shared search: publishes target 0 through on_found, then waits until released."""

    def __init__(self, body, release=None):
        self.slots = [target.slot_id for target in body.targets]
        self.on_found = None
        self.release = release or asyncio.Event()
        self.found = asyncio.Event()
        self.returned = asyncio.Event()

    async def run(self):
        self.on_found(0, found_result(self.slots[0]), png())
        self.found.set()
        await self.release.wait()
        self.returned.set()
        return self.outcomes()

    def outcomes(self):
        if self.returned.is_set():
            return [(found_result(slot), png()) for slot in self.slots]
        return [(found_result(self.slots[0]), png())] + [(missing_result(slot), None) for slot in self.slots[1:]]


def live_service(searches, release=None):
    def create(body):
        search = LiveSearch(body, release)
        searches.append(search)
        return search
    return SimpleNamespace(create=create)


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


    async def test_found_target_stored_once(self):
        searches = []
        release = asyncio.Event()
        self.build(live_service(searches, release))
        running = asyncio.create_task(self.capture_placements(two_targets(), self.request))
        await asyncio.wait_for(self.wait_for(lambda: searches and searches[0].found.is_set()), 5)
        await asyncio.wait_for(self.wait_for(lambda: len(self.storage.images) == 1), 5)
        release.set()
        outcomes = await asyncio.wait_for(running, 5)
        self.assertEqual([o["error"] for o in outcomes], [None, None])
        names = [o["objects"]["screenshot"] for o in outcomes]
        # Target 0 was stored live and not again at the end: one object each.
        self.assertEqual(len(self.storage.images), 2)
        self.assertEqual(sorted(self.storage.images), sorted(names))

    async def test_run_waits_for_pending_store(self):
        unblock = threading.Event()
        uploaded = []
        storage = MemoryStorage()

        def slow_upload(name, image, captured_at):
            unblock.wait(5)
            uploaded.append(name)
            return MemoryStorage.upload(storage, name, image, captured_at)

        storage.upload = slow_upload

        class ReleaseAfterRun(LiveSearch):
            async def run(self):
                self.on_found(0, found_result(self.slots[0]), png())
                # The upload is released only after run() has returned.
                asyncio.get_running_loop().call_later(0.2, unblock.set)
                return [(found_result(self.slots[0]), png()), (missing_result(self.slots[1]), None)]

        self.build(SimpleNamespace(create=lambda body: ReleaseAfterRun(body)), storage)
        outcomes = await asyncio.wait_for(self.capture_placements(two_targets(), self.request), 10)
        self.assertEqual(len(uploaded), 1)
        self.assertTrue(outcomes[0]["objects"])
        self.assertEqual(outcomes[0]["objects"]["screenshot"], uploaded[0])
        self.assertIsNone(outcomes[0]["error"])

    async def test_disconnect_keeps_live_completed_row(self):
        searches = []
        self.build(live_service(searches))
        running = asyncio.create_task(self.capture_placements(two_targets(), self.request))
        await asyncio.wait_for(self.wait_for(lambda: searches and searches[0].found.is_set()), 5)
        self.request.is_disconnected = AsyncMock(return_value=True)
        outcomes = await asyncio.wait_for(running, 15)
        self.assertIsNone(outcomes[0]["error"])
        self.assertTrue(outcomes[0]["objects"]["screenshot"])
        self.assertEqual(outcomes[0]["result"]["status"], "found")
        self.assertEqual(len(self.storage.images), 1)
        self.assertEqual(outcomes[1]["error"].code, "CLIENT_DISCONNECTED")

    async def test_caller_on_found_receives_stored_outcome(self):
        searches = []
        seen = []
        release = asyncio.Event()

        async def on_found(index, outcome):
            seen.append((index, outcome))
            raise RuntimeError("caller failure is contained")

        self.build(live_service(searches, release))
        running = asyncio.create_task(self.capture_placements(two_targets(), self.request, on_found=on_found))
        await asyncio.wait_for(self.wait_for(lambda: seen), 5)
        self.assertFalse(running.done())
        self.assertEqual(seen[0][0], 0)
        self.assertIsNone(seen[0][1]["error"])
        self.assertTrue(seen[0][1]["objects"]["screenshot"])
        release.set()
        outcomes = await asyncio.wait_for(running, 5)
        self.assertEqual(outcomes[0]["objects"], seen[0][1]["objects"])
        self.assertEqual(len(seen), 1)

    @staticmethod
    async def wait_for(condition):
        while not condition():
            await asyncio.sleep(0.01)


if __name__ == "__main__":
    unittest.main()
