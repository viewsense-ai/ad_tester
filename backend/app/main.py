import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import Settings
from app.services.cleanup import observe_cleanup
from app.errors import ApiError
from app.schemas import AdScreenshotRequest, ScreenshotRequest, ScreenshotResponse
from app.services.ad_search_service import AdSearchService
from app.services.screenshot_service import ScreenshotService
from app.services.storage_service import StorageService
from app.services.url_safety import validate_public_url
from app.services.extension_capture import ExtensionCaptures
from app.services.spreadsheet_capture import SpreadsheetCaptures
from app.services.workbook_extractor import WorkbookExtractor

logger = logging.getLogger(__name__)


async def run_until_disconnect(request, operation):
    task = asyncio.create_task(operation)
    try:
        while True:
            done, pending = await asyncio.wait({task}, timeout=0.5)
            if done:
                return task.result()
            if await request.is_disconnected():
                task.cancel("client_disconnected")
                await asyncio.wait({task}, timeout=10)
                raise ApiError(499, "CLIENT_DISCONNECTED", "The capture request was disconnected.")
    finally:
        # Do not interrupt an operation already finishing its cancellation cleanup.
        if not task.done() and not task.cancelling():
            task.cancel()
        task.add_done_callback(observe_cleanup)


async def settle(tasks):
    """Wait for every task in the (live) set, including ones added while waiting."""
    while any(not task.done() for task in tasks):
        await asyncio.gather(*list(tasks), return_exceptions=True)


