import asyncio
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from app.recovery_schemas import AccessAdvice
from app.services.access_detector import AccessDetector, safe_text


def retry_after_seconds(value, now=None):
    if not value:
        return None
    try:
        if value.strip().isdigit():
            return float(value.strip())
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0, (date - (now or datetime.now(timezone.utc))).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return None


class RecoveryController:
    def __init__(self, settings, assistant):
        self.settings = settings
        self.assistant = assistant
        self.detector = AccessDetector()
        self.seconds_used = 0.0
        self.ai_calls = 0
        self.denials = 0
        self.stop_host = False
        self.summary = {"attempted": False, "resolved": False, "actions": []}

    def available(self, remaining, opened):
        return max(0, min(remaining(), self.settings.recovery_max_automatic_seconds_per_search - self.seconds_used,
                          self.settings.recovery_max_automatic_seconds_per_page - opened.get("recovery_seconds_used", 0)))

    def observe_block(self, opened, observation):
        if observation.state == "access_denied" and not opened.get("denial_counted"):
            opened["denial_counted"] = True
            self.denials += 1
            self.stop_host = self.denials >= 2
        if observation.state == "rate_limited":
            self.stop_host = True
            self.summary["retryable"] = True
            self.summary["retry_after_seconds"] = retry_after_seconds(observation.headers.get("retry-after"))
    async def recover(self, opened, observation, remaining, reload_page, rotate_scope):
        report = {"attempted": False, "resolved": False, "actions": [],
                  "initial_state": observation.state}
        if observation.permits_inspection():
            return observation, report
        self.observe_block(opened, observation)
        if observation.state == "rate_limited":
            self.stop_host = True
            report["retryable"] = True
            report["retry_after_seconds"] = retry_after_seconds(observation.headers.get("retry-after"))
        if not self.settings.recovery_enabled:
            return observation, report
        start = time.monotonic()
        allowance = self.available(remaining, opened)
        if allowance <= 0:
            report["budget_exhausted"] = True
            return observation, report
        retries = opened.get("recovery_retries", 0)
        try:
            async with asyncio.timeout(allowance):
                if observation.state == "unknown" and self.ai_calls < self.settings.recovery_max_ai_calls_per_search:
                    if self.settings.gemini_enabled and self.settings.gemini_api_key.get_secret_value() and self.settings.gemini_model:
                        report["attempted"] = True
                        report["actions"].append("ai_classification")
                        self.ai_calls += 1
                        try:
                            async with asyncio.timeout(min(self.settings.recovery_ai_timeout_seconds, allowance)):
                                advice = AccessAdvice.model_validate(await self.assistant.classify_access({
                                    "http_status": observation.http_status, "final_url": observation.final_url,
                                    "page_title": observation.page_title, "visible_text": observation.excerpt,
                                }))
                            observation.ai_used = True
                            # AI cannot make an unknown document accessible or override headers.
                            if advice.classification == "accessible":
                                checked = await self.inspect_current(opened)
                                if checked.permits_inspection():
                                    observation = checked
                                    observation.ai_used = True
                            else:
                                observation.state = advice.classification
                                observation.reason = safe_text(advice.reason, 240)
                        except Exception:
                            report["warning"] = "AI access classification was unavailable or invalid; access remains uncertain."
                if observation.state == "challenge":
                    report["attempted"] = True
                    report["actions"].append("wait")
                    rotate_scope()
                    await asyncio.sleep(min(2, max(0, allowance - (time.monotonic() - start))))
                    observation = await self.inspect_current(opened)
                while observation.state in ("transient_error", "rate_limited") and retries < self.settings.recovery_max_retries_per_page:
                    delay = retry_after_seconds(observation.headers.get("retry-after"))
                    if delay is None:
                        delay = 1
                    left = min(remaining(), allowance - (time.monotonic() - start))
                    if delay + 0.1 >= left:
                        report.update(retryable=True, retry_after_seconds=delay, budget_exhausted=True)
                        break
                    report["attempted"] = True
                    report["actions"].append("wait_and_retry")
                    await asyncio.sleep(delay)
                    retries += 1
                    opened["recovery_retries"] = retries
                    await reload_page()
                    observation = await self.inspect_current(opened)
                if observation.permits_inspection():
                    report["resolved"] = True
                    self.stop_host = False
                elif observation.state == "rate_limited":
                    self.stop_host = True
                    report["retryable"] = True
        except TimeoutError:
            report["budget_exhausted"] = True
        finally:
            spent = time.monotonic() - start
            self.seconds_used += spent
            opened["recovery_seconds_used"] = opened.get("recovery_seconds_used", 0) + spent
            report["automatic_seconds"] = round(time.monotonic() - start, 3)
            for field in ("retryable", "retry_after_seconds"):
                if field in report:
                    self.summary[field] = report[field]
            self.summary["attempted"] = self.summary["attempted"] or report["attempted"]
            self.summary["resolved"] = report["resolved"]
            self.summary["actions"] = list(dict.fromkeys(self.summary["actions"] + report["actions"]))
        return observation, report

    async def inspect_current(self, opened):
        navigator = opened["navigator"]
        # Complete only already-validated same-publisher redirects; never reload a challenge repeatedly.
        if getattr(navigator, "redirect", None):
            await navigator.navigate(navigator.redirect)
        navigator.check_current_page()
        return await self.detector.inspect(opened["page"], navigator)

