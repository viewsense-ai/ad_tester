from typing import Literal
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field

AccessState = Literal[
    "accessible", "challenge", "access_denied", "rate_limited", "transient_error",
    "consent_required", "authentication_required", "unknown",
]
RecoveryAction = Literal["continue", "wait_and_retry", "report_blocked"]


class AccessObservation(BaseModel):
    state: AccessState
    reason: str
    http_status: int | None = None
    final_url: str = ""
    page_title: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    provider: str | None = None
    ai_used: bool = False
    observed_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    usable_document: bool = False
    excerpt: str = Field(default="", exclude=True)

    def permits_inspection(self):
        return self.usable_document and self.state in ("accessible", "consent_required")


class AccessAdvice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    classification: AccessState
    recommended_action: RecoveryAction
    reason: str = Field(min_length=1, max_length=240)
