import base64
import json
from pathlib import Path
import struct
import unittest
from unittest.mock import AsyncMock, patch
import zlib

import httpx

from app.config import Settings
from app.main import create_app
from app.services.extension_capture import ExtensionCaptures, png_dimensions
from tests.test_api import FakeStorage


def png():
    def chunk(kind, payload):
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 320, 200, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress((b"\0" + b"\xff\0\0" * 320) * 200)) + chunk(b"IEND", b""))


def failed_result():
    return {"status": "blocked", "requested_url": "https://93.184.216.34/", "publisher_id": "3", "slot_id": "213",
            "browser_fallback": {"attempted": True}, "attempts": [], "warnings": []}


class ExtensionCaptureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.settings = Settings(_env_file=None, gemini_enabled=False)
        self.storage = FakeStorage()
        self.jobs = ExtensionCaptures(self.settings, self.storage)
        self.app = create_app(self.settings, AsyncMock(), self.storage)
        # A dedicated route store lets tests issue capabilities without performing browser searches.
        from fastapi import FastAPI
        self.route_app = FastAPI()
        self.jobs.register(self.route_app)
        from fastapi.responses import JSONResponse
        from app.errors import ApiError

        @self.route_app.exception_handler(ApiError)
        async def handler(request, error):
            return JSONResponse(status_code=error.status, content={"error": {"code": error.code}})

        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.route_app), base_url="http://fixture")
        self.original = failed_result()
        self.jobs.offer(self.original)
        self.ticket = self.original["extension_retry"]
        self.path = "/api/extension-searches/" + self.ticket["id"]
        self.headers = {"Authorization": "Bearer " + self.ticket["token"]}

    async def asyncTearDown(self):
        await self.client.aclose()

    async def start(self):
        response = await self.client.post(self.path + "/start", headers=self.headers)
        self.assertEqual(response.status_code, 200)

    def capture(self):
        return {"status": "found", "final_url": self.original["requested_url"], "page_type": "home",
            "image": "data:image/png;base64," + base64.b64encode(png()).decode(),
            "evidence": {"identity_match": True, "rendered_element_verified": True,
                "publisher_id": "3", "slot_id": "213", "frame_id": 7, "document_id": "current-document",
                "visit_id": "current-visit", "association_method": "viewsense_v5_slot_registry",
                "bounding_box": {"x": 0, "y": 0, "width": 100, "height": 80},
                "network": {"url": "https://delivery.viewsense.ai/api/v1/request/?pub_id=3&slotid=213",
                    "status": 200, "frame_id": 7, "document_id": "current-document", "visit_id": "current-visit"}}}

    def test_offer_requires_both_browser_passes_to_fail(self):
        for changes in ({"status": "found"}, {"browser_fallback": {"attempted": False}}):
            result = {**failed_result(), **changes}
            self.jobs.offer(result)
            self.assertNotIn("extension_retry", result)

    def test_rate_limit_and_host_stop_do_not_offer_extra_navigation(self):
        for changes in ({"attempts": [{"access": {"state": "rate_limited"}}]},
                        {"stage_summary": {"category": {"reason_code": "host_access_restriction"}}}):
            result = {**failed_result(), **changes}
            self.jobs.offer(result)
            self.assertNotIn("extension_retry", result)
            self.assertIn("extension_unavailable_reason", result)

    async def test_capability_required_and_single_use(self):
        self.assertEqual((await self.client.get(self.path)).status_code, 404)
        await self.start()
        self.assertEqual((await self.client.post(self.path + "/start", headers=self.headers)).status_code, 409)

    async def test_cap_counts_only_live_searches(self):
        import time
        from app.errors import ApiError
        from app.schemas import AdScreenshotRequest
        request = AdScreenshotRequest(url="https://93.184.216.34/", publisher_id="5", slot_id="34")
        issued = [self.jobs.issue(request)["id"] for _ in range(32 - self.jobs.live_jobs())]
        with self.assertRaises(ApiError) as caught:
            self.jobs.issue(request)
        self.assertEqual(caught.exception.status, 429)
        for index, identifier in enumerate(issued):
            job = self.jobs.jobs[identifier]
            job["targets"][0]["result"] = {"status": "found"}
            if index % 2:
                job["state"] = "completed"
            else:
                job["deadline"] = time.monotonic() - 1
        self.assertGreaterEqual(len(self.jobs.jobs), 32)
        response = await self.client.post("/api/extension-searches", json={
            "url": "https://93.184.216.34/", "publisher_id": "5", "slot_id": "34"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(all(identifier in self.jobs.jobs for identifier in issued))

    async def test_direct_extension_search_needs_no_previous_browser_failure(self):
        response = await self.client.post("/api/extension-searches", json={
            "url": "https://93.184.216.34/", "publisher_id": "5", "slot_id": "34"})
        self.assertEqual(response.status_code, 200)
        ticket = response.json()
        start = await self.client.post("/api/extension-searches/" + ticket["id"] + "/start",
                                       headers={"Authorization": "Bearer " + ticket["token"]})
        self.assertEqual(start.status_code, 200)
        self.assertEqual(start.json()["publisher_id"], "5")
        self.assertEqual(start.json()["slot_id"], "34")

    async def test_direct_extension_still_rejects_private_destinations(self):
        response = await self.client.post("/api/extension-searches", json={
            "url": "http://127.0.0.1/", "publisher_id": "5", "slot_id": "34"})
        self.assertEqual(response.status_code, 400)

    async def test_expired_ticket_is_rejected(self):
        self.jobs.jobs[self.ticket["id"]]["deadline"] = 0
        self.assertEqual((await self.client.get(self.path, headers=self.headers)).status_code, 404)

    async def test_private_or_other_publisher_destination_rejected(self):
        await self.start()
        for url in ("http://127.0.0.1/", "https://example.com/", "file:///C:/Windows/"):
            response = await self.client.post(self.path + "/check-url", headers=self.headers, json={"url": url})
            self.assertEqual(response.status_code, 400)

    async def test_exact_same_document_capture_saved_once_with_actual_dimensions(self):
        await self.start()
        body = self.capture()
        response = await self.client.post(self.path + "/finish", headers=self.headers, json=body)
        self.assertEqual(response.status_code, 200)
        result = (await self.client.get(self.path, headers=self.headers)).json()["result"]
        self.assertEqual(result["screenshot"]["width"], 320)
        self.assertEqual(result["screenshot"]["height"], 200)
        self.assertEqual(result["evidence"]["source"], "chrome_extension")
        self.assertEqual(len(self.storage.names), 1)
        self.assertEqual((await self.client.post(self.path + "/finish", headers=self.headers, json=body)).status_code, 409)

    async def test_wrong_ids_failed_request_or_old_frame_document_cannot_verify(self):
        await self.start()
        for field, value in (("slot_id", "214"), ("frame_id", 0), ("document_id", "old-homepage"), ("visit_id", "old-visit")):
            body = self.capture()
            body["evidence"][field] = value
            self.assertEqual((await self.client.post(self.path + "/finish", headers=self.headers, json=body)).status_code, 422)
        for status in (403, 429, 500):
            body = self.capture()
            body["evidence"]["network"]["status"] = status
            self.assertEqual((await self.client.post(self.path + "/finish", headers=self.headers, json=body)).status_code, 422)
        self.assertFalse(self.storage.names)

    async def test_invalid_png_cannot_be_saved(self):
        await self.start()
        body = self.capture()
        body["image"] = base64.b64encode(b"not-a-screenshot").decode()
        self.assertEqual((await self.client.post(self.path + "/finish", headers=self.headers, json=body)).status_code, 422)
        self.assertFalse(self.storage.names)

    async def test_bad_video_does_not_discard_verified_screenshot(self):
        self.jobs.jobs[self.ticket["id"]]["request"].capture_recording = True
        await self.start()
        body = {**self.capture(), "recording": base64.b64encode(b"not-a-video").decode()}
        response = await self.client.post(self.path + "/finish", headers=self.headers, json=body)
        self.assertEqual(response.status_code, 200)
        result = (await self.client.get(self.path, headers=self.headers)).json()["result"]
        self.assertIsNotNone(result["screenshot"])
        self.assertIsNone(result["recording"])
        self.assertTrue(result["warnings"])

    async def test_recording_only_cannot_be_satisfied_by_a_png(self):
        placement = self.jobs.jobs[self.ticket["id"]]["request"]
        placement.capture_screenshot = False
        placement.capture_recording = True
        await self.start()
        response = await self.client.post(self.path + "/finish", headers=self.headers, json=self.capture())
        self.assertEqual(response.status_code, 422)
        self.assertFalse(self.storage.names)

    async def test_challenge_403_is_classified_before_generic_denial(self):
        await self.start()
        response = await self.client.post(self.path + "/access", headers=self.headers, json={
            "url": self.original["requested_url"], "document": {"title": "Just a moment", "text": "Checking your browser"},
            "status": 403, "challenge": True})
        self.assertEqual(response.json()["state"], "challenge")
        self.assertFalse(response.json()["allowed"])

    async def test_plan_retains_article_then_category_candidate_groups(self):
        await self.start()
        response = await self.client.post(self.path + "/plan", headers=self.headers, json={"links": [
            {"url": self.original["requested_url"] + "article", "text": "A news headline", "article": True},
            {"url": self.original["requested_url"] + "section", "text": "Section", "nav": True},
            {"url": "http://127.0.0.1/private", "text": "Private", "nav": True}]})
        self.assertEqual(response.json()["articles"], [self.original["requested_url"] + "article"])
        self.assertEqual(response.json()["categories"], [self.original["requested_url"] + "section"])

    def issue_pair(self):
        from app.schemas import MultiPlacementRequest, PlacementTarget
        ticket = self.jobs.issue(MultiPlacementRequest(url=self.original["requested_url"], targets=[
            PlacementTarget(publisher_id="3", slot_id="213"), PlacementTarget(publisher_id="3", slot_id="214")]))
        return "/api/extension-searches/" + ticket["id"], {"Authorization": "Bearer " + ticket["token"]}, ticket

    def found(self, index, slot_id):
        body = self.capture()
        body["target_index"] = index
        body["evidence"]["slot_id"] = slot_id
        body["evidence"]["network"]["url"] = "https://delivery.viewsense.ai/api/v1/request/?pub_id=3&slotid=" + slot_id
        return body

    async def test_found_stores_one_pair_while_running(self):
        path, headers, _ = self.issue_pair()
        self.assertEqual((await self.client.post(path + "/start", headers=headers)).status_code, 200)
        response = await self.client.post(path + "/found", headers=headers, json=self.found(1, "214"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"saved": True})
        status = (await self.client.get(path, headers=headers)).json()
        self.assertEqual(status["state"], "running")
        self.assertIsNone(status["results"][0])
        self.assertEqual(status["results"][1]["status"], "found")
        self.assertEqual(status["results"][1]["slot_id"], "214")
        self.assertIsNotNone(status["results"][1]["screenshot"])

    async def test_found_rejects_evidence_for_another_pair(self):
        path, headers, ticket = self.issue_pair()
        await self.client.post(path + "/start", headers=headers)
        response = await self.client.post(path + "/found", headers=headers, json=self.found(0, "214"))
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["error"]["code"], "UNVERIFIED_EXTENSION_CAPTURE")
        self.assertEqual(self.jobs.jobs[ticket["id"]]["targets"][0]["state"], "pending")
        self.assertFalse(self.storage.names)
        self.assertEqual((await self.client.post(path + "/found", headers=headers, json=self.found(0, "213"))).status_code, 200)

    async def test_found_after_finish_or_twice_is_409(self):
        path, headers, _ = self.issue_pair()
        await self.client.post(path + "/start", headers=headers)
        self.assertEqual((await self.client.post(path + "/found", headers=headers, json=self.found(0, "213"))).status_code, 200)
        self.assertEqual((await self.client.post(path + "/found", headers=headers, json=self.found(0, "213"))).status_code, 409)
        for index in (-1, 2, "1", None):
            body = self.found(1, "214")
            body["target_index"] = index
            self.assertEqual((await self.client.post(path + "/found", headers=headers, json=body)).status_code, 422)
        finish = await self.client.post(path + "/finish", headers=headers, json={"status": "not_found", "attempts": []})
        self.assertEqual(finish.status_code, 200)
        self.assertEqual((await self.client.post(path + "/found", headers=headers, json=self.found(1, "214"))).status_code, 409)
        self.assertEqual(len(self.storage.names), 1)

    async def test_finish_settles_pending_targets(self):
        path, headers, ticket = self.issue_pair()
        await self.client.post(path + "/start", headers=headers)
        await self.client.post(path + "/found", headers=headers, json=self.found(0, "213"))
        finish = await self.client.post(path + "/finish", headers=headers, json={"status": "not_found", "attempts": []})
        self.assertEqual(finish.status_code, 200)
        status = (await self.client.get(path, headers=headers)).json()
        self.assertEqual(status["state"], "completed")
        self.assertEqual(status["results"][0]["status"], "found")
        self.assertEqual(status["results"][1]["status"], "not_found")
        self.assertEqual(status["results"][1]["slot_id"], "214")
        self.assertEqual(status["result"]["status"], "found")
        job = self.jobs.jobs[ticket["id"]]
        self.assertEqual(self.jobs.target_result(job, 1)["status"], "not_found")
        self.assertEqual([target["state"] for target in job["targets"]], ["found", "failed"])
        self.assertTrue(job["targets"][0]["object_name"])
        self.assertEqual(job["object_name"], job["targets"][0]["object_name"])

    async def test_finish_uses_each_pairs_own_page_outcome(self):
        path, headers, ticket = self.issue_pair()
        await self.client.post(path + "/start", headers=headers)
        await self.client.post(path + "/found", headers=headers, json=self.found(0, "213"))
        attempts = [{"url": self.original["requested_url"], "page_type": "home", "outcome": "found",
                     "reason": "Captured 1 of 2 placements searched on this page.", "duration_ms": 5,
                     "targets": {"3/213": {"outcome": "found", "reason": "Captured."},
                                 "3/214": {"outcome": "not_found", "reason": "Slot 214 never rendered."}}}]
        finish = await self.client.post(path + "/finish", headers=headers, json={"status": "not_found", "attempts": attempts})
        self.assertEqual(finish.status_code, 200)
        job = self.jobs.jobs[ticket["id"]]
        self.assertEqual(job["targets"][0]["state"], "found")
        second = job["targets"][1]["result"]
        self.assertEqual(second["status"], "not_found")
        self.assertEqual(second["attempts"][0]["outcome"], "not_found")
        self.assertEqual(second["attempts"][0]["reason"], "Slot 214 never rendered.")

    async def test_finish_marks_pair_incomplete_from_its_own_entries(self):
        path, headers, ticket = self.issue_pair()
        await self.client.post(path + "/start", headers=headers)
        attempts = [{"url": self.original["requested_url"], "page_type": "home", "outcome": "not_found",
                     "reason": "x", "duration_ms": 5,
                     "targets": {"3/213": {"outcome": "not_found", "reason": "Not seen."},
                                 "3/214": {"outcome": "incomplete", "reason": "Capture failed."}}}]
        await self.client.post(path + "/finish", headers=headers, json={"status": "not_found", "attempts": attempts})
        job = self.jobs.jobs[ticket["id"]]
        self.assertEqual(job["targets"][0]["result"]["status"], "not_found")
        self.assertEqual(job["targets"][1]["result"]["status"], "incomplete")
        self.assertEqual(job["targets"][1]["result"]["attempts"][0]["reason"], "Capture failed.")

    async def test_finish_waits_for_in_flight_found(self):
        import asyncio
        import threading
        path, headers, ticket = self.issue_pair()
        await self.client.post(path + "/start", headers=headers)
        entered, release = threading.Event(), threading.Event()
        upload = self.storage.upload

        def blocked_upload(*args):
            entered.set()
            release.wait(10)
            return upload(*args)
        self.storage.upload = blocked_upload
        found = asyncio.create_task(self.client.post(path + "/found", headers=headers, json=self.found(0, "213")))
        while not entered.is_set():
            await asyncio.sleep(0.01)
        finish = asyncio.create_task(self.client.post(path + "/finish", headers=headers,
                                                      json={"status": "not_found", "attempts": []}))
        await asyncio.sleep(0.1)
        self.assertFalse(finish.done())
        late = await self.client.post(path + "/found", headers=headers, json=self.found(1, "214"))
        self.assertEqual(late.status_code, 409)
        release.set()
        self.assertEqual((await found).status_code, 200)
        self.assertEqual((await finish).status_code, 200)
        job = self.jobs.jobs[ticket["id"]]
        self.assertEqual(job["state"], "completed")
        self.assertEqual([target["state"] for target in job["targets"]], ["found", "failed"])
        self.assertEqual(job["targets"][0]["object_name"], self.storage.names[0])
        self.assertEqual(job["targets"][1]["result"]["status"], "not_found")
        self.assertEqual(len(self.storage.names), 1)

    async def test_finish_still_409_when_store_outlasts_wait(self):
        path, headers, ticket = self.issue_pair()
        await self.client.post(path + "/start", headers=headers)
        self.jobs.store_wait_seconds = 0.05
        self.jobs.jobs[ticket["id"]]["targets"][0]["busy"] = True
        finish = await self.client.post(path + "/finish", headers=headers, json={"status": "not_found", "attempts": []})
        self.assertEqual(finish.status_code, 409)
        job = self.jobs.jobs[ticket["id"]]
        self.assertEqual(job["state"], "running")
        self.assertFalse(job["busy"])

    async def test_legacy_found_finish_still_works_single_target(self):
        await self.start()
        self.assertEqual((await self.client.post(self.path + "/finish", headers=self.headers, json=self.capture())).json(),
                         {"saved": True})
        status = (await self.client.get(self.path, headers=self.headers)).json()
        self.assertEqual(status["state"], "completed")
        self.assertEqual(status["result"]["status"], "found")
        self.assertEqual(status["results"][0]["status"], "found")
        self.assertTrue(self.jobs.jobs[self.ticket["id"]]["object_name"])

    async def test_start_lists_targets_and_limits(self):
        path, headers, _ = self.issue_pair()
        start = (await self.client.post(path + "/start", headers=headers)).json()
        self.assertEqual(start["targets"], [{"index": 0, "publisher_id": "3", "slot_id": "213"},
                                            {"index": 1, "publisher_id": "3", "slot_id": "214"}])
        self.assertEqual(start["capture_extension_seconds"], 45)
        self.assertEqual(start["ceiling_seconds"], 330)
        self.assertEqual((start["publisher_id"], start["slot_id"]), ("3", "213"))
        self.assertEqual(start["url"], self.original["requested_url"])
        self.assertEqual(start["timeout_seconds"], 180)

    def test_bundle_matches_current_detector_and_manifest_is_generic(self):
        root = Path(__file__).resolve().parents[2]
        bundle = (root / "extension/viewsense-capture/inspector.bundle.js").read_text(encoding="utf-8")
        from app.services.viewsense_detector import CANDIDATES, STATE
        for source in (CANDIDATES, STATE):
            self.assertIn(source.replace("/* eslint-disable @typescript-eslint/no-unused-expressions */", ""), bundle)
        manifest = json.loads((root / "extension/viewsense-capture/manifest.json").read_text())
        self.assertEqual(manifest["incognito"], "not_allowed")
        self.assertIn("debugger", manifest["permissions"])
        self.assertNotIn("tabCapture", manifest["permissions"])
        self.assertNotIn("offscreen", manifest["permissions"])
        self.assertEqual(png_dimensions(png()), (320, 200))
