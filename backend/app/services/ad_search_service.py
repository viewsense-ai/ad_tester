import asyncio
import copy
import time
from contextlib import suppress
from uuid import uuid4

from playwright.async_api import Error as PlaywrightError

from app.errors import ApiError
from app.schemas import MultiPlacementRequest
from app.services.gemini_assistant import GeminiAssistant, gemini_failure_category
from app.services.cleanup import bounded_close
from app.services.browser_diagnostics import log_page_diagnostics
from app.services.search_trace import SearchTrace
from app.services.ad_overlay import dismiss_known_ad_overlay
from app.services.recovery_controller import RecoveryController
from app.services.navigation_assistant import ordered_candidates, validate_ranking
from app.services.network_observer import NetworkObserver, redact_url
from app.services.page_discovery import DISCOVER_LINKS, PAGE_TYPE, homepage_url, normalize_url, rank_candidates
from app.services.public_proxy import PublicNetworkProxy
from app.services.safe_navigation import SafeNavigator
from app.services.url_safety import validate_public_url
from app.services.viewsense_detector import ViewSenseDetector
from app.services.recording_service import record_placement


class AdSearchService:
    def __init__(self, settings, browser_service, assistant=None):
        self.settings = settings
        self.browser_service = browser_service
        self.assistant = assistant or GeminiAssistant(settings)

    async def search(self, request):
        return (await self.search_many(MultiPlacementRequest.from_single(request)))[0]

    def create(self, request):
        return PlacementSearch(self.settings, self.browser_service, self.assistant, request)

    async def search_many(self, request):
        return await self.create(request).run()


FOUND_REASON = "Exact placement, successful ViewSense request, and visible loaded creative verified."
FOUND_CALLBACK_WARNING = "This capture could not be published immediately; it will be saved when the search ends."
NO_MATCH_REASON = "No exact target placement was observed within this page's inspection limits."
TARGET_BLOCKED_REASON = "The target ad resource is blocked; publisher document access remains separate."
# Page-level outcome when no target was found: the first of these any target reported.
PAGE_OUTCOME_ORDER = ("target_unverified", "target_changed", "obstructed")
# Each verified capture extends the search and page deadlines by its own duration, up to this cap.
CAPTURE_EXTENSION_CAP_SECONDS = 45
# No search runs past this many seconds from its start, extensions included; the frontend
# gives up on /items/{i}/run after 360 s, so the backend must always answer first.
SEARCH_CEILING_SECONDS = 330
# Result keys that describe the shared website search, copied into every target result.
SHARED_RESULT_KEYS = ("attempts", "warnings", "access", "recovery", "stage_summary", "search_id",
                      "homepage_url", "cleanup_reason", "browser_mode", "gemini_ranking")


class SearchTarget:
    """One requested publisher/slot pair. Verification evidence never crosses targets."""
    def __init__(self, publisher_id, slot_id, requested_url):
        self.publisher_id = publisher_id
        self.slot_id = slot_id
        self.key = f"{publisher_id}/{slot_id}"
        self.found = False
        self.incomplete = False
        self.image = None
        # Target-specific warnings; results() appends them after the shared search warnings.
        self.own_warnings = []
        self.result = {
            "browser_mode": "playwright",
            "status": "not_found", "requested_url": requested_url, "homepage_url": None,
            "publisher_id": publisher_id, "slot_id": slot_id,
            "found_page_type": None, "final_url": None, "captured_at": None,
            "screenshot": None, "evidence": None, "attempts": [], "warnings": [],
            "search_id": None, "access": None, "recovery": None, "coverage_complete": True,
        }
        self.reset_page()

    def reset_page(self):
        """Per-page verification state; a new page never inherits another page's observations."""
        self.detector = ViewSenseDetector(self.publisher_id, self.slot_id)
        self.screenshots_tried = 0
        self.changed = False
        self.retry = False
        # Set once this target's outcome on the current page is settled without a capture
        # (blocked ad request, failed screenshot or recording); other targets continue.
        self.page_done = False


