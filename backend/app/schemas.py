from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class ScreenshotRequest(BaseModel):
    url: str = Field(min_length=1, max_length=4096)


class ScreenshotResponse(BaseModel):
    id: str
    requested_url: str
    final_url: str
    captured_at: datetime
    content_type: str = "image/png"
    width: int = 1440
    height: int = 900
    size_bytes: int
    preview_url: str
    download_url: str
    expires_at: datetime


class CaptureOptions(BaseModel):
    capture_screenshot: bool = True
    capture_recording: bool = False

    @model_validator(mode="after")
    def require_output(self):
        if not self.capture_screenshot and not self.capture_recording:
            raise ValueError("Select a screenshot, a recording, or both")
        return self


def _validate_placement_id(value):
    if not isinstance(value, str):
        raise ValueError("Placement IDs must be strings")
    value = value.strip()
    if not value or not value.isascii() or not value.isdigit():
        raise ValueError("Placement IDs must contain only digits")
    return value


class AdScreenshotRequest(CaptureOptions):
    url: str = Field(min_length=1, max_length=4096)
    publisher_id: str = Field(min_length=1, max_length=32)
    slot_id: str = Field(min_length=1, max_length=32)
    # Legacy auto requests now use only Playwright; extension has its own endpoint.
    method: Literal["auto", "playwright"] = "playwright"

    @field_validator("publisher_id", "slot_id", mode="before")
    @classmethod
    def validate_id(cls, value):
        return _validate_placement_id(value)


class PlacementTarget(BaseModel):
    publisher_id: str = Field(min_length=1, max_length=32)
    slot_id: str = Field(min_length=1, max_length=32)

    @field_validator("publisher_id", "slot_id", mode="before")
    @classmethod
    def validate_id(cls, value):
        return _validate_placement_id(value)


class MultiPlacementRequest(CaptureOptions):
    url: str = Field(min_length=1, max_length=4096)
    targets: list[PlacementTarget] = Field(min_length=1, max_length=40)

    @field_validator("targets", mode="after")
    @classmethod
    def dedupe_targets(cls, targets):
        seen = set()
        unique = []
        for target in targets:
            key = (target.publisher_id, target.slot_id)
            if key not in seen:
                seen.add(key)
                unique.append(target)
        return unique

    @classmethod
    def from_single(cls, request: AdScreenshotRequest) -> "MultiPlacementRequest":
        options = request.model_dump(include=set(CaptureOptions.model_fields))
        return cls(
            url=request.url,
            targets=[
                PlacementTarget(publisher_id=request.publisher_id, slot_id=request.slot_id)
            ],
            **options,
        )