def create_app(settings=None, capture_service=None, storage_service=None, ad_search_service=None, workbook_extractor=None):
    settings = settings or Settings()
    capture_service = capture_service or ScreenshotService(settings)
    storage_service = storage_service or StorageService(settings)
    ad_search_service = ad_search_service or AdSearchService(settings, capture_service)
    active_captures = 0
    extension_captures = ExtensionCaptures(settings, storage_service)

    @asynccontextmanager
    async def lifespan(app):
        # Storage failure leaves /health available and can recover on the next request.
        try:
            await asyncio.to_thread(storage_service.ensure_bucket)
        except ApiError:
            logger.warning("MinIO is unavailable or its bucket policy needs attention.")
        yield
        await capture_service.close()

    app = FastAPI(title="Website Screenshot API", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[origin.strip() for origin in settings.cors_origins.split(",") if origin.strip()],
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "Authorization"],
    )
    extension_captures.register(app)

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, error: ApiError):
        headers = {"Retry-After": "3"} if error.code == "CAPACITY_BUSY" else None
        return JSONResponse(
            status_code=error.status,
            content={"error": {"code": error.code, "message": error.message}},
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, error: RequestValidationError):
        return JSONResponse(status_code=422, content={"error": {
            "code": "INVALID_REQUEST", "message": "Provide valid website URL and digit-only placement ID strings for this endpoint.",
        }})

    @app.exception_handler(Exception)
    async def unexpected_error_handler(request: Request, error: Exception):
        # Avoid logging exception values, which may contain signed URLs or credentials.
        logger.error("Unexpected screenshot API error: %s", type(error).__name__)
        return JSONResponse(status_code=500, content={"error": {
            "code": "INTERNAL_ERROR", "message": "The screenshot service encountered an error.",
        }})

    @app.get("/health")
    async def health():
        try:
            await asyncio.to_thread(storage_service.ensure_bucket)
        except ApiError:
            return JSONResponse(status_code=503, content={"status": "degraded", "storage": "unavailable"})
        return {"status": "ok", "storage": "reachable"}

    @app.post("/api/screenshots", response_model=ScreenshotResponse, status_code=201)
    async def screenshot(body: ScreenshotRequest):
        nonlocal active_captures
        # No await between checking and incrementing: excess requests never queue.
        if active_captures >= settings.max_concurrent_captures:
            raise ApiError(429, "CAPACITY_BUSY", "A capture is already running. Please retry shortly.")
        active_captures += 1
        try:
            requested_url = body.url.strip()
            await validate_public_url(requested_url)
            await asyncio.to_thread(storage_service.ensure_bucket)
            image, final_url = await capture_service.capture(requested_url)
            captured_at = datetime.now(timezone.utc)
            screenshot_id = str(uuid4())
            object_name = f"screenshots/{captured_at:%Y/%m/%d}/{screenshot_id}.png"
            preview, download = await asyncio.to_thread(
                storage_service.upload, object_name, image, captured_at,
            )
            return ScreenshotResponse(
                id=screenshot_id,
                requested_url=requested_url,
                final_url=final_url,
                captured_at=captured_at,
                size_bytes=len(image),
                preview_url=preview,
                download_url=download,
                expires_at=captured_at + timedelta(seconds=settings.screenshot_url_expiry_seconds),
            )
        finally:
            active_captures -= 1

    async def store_ad_result(result, image, options, objects=None):
        video = result.pop("_video_bytes", None)
        if result["status"] != "found":
            result.pop("recording", None)
            return result
        captured_at = datetime.now(timezone.utc)
        result["captured_at"] = captured_at
        metadata = result.pop("recording", {}) or {}
        result.update(screenshot=None, recording=None)
        errors = []
        outputs = []
        if options.capture_screenshot:
            outputs.append(("screenshot", image, "png", "image/png", {"width": 1440, "height": 900}))
        if options.capture_recording:
            outputs.append(("recording", video, "mp4", "video/mp4", metadata))
        for kind, content, extension, content_type, details in outputs:
            if not content:
                errors.append(ApiError(502, "SCREENSHOT_FAILED" if kind == "screenshot" else "RECORDING_FAILED", f"The verified target did not produce a {kind}."))
                continue
            object_name = f"screenshots/{captured_at:%Y/%m/%d}/{uuid4()}.{extension}"
            try:
                if kind == "screenshot":
                    preview, download = await asyncio.to_thread(storage_service.upload, object_name, content, captured_at)
                else:
                    preview, download = await asyncio.to_thread(storage_service.upload_media, object_name, content, captured_at, content_type)
            except ApiError as error:
                errors.append(error)
                continue
            result[kind] = {**details, "preview_url": preview, "download_url": download,
                            "expires_at": captured_at + timedelta(seconds=settings.screenshot_url_expiry_seconds),
                            "content_type": content_type, "size_bytes": len(content)}
            if objects is not None:
                objects[kind] = object_name
        if not result["screenshot"] and not result["recording"]:
            raise errors[0]
        if errors:
            result.setdefault("warnings", []).append("One requested output could not be saved. The other verified capture is available.")
        return result

    @app.post("/api/ad-screenshots")
    async def ad_screenshot(body: AdScreenshotRequest, request: Request):
        result, name = await capture_placement(body, request)
        extension_captures.offer(result)
        return result

    async def capture_placement(body, request):
        nonlocal active_captures
        if active_captures >= settings.max_concurrent_captures:
            raise ApiError(429, "CAPACITY_BUSY", "A capture or search is already running. Please retry shortly.")
        active_captures += 1
        try:
            await validate_public_url(body.url.strip())
            await asyncio.to_thread(storage_service.ensure_bucket)
            result, image = await run_until_disconnect(request, ad_search_service.search(body))
            objects = {}
            result = await store_ad_result(result, image, body, objects)
            return result, objects
        finally:
            active_captures -= 1

    async def capture_placements(body, request, on_found=None):
        """One website search for several targets. Returns one {"result", "objects", "error"}
        per target in request order; a storage failure affects only its own target.
        With a shared search, each target is stored the moment it is found and reported to
        `on_found(index, outcome)`; it is not stored again at the end."""
        nonlocal active_captures
        if active_captures >= settings.max_concurrent_captures:
            raise ApiError(429, "CAPACITY_BUSY", "A capture or search is already running. Please retry shortly.")
        active_captures += 1
        stored = {}
        pending = set()
        search = None
        try:
            await validate_public_url(body.url.strip())
            await asyncio.to_thread(storage_service.ensure_bucket)
            create = getattr(ad_search_service, "create", None)
            search = create(body) if create else None

            async def store_one(index, result, image):
                objects = {}
                error = None
                try:
                    result = await store_ad_result(result, image, body, objects)
                except ApiError as caught:
                    error = caught
                except Exception as caught:
                    # Left unrecorded: the end-of-search pass stores this target as before.
                    logger.warning("Live placement storage failed: %s", type(caught).__name__)
                    return
                stored[index] = outcome = {"result": result, "objects": objects, "error": error}
                if on_found is not None:
                    try:
                        await on_found(index, outcome)
                    except Exception as caught:
                        logger.warning("Live placement callback failed: %s", type(caught).__name__)

            def found_now(index, result, image):
                # Called synchronously inside the search: schedule storage, never block it.
                task = asyncio.create_task(store_one(index, result, image))
                pending.add(task)
                task.add_done_callback(pending.discard)

            if search is not None:
                search.on_found = found_now
            operation = search.run() if search else ad_search_service.search_many(body)
            disconnected = None
            try:
                found = await run_until_disconnect(request, operation)
            except ApiError as error:
                # A disconnect must not discard verified captures the search already holds.
                if error.code != "CLIENT_DISCONNECTED" or search is None:
                    raise
                disconnected = error
                found = search.outcomes()
            if search is not None:
                search.on_found = None  # A search still unwinding must not start stores after this.
            await settle(pending)
            outcomes = []
            for index, (result, image) in enumerate(found):
                if index in stored:
                    outcomes.append(stored[index])
                    continue
                objects = {}
                error = None
                if disconnected and result.get("status") != "found":
                    error = disconnected
                else:
                    try:
                        result = await store_ad_result(result, image, body, objects)
                    except ApiError as caught:
                        error = caught
                outcomes.append({"result": result, "objects": objects, "error": error})
            return outcomes
        finally:
            # On every exit path, let live stores finish so saved captures are recorded.
            if search is not None:
                search.on_found = None
            try:
                await settle(pending)
            finally:
                active_captures -= 1

    app.state.capture_placements = capture_placements
    app.state.extension_captures = extension_captures
    spreadsheet_captures = SpreadsheetCaptures(
        workbook_extractor or WorkbookExtractor(settings), storage_service, extension_captures, capture_placement,
        capture_placements,
    )
    spreadsheet_captures.register(app)
    return app


app = create_app()
