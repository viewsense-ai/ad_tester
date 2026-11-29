"""Short-lived capabilities for the user-started Chrome extension fallback."""

import asyncio
import base64
from datetime import datetime, timedelta, timezone
import json
import math
import secrets
import struct
import time
from uuid import uuid4
import zlib
from urllib.parse import parse_qs, urlsplit

from fastapi import Request

from app.errors import ApiError
from app.schemas import AdScreenshotRequest, MultiPlacementRequest
from app.services.recording_service import normalize_recording, encode_screencast_frames
from app.services.page_discovery import homepage_url, rank_candidates, same_publisher
from app.services.navigation_assistant import ordered_candidates
from app.services.url_safety import validate_public_url
from app.services.access_detector import classify_document


def png_dimensions(data):
    if not data.startswith(b"\x89PNG\r\n\x1a\n") or len(data) < 45:
        raise ApiError(422, "INVALID_SCREENSHOT", "The extension must supply a complete PNG screenshot.")
    offset = 8
    width = height = None
    image_data = False
    while offset + 12 <= len(data):
        length = int.from_bytes(data[offset:offset + 4], "big")
        end = offset + 12 + length
        if end > len(data):
            break
        kind = data[offset + 4:offset + 8]
        payload = data[offset + 8:offset + 8 + length]
        crc = int.from_bytes(data[end - 4:end], "big")
        if zlib.crc32(kind + payload) & 0xffffffff != crc:
            break
        if offset == 8:
            if kind != b"IHDR" or length != 13:
                break
            width, height = struct.unpack(">II", payload[:8])
            if not 100 <= width <= 10000 or not 100 <= height <= 10000 or width * height > 24000000:
                break
        if kind == b"IDAT":
            image_data = True
        if kind == b"IEND" and length == 0 and end == len(data) and image_data:
            return width, height
        offset = end
    raise ApiError(422, "INVALID_SCREENSHOT", "The extension screenshot is incomplete or invalid.")


