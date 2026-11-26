"""One protected publisher visit; local diagnostics only, never verified ad storage."""
import argparse
import asyncio
import json
from pathlib import Path
from uuid import uuid4
from urllib.parse import parse_qs, urlsplit

from app.services.access_detector import AccessDetector, safe_text
from app.services.chrome_search_session import ChromeSearchSession
from app.services.network_observer import NetworkObserver, redact_url
from app.services.public_proxy import PublicNetworkProxy
from app.services.safe_navigation import SafeNavigator
from app.services.url_safety import validate_public_url


async def run(url, label):
    await validate_public_url(url)
    proxy, owned = PublicNetworkProxy(), ChromeSearchSession()
    report = {"diagnostic_only": True, "frames": []}
    directory = Path(__file__).resolve().parents[2] / ".data" / "diagnostics"
    directory.mkdir(parents=True, exist_ok=True)
    observer = None
    try:
        async with asyncio.timeout(65):
            await owned.start(await proxy.start())
            page = await owned.context.new_page()
            await page.set_viewport_size({"width": 1440, "height": 900})
            observer = NetworkObserver(page, str(uuid4()))
            report["page_errors"] = []
            report["ad_request_summaries"] = []
            page.on("pageerror", lambda error: report["page_errors"].append(safe_text(str(error), 300)))

            def request_response(response):
                parsed = urlsplit(response.url)
                if not parsed.path.startswith("/api/v1/request"):
                    return
                query = parse_qs(parsed.query)
                report["ad_request_summaries"].append({"host": parsed.hostname, "path": parsed.path,
                    "publisher_id": query.get("pub_id", query.get("publisher_id")),
                    "slot_id": query.get("slotid", query.get("slot_id")), "status": response.status})

            page.on("response", request_response)
            navigator = SafeNavigator(page, url)
            await navigator.install()
            await navigator.navigate(url)
            await asyncio.sleep(6)
            access = await AccessDetector().inspect(page, navigator)
            report["access"] = access.model_dump(exclude={"excerpt"})
            report["frame_count"] = len(page.frames)
            for frame in page.frames[:30]:
                item = {"url": redact_url(frame.url)}
                try:
                    async with asyncio.timeout(1):
                        item.update(await frame.evaluate("""() => ({
                            tags: Array.from(document.querySelectorAll('script[data-pub-id],script[data-slotid]')).map(s => ({
                                publisher_id:s.getAttribute('data-pub-id'), slot_id:s.getAttribute('data-slotid'),
                                loader:new URL(s.src, location.href).origin + new URL(s.src, location.href).pathname,
                                type:s.type,claimed:s.getAttribute('data-adserve-rendered'),adzoic_claimed:s.getAttribute('data-adserve-tag'),
                                previous:s.previousElementSibling?.className,
                                integrity_present:!!s.integrity})),
                            sdk_version:window.AdServe?.version,
                            sdk_publisher:window.AdServe?._state?.config?.publisherId,
                            sdk_base:window.AdServe?._state?.config?.baseUrl,
                            sdk_initialized:!!window.AdServe?._state?.initialized,
                            sdk_consent_checked:!!window.AdServe?._state?.consentChecked,
                            wrappers:Array.from(document.querySelectorAll('.adserve-slot')).slice(0,20).map(s => ({
                                badge:s.querySelector('.adserve-badge')?.getAttribute('data-slot'),
                                box:{width:s.getBoundingClientRect().width,height:s.getBoundingClientRect().height},
                                iframes:s.querySelectorAll('iframe').length})),
                            sdk_slots:window.AdServe?._state?.slots instanceof Map ? Array.from(window.AdServe._state.slots.values()).map(s => ({
                                slot_id:String(s.slotId),loaded:!!s.loaded,connected:!!s.container?.isConnected})) : []
                        })"""))
                except Exception:
                    item["inspection"] = "unavailable"
                report["frames"].append(item)
            report["network"] = list(observer.records.values())
            await page.screenshot(path=str(directory / f"{label}-publisher-diagnostic.png"), timeout=10000)
    except TimeoutError:
        report["timeout"] = True
    finally:
        if observer:
            observer.stop()
        await owned.close()
        await proxy.close()
        (directory / f"{label}-publisher-diagnostic.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print("Access:", (report.get("access") or {}).get("state"), "frames:", report.get("frame_count"), flush=True)
        print("Placements:", [tag for frame in report["frames"] for tag in frame.get("tags", [])], flush=True)
        print("Observed placement requests:", [(r["publisher_id"],r["slot_id"],r["status"]) for r in report.get("network", []) if r["is_ad_request"]], flush=True)
        print("All provider request summaries:", report.get("ad_request_summaries"), flush=True)
        print("Page errors:", report.get("page_errors"), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--label", default="publisher")
    arguments = parser.parse_args()
    if not arguments.label.replace("-", "").isalnum():
        parser.error("Use a simple alphanumeric diagnostic label")
    asyncio.run(run(arguments.url, arguments.label))
