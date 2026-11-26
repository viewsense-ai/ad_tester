"""Bounded lifecycle diagnostics; never log page text, headers, cookies or exceptions."""
import json
import logging
import time
from datetime import datetime, timezone
from uuid import uuid4

from app.services.network_observer import redact_url

logger = logging.getLogger("uvicorn.error.placement")


class SearchTrace:
    def __init__(self, search_id, limit=200):
        self.search_id = search_id
        self.run_id = str(uuid4())
        self.limit = limit
        self.events = []
        self.started = time.monotonic()

    def emit(self, event, **details):
        # Reserve a bounded tail for the events that explain why owned work closed.
        terminal = event in ("cleanup_start", "cleanup_end", "context_closed", "browser_disconnected", "page_crashed")
        reserve = min(12, self.limit // 4)
        if len(self.events) >= self.limit or not terminal and len(self.events) >= self.limit - reserve:
            return
        record = {"search_id": self.search_id, "run_id": self.run_id, "event": event,
                  "observed_at": datetime.now(timezone.utc).isoformat(),
                  "elapsed_ms": round((time.monotonic() - self.started) * 1000)}
        for key, value in details.items():
            if key.endswith("url") and isinstance(value, str):
                value = redact_url(value)
            if isinstance(value, str):
                value = value[:1000]
            record[key] = value
        self.events.append(record)
        logger.info("Placement trace: %s", json.dumps(record, ensure_ascii=True))
