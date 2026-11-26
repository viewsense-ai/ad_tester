from contextlib import suppress

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

from app.errors import ApiError
from app.services.access_detector import safe_headers
from app.services.page_discovery import same_publisher
from app.services.url_safety import validate_public_url


class SafeNavigator:
    def __init__(self, page, homepage):
        self.page = page
        self.homepage = homepage
        self.redirect = None
        self.error = None
        self.status = None
        self.headers = {}
        self.before_navigation = None
        self.navigation_error = None
        self.session = None
        self.main_frame_id = None

    async def install(self):
        # Keep requests in Chrome's network stack. route.fetch uses an API client instead.
        # CDP pauses each request, including redirect hops, before it is sent.
        self.session = await self.page.context.new_cdp_session(self.page)
        tree = await self.session.send("Page.getFrameTree")
        self.main_frame_id = tree["frameTree"]["frame"]["id"]
        self.session.on("Fetch.requestPaused", self.guard)
        await self.session.send("Network.setCacheDisabled", {"cacheDisabled": True})
        await self.session.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})
        self.page.on("response", self.record_response)
        await self.page.route_web_socket("**/*", lambda socket: socket.close())

    async def guard(self, event):
        request_id = event["requestId"]
        target = event["request"]["url"]
        main = event.get("resourceType") == "Document" and event.get("frameId") == self.main_frame_id
        try:
            await validate_public_url(target)
            if main and not same_publisher(target, self.homepage):
                raise ApiError(400, "DESTINATION_BLOCKED", "Publisher navigation left the allowed website.")
            if main and self.before_navigation:
                self.before_navigation()
            # No URL/header/UA/body overrides. The existing safety proxy still checks and pins IPs.
            await self.session.send("Fetch.continueRequest", {"requestId": request_id})
        except ApiError as error:
            if main:
                self.error = error
            with suppress(PlaywrightError):
                await self.session.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"})
        except PlaywrightError:
            if main:
                self.error = ApiError(502, "NAVIGATION_FAILED", "Could not open the publisher page.")
            with suppress(PlaywrightError):
                await self.session.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "Failed"})

    def record_response(self, response):
        request = response.request
        if request.is_navigation_request() and request.frame == self.page.main_frame:
            self.status = response.status
            self.headers = safe_headers(response.headers)

    async def navigate(self, target):
        self.redirect = None
        self.error = None
        self.status = None
        self.headers = {}
        self.navigation_error = None
        await validate_public_url(target)
        if not same_publisher(target, self.homepage):
            raise ApiError(400, "DESTINATION_BLOCKED", "Publisher navigation left the allowed website.")
        try:
            response = await self.page.goto(target, wait_until="domcontentloaded", timeout=15000)
            if response:
                self.status = response.status
                self.headers = safe_headers(response.headers)
        except PlaywrightTimeout:
            self.navigation_error = "Navigation timed out; document access must be inspected."
            return
        except PlaywrightError:
            if self.error:
                raise self.error
            raise ApiError(502, "NAVIGATION_FAILED", "The publisher page failed to load or timed out.") from None
        self.check_current_page()

    def check_current_page(self):
        if self.error:
            raise self.error
        if self.redirect:
            raise ApiError(502, "NAVIGATION_FAILED", "The page navigated again while inspecting its placement.")
        if not same_publisher(self.page.url, self.homepage):
            raise ApiError(400, "DESTINATION_BLOCKED", "Publisher navigation left the allowed website.")