class ExtensionCaptures:
    store_wait_seconds = 120

    def __init__(self, settings, storage):
        self.settings = settings
        self.storage = storage
        self.jobs = {}

    def offer(self, result):
        fallback = result.get("browser_fallback") or {}
        if result.get("status") == "found" or not fallback.get("attempted"):
            return
        restricted = any((attempt.get("access") or {}).get("state") == "rate_limited"
                         for attempt in result.get("attempts", []))
        restricted = restricted or any(stage.get("reason_code") == "host_access_restriction"
                                      for stage in result.get("stage_summary", {}).values())
        if restricted:
            result["extension_unavailable_reason"] = "Extension search is unavailable while the publisher's host restriction stop applies."
            return
        self.prune()
        if self.live_jobs() >= 32:
            return
        request = AdScreenshotRequest(url=result["requested_url"], publisher_id=result["publisher_id"], slot_id=result["slot_id"])
        result["extension_retry"] = self.issue(request)

    def live_jobs(self):
        """Only searches that can still run count toward the cap; retained results do not."""
        now = time.monotonic()
        return sum(job["deadline"] > now and job["state"] != "completed" for job in self.jobs.values())

    def prune(self):
        now = time.monotonic()
        # An expired job that already holds a stored result stays readable (not authorizable) for the
        # spreadsheet batch lifetime, so a batch poll can still settle its found rows.
        self.jobs = {key: job for key, job in self.jobs.items() if job["deadline"] > now
                     or (now < job["deadline"] + 7200 and any(t["result"] is not None for t in job.get("targets", [])))}

    def issue(self, request):
        self.prune()
        if self.live_jobs() >= 32:
            raise ApiError(429, "CAPACITY_BUSY", "Too many extension searches are pending. Please try again later.")
        if isinstance(request, AdScreenshotRequest):
            request = MultiPlacementRequest.from_single(request)
        identifier, token = str(uuid4()), secrets.token_urlsafe(32)
        request = request.model_copy(update={"url": request.url.strip()})
        targets = [{"publisher_id": target.publisher_id, "slot_id": target.slot_id, "state": "pending",
                    "result": None, "object_name": None, "recording_object_name": None, "busy": False}
                   for target in request.targets]
        self.jobs[identifier] = {"token": token, "deadline": time.monotonic() + 1200,
            "request": request, "targets": targets, "state": "pending", "result": None,
            "message": "Ready for extension search.", "attempts": [], "busy": False}
        return {"id": identifier, "token": token}

    @staticmethod
    def target_result(job, index):
        targets = job.get("targets") or []
        return targets[index]["result"] if 0 <= index < len(targets) else None

    def authorize(self, identifier, request):
        job = self.jobs.get(identifier)
        bearer = request.headers.get("authorization", "")
        if not job or job["deadline"] <= time.monotonic() or not secrets.compare_digest(bearer, "Bearer " + job["token"]):
            raise ApiError(404, "EXTENSION_JOB_EXPIRED", "This extension search expired. Start a new extension search.")
        return job

    async def body(self, request, maximum=26000000):
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > maximum:
                raise ApiError(413, "EXTENSION_PAYLOAD_TOO_LARGE", "The extension result is too large.")
        try:
            value = json.loads(data)
            if not isinstance(value, dict):
                raise ValueError()
            return value
        except (ValueError, UnicodeError):
            raise ApiError(422, "INVALID_EXTENSION_RESULT", "The extension result is invalid.") from None

    async def validate_page(self, job, url):
        if not isinstance(url, str) or len(url) > 4096 or not same_publisher(url, job["request"].url):
            raise ApiError(400, "DESTINATION_BLOCKED", "Extension navigation must stay on the submitted publisher.")
        await validate_public_url(url)

    def register(self, app):
        @app.post("/api/extension-searches")
        async def create(body: AdScreenshotRequest):
            await validate_public_url(body.url.strip())
            await asyncio.to_thread(self.storage.ensure_bucket)
            return self.issue(body)

        @app.get("/api/extension-searches/{identifier}")
        async def status(identifier: str, request: Request):
            job = self.authorize(identifier, request)
            return {"state": job["state"], "message": job["message"], "result": job["result"],
                    "results": [target["result"] for target in job["targets"]]}

        @app.post("/api/extension-searches/{identifier}/start")
        async def start(identifier: str, request: Request):
            job = self.authorize(identifier, request)
            if job["state"] != "pending":
                raise ApiError(409, "EXTENSION_JOB_USED", "This extension search has already started.")
            job["state"] = "starting"
            try:
                await self.validate_page(job, job["request"].url)
            except Exception:
                job["state"] = "pending"
                raise
            job.update(state="running", started=time.monotonic(), message="Extension is searching in your Chrome session.")
            first = job["targets"][0]
            return {**job["request"].model_dump(exclude={"targets"}),
                    "publisher_id": first["publisher_id"], "slot_id": first["slot_id"],
                    "targets": [{"index": index, "publisher_id": target["publisher_id"], "slot_id": target["slot_id"]}
                                for index, target in enumerate(job["targets"])],
                    "homepage_url": homepage_url(job["request"].url),
                    "max_articles": self.settings.ad_max_articles, "max_categories": self.settings.ad_max_categories,
                    "max_scrolls": self.settings.ad_max_scroll_steps, "timeout_seconds": 180,
                    "capture_extension_seconds": 45, "ceiling_seconds": 330}

        @app.post("/api/extension-searches/{identifier}/check-url")
        async def check_url(identifier: str, request: Request):
            job = self.authorize(identifier, request)
            body = await self.body(request, 10000)
            await self.validate_page(job, body.get("url"))
            return {"allowed": True}

        @app.post("/api/extension-searches/{identifier}/access")
        async def access(identifier: str, request: Request):
            job = self.authorize(identifier, request)
            body = await self.body(request, 20000)
            await self.validate_page(job, body.get("url"))
            document = body.get("document")
            if not isinstance(document, dict):
                raise ApiError(422, "INVALID_EXTENSION_RESULT", "Invalid document observation.")
            observation = classify_document(document, body.get("status"),
                {"cf-mitigated": "challenge"} if body.get("challenge") else {}, body["url"])
            return {"allowed": observation.permits_inspection(), "state": observation.state,
                    "reason": observation.reason}

        @app.post("/api/extension-searches/{identifier}/plan")
        async def plan(identifier: str, request: Request):
            job = self.authorize(identifier, request)
            body = await self.body(request, 200000)
            links = body.get("links", [])
            if not isinstance(links, list) or len(links) > 300 or any(not isinstance(link, dict) for link in links):
                raise ApiError(422, "INVALID_EXTENSION_RESULT", "The discovered link list is invalid.")
            cleaned = [{"url": str(link.get("url", ""))[:4096], "text": str(link.get("text", ""))[:180],
                        **{key: bool(link.get(key)) for key in ("nav", "article", "headline", "card")}} for link in links]
            articles, categories = ordered_candidates(rank_candidates(cleaned, homepage_url(job["request"].url)))
            return {"articles": [item["url"] for item in articles[:self.settings.ad_max_articles]],
                    "categories": [item["url"] for item in categories[:self.settings.ad_max_categories]]}

        @app.post("/api/extension-searches/{identifier}/found")
        async def found(identifier: str, request: Request):
            job = self.authorize(identifier, request)
            if job["state"] != "running" or job["busy"]:
                raise ApiError(409, "EXTENSION_JOB_USED", "This extension search is not accepting another result.")
            body = await self.body(request)
            index = body.get("target_index")
            if type(index) is not int or not 0 <= index < len(job["targets"]):
                raise ApiError(422, "INVALID_EXTENSION_RESULT", "Unknown placement target.")
            target = job["targets"][index]
            # Re-checked after the body arrives: the job may have closed or the pair been stored meanwhile.
            if job["state"] != "running" or job["busy"] or target["state"] != "pending" or target["busy"]:
                raise ApiError(409, "EXTENSION_JOB_USED", "This placement already has a result.")
            target["busy"] = True
            try:
                await self.store_found(job, index, body)
            finally:
                target["busy"] = False
            return {"saved": True}

        @app.post("/api/extension-searches/{identifier}/finish")
        async def finish(identifier: str, request: Request):
            job = self.authorize(identifier, request)
            if job["state"] != "running" or job["busy"]:
                raise ApiError(409, "EXTENSION_JOB_USED", "This extension search is not accepting another result.")
            # Marking the job busy first makes any later /found return 409; then wait (bounded)
            # for saves already in flight, so a capture the extension stopped waiting for is kept.
            job["busy"] = True
            try:
                deadline = time.monotonic() + self.store_wait_seconds
                while any(target["busy"] for target in job["targets"]):
                    if time.monotonic() >= deadline:
                        raise ApiError(409, "EXTENSION_JOB_USED", "A placement capture is still being saved.")
                    await asyncio.sleep(0.05)
                body = await self.body(request)
                return await self.close(job, body)
            finally:
                job["busy"] = False

        @app.post("/api/extension-searches/{identifier}/progress")
        async def progress(identifier: str, request: Request):
            job = self.authorize(identifier, request)
            if job["state"] != "running" or not job["request"].capture_recording:
                raise ApiError(409, "EXTENSION_JOB_USED", "This search is not waiting for recording.")
            body = await self.body(request, 1000)
            messages = {"recording": "Recording automatically for eight seconds with gentle scrolling. Keep the publisher tab active."}
            if body.get("stage") not in messages:
                raise ApiError(422, "INVALID_EXTENSION_RESULT", "Unknown recording progress stage.")
            job["message"] = messages[body["stage"]]
            return {"ok": True}

    async def close(self, job, body):
        """Close the job. Every still-pending target gets the given outcome; a found-style body
        (extension 1.3.x) is first stored as target 0's capture."""
        status = body.get("status")
        if status not in ("found", "not_found", "blocked", "budget_exhausted", "incomplete"):
            raise ApiError(422, "INVALID_EXTENSION_RESULT", "Unknown extension outcome.")
        first = job["targets"][0]
        if status == "found" and first["state"] == "pending":
            await self.store_found(job, 0, body)
        outcome = "not_found" if status == "found" else status
        settled = []
        for target in job["targets"]:
            if target["state"] != "pending":
                continue
            result = await self.base_result(job, target, body, outcome)
            # A pair whose own page entry is incomplete (its capture or save failed) is incomplete
            # even when other pairs on that page ended the run as not_found.
            if outcome == "not_found" and any(attempt["outcome"] == "incomplete" for attempt in result["attempts"]):
                result["status"] = "incomplete"
            settled.append((target, result))
        for target, result in settled:
            target.update(state="failed", result=result)
        found = sum(target["state"] == "found" for target in job["targets"])
        if len(job["targets"]) == 1:
            message = first["result"]["summary"]
        else:
            message = f"Extension search finished: {found} of {len(job['targets'])} placements saved."
        job.update(state="completed", result=first["result"], message=message,
                   object_name=first["object_name"], recording_object_name=first["recording_object_name"])
        return {"saved": found > 0}

    async def base_result(self, job, target, body, status):
        request = job["request"]
        final_url = body.get("final_url") or homepage_url(request.url)
        await self.validate_page(job, final_url)
        result = {"status": status, "requested_url": request.url, "homepage_url": homepage_url(request.url),
            "publisher_id": target["publisher_id"], "slot_id": target["slot_id"], "final_url": final_url,
            "found_page_type": None, "captured_at": None, "screenshot": None, "evidence": None,
            "attempts": [], "warnings": [], "browser_mode": "chrome_extension",
            "summary": "Extension search ended without a verified screenshot."}
        attempts = body.get("attempts", [])
        if not isinstance(attempts, list):
            raise ApiError(422, "INVALID_EXTENSION_RESULT", "Invalid page attempts.")
        key = f"{target['publisher_id']}/{target['slot_id']}"
        for attempt in attempts[:6]:
            if not isinstance(attempt, dict):
                continue
            # The page-level outcome summarizes every pair searched there; this target's own
            # entry (when the extension sent one) is what its search details must show.
            targets = attempt.get("targets")
            own = targets.get(key) if isinstance(targets, dict) else None
            if isinstance(own, dict):
                attempt = {**attempt, "outcome": own.get("outcome", ""), "reason": own.get("reason", "")}
            result["attempts"].append({"url": str(attempt.get("url", ""))[:4096], "final_url": None,
                "page_type": attempt.get("page_type") if attempt.get("page_type") in ("home", "article", "category") else "home",
                "classification": "unknown", "visit_id": str(attempt.get("visit_id", ""))[:100],
                "outcome": str(attempt.get("outcome", ""))[:40], "reason": str(attempt.get("reason", ""))[:240],
                "duration_ms": max(0, min(180000, attempt.get("duration_ms", 0))) if isinstance(attempt.get("duration_ms", 0), (int, float)) else 0})
        return result

    async def store_found(self, job, index, body):
        """Verify one pair's evidence, upload its captures and mark that target found.
        On ApiError the target stays pending."""
        request = job["request"]
        target = job["targets"][index]
        result = await self.base_result(job, target, body, "found")
        evidence = body.get("evidence")
        if not isinstance(evidence, dict) or not isinstance(evidence.get("network"), dict):
            raise ApiError(422, "UNVERIFIED_EXTENSION_CAPTURE", "Missing extension evidence.")
        network = evidence["network"]
        try:
            url = urlsplit(network.get("url", ""))
            query = parse_qs(url.query)
            valid = (url.scheme == "https" and (url.hostname or "").endswith(".viewsense.ai")
                     and url.path.startswith("/api/v1/request/")
                     and query.get("pub_id", query.get("publisher_id")) == [target["publisher_id"]]
                     and query.get("slotid") == [target["slot_id"]]
                     and 200 <= network.get("status", 0) < 300
                     and not network.get("challenge")
                     and evidence.get("publisher_id") == target["publisher_id"] and evidence.get("slot_id") == target["slot_id"]
                     and evidence.get("identity_match") is True and evidence.get("rendered_element_verified") is True
                     and type(evidence.get("frame_id")) is int and evidence["frame_id"] >= 0
                     and evidence.get("frame_id") == network.get("frame_id")
                     and isinstance(evidence.get("document_id"), str) and 1 <= len(evidence["document_id"]) <= 100
                     and evidence.get("document_id") == network.get("document_id")
                     and isinstance(evidence.get("visit_id"), str) and 1 <= len(evidence["visit_id"]) <= 100
                     and evidence.get("visit_id") == network.get("visit_id"))
            valid = valid and evidence.get("association_method") in (
                "viewsense_v5_slot_registry", "viewsense_v5_claimed_wrapper_and_slot_badge", "exact_attributes_on_rendered_wrapper")
            box = evidence.get("bounding_box")
            valid = valid and isinstance(box, dict) and all(
                isinstance(box.get(key), (int, float)) and math.isfinite(box[key]) and box[key] >= 0
                for key in ("x", "y", "width", "height")) and box["width"] >= 8 and box["height"] >= 8
        except (TypeError, ValueError):
            valid = False
        if not valid:
            raise ApiError(422, "UNVERIFIED_EXTENSION_CAPTURE", "Exact placement, visible creative, and same-document successful request evidence are required.")
        captured_at = datetime.now(timezone.utc)
        result.update(found_page_type=body.get("page_type") if body.get("page_type") in ("home", "article", "category") else "home",
                      captured_at=captured_at.isoformat(), recording=None,
                      evidence={"identity_match": True, "viewsense_network_seen": True,
                          "rendered_element_verified": True, "source": "chrome_extension",
                          "association_method": evidence["association_method"], "bounding_box": box,
                          "visit_id": str(evidence["visit_id"])[:100], "frame_id": evidence["frame_id"],
                          "document_id": str(evidence["document_id"])[:100]})
        outputs, errors = [], []
        if request.capture_screenshot:
            try:
                image = base64.b64decode(body.get("image", "").removeprefix("data:image/png;base64,"), validate=True)
                if len(image) > 6000000:
                    raise ApiError(413, "EXTENSION_PAYLOAD_TOO_LARGE", "The screenshot is too large.")
                width, height = png_dimensions(image)
                outputs.append(("screenshot", image, "png", "image/png", {"width": width, "height": height}))
            except (ValueError, TypeError, AttributeError):
                errors.append(ApiError(422, "INVALID_SCREENSHOT", "The screenshot encoding is invalid."))
            except ApiError as error:
                errors.append(error)
        if request.capture_recording:
            try:
                if body.get("recording_error") and not body.get("recording") and not body.get("recording_frames"):
                    if body["recording_error"] == "target_verification":
                        message = "Recording was discarded because the verified target or active publisher tab changed."
                    elif body["recording_error"] in ("permission", "attach", "setup"):
                        message = "Chrome could not start automatic recording. Reload the extension with its debugger permission enabled and close DevTools on the publisher tab."
                    else:
                        message = "Chrome could not complete the requested recording. Keep the publisher tab active and try again."
                    raise ApiError(422, "RECORDING_NOT_COMPLETED", message)
                if body.get("recording_frames") is not None:
                    video, metadata = await asyncio.to_thread(encode_screencast_frames, body["recording_frames"])
                else:
                    # Existing WebM results remain readable during an extension update.
                    video = base64.b64decode(body.get("recording", "").removeprefix("data:video/webm;base64,"), validate=True)
                    if len(video) > 12000000:
                        raise ApiError(413, "EXTENSION_PAYLOAD_TOO_LARGE", "The recording is too large.")
                    video, metadata = await asyncio.to_thread(normalize_recording, video)
                distance = body.get("recording_scroll_distance")
                if isinstance(distance, (int, float)) and math.isfinite(distance) and abs(distance) <= 70:
                    metadata["scroll_distance_pixels"] = round(distance)
                    if distance == 0:
                        result["warnings"].append("Page boundaries or the ad position prevented safe scrolling; the recording kept the verified ad still.")
                outputs.append(("recording", video, "mp4", "video/mp4", metadata))
            except (ValueError, TypeError, AttributeError):
                errors.append(ApiError(422, "INVALID_RECORDING", "Automatic recording was not completed. Reload the extension and try again."))
            except ApiError as error:
                errors.append(error)
        await asyncio.to_thread(self.storage.ensure_bucket)
        names = {}
        for kind, content, extension, content_type, metadata in outputs:
            name = f"screenshots/{captured_at:%Y/%m/%d}/{uuid4()}.{extension}"
            try:
                if kind == "screenshot":
                    preview, download = await asyncio.to_thread(self.storage.upload, name, content, captured_at)
                else:
                    preview, download = await asyncio.to_thread(self.storage.upload_media, name, content, captured_at, content_type)
            except ApiError as error:
                errors.append(error)
                continue
            names["object_name" if kind == "screenshot" else "recording_object_name"] = name
            result[kind] = {**metadata, "preview_url": preview, "download_url": download,
                            "content_type": content_type, "size_bytes": len(content),
                            "expires_at": (captured_at + timedelta(seconds=self.settings.screenshot_url_expiry_seconds)).isoformat()}
        if not result.get("screenshot") and not result.get("recording"):
            raise errors[0]
        if errors:
            result["warnings"].extend(error.message for error in errors)
            result["warnings"].append("The other verified capture is available.")
        result["summary"] = "Extension verified the placement and saved its capture."
        target.update(state="found", result=result, **names)
        if index == 0:
            job.update(names)
        if len(job["targets"]) > 1:
            found = sum(item["state"] == "found" for item in job["targets"])
            job["message"] = f"Extension saved {found} of {len(job['targets'])} placements."
        return result