class PlacementSearch:
    """One bounded search of one website for one or more placement targets.
    Mutable observations never cross request, page or target boundaries."""
    def __init__(self, settings, browser_service, assistant, request):
        if not isinstance(request, MultiPlacementRequest):
            request = MultiPlacementRequest.from_single(request)
        self.settings = settings
        self.browser_service = browser_service
        self.assistant = assistant
        self.request = request
        self.targets = [SearchTarget(t.publisher_id, t.slot_id, request.url.strip()) for t in request.targets]
        # /api/ad-screenshots behaviour is unchanged: per-target failure isolation and capture
        # time extensions apply only when several targets share one search.
        self.single = len(self.targets) == 1
        # Called once per target as (index, result, image) the moment it verifies; set after create().
        self.on_found = None
        self.homepage = homepage_url(request.url.strip())
        self.started = time.monotonic()
        self.deadline = self.started + min(settings.ad_search_timeout_seconds, SEARCH_CEILING_SECONDS)
        self.overall_timer = None
        self.visit_timer = None
        self.context = None
        self.proxy = PublicNetworkProxy()
        self.open_pages = []
        self.visited = set()
        self.links = []
        self.recovery = RecoveryController(settings, assistant)
        self.pending_articles = []
        self.pending_categories = []
        self.stage_candidates = {"article": None, "category": None}
        self.deferred = []
        self.category_budget = settings.ad_max_categories
        self.current_url = self.homepage
        self.current_stage = "home"
        self.current_opened = None
        self.incomplete = False
        self.search_id = str(uuid4())
        self.trace = SearchTrace(self.search_id)
        self.browser_id = None
        self.context_id = None
        self.cleanup_started = False
        self.cleanup_reason = None
        self.unexpected_close = None
        self.browser = None
        self.headless = settings.browser_headless
        # Search-wide facts. "status" here only marks the whole-search deadline; each target has its own.
        self.result = {
            "browser_mode": "playwright", "status": "not_found",
            "requested_url": request.url.strip(), "homepage_url": self.homepage,
            "attempts": [], "warnings": [], "search_id": self.search_id, "access": None,
            "recovery": self.recovery.summary, "coverage_complete": True,
        }

    def pending_targets(self):
        return [target for target in self.targets if not target.found]

    def page_targets(self):
        """Pending targets still being checked on the current page."""
        return [target for target in self.pending_targets() if not target.page_done]

    def log(self, event, opened=None, **details):
        attempt = opened["attempt"] if opened else None
        self.trace.emit(event, browser_id=self.browser_id, context_id=self.context_id,
                        page_id=opened.get("page_id") if opened else None,
                        attempt_id=attempt.get("attempt_id") if attempt else None,
                        visit_id=attempt.get("visit_id") if attempt else None,
                        remaining_seconds=round(self.remaining(), 3), **details)

    def log_access(self, opened, observation):
        previous = opened.get("last_access_state")
        self.log("access_observed", opened, state=observation.state, http_status=observation.http_status,
                 final_url=observation.final_url)
        if previous != observation.state:
            self.log("access_transition", opened, from_state=previous, to_state=observation.state)
        opened["last_access_state"] = observation.state

    def cancellation_reason(self, error):
        if error.args == ("client_disconnected",):
            return "client_disconnected"
        if self.remaining() <= 0:
            return "budget_exhausted"
        return "cancelled"

    def browser_disconnected(self, browser):
        if not self.cleanup_started:
            self.unexpected_close = self.unexpected_close or "user_or_external_close"
        self.log("browser_disconnected", cleanup_reason=self.cleanup_reason,
                 expected=self.cleanup_started)

    def page_closed(self, opened):
        expected = self.cleanup_started or opened.get("close_requested", False)
        if not expected:
            self.unexpected_close = self.unexpected_close or "user_or_external_close"
        self.log("page_closed", opened, expected=expected,
                 cleanup_reason=self.cleanup_reason if self.cleanup_started else opened.get("close_reason"))

    def page_crashed(self, opened):
        self.unexpected_close = "page_crashed"
        self.log("page_crashed", opened)

    def remaining(self):
        return max(0, self.deadline - time.monotonic())

    def extend_deadline(self, seconds):
        """Give back the time a verified capture took, capped per capture and by the search ceiling."""
        extension = max(0, min(seconds, CAPTURE_EXTENSION_CAP_SECONDS))
        ceiling = self.started + SEARCH_CEILING_SECONDS
        self.deadline = min(self.deadline + extension, ceiling)
        for timer in (self.overall_timer, self.visit_timer):
            if timer:
                timer.reschedule(self.deadline)
        opened = self.current_opened
        if opened and "page_deadline" in opened:
            opened["page_deadline"] = min(opened["page_deadline"] + extension, self.deadline)
            timer = opened.get("inspection_timer")
            if timer:
                timer.reschedule(opened["page_deadline"])

    def warn(self, message):
        if message not in self.result["warnings"] and len(self.result["warnings"]) < 30:
            self.result["warnings"].append(message)

    async def run(self):
        await validate_public_url(self.request.url.strip())
        self.log("search_start")
        try:
            async with asyncio.timeout(self.remaining()) as overall_timer:
                self.overall_timer = overall_timer
                proxy = await self.proxy.start()
                browser = await self.browser_service.get_browser()
                self.context = await browser.new_context(
                    viewport={"width": 1440, "height": 900}, proxy=proxy,
                    accept_downloads=False,
                )
                self.browser = browser
                self.browser_id = str(uuid4())
                browser.on("disconnected", self.browser_disconnected)
                self.log("browser_acquired", owns_browser=False,
                         mode="playwright", headless=self.headless)
                self.context_id = str(uuid4())
                self.context.on("close", lambda context: self.log("context_closed", expected=self.cleanup_started, cleanup_reason=self.cleanup_reason))
                self.log("context_created")
                await self.search_stages()
        except TimeoutError:
            self.cleanup_reason = "budget_exhausted"
            self.incomplete = True
            self.result.update(status="budget_exhausted", coverage_complete=False)
            self.warn("The overall search deadline was reached; this is not complete website coverage.")
            for attempt in self.result["attempts"]:
                if attempt["outcome"] == "inspecting":
                    attempt.update(outcome="budget_exhausted", reason="Overall search deadline reached.")
        except asyncio.CancelledError as error:
            self.cleanup_reason = self.cancellation_reason(error)
            raise
        except PlaywrightError:
            self.cleanup_reason = self.unexpected_close or "browser_failed"
            if not self.keep_found_targets():
                raise ApiError(502, "BROWSER_FAILED", "Could not start or use the capture browser.") from None
        except ApiError as error:
            self.cleanup_reason = self.unexpected_close or "exception"
            if error.code != "BROWSER_CLOSED" or not self.keep_found_targets():
                raise
        except Exception:
            self.cleanup_reason = self.unexpected_close or "exception"
            raise
        finally:
            self.cleanup_started = True
            for target in self.targets:
                self.finish_target(target)
            exhausted = any(t.result["status"] == "budget_exhausted" for t in self.targets)
            self.cleanup_reason = self.cleanup_reason or self.unexpected_close or (
                "budget_exhausted" if exhausted else "search_completed")
            self.finalize_stages()
            self.finalize_summary()
            self.result["cleanup_reason"] = self.cleanup_reason
            self.log("cleanup_start", cleanup_reason=self.cleanup_reason,
                     status="found" if not self.pending_targets() else "budget_exhausted" if exhausted else "not_found",
                     target_statuses={t.key: t.result["status"] for t in self.targets})
            for opened in self.open_pages:
                opened["observer"].stop()
            if self.context:
                with suppress(Exception):
                    await bounded_close(self.context.close(), 3)
            await self.proxy.close()
            if self.browser:
                self.browser.remove_listener("disconnected", self.browser_disconnected)
            self.log("cleanup_end", cleanup_reason=self.cleanup_reason)
            if self.proxy.blocked:
                self.warn("Some resource connections failed or were blocked by destination safety checks.")
        return self.results()

    def keep_found_targets(self):
        """After a browser failure, verified captures survive: the search returns with the
        pending targets incomplete. Returns False when the caller must raise as before
        (single-target search, or nothing was found)."""
        if self.single or not any(target.found for target in self.targets):
            return False
        self.incomplete = True
        self.result["coverage_complete"] = False
        for target in self.pending_targets():
            target.incomplete = True
        self.warn("The capture browser failed before the search completed; verified captures were kept.")
        return True

    async def search_stages(self):
        """Home, then articles, then categories; stop as soon as no target is pending."""
        home = await self.visit(self.homepage, "home")
        if not self.pending_targets():
            return
        if not home or not home.get("access_ok"):
            self.warn("Homepage discovery was unavailable; article and category coverage was not completed.")
            return
        await self.prepare_candidates()
        while self.pending_articles and not self.recovery.stop_host:
            url = self.pending_articles.pop(0)
            opened = await self.visit(url, "article")
            if not self.pending_targets():
                break
            if opened and opened.get("deferred"):
                self.deferred.append(opened)
        while self.pending_targets() and self.category_budget > 0 and not self.recovery.stop_host and (self.deferred or self.pending_categories):
            if self.deferred:
                self.category_budget -= 1
                await self.resume_category(self.deferred.pop(0))
            else:
                url = self.pending_categories.pop(0)
                if normalize_url(url) in self.visited:
                    continue
                self.category_budget -= 1
                await self.visit(url, "category")
            if not self.pending_targets():
                break
        if self.recovery.stop_host:
            self.log("host_navigation_stopped", denial_count=self.recovery.denials)

    def results(self):
        """One (result, image) per target in request order; shared facts copied into each."""
        output = []
        for target in self.targets:
            self.apply_shared(target.result, target)
            output.append((target.result, target.image if target.found else None))
        return output

    def apply_shared(self, result, target):
        for key in SHARED_RESULT_KEYS:
            if key in self.result:
                result[key] = copy.deepcopy(self.result[key])
        for message in target.own_warnings:
            if message not in result["warnings"]:
                result["warnings"].append(message)

    def found_outcome(self, target):
        """A finished, independent copy of one found target's (result, image), safe to publish mid-search."""
        result = copy.deepcopy(self.finish_target(target))
        self.apply_shared(result, target)
        return result, target.image

    def notify_found(self, target):
        if not self.on_found:
            return
        try:
            self.on_found(self.targets.index(target), *self.found_outcome(target))
        except Exception as error:
            self.log("found_callback_failed", target=target.key, error_type=type(error).__name__)
            target.own_warnings.append(FOUND_CALLBACK_WARNING)

    def outcomes(self):
        """Current (result, image) per target in request order; safe to call mid-search.
        Targets already found carry their final found result and screenshot."""
        for target in self.targets:
            if target.found:
                self.finish_target(target)
        return self.results()

    async def prepare_candidates(self):
        candidates = rank_candidates(self.links, self.homepage)
        self.log("link_ranking_start", discovered_links=len(self.links), eligible_candidates=len(candidates))
        ranking = await self.rank(candidates)
        articles, categories = ordered_candidates(candidates, ranking)
        self.stage_candidates = {"article": len(articles), "category": len(categories)}
        self.log("stage_candidates", article_count=len(articles), category_count=len(categories))
        self.pending_articles = [c["url"] for c in articles[:self.settings.ad_max_articles]]
        self.pending_categories = [c["url"] for c in categories]
        if not candidates:
            self.warn("No eligible article or category links were discovered on the homepage.")

    def finish_target(self, target):
        """Final status for one target: found, else today's precedence over search-wide facts
        and this target's own per-page outcomes."""
        result = target.result
        attempts = self.result["attempts"]
        incomplete = self.incomplete or target.incomplete
        result["coverage_complete"] = not incomplete
        if target.found:
            result["status"] = "found"
            if self.single:
                # As before: a found single result reports the search-wide flag as it stood.
                result["coverage_complete"] = self.result["coverage_complete"]
        elif self.result["status"] == "budget_exhausted" or self.remaining() <= 0 or any(a["outcome"] in ("page_budget_exhausted", "budget_exhausted") for a in attempts):
            result["status"] = "budget_exhausted"
            result["coverage_complete"] = False
        elif self.incomplete:
            state = (self.result.get("access") or {}).get("state")
            result["status"] = "blocked" if state in ("challenge", "access_denied", "rate_limited", "authentication_required") else "incomplete"
        elif any(a.get("targets", {}).get(target.key, {}).get("outcome") in ("target_unverified", "obstructed", "target_changed") for a in attempts):
            result["status"] = "target_unverified"
        else:
            result["status"] = "not_found"
        return result

    def finalize_stages(self):
        stages = {}
        for stage in ("article", "category"):
            attempts = [a for a in self.result["attempts"] if a["page_type"] == stage]
            count = self.stage_candidates[stage]
            record = {"attempt_count": len(attempts), "candidates_discovered": count,
                      "status": "attempted" if attempts else "skipped", "reason": None, "reason_code": None}
            if not attempts:
                if not self.pending_targets():
                    code, reason = "target_already_found", "A verified target was found before this stage."
                elif any(t.result["status"] == "budget_exhausted" for t in self.pending_targets()):
                    if self.remaining() <= 0:
                        code, reason = "overall_time_budget", "Overall time budget exhausted."
                    else:
                        code, reason = "page_time_budget", "A page inspection time budget was exhausted."
                elif self.recovery.stop_host:
                    code, reason = "host_access_restriction", "Stopped due to the host-wide access restriction policy; this stage was not visited."
                elif self.cleanup_reason in ("exception", "cancelled", "client_disconnected", "browser_failed", "page_crashed", "user_or_external_close"):
                    code, reason = "search_interrupted", "Search interrupted: " + self.cleanup_reason + "."
                elif count is None:
                    code, reason = "homepage_discovery_unavailable", "Homepage link discovery was unavailable."
                elif count == 0:
                    code, reason = "no_candidates", "No category links discovered." if stage == "category" else "No article links discovered."
                elif (self.settings.ad_max_categories if stage == "category" else self.settings.ad_max_articles) == 0:
                    code, reason = "stage_disabled", "This stage is disabled by the configured page limit."
                else:
                    code, reason = "already_visited", "Eligible destinations were already visited or deduplicated."
                record.update(reason_code=code, reason=reason)
                self.log("stage_skipped", stage=stage, reason_code=code, candidates_discovered=count,
                         host_denial_count=self.recovery.denials)
            stages[stage] = record
        self.result["stage_summary"] = stages

    def finalize_summary(self):
        attempts = self.result["attempts"]
        homes = [a for a in attempts if a["page_type"] == "home"]
        discovered = any(a.get("discovery_complete") for a in homes)
        # Rebuild access warnings from unresolved final attempts, not stale access observations.
        prefixes = ("Home page access was not restored:", "Article page access was not restored:",
                    "Category page access was not restored:", "Homepage discovery was unavailable;")
        self.result["warnings"] = [w for w in self.result["warnings"] if not w.startswith(prefixes)]
        for attempt in attempts:
            access = attempt.get("access") or {}
            readable_consent = access.get("state") == "consent_required" and access.get("usable_document")
            if attempt.get("uninspectable") and access.get("state") not in (None, "accessible") and not readable_consent:
                self.warn(f"{attempt['page_type'].capitalize()} page access was not restored: {access['reason']}")
        if not discovered:
            self.warn("Homepage discovery was unavailable; article and category coverage was not completed.")
        for target in self.targets:
            target.result["summary"] = self.target_summary(target, attempts, homes, discovered)

    def target_summary(self, target, attempts, homes, discovered):
        """Today's wording, applied to one target's own status and homepage outcome."""
        status = target.result["status"]
        if status == "found":
            summary = "Verified placement captured."
        elif status == "budget_exhausted":
            summary = "The inspection or search time budget was exhausted. Search coverage incomplete."
        elif discovered:
            home = homes[-1]
            home_outcome = home.get("targets", {}).get(target.key, {}).get("outcome", home["outcome"])
            summary = "Homepage inspected; target not observed." if home_outcome == "no_matching_tag" else "Homepage access restored and links discovered."
            blocked_articles = any(a["page_type"] == "article" and a.get("uninspectable") and a["outcome"] != "destination_mismatch" for a in attempts)
            blocked_categories = any(a["page_type"] == "category" and a.get("uninspectable") and a["outcome"] != "destination_mismatch" for a in attempts)
            if blocked_articles:
                summary += " Article access blocked."
            if blocked_categories:
                summary += " Category access blocked."
            if any(a["outcome"] == "destination_mismatch" for a in attempts):
                summary += " A requested destination redirected to the homepage and was not inspected."
            if not target.result["coverage_complete"]:
                summary += " Search coverage incomplete."
        else:
            summary = "Homepage access was not restored. Search coverage incomplete."
        return summary

    def rotate_scope(self, opened):
        old = opened["observer"]
        old.stop()
        visit_id = str(uuid4())
        history = opened["attempt"].get("previous_visit_ids", [])
        opened["attempt"]["previous_visit_ids"] = (history + [old.visit_id])[-20:]
        opened["attempt"]["visit_id"] = visit_id
        opened["observer"] = NetworkObserver(opened["page"], visit_id, self.settings.ad_network_event_limit)
        opened["access_generation"] += 1

    async def ensure_access(self, opened, recover=True):
        observation = await self.recovery.detector.inspect(opened["page"], opened["navigator"])
        await log_page_diagnostics(self.settings, opened["page"],
                                   self.headless, observation)
        attempt = opened["attempt"]
        self.log_access(opened, observation)
        attempt.setdefault("initial_access", observation.model_dump())
        attempt.setdefault("recovery", {"attempted": False, "resolved": False, "actions": [],
                                         "skipped_reason": "Page is accessible; recovery is unnecessary.", "outcome": "skipped"})
        attempt["final_url"] = observation.final_url or redact_url(opened["page"].url)
        attempt["access"] = observation.model_dump()
        self.result["access"] = attempt["access"]
        if observation.permits_inspection():
            self.record_restoration(opened)
            return True
        opened["access_ok"] = False
        self.recovery.summary["resolved"] = False
        self.recovery.observe_block(opened, observation)
        self.incomplete = True
        self.result["coverage_complete"] = False
        # Recovery has separate strict budgets. Do not spend the detector's allowance waiting.
        remaining = self.remaining
        timer = opened.get("inspection_timer")
        if timer:
            timer.reschedule(self.deadline)

        async def reload_page():
            self.rotate_scope(opened)
            await opened["navigator"].navigate(opened["target_url"])

        if recover:
            observation, report = await self.recovery.recover(opened, observation, remaining, reload_page,
                                                              lambda: self.rotate_scope(opened))
        else:
            report = {"attempted": False, "resolved": False, "actions": []}
        if not report["attempted"]:
            report["skipped_reason"] = (
                "Access check only; recovery was not requested." if not recover else
                "Stopped due to host-wide access restriction." if self.recovery.stop_host else
                "Recovery is disabled." if not self.settings.recovery_enabled else
                "Recovery budget exhausted." if report.get("budget_exhausted") else
                "No automatic action is permitted for this access state.")
        await log_page_diagnostics(self.settings, opened["page"],
                                   self.headless, observation)
        self.log_access(opened, observation)
        attempt["final_url"] = observation.final_url or redact_url(opened["page"].url)
        attempt["access"] = observation.model_dump()
        report["outcome"] = ("restored" if report["resolved"] else
                             "exhausted" if report.get("timed_out") or report.get("budget_exhausted") else
                             "unresolved" if report["attempted"] else "skipped")
        attempt["recovery"] = report
        self.result["access"] = attempt["access"]
        if observation.permits_inspection():
            self.record_restoration(opened)
            return True
        attempt["uninspectable"] = True
        attempt.update(outcome="blocked" if observation.state not in ("unknown", "consent_required") else "access_uncertain",
                       reason=observation.reason)
        self.warn(f"{self.current_stage.capitalize()} page access was not restored: {observation.reason}")
        if self.remaining() <= 0:
            raise TimeoutError()
        return False

    def record_restoration(self, opened):
        was_ready = opened.get("access_ok", False)
        opened["access_ok"] = True
        if opened.pop("denial_counted", False):
            self.recovery.denials = max(0, self.recovery.denials - 1)
        self.log("access_ready", opened)
        attempt = opened["attempt"]
        attempt.pop("uninspectable", None)
        if attempt["recovery"].get("resolved"):
            self.recovery.summary.update(resolved=True, access_restored=True)
        if not was_ready:
            opened["page_deadline"] = min(self.deadline, time.monotonic() + self.settings.ad_page_timeout_seconds)
            timer = opened.get("inspection_timer")
            if timer:
                timer.reschedule(opened["page_deadline"])
        self.incomplete = any(a is not attempt and a.get("uninspectable") for a in self.result["attempts"])
        self.result["coverage_complete"] = not self.incomplete
    async def rank(self, candidates):
        if not candidates:
            return None
        if not self.settings.gemini_enabled:
            self.result["gemini_ranking"] = {"status": "disabled", "error_category": "disabled"}
            self.warn("Gemini is disabled; deterministic link ranking was used.")
            return None
        if not self.settings.gemini_api_key.get_secret_value() or not self.settings.gemini_model:
            self.result["gemini_ranking"] = {"status": "fallback", "error_category": "missing_configuration"}
            self.warn("Gemini API key or model is missing in backend/.env; deterministic link ranking was used.")
            return None
        if self.settings.gemini_max_calls_per_search < 2:
            self.result["gemini_ranking"] = {"status": "fallback", "error_category": "call_budget_exhausted"}
            self.warn("Gemini call budget is below the model-check and ranking requirement; deterministic ranking was used.")
            return None
        try:
            async with asyncio.timeout(min(self.settings.gemini_timeout_seconds, self.remaining())):
                ranking = await self.assistant.rank_candidates(candidates, {"homepage": redact_url(self.homepage)})
                validated = validate_ranking(ranking, candidates)
                self.result["gemini_ranking"] = {"status": "ranked", "error_category": None}
                return validated
        except Exception as error:
            category = gemini_failure_category(error)
            self.result["gemini_ranking"] = {"status": "fallback", "error_category": category}
            diagnostics = getattr(self.assistant, "last_ranking_diagnostics", None)
            if isinstance(diagnostics, dict):
                self.result["gemini_ranking"]["diagnostics"] = diagnostics
            self.log("gemini_ranking_failed", category=category)
            self.warn(f"Gemini ranking failed ({category}); deterministic link ranking was used.")
            return None

    def attempt(self, url, stage):
        attempt = {"url": redact_url(url), "final_url": None, "page_type": stage,
                   "classification": "home" if stage == "home" else "unknown",
                   "outcome": "inspecting", "reason": "", "duration_ms": 0,
                   "visit_id": str(uuid4()), "attempt_id": str(uuid4()), "targets": {}}
        self.result["attempts"].append(attempt)
        return attempt

    async def visit(self, url, stage):
        self.current_url, self.current_stage = url, stage
        attempt = self.attempt(url, stage)
        start = time.monotonic()
        opened = None
        try:
            async with asyncio.timeout(self.remaining()) as visit_timer:
                self.visit_timer = visit_timer
                page = await self.context.new_page()
                page.set_default_timeout(5000)
                page.on("popup", lambda popup: popup.close())
                observer = NetworkObserver(page, attempt["visit_id"], self.settings.ad_network_event_limit)
                navigator = SafeNavigator(page, self.homepage)
                opened = {"page": page, "observer": observer, "navigator": navigator,
                          "attempt": attempt, "target_url": url, "deferred": False, "access_ok": False, "access_generation": 0,
                          "page_deadline": time.monotonic() + self.settings.ad_page_timeout_seconds}
                opened["page_id"] = str(uuid4())
                attempt.update(browser_id=self.browser_id, context_id=self.context_id, page_id=opened["page_id"])
                page.on("close", lambda closed: self.page_closed(opened))
                page.on("crash", lambda crashed: self.page_crashed(opened))
                self.current_opened = opened
                self.open_pages.append(opened)
                navigator.before_navigation = lambda: self.rotate_scope(opened)
                await navigator.install()
                self.log("navigation_start", opened, requested_url=url, stage=stage)
                await navigator.navigate(url)
                self.log("navigation_end", opened, final_url=page.url, http_status=navigator.status)
                final = normalize_url(page.url)
                attempt["final_url"] = redact_url(final)
                if final in self.visited and not (stage != "home" and final == normalize_url(self.homepage)):
                    attempt.update(outcome="duplicate", reason="This final page was already visited.")
                    return None
                self.visited.add(final)
                opened["initial_final_url"] = final
                self.current_url = page.url
                await self.inspect_page_with_recovery(opened, stage)
                return opened
        except asyncio.CancelledError as error:
            self.cleanup_reason = self.cancellation_reason(error)
            attempt.update(outcome="cancelled", reason="The request was cancelled before this page finished.")
            raise
        except TimeoutError:
            self.incomplete = True
            attempt["uninspectable"] = True
            if self.remaining() <= 0:
                attempt.update(outcome="budget_exhausted", reason="Overall search deadline reached.")
                raise
            attempt.update(outcome="page_budget_exhausted", reason="Per-page inspection deadline reached.")
            # Link discovery has already completed on this accessible homepage.
            # Its detector timeout must not discard the discovered destinations.
            if stage == "home" and opened and opened.get("access_ok") and attempt.get("discovery_complete"):
                return opened
            return None
        except ApiError as error:
            if error.code in ("SCREENSHOT_FAILED", "BROWSER_FAILED"):
                raise
            self.incomplete = True
            attempt["uninspectable"] = True
            outcome = "blocked" if error.code == "DESTINATION_BLOCKED" else "navigation_failed"
            attempt.update(outcome=outcome, reason=error.message)
            return None
        except PlaywrightError:
            if self.unexpected_close:
                raise ApiError(502, "BROWSER_CLOSED", "The browser was closed or crashed before the search completed.") from None
            self.incomplete = True
            attempt["uninspectable"] = True
            if attempt.get("identity_seen"):
                attempt.update(outcome="target_unverified", reason="The matching placement became unavailable before verification completed.")
            else:
                attempt.update(outcome="navigation_failed", reason="The page changed or failed while being inspected.")
            return None
        finally:
            self.visit_timer = None
            attempt["duration_ms"] = round((time.monotonic() - start) * 1000)
            if opened:
                attempt["viewsense_request_count"] = len(opened["observer"].records)
                attempt["network"] = list(opened["observer"].records.values())[:12]
            attempt["inspection_outcome"] = attempt["outcome"] if attempt.get("inspection") else "not_started"
            if opened and not opened["deferred"]:
                await self.close_page(opened)

    async def inspect_page_with_recovery(self, opened, stage):
        """Use the active session for access, recovery, discovery and placement inspection."""
        if not await self.ensure_access(opened):
            return
        page, attempt = opened["page"], opened["attempt"]
        final = normalize_url(page.url)
        opened["navigator"].check_current_page()
        attempt["final_url"] = redact_url(final)
        self.current_url = page.url
        # A redirect must not silently turn an article/category visit into homepage evidence.
        if stage != "home" and final == normalize_url(self.homepage):
            attempt.update(outcome="destination_mismatch", reason="Destination redirected to the homepage; requested page was not inspected.", uninspectable=True)
            self.incomplete = True
            return
        if final != opened.get("initial_final_url") and final in self.visited and not opened.get("resuming_category"):
            attempt.update(outcome="duplicate", reason="Recovery redirected to an already inspected page.")
            return
        self.visited.add(final)
        if stage == "home":
            self.homepage = final
            self.result["homepage_url"] = final
            found_links = await page.evaluate(DISCOVER_LINKS)
            self.links.extend(found_links)
            attempt["discovery_complete"] = True
            attempt["discovered_link_count"] = len(found_links)
            self.log("homepage_discovery", opened, discovered_links=len(found_links))
        else:
            kind = await page.evaluate(PAGE_TYPE)
            attempt["classification"] = kind
            if kind == "unknown":
                self.warn("Some candidate page types could not be verified from page metadata/structure.")
            if stage == "article" and kind == "category":
                opened["deferred"] = True
                attempt.update(outcome="deferred_category", reason="Destination is a category; inspection deferred until articles finish.")
                return
        await self.inspect(opened, stage)

    async def resume_category(self, opened):
        self.current_opened = opened
        opened["deferred"] = False
        self.current_url, self.current_stage = opened["page"].url, "category"
        opened["page_deadline"] = time.monotonic() + self.settings.ad_page_timeout_seconds
        attempt = self.attempt(opened["page"].url, "category")
        attempt["classification"] = "category"
        attempt["final_url"] = redact_url(opened["page"].url)
        opened["attempt"] = attempt
        attempt.update(browser_id=self.browser_id, context_id=self.context_id, page_id=opened["page_id"])
        # This is the same destination/document deferred to a later stage. Preserve
        # its attributable load evidence; a real navigation still rotates the observer.
        attempt["visit_id"] = opened["observer"].visit_id
        opened["resuming_category"] = True
        opened["target_url"] = opened["page"].url
        start = time.monotonic()
        try:
            async with asyncio.timeout(self.remaining()) as visit_timer:
                self.visit_timer = visit_timer
                await self.inspect_page_with_recovery(opened, "category")
        except asyncio.CancelledError as error:
            self.cleanup_reason = self.cancellation_reason(error)
            attempt.update(outcome="cancelled", reason="The request was cancelled before this page finished.")
            raise
        except TimeoutError:
            self.incomplete = True
            attempt["uninspectable"] = True
            if self.remaining() <= 0:
                attempt.update(outcome="budget_exhausted", reason="Overall search deadline reached.")
                raise
            attempt.update(outcome="page_budget_exhausted", reason="Per-page inspection deadline reached.")
        except ApiError as error:
            if error.code in ("SCREENSHOT_FAILED", "BROWSER_FAILED"):
                raise
            self.incomplete = True
            attempt["uninspectable"] = True
            attempt.update(outcome="navigation_failed", reason=error.message)
        except PlaywrightError:
            self.incomplete = True
            attempt["uninspectable"] = True
            attempt.update(outcome="navigation_failed", reason="The deferred category page was no longer available.")
        finally:
            self.visit_timer = None
            attempt["duration_ms"] = round((time.monotonic() - start) * 1000)
            attempt["inspection_outcome"] = attempt["outcome"] if attempt.get("inspection") else "not_started"
            await self.close_page(opened)

    async def close_page(self, opened):
        opened["close_requested"] = True
        opened["close_reason"] = self.cleanup_reason or "page_work_complete"
        self.log("page_close_requested", opened, outcome=opened["attempt"]["outcome"])
        opened["observer"].stop()
        with suppress(Exception):
            await bounded_close(opened["page"].close(), 1)

    async def inspect(self, opened, stage):
        attempt = opened["attempt"]
        opened["inspection_started"] = time.monotonic()
        attempt["inspection"] = {"scroll_count": 0, "exact_tag_seen": False,
                                 "viewsense_network_seen": False, "render_association_identified": False,
                                 "target_visible": False, "loaded_media_seen": False}
        self.log("detector_start", opened, stage=stage)
        try:
            if self.remaining() <= 0:
                raise TimeoutError()
            opened["page_deadline"] = min(self.deadline, time.monotonic() + self.settings.ad_page_timeout_seconds)
            attempt["inspection"]["allowance_seconds"] = round(opened["page_deadline"] - time.monotonic(), 3)
            async with asyncio.timeout_at(opened["page_deadline"]) as timer:
                opened["inspection_timer"] = timer
                return await self.inspect_placement(opened, stage)
        except TimeoutError:
            attempt["inspection"]["stop_reason"] = "overall_deadline" if self.remaining() <= 0 else "page_timeout"
            raise
        finally:
            opened.pop("inspection_timer", None)
            metrics = attempt["inspection"]
            metrics["elapsed_ms"] = round((time.monotonic() - opened["inspection_started"]) * 1000)
            metrics.setdefault("stop_reason", attempt["outcome"])
            metrics["viewsense_network_seen"] = bool(opened["observer"].records)
            self.log("detector_end", opened, inspection_elapsed_ms=metrics["elapsed_ms"],
                     **{key: value for key, value in metrics.items() if key != "elapsed_ms"})

    async def inspect_placement(self, opened, stage):
        page, observer = opened["page"], opened["observer"]
        attempt = opened["attempt"]
        page_targets = self.pending_targets()
        for target in page_targets:
            target.reset_page()
        await asyncio.sleep(self.settings.screenshot_render_delay_ms / 1000)
        at_bottom = False
        scrolls = 0
        # Scan cursor: where the downward scan stands. Candidates are scrolled into view to check
        # them; with several targets the page returns here after each, so one target's position
        # never skips or repeats page sections for the others. Retry steps keep the cursor.
        scan_y = await page.evaluate("() => scrollY")
        # One step per scroll position (max scrolls + the final position) plus a no-scroll retry
        # allowance of two steps per target, so retries never use steps meant for scrolling.
        # With one target this is today's max + 3.
        for _ in range(self.settings.ad_max_scroll_steps + 1 + 2 * len(page_targets)):
            # Closing a known ad overlay is separate from controller-owned browser cleanup.
            if opened.get("overlay_close_attempts", 0) < 2:
                overlay = await dismiss_known_ad_overlay(page)
                if overlay != "not_present":
                    self.log("ad_overlay_control", opened, result=overlay)
                if overlay in ("dismissed", "close_unconfirmed"):
                    opened["overlay_close_attempts"] = opened.get("overlay_close_attempts", 0) + 1
                if overlay == "dismissed":
                    opened["overlay_dismissals"] = opened.get("overlay_dismissals", 0) + 1
                    attempt["inspection"]["ad_overlays_dismissed"] = opened["overlay_dismissals"]
                    if not await self.ensure_access(opened, recover=False):
                        return
            opened["navigator"].check_current_page()
            for target in self.page_targets():
                if not await self.inspect_target(opened, stage, target):
                    return
                if not self.single:
                    await page.evaluate("y => scrollTo(0, y)", scan_y)
            if not self.pending_targets():
                attempt["inspection"]["stop_reason"] = "found"
                return
            if not self.page_targets():
                # Every remaining target is settled on this page; scrolling further checks nothing.
                attempt["inspection"]["stop_reason"] = "targets_settled"
                break
            if stage == "home":
                self.links.extend(await page.evaluate(DISCOVER_LINKS))
            if any(target.retry and target.screenshots_tried < 2 for target in self.page_targets()):
                continue
            if at_bottom:
                at_bottom = await page.evaluate("() => scrollY + innerHeight >= document.documentElement.scrollHeight - 2")
            if scrolls >= self.settings.ad_max_scroll_steps or at_bottom:
                attempt["inspection"]["stop_reason"] = "bottom_reached" if at_bottom else "scroll_limit"
                break
            scrolls += 1
            movement = await page.evaluate("""() => {
                const before = scrollY;
                scrollBy({top: Math.round(innerHeight * 0.7), behavior: "instant"});
                return {before, after: scrollY};
            }""")
            await asyncio.sleep(self.settings.ad_scroll_pause_ms / 1000)
            # Measure after the lazy-load wait. Smooth scrolling or growing content is not bottom.
            settled = await page.evaluate("() => ({y:scrollY, height:innerHeight, document_height:document.documentElement.scrollHeight})")
            at_bottom = settled["y"] + settled["height"] >= settled["document_height"] - 2
            scan_y = settled["y"]
            attempt["inspection"]["scroll_count"] = scrolls
            self.log("scroll_step", opened, scroll_count=scrolls, before=movement["before"], after=settled["y"],
                     document_height=settled["document_height"], at_bottom=at_bottom)
        else:
            # Only reachable when retries outlast their allowance; never report a full scan.
            attempt["inspection"]["stop_reason"] = "step_limit"
        for target in self.page_targets():
            problem = observer.target_problem(target.publisher_id, target.slot_id)
            if problem:
                self.target_blocked(attempt, target, problem)
                continue
            if observer.worker_seen:
                self.warn("Worker-mediated traffic was observed; missing attributable network evidence remains unverified.")
            if target.changed:
                self.record_target(attempt, target, "target_changed", "The target changed or disappeared during capture; its screenshot was discarded.")
            elif target.detector.obstructed:
                self.record_target(attempt, target, "obstructed", "The matching target was covered, clipped, or outside the visible viewport.")
            elif target.detector.identity_seen:
                self.record_target(attempt, target, "target_unverified", "Exact identity seen, but a loaded visible creative and attributable successful request were not both verified.")
            else:
                self.record_target(attempt, target, "no_matching_tag", NO_MATCH_REASON)
        self.settle_page_outcome(attempt)

    async def inspect_target(self, opened, stage, target):
        """One scroll step of today's candidate, verification and capture sequence for one
        pending target. Returns False when inspection of the whole page must stop."""
        page, observer = opened["page"], opened["observer"]
        attempt = opened["attempt"]
        detector = target.detector
        target.retry = False
        if not self.single:
            # A denied ad request is never verified through rendering alone (no candidates), so
            # settle it now instead of scrolling the page for a target that cannot be captured.
            problem = observer.target_problem(target.publisher_id, target.slot_id)
            if problem:
                self.target_blocked(attempt, target, problem)
                return True
        candidates = await detector.candidates(page, observer)
        inspection = attempt["inspection"]
        attempt["identity_seen"] = attempt.get("identity_seen", False) or detector.identity_seen
        inspection["exact_tag_seen"] = inspection["exact_tag_seen"] or detector.matching_tag_seen
        inspection["render_association_identified"] = inspection["render_association_identified"] or bool(candidates)
        try:
            for candidate in candidates:
                await candidate.element.scroll_into_view_if_needed(timeout=2000)
                await candidate.element.evaluate("e => e.scrollIntoView({block:'center', inline:'center', behavior:'instant'})")
                await asyncio.sleep(min(0.2, self.settings.ad_scroll_pause_ms / 1000))
                state = await candidate.state()
                inspection["target_visible"] = inspection["target_visible"] or bool(state.get("visible"))
                inspection["loaded_media_seen"] = inspection["loaded_media_seen"] or bool(state.get("media"))
                detector.obstructed = detector.obstructed or state.get("obstructed", False)
                if not state.get("identity") or not state.get("visible") or not state.get("media"):
                    continue
                if target.screenshots_tried >= 2:
                    continue
                problem = observer.target_problem(target.publisher_id, target.slot_id)
                if problem:
                    self.target_blocked(attempt, target, problem)
                    # A single-target search ends the page here, as before.
                    return not self.single
                generation = opened["access_generation"]
                if not await self.ensure_access(opened):
                    return False
                if generation != opened["access_generation"]:
                    target.changed = True
                    target.retry = True
                    break
                target.screenshots_tried += 1
                before = await candidate.state()
                if not all(before.get(key) for key in ("identity", "visible", "media")):
                    continue
                capture_started = time.monotonic()
                try:
                    image = await page.screenshot(type="png", full_page=False, timeout=5000) if self.request.capture_screenshot else None
                except PlaywrightError:
                    image = None
                    if not self.request.capture_recording and self.single:
                        raise ApiError(502, "SCREENSHOT_FAILED", "Could not capture the verified placement.") from None
                    if not self.request.capture_recording:
                        # This target's failure only; the page and the other targets continue.
                        self.warn("Screenshot capture failed for a verified placement; it was not captured.")
                        self.target_unverified(attempt, target, "The placement was observed but its screenshot could not be captured.")
                        return True
                    self.warn("Screenshot capture failed; recording will still be attempted.")
                if not await self.ensure_access(opened, recover=False):
                    return False
                after = await candidate.state()
                opened["navigator"].check_current_page()
                if not all(after.get(key) for key in ("identity", "visible", "media")) or before.get("signature") != after.get("signature"):
                    target.changed = True
                    target.retry = True
                    continue
                evidence = await candidate.evidence(after, observer)
                if not evidence["bounding_box"] or not evidence["network"]:
                    target.changed = True
                    target.retry = True
                    continue
                if self.request.capture_recording:
                    recording_diagnostics = {"stage": "time_budget"}
                    attempt["recording"] = recording_diagnostics
                    try:
                        capture_budget = min(40, self.remaining() - 2)
                        if capture_budget < 10:
                            raise ApiError(408, "RECORDING_BUDGET", "Not enough search time remains for a complete recording.")
                        # Add bounded capture time only after exact placement verification.
                        opened["inspection_timer"].reschedule(min(self.deadline, time.monotonic() + capture_budget + 1))
                        async with asyncio.timeout(capture_budget):
                            video, metadata = await record_placement(page, candidate, recording_diagnostics)
                        recording_diagnostics["stage"] = "final_verification"
                        opened["navigator"].check_current_page()
                        if not await self.ensure_access(opened, recover=False):
                            return False
                        recorded_state = await candidate.state()
                        if not all(recorded_state.get(key) for key in ("identity", "visible", "media")) or recorded_state.get("signature") != after.get("signature"):
                            raise ApiError(422, "RECORDING_TARGET_CHANGED", "The target changed while recording.")
                        target.result["_video_bytes"] = video
                        target.result["recording"] = metadata
                        recording_diagnostics.update(stage="completed", status="completed")
                        if metadata.get("scroll_distance_pixels") == 0:
                            self.warn("Page boundaries or the ad position prevented safe scrolling; the recording kept the verified ad still.")
                    except (ApiError, PlaywrightError, OSError, TimeoutError) as error:
                        code = error.code if isinstance(error, ApiError) else "RECORDING_TIMEOUT" if isinstance(error, TimeoutError) else "RECORDING_BROWSER_ERROR"
                        recording_diagnostics.update(status="failed", code=code, error_type=type(error).__name__)
                        if isinstance(error, OSError):
                            recording_diagnostics["errno"] = error.errno
                        self.log("recording_failed", opened, code=code, stage=recording_diagnostics["stage"], target=target.key)
                        message = error.message if isinstance(error, ApiError) else "Recording timed out." if isinstance(error, TimeoutError) else "The browser could not complete recording."
                        self.warn(f"{message} ({code})" + (" The verified screenshot is preserved." if image else " No verified recording was saved."))
                        if not image:
                            if self.single:
                                self.record_target(attempt, target, "target_unverified", "The placement was observed but no verified recording was saved.")
                                self.settle_page_outcome(attempt)
                                return False
                            self.extend_deadline(time.monotonic() - capture_started)
                            self.target_unverified(attempt, target, "The placement was observed but no verified recording was saved.")
                            return True
                # Capture time (screenshot, verification, recording) must not starve a shared search.
                if not self.single:
                    self.extend_deadline(time.monotonic() - capture_started)
                found_kind = "home" if stage == "home" else attempt["classification"]
                target.result.update(status="found", found_page_type=found_kind, final_url=page.url, evidence=evidence)
                target.image = image
                target.found = True
                self.record_target(attempt, target, "found", FOUND_REASON)
                self.settle_page_outcome(attempt)
                self.log("target_found", opened, target=target.key, remaining_targets=len(self.pending_targets()))
                self.notify_found(target)
                return True
        finally:
            for candidate in candidates:
                await candidate.element.dispose()
        return True

    def target_blocked(self, attempt, target, problem):
        """A blocked ad request for this target's own pair. With several targets it affects only
        this target: its page outcome is target_unverified, its coverage is incomplete, and the
        page and every other target continue. A single-target search keeps today's handling:
        the page is uninspectable and the search incomplete."""
        attempt["target_access"] = problem
        if self.single:
            attempt["uninspectable"] = True
            self.incomplete = True
            self.result["coverage_complete"] = False
        else:
            target.incomplete = True
        self.target_unverified(attempt, target, TARGET_BLOCKED_REASON)
        attempt["targets"][target.key]["target_access"] = problem

    def target_unverified(self, attempt, target, reason):
        """Settle this target as unverified on the current page; it is not checked again here."""
        target.page_done = True
        target.retry = False
        self.record_target(attempt, target, "target_unverified", reason)
        self.settle_page_outcome(attempt)

    @staticmethod
    def record_target(attempt, target, outcome, reason):
        attempt["targets"][target.key] = {"outcome": outcome, "reason": reason}

    @staticmethod
    def settle_page_outcome(attempt):
        """Page outcome: found if any target was found here, else the first per-target problem."""
        entries = list(attempt["targets"].values())
        if not entries:
            return
        if any(entry["outcome"] == "found" for entry in entries):
            attempt.update(outcome="found", reason=FOUND_REASON)
            return
        for outcome in PAGE_OUTCOME_ORDER:
            for entry in entries:
                if entry["outcome"] == outcome:
                    attempt.update(outcome=outcome, reason=entry["reason"])
                    return
        attempt.update(outcome="no_matching_tag", reason=NO_MATCH_REASON)
