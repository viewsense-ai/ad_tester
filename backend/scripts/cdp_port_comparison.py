"""Bounded launch-port comparison with application network protections intact."""

import argparse
import asyncio
import json
from pathlib import Path
import socket
import subprocess
import tempfile

from app.services.access_detector import AccessDetector
from app.services.chrome_search_session import PROFILE, ChromeSearchSession, browser_endpoint, installed_chrome
from app.services.public_proxy import PublicNetworkProxy
from app.services.safe_navigation import SafeNavigator
from app.services.url_safety import validate_public_url
from playwright.async_api import async_playwright


OUTPUT = Path(__file__).resolve().parents[2] / ".data" / "diagnostics"


async def inspect(url, dynamic_port, reuse_profile=False):
    proxy = PublicNetworkProxy()
    owned = ChromeSearchSession()
    profile = PROFILE if reuse_profile else Path(tempfile.mkdtemp(prefix="cdp-port-check-", dir=OUTPUT))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        selected_port = listener.getsockname()[1]
    argument_port = 0 if dynamic_port else selected_port
    label = "retained-zero" if reuse_profile else "zero" if dynamic_port else "explicit"
    result = {"variant": label, "diagnostic_only": True, "ad_evidence": False}
    try:
        options = await proxy.start()
        arguments = [str(installed_chrome()), f"--user-data-dir={profile}",
                     f"--remote-debugging-port={argument_port}", "--remote-debugging-address=127.0.0.1",
                     "--no-first-run", "--no-default-browser-check",
                     f"--proxy-server={options['server']}", "--proxy-bypass-list=<-loopback>",
                     "--disable-quic", "about:blank"]
        owned.process = subprocess.Popen(arguments, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        endpoint = None
        for _ in range(60):
            if owned.process.poll() is not None:
                raise RuntimeError("Diagnostic Chrome exited")
            try:
                port = int((profile / "DevToolsActivePort").read_text().splitlines()[0]) if dynamic_port else selected_port
                endpoint = await asyncio.to_thread(browser_endpoint, port)
                break
            except (OSError, ValueError, KeyError, IndexError):
                await asyncio.sleep(0.2)
        if not endpoint:
            raise RuntimeError("No local Chrome endpoint")
        owned.playwright = await async_playwright().start()
        owned.browser = await owned.playwright.chromium.connect_over_cdp(endpoint, timeout=10000)
        owned.context = owned.browser.contexts[0]
        page = await owned.context.new_page()
        await page.set_viewport_size({"width": 1440, "height": 900})
        result["native_browser_properties"] = await page.evaluate(
            "() => ({webdriver:navigator.webdriver, user_agent:navigator.userAgent})")
        navigator = SafeNavigator(page, url)
        await navigator.install()
        await navigator.navigate(url)
        await asyncio.sleep(3)
        observation = await AccessDetector().inspect(page, navigator)
        result["access"] = observation.model_dump(exclude={"excerpt"})
        image = OUTPUT / f"cdp-port-{label}.png"
        await page.screenshot(path=str(image), timeout=10000)
        result["screenshot"] = str(image)
        result["browser_version"] = owned.browser.version
        print(label, "webdriver:", result["native_browser_properties"]["webdriver"],
              "status:", observation.http_status, "access:", observation.state, flush=True)
    finally:
        await owned.close()
        await proxy.close()
    return result


async def run(url, existing_profile_only=False):
    await validate_public_url(url)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    results = []
    for dynamic_port in ((True,) if existing_profile_only else (True, False)):
        result = await inspect(url, dynamic_port, reuse_profile=existing_profile_only)
        results.append(result)
        # Do not continue diagnostic traffic after rate limiting.
        if result.get("access", {}).get("state") == "rate_limited":
            break
    path = OUTPUT / ("cdp-retained-profile.json" if existing_profile_only else "cdp-port-comparison.json")
    path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Report:", path, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--existing-profile-only", action="store_true")
    args = parser.parse_args()
    asyncio.run(run(args.url, args.existing_profile_only))
