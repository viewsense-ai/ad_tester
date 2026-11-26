import asyncio
import time
from contextlib import suppress
from uuid import uuid4

from playwright.async_api import Error as PlaywrightError

from app.errors import ApiError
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
        search = PlacementSearch(self.settings, self.browser_service, self.assistant, request)
        return await search.run()


class PlacementSearch:
    """One bounded search. Mutable observations never cross request or page boundaries."""
    def __init__(self, settings, browser_service, assistant, request):
        self.settings = settings
        self.browser_service = browser_service
        self.assistant = assistant
        self.request = request
        self.homepage = homepage_url(request.url.strip())
        self.deadline = time.monotonic() + settings.ad_search_timeout_seconds
        self.context = None
        self.proxy = PublicNetworkProxy()
        self.open_pages = []
        self.visited = set()
        self.links = []
        self.image = None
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
        self.result = {
            "browser_mode": "playwright",
            "status": "not_found", "requested_url": request.url.strip(), "homepage_url": self.homepage,
            "publisher_id": request.publisher_id, "slot_id": request.slot_id,
            "found_page_type": None, "final_url": None, "captured_at": None,
            "screenshot": None, "evidence": None, "attempts": [], "warnings": [],
        }

        self.result.update(search_id=self.search_id, access=None, recovery=self.recovery.summary, coverage_complete=True)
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

    def warn(self, message):
        if message not in self.result["warnings"] and len(self.result["warnings"]) < 30:
            self.result["warnings"].append(message)

    async def run(self):
        await validate_public_url(self.request.url.strip())
        self.log("search_start")
        try:
            async with asyncio.timeout(self.remaining()):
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
                home = await self.visit(self.homepage, "home")
                if self.result["status"] == "found":
                    return self.result, self.image
                if not home or not home.get("access_ok"):
                    self.warn("Homepage discovery was unavailable; article and category coverage was not completed.")
                    return self.finish(), None
                await self.prepare_candidates()
                while self.pending_articles and not self.recovery.stop_host:
                    url = self.pending_articles.pop(0)
                    opened = await self.visit(url, "article")
                    if self.result["status"] == "found":
                        return self.result, self.image
                    if opened and opened.get("deferred"):
                        self.deferred.append(opened)
                while self.category_budget > 0 and not self.recovery.stop_host and (self.deferred or self.pending_categories):
                    if self.deferred:
                        self.category_budget -= 1
                        await self.resume_category(self.deferred.pop(0))
                    else:
                        url = self.pending_categories.pop(0)
                        if normalize_url(url) in self.visited:
                            continue
                        self.category_budget -= 1
                        await self.visit(url, "category")
                    if self.result["status"] == "found":
                        return self.result, self.image
                if self.recovery.stop_host:
                    self.log("host_navigation_stopped", denial_count=self.recovery.denials)
                return self.finish(), None
        except TimeoutError:
            self.cleanup_reason = "budget_exhausted"
            self.incomplete = True
            self.result.update(status="budget_exhausted", coverage_complete=False)
            self.warn("The overall search deadline was reached; this is not complete website coverage.")
            for attempt in self.result["attempts"]:
                if attempt["outcome"] == "inspecting":
                    attempt.update(outcome="budget_exhausted", reason="Overall search deadline reached.")
            return self.result, None
        except asyncio.CancelledError as error:
            self.cleanup_reason = self.cancellation_reason(error)
            raise
        except PlaywrightError:
            self.cleanup_reason = self.unexpected_close or "browser_failed"
            raise ApiError(502, "BROWSER_FAILED", "Could not start or use the capture browser.") from None
        except Exception:
            self.cleanup_reason = self.unexpected_close or "exception"
            raise
        finally:
            self.cleanup_started = True
            self.cleanup_reason = self.cleanup_reason or self.unexpected_close or (
                "budget_exhausted" if self.result["status"] == "budget_exhausted" else
                "search_completed")
            self.finalize_stages()
            self.finalize_summary()
            self.result["cleanup_reason"] = self.cleanup_reason
            self.log("cleanup_start", cleanup_reason=self.cleanup_reason, status=self.result["status"])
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

    def finish(self):
        attempts = self.result["attempts"]
        self.result["coverage_complete"] = not self.incomplete
        if self.result["status"] == "budget_exhausted" or self.remaining() <= 0 or any(a["outcome"] in ("page_budget_exhausted", "budget_exhausted") for a in attempts):
            self.result["status"] = "budget_exhausted"
            self.result["coverage_complete"] = False
        elif self.incomplete:
            state = (self.result.get("access") or {}).get("state")
            self.result["status"] = "blocked" if state in ("challenge", "access_denied", "rate_limited", "authentication_required") else "incomplete"
        elif any(a["outcome"] in ("target_unverified", "obstructed", "target_changed") for a in attempts):
            self.result["status"] = "target_unverified"
        elif any(a["outcome"] == "page_budget_exhausted" for a in attempts):
            self.result["status"] = "budget_exhausted"
        return self.result

    def finalize_stages(self):
        stages = {}
        for stage in ("article", "category"):
            attempts = [a for a in self.result["attempts"] if a["page_type"] == stage]
            count = self.stage_candidates[stage]
            record = {"attempt_count": len(attempts), "candidates_discovered": count,
                      "status": "attempted" if attempts else "skipped", "reason": None, "reason_code": None}
            if not attempts:
                if self.result["status"] == "found":
                    code, reason = "target_already_found", "A verified target was found before this stage."
                elif self.result["status"] == "budget_exhausted":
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
        if self.result["status"] == "found":
            summary = "Verified placement captured."
        elif self.result["status"] == "budget_exhausted":
            summary = "The inspection or search time budget was exhausted. Search coverage incomplete."
        elif discovered:
            home = homes[-1]
            summary = "Homepage inspected; target not observed." if home["outcome"] == "no_matching_tag" else "Homepage access restored and links discovered."
            blocked_articles = any(a["page_type"] == "article" and a.get("uninspectable") and a["outcome"] != "destination_mismatch" for a in attempts)
            blocked_categories = any(a["page_type"] == "category" and a.get("uninspectable") and a["outcome"] != "destination_mismatch" for a in attempts)
            if blocked_articles:
                summary += " Article access blocked."
            if blocked_categories:
                summary += " Category access blocked."
            if any(a["outcome"] == "destination_mismatch" for a in attempts):
                summary += " A requested destination redirected to the homepage and was not inspected."
            if not self.result["coverage_complete"]:
                summary += " Search coverage incomplete."
        else:
            summary = "Homepage access was not restored. Search coverage incomplete."
        self.result["summary"] = summary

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
                   "visit_id": str(uuid4()), "attempt_id": str(uuid4())}
        self.result["attempts"].append(attempt)
        return attempt

    async def visit(self, url, stage):
        self.current_url, self.current_stage = url, stage
        attempt = self.attempt(url, stage)
        start = time.monotonic()
        opened = None
        try:
            async with asyncio.timeout(self.remaining()):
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
            async with asyncio.timeout(self.remaining()):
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
        detector = ViewSenseDetector(self.request.publisher_id, self.request.slot_id)
        await asyncio.sleep(self.settings.screenshot_render_delay_ms / 1000)
        screenshots_tried = 0
        changed = False
        at_bottom = False
        scrolls = 0
        for _ in range(self.settings.ad_max_scroll_steps + 3):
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
            retry_here = False
            opened["navigator"].check_current_page()
            candidates = await detector.candidates(page, observer)
            attempt["identity_seen"] = detector.identity_seen
            attempt["inspection"]["exact_tag_seen"] = detector.matching_tag_seen
            attempt["inspection"]["render_association_identified"] = attempt["inspection"]["render_association_identified"] or bool(candidates)
            try:
                for candidate in candidates:
                    await candidate.element.scroll_into_view_if_needed(timeout=2000)
                    await candidate.element.evaluate("e => e.scrollIntoView({block:'center', inline:'center', behavior:'instant'})")
                    await asyncio.sleep(min(0.2, self.settings.ad_scroll_pause_ms / 1000))
                    state = await candidate.state()
                    attempt["inspection"]["target_visible"] = attempt["inspection"]["target_visible"] or bool(state.get("visible"))
                    attempt["inspection"]["loaded_media_seen"] = attempt["inspection"]["loaded_media_seen"] or bool(state.get("media"))
                    detector.obstructed = detector.obstructed or state.get("obstructed", False)
                    if not state.get("identity") or not state.get("visible") or not state.get("media"):
                        continue
                    if screenshots_tried >= 2:
                        continue
                    problem = observer.target_problem(self.request.publisher_id, self.request.slot_id)
                    if problem:
                        attempt["target_access"] = problem
                        attempt["uninspectable"] = True
                        attempt.update(outcome="target_unverified", reason="The target ad resource is blocked; publisher document access remains separate.")
                        self.incomplete = True
                        self.result["coverage_complete"] = False
                        return
                    generation = opened["access_generation"]
                    if not await self.ensure_access(opened):
                        return
                    if generation != opened["access_generation"]:
                        changed = True
                        retry_here = True
                        break
                    screenshots_tried += 1
                    before = await candidate.state()
                    if not all(before.get(key) for key in ("identity", "visible", "media")):
                        continue
                    try:
                        image = await page.screenshot(type="png", full_page=False, timeout=5000) if self.request.capture_screenshot else None
                    except PlaywrightError:
                        if not self.request.capture_recording:
                            raise ApiError(502, "SCREENSHOT_FAILED", "Could not capture the verified placement.") from None
                        image = None
                        self.warn("Screenshot capture failed; recording will still be attempted.")
                    if not await self.ensure_access(opened, recover=False):
                        return
                    after = await candidate.state()
                    opened["navigator"].check_current_page()
                    if not all(after.get(key) for key in ("identity", "visible", "media")) or before.get("signature") != after.get("signature"):
                        changed = True
                        retry_here = True
                        continue
                    evidence = await candidate.evidence(after, observer)
                    if not evidence["bounding_box"] or not evidence["network"]:
                        changed = True
                        retry_here = True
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
                                return
                            recorded_state = await candidate.state()
                            if not all(recorded_state.get(key) for key in ("identity", "visible", "media")) or recorded_state.get("signature") != after.get("signature"):
                                raise ApiError(422, "RECORDING_TARGET_CHANGED", "The target changed while recording.")
                            self.result["_video_bytes"] = video
                            self.result["recording"] = metadata
                            recording_diagnostics.update(stage="completed", status="completed")
                            if metadata.get("scroll_distance_pixels") == 0:
                                self.warn("Page boundaries or the ad position prevented safe scrolling; the recording kept the verified ad still.")
                        except (ApiError, PlaywrightError, OSError, TimeoutError) as error:
                            code = error.code if isinstance(error, ApiError) else "RECORDING_TIMEOUT" if isinstance(error, TimeoutError) else "RECORDING_BROWSER_ERROR"
                            recording_diagnostics.update(status="failed", code=code, error_type=type(error).__name__)
                            if isinstance(error, OSError):
                                recording_diagnostics["errno"] = error.errno
                            self.log("recording_failed", opened, code=code, stage=recording_diagnostics["stage"])
                            message = error.message if isinstance(error, ApiError) else "Recording timed out." if isinstance(error, TimeoutError) else "The browser could not complete recording."
                            self.warn(f"{message} ({code})" + (" The verified screenshot is preserved." if image else " No verified recording was saved."))
                            if not image:
                                attempt.update(outcome="target_unverified", reason="The placement was observed but no verified recording was saved.")
                                return
                    attempt.update(outcome="found", reason="Exact placement, successful ViewSense request, and visible loaded creative verified.")
                    found_kind = "home" if stage == "home" else attempt["classification"]
                    self.result.update(status="found", found_page_type=found_kind, final_url=page.url, evidence=evidence)
                    self.image = image
                    return
            finally:
                for candidate in candidates:
                    await candidate.element.dispose()
            if stage == "home":
                self.links.extend(await page.evaluate(DISCOVER_LINKS))
            if retry_here and screenshots_tried < 2:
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
            attempt["inspection"]["scroll_count"] = scrolls
            self.log("scroll_step", opened, scroll_count=scrolls, before=movement["before"], after=settled["y"],
                     document_height=settled["document_height"], at_bottom=at_bottom)
        problem = observer.target_problem(self.request.publisher_id, self.request.slot_id)
        if problem:
            attempt["target_access"] = problem
            attempt["uninspectable"] = True
            attempt.update(outcome="target_unverified", reason="The target ad resource is blocked; publisher document access remains separate.")
            self.incomplete = True
            self.result["coverage_complete"] = False
            return
        if observer.worker_seen:
            self.warn("Worker-mediated traffic was observed; missing attributable network evidence remains unverified.")
        if changed:
            attempt.update(outcome="target_changed", reason="The target changed or disappeared during capture; its screenshot was discarded.")
        elif detector.obstructed:
            attempt.update(outcome="obstructed", reason="The matching target was covered, clipped, or outside the visible viewport.")
        elif detector.identity_seen:
            attempt.update(outcome="target_unverified", reason="Exact identity seen, but a loaded visible creative and attributable successful request were not both verified.")
        else:
            attempt.update(outcome="no_matching_tag", reason="No exact target placement was observed within this page's inspection limits.")
