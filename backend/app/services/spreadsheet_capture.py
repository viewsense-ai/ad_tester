"""Sequential spreadsheet searches using the existing capture implementations."""

import asyncio
import secrets
import tempfile
import time
from uuid import uuid4
from zipfile import ZIP_STORED, ZipFile

from fastapi import Request
from fastapi.responses import Response, StreamingResponse
from typing import Literal

from app.errors import ApiError
from app.schemas import AdScreenshotRequest, CaptureOptions, MultiPlacementRequest, PlacementTarget
from app.services.url_safety import validate_public_url
from app.services.workbook_reader import MAX_UPLOAD


class BatchMethod(CaptureOptions):
    method: Literal["playwright", "extension"]


class SpreadsheetCaptures:
    def __init__(self, extractor, storage, extension, capture, capture_many=None):
        self.extractor = extractor
        self.storage = storage
        self.extension = extension
        self.capture = capture
        self.capture_many = capture_many
        self.jobs = {}
        self.extracting = False

    def authorize(self, identifier, request):
        job = self.jobs.get(identifier)
        if (not job or job["deadline"] <= time.monotonic()
                or not secrets.compare_digest(request.headers.get("authorization", ""), "Bearer " + job["token"])):
            raise ApiError(404, "BATCH_EXPIRED", "This batch expired. Upload the spreadsheet again.")
        return job

    def finish(self, item, result, object_name):
        names = object_name if isinstance(object_name, dict) else {"screenshot": object_name}
        item.update(state="completed", result=result, object_name=names.get("screenshot"), recording_object_name=names.get("recording"),
                    message=result.get("summary") or result["status"].replace("_", " ").capitalize())

    def synchronize(self, job):
        for item in job["items"]:
            if item["state"] != "running" or not item.get("extension_job"):
                continue
            extension = self.extension.jobs.get(item["extension_job"])
            index = item.get("extension_target", 0)
            target = (extension or {}).get("targets", [])[index:index + 1]
            result = self.extension.target_result(extension, index) if extension else None
            if result is not None:
                self.finish(item, result, {"screenshot": target[0].get("object_name"), "recording": target[0].get("recording_object_name")})
            elif not extension or extension["deadline"] <= time.monotonic():
                item.update(state="failed", message="The extension search expired without a result.")
            else:
                item["message"] = extension["message"]

        # Honor evidenced host-wide stops; a single missing placement does not stop the batch.
        for finished in job["items"]:
            result = finished.get("result") or {}
            limited = (result.get("access") or {}).get("state") == "rate_limited"
            limited = limited or any((attempt.get("access") or {}).get("state") == "rate_limited"
                                     for attempt in result.get("attempts", []))
            limited = limited or any(stage.get("reason_code") == "host_access_restriction"
                                     for stage in result.get("stage_summary", {}).values())
            if limited:
                for item in job["items"]:
                    if item["state"] == "pending" and item["url"] == finished["url"]:
                        item.update(state="skipped", message="Stopped due to an evidenced publisher-wide access restriction.")

    def view(self, job):
        self.synchronize(job)
        return {"filename": job["filename"], "items": [
            {key: value for key, value in item.items() if key not in ("object_name", "recording_object_name", "extension_job", "extension_target")}
            for item in job["items"]
        ]}

    def item(self, job, index):
        if index < 0 or index >= len(job["items"]):
            raise ApiError(404, "BATCH_ITEM_NOT_FOUND", "This placement does not exist in the batch.")
        return job["items"][index]

    def archive(self, items):
        output = tempfile.SpooledTemporaryFile(max_size=8_000_000, mode="w+b")
        total = 0
        try:
            with ZipFile(output, "w", compression=ZIP_STORED) as archive:
                for item in items:
                    for kind, key, extension in (("screenshot", "object_name", "png"), ("recording", "recording_object_name", "mp4")):
                        if not item.get(key):
                            continue
                        content = self.storage.read_image(item[key])
                        total += len(content)
                        if total > 160_000_000:
                            raise ApiError(413, "ZIP_TOO_LARGE", "Download these captures individually; this archive exceeds 160 MB.")
                        archive.writestr(self.image_name(item, extension), content)
            output.seek(0)
            return output
        except BaseException:
            output.close()
            raise

    @staticmethod
    def image_name(item, extension="png"):
        return f"{item['index'] + 1:02d}-publisher-{item['publisher_id']}-slot-{item['slot_id']}.{extension}"

    def register(self, app):
        @app.post("/api/spreadsheet-searches")
        async def upload(request: Request, filename: str = "placements.xlsx"):
            if self.extracting:
                raise ApiError(429, "CAPACITY_BUSY", "A spreadsheet is already being extracted. Retry shortly.")
            self.jobs = {key: job for key, job in self.jobs.items() if job["deadline"] > time.monotonic()}
            if len(self.jobs) >= 16:
                raise ApiError(429, "CAPACITY_BUSY", "Too many active spreadsheet batches. Try again after they expire.")
            filename = filename.replace("\\", "/").rsplit("/", 1)[-1][:150]
            self.extracting = True
            try:
                data = bytearray()
                async for chunk in request.stream():
                    if len(data) + len(chunk) > MAX_UPLOAD:
                        raise ApiError(413, "WORKBOOK_TOO_LARGE", "Choose an .xlsx workbook up to 5 MB.")
                    data.extend(chunk)
                placements = await self.extractor.extract(bytes(data), filename)
                identifier, token = str(uuid4()), secrets.token_urlsafe(32)
                job = {"token": token, "deadline": time.monotonic() + 7200, "filename": filename,
                       "items": [{**placement, "index": index, "state": "pending", "result": None,
                                  "message": "Ready to search.", "object_name": None}
                                 for index, placement in enumerate(placements)]}
                self.jobs[identifier] = job
                return {"id": identifier, "token": token, **self.view(job)}
            finally:
                self.extracting = False

        @app.get("/api/spreadsheet-searches/{identifier}")
        async def status(identifier: str, request: Request):
            return self.view(self.authorize(identifier, request))

        @app.post("/api/spreadsheet-searches/{identifier}/items/{index}/run")
        async def run(identifier: str, index: int, body: BatchMethod, request: Request):
            job = self.authorize(identifier, request)
            self.synchronize(job)
            item = self.item(job, index)
            if item["state"] != "pending" or any(row["state"] == "running" for row in job["items"]):
                raise ApiError(409, "BATCH_ITEM_BUSY", "Search pending placements one at a time.")
            job["deadline"] = time.monotonic() + 7200
            if body.method == "extension" or (body.method == "playwright" and self.capture_many):
                # One shared search per website: every pending row for this URL runs together.
                group = [row for row in job["items"] if row is item or (row["state"] == "pending" and row["url"] == item["url"])]
            else:
                group = [item]
            for row in group:
                row.update(state="running", method=body.method, message="Searching homepage, articles, then categories...")
            try:
                if body.method == "extension":
                    pairs = list(dict.fromkeys((row["publisher_id"], row["slot_id"]) for row in group))
                    placement = MultiPlacementRequest(
                        url=item["url"], targets=[PlacementTarget(publisher_id=p, slot_id=s) for p, s in pairs],
                        capture_screenshot=body.capture_screenshot, capture_recording=body.capture_recording)
                    await validate_public_url(placement.url)
                    await asyncio.to_thread(self.storage.ensure_bucket)
                    ticket = self.extension.issue(placement)
                    for row in group:
                        row.update(extension_job=ticket["id"], extension_target=pairs.index((row["publisher_id"], row["slot_id"])))
                    return {"batch": self.view(job), "extension_ticket": ticket}
                if len(group) == 1 and not self.capture_many:
                    placement = AdScreenshotRequest(url=item["url"], publisher_id=item["publisher_id"], slot_id=item["slot_id"],
                                                   capture_screenshot=body.capture_screenshot, capture_recording=body.capture_recording)
                    result, name = await self.capture(placement, request)
                    self.finish(item, result, name)
                else:
                    pairs = list(dict.fromkeys((row["publisher_id"], row["slot_id"]) for row in group))

                    def settle(row, outcome):
                        if outcome is None:
                            row.update(state="failed", message="This placement search returned no result.")
                        elif outcome.get("error") is not None:
                            row.update(state="failed", message=outcome["error"].message)
                        else:
                            self.finish(row, outcome["result"], outcome["objects"])

                    async def found(index, outcome):
                        # A stored find completes its rows now; the shared search keeps going.
                        pair = pairs[index] if 0 <= index < len(pairs) else None
                        for row in group:
                            if row["state"] == "running" and (row["publisher_id"], row["slot_id"]) == pair:
                                settle(row, outcome)

                    outcomes = await self.capture_many(MultiPlacementRequest(
                        url=item["url"], targets=[PlacementTarget(publisher_id=p, slot_id=s) for p, s in pairs],
                        capture_screenshot=body.capture_screenshot, capture_recording=body.capture_recording), request,
                        on_found=found)
                    by_pair = dict(zip(pairs, outcomes))
                    for row in group:
                        if row["state"] == "running":
                            settle(row, by_pair.get((row["publisher_id"], row["slot_id"])))
            except ApiError as error:
                if error.code == "CAPACITY_BUSY":
                    for row in group:
                        row.update(state="pending", message=error.message)
                    raise
                for row in group:
                    if row["state"] == "running":
                        row.update(state="failed", message=error.message)
            except asyncio.CancelledError:
                for row in group:
                    if row["state"] == "running":
                        row.update(state="failed", message="The search was interrupted. Other saved screenshots remain available.")
                raise
            except Exception:
                for row in group:
                    if row["state"] == "running":
                        row.update(state="failed", message="This placement search failed. Other saved screenshots remain available.")
            return {"batch": self.view(job), "extension_ticket": None}

        @app.get("/api/spreadsheet-searches/{identifier}/items/{index}/image")
        async def image(identifier: str, index: int, request: Request):
            job = self.authorize(identifier, request)
            self.synchronize(job)
            item = self.item(job, index)
            if not item.get("object_name"):
                raise ApiError(404, "NO_SCREENSHOT", "This placement has no verified screenshot.")
            content = await asyncio.to_thread(self.storage.read_image, item["object_name"])
            return Response(content, media_type="image/png", headers={
                "Content-Disposition": f'attachment; filename="{self.image_name(item)}"', "Cache-Control": "no-store"})

        @app.post("/api/spreadsheet-searches/{identifier}/items/{index}/abandon")
        async def abandon(identifier: str, index: int, request: Request):
            job = self.authorize(identifier, request)
            item = self.item(job, index)
            extension = self.extension.jobs.get(item.get("extension_job"))
            if item["state"] != "running" or not extension or extension["state"] != "pending":
                raise ApiError(409, "BATCH_ITEM_BUSY", "The extension already started. Wait for its result.")
            self.extension.jobs.pop(item["extension_job"])
            for row in job["items"]:
                if row["state"] == "running" and row.get("extension_job") == item["extension_job"]:
                    row.update(state="failed", message="The Chrome extension could not start this placement search.")
            return self.view(job)

        @app.get("/api/spreadsheet-searches/{identifier}/items/{index}/recording")
        async def recording(identifier: str, index: int, request: Request):
            job = self.authorize(identifier, request)
            self.synchronize(job)
            item = self.item(job, index)
            if not item.get("recording_object_name"):
                raise ApiError(404, "NO_RECORDING", "This placement has no verified recording.")
            content = await asyncio.to_thread(self.storage.read_image, item["recording_object_name"])
            return Response(content, media_type="video/mp4", headers={
                "Content-Disposition": f'attachment; filename="{self.image_name(item, "mp4")}"', "Cache-Control": "no-store"})

        @app.get("/api/spreadsheet-searches/{identifier}/zip")
        async def download_zip(identifier: str, request: Request):
            job = self.authorize(identifier, request)
            self.synchronize(job)
            items = [dict(item) for item in job["items"] if item.get("object_name") or item.get("recording_object_name")]
            if not items:
                raise ApiError(404, "NO_SCREENSHOTS", "No verified captures are available yet.")
            archive = await asyncio.to_thread(self.archive, items)

            def chunks():
                try:
                    while chunk := archive.read(65536):
                        yield chunk
                finally:
                    archive.close()

            return StreamingResponse(chunks(), media_type="application/zip", headers={
                "Content-Disposition": 'attachment; filename="placement-screenshots.zip"', "Cache-Control": "no-store"})
