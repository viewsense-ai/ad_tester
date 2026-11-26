"""Check Chrome's screenshot API on public URLs; saves local diagnostics only."""
import argparse
import asyncio
import base64
import json
from pathlib import Path
import socket
import subprocess
import tempfile

from playwright.async_api import async_playwright

from app.services.chrome_search_session import ChromeSearchSession, browser_endpoint, installed_chrome
from app.services.url_safety import validate_public_url


async def run(urls):
    for url in urls:
        await validate_public_url(url)
    root = Path(__file__).resolve().parents[2]
    directory = root / ".data" / "diagnostics"
    directory.mkdir(parents=True, exist_ok=True)
    profile = tempfile.mkdtemp(prefix="extension-capability-", dir=directory)
    owned = ChromeSearchSession()
    results = []
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    try:
        owned.process = subprocess.Popen([str(installed_chrome()), f"--user-data-dir={profile}",
            f"--remote-debugging-port={port}", "--remote-debugging-address=127.0.0.1",
            "--enable-unsafe-extension-debugging", "--no-first-run", "--no-default-browser-check", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        endpoint = None
        for _ in range(60):
            try:
                endpoint = await asyncio.to_thread(browser_endpoint, port)
                break
            except OSError:
                await asyncio.sleep(0.2)
        owned.playwright = await async_playwright().start()
        owned.browser = await owned.playwright.chromium.connect_over_cdp(endpoint, timeout=10000)
        cdp = await owned.browser.new_browser_cdp_session()
        loaded = await cdp.send("Extensions.loadUnpacked", {"path": str(root / "extension" / "viewsense-capture")})
        context = owned.context = owned.browser.contexts[0]
        worker_url = "chrome-extension://" + loaded["id"] + "/background.js"
        worker = next((worker for worker in context.service_workers if worker.url == worker_url), None)
        if worker is None:
            worker = await context.wait_for_event("serviceworker", predicate=lambda worker: worker.url == worker_url, timeout=10000)
        permissions = await worker.evaluate("() => chrome.permissions.getAll()")
        print("Granted screenshot host permissions:", permissions.get("origins", []), flush=True)
        for index, url in enumerate(urls):
            tab = await worker.evaluate("url => chrome.tabs.create({url, active:true})", url)
            await asyncio.sleep(8)
            current = await worker.evaluate("tab => chrome.tabs.get(tab.id)", tab)
            result = {"requested_url": url, "diagnostic_only": True, "ad_verified": False,
                      "granted_origins": permissions.get("origins", []), "final_url": current.get("url")}
            try:
                capture = await worker.evaluate("""async tab => {
                    try {return {image:await chrome.tabs.captureVisibleTab(tab.windowId,{format:'png'})};}
                    catch(error) {return {error:String(error.message).replace(/https?:\\/\\/\\S+/g,'[URL]').slice(0,300)};}
                }""", tab)
                if capture.get("error"):
                    result.update(capture_succeeded=False, error_message=capture["error"])
                    results.append(result)
                    print("Screenshot API:", url, capture["error"], flush=True)
                    continue
                data = base64.b64decode(capture["image"].split(",", 1)[1])
                path = directory / f"extension-capability-{index}.png"
                path.write_bytes(data)
                result.update(capture_succeeded=True, size_bytes=len(data), screenshot=str(path))
            except Exception as error:
                result.update(capture_succeeded=False, error_category=type(error).__name__)
            results.append(result)
            print("Screenshot capability:", url, result["capture_succeeded"], flush=True)
    finally:
        await owned.close()
        (directory / "extension-screenshot-capabilities.json").write_text(json.dumps(results, indent=2), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("urls", nargs="+")
    asyncio.run(run(parser.parse_args().urls))
