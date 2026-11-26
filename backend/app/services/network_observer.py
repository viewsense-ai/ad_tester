"""Small, per-page network records. No headers, cookies, or response bodies are retained."""
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit


def redact_url(raw):
    try:
        url = urlsplit(raw)
        query = parse_qs(url.query, keep_blank_values=True)
        safe = {}
        for name, values in list(query.items())[:20]:
            value = values[0]
            safe[name[:40]] = value if name in ("pub_id", "publisher_id", "slotid") and value.isascii() and value.isdigit() and len(value) <= 32 else "[redacted]"
        path = "/".join(part if len(part) <= 80 else "[redacted]" for part in url.path.split("/"))
        return urlunsplit((url.scheme, url.netloc.split("@")[-1], path[:400], urlencode(safe), ""))[:1000]
    except ValueError:
        return "[invalid URL]"


class NetworkObserver:
    def __init__(self, page, visit_id, limit=120):
        self.page = page
        self.visit_id = visit_id
        self.limit = limit
        self.records = {}
        self.frames = {}
        self.worker_seen = False
        page.on("request", self.request)
        page.on("response", self.response)
        page.on("requestfailed", self.failed)

    def request(self, request):
        if "viewsense" not in request.url.lower() or len(self.records) >= self.limit:
            return
        query = parse_qs(urlsplit(request.url).query)
        try:
            frame = request.frame
        except Exception:
            frame = None
            self.worker_seen = True
        key = request
        self.frames[key] = frame
        publisher = query.get("pub_id", query.get("publisher_id", [None]))[0]
        slot = query.get("slotid", [None])[0]
        publisher = publisher if publisher and publisher.isascii() and publisher.isdigit() and len(publisher) <= 32 else None
        slot = slot if slot and slot.isascii() and slot.isdigit() and len(slot) <= 32 else None
        # These parameter names were verified in the public v5 loader.
        self.records[key] = {
            "visit_id": self.visit_id,
            "url": redact_url(request.url),
            "resource_type": request.resource_type,
            "is_ad_request": urlsplit(request.url).path.startswith("/api/v1/request/"),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "frame_url": redact_url(frame.url) if frame else None,
            "publisher_id": publisher,
            "slot_id": slot,
            "status": None,
            "failure": None,
        }

    def response(self, response):
        record = self.records.get(response.request)
        if record:
            record["status"] = response.status
            headers = getattr(response, "headers", {})
            if isinstance(headers, dict):
                record["challenge"] = headers.get("cf-mitigated", "").lower() == "challenge"
            record["from_service_worker"] = response.from_service_worker
            self.worker_seen = self.worker_seen or response.from_service_worker

    def failed(self, request):
        record = self.records.get(request)
        if record:
            # Failure strings can contain URLs. Keep only the diagnostic category.
            record["failure"] = "request_failed"

    def matching(self, frame, publisher_id, slot_id):
        return [record for key, record in self.records.items()
                if self.frames[key] == frame
                and record["is_ad_request"]
                and record["publisher_id"] == publisher_id
                and record["slot_id"] == slot_id
                and record["status"] is not None
                and 200 <= record["status"] < 300
                and not record["failure"] and not record.get("challenge")]

    def target_problem(self, publisher_id, slot_id):
        records = [record for record in self.records.values() if record["is_ad_request"]
                   and record["publisher_id"] == publisher_id and record["slot_id"] == slot_id]
        if not records:
            return None
        latest = records[-1]
        if latest.get("challenge") or latest["status"] in (401, 403, 429):
            return {"state": "challenge" if latest.get("challenge") else "access_denied",
                    "http_status": latest["status"], "reason": "Target placement request was challenged or denied."}
        return None

    def stop(self):
        self.page.remove_listener("request", self.request)
        self.page.remove_listener("response", self.response)
        self.page.remove_listener("requestfailed", self.failed)
