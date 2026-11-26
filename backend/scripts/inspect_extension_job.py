"""Read sanitized state from a known, owned diagnostic Chrome endpoint."""
import argparse
import asyncio
import json
from pathlib import Path

from playwright.async_api import async_playwright


async def run(port):
    async with async_playwright() as playwright:
        browser = await playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=5000)
        for worker in browser.contexts[0].service_workers:
            if not worker.url.startswith("chrome-extension://"):
                continue
            name = await worker.evaluate("() => chrome.runtime.getManifest().name")
            if name != "ViewSense Capture Fallback":
                continue
            snapshot = await worker.evaluate("""() => activeJob ? ({
                remaining_ms: activeJob.deadline - Date.now(),
                attempts: activeJob.attempts,
                root_failure: activeJob.rootFailure,
                injected_documents: activeJob.injected.size,
                network: Array.from(activeJob.requests.values()).map(record => {
                    const url = new URL(record.url);
                    return {host:url.hostname,path:url.pathname,status:record.status,
                        publisher_id:url.searchParams.get('pub_id'),slot_id:url.searchParams.get('slotid'),
                        frame_id:record.frame_id,document_id:record.document_id};
                })
            }) : ({active:false})""")
            path = Path(__file__).resolve().parents[2] / ".data/diagnostics/itv-extension-inflight.json"
            path.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
            print(json.dumps(snapshot, indent=2), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int)
    asyncio.run(run(parser.parse_args().port))
