"""Isolated access experiment. Does not change the application or verify ads."""

import argparse
import asyncio
import base64
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
from urllib.parse import urlsplit
from urllib.request import urlopen

from playwright.async_api import async_playwright
from websockets.asyncio.client import connect


ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / ".data" / "diagnostics"
SNAPSHOT = """(() => ({
    url: location.href,
    title: document.title,
    user_agent: navigator.userAgent,
    document_status: performance.getEntriesByType('navigation')[0]?.responseStatus,
    visible_text: (document.body?.innerText || '').slice(0, 1600),
    links: Array.from(document.querySelectorAll('a[href]'))
        .map(a => ({url: a.href, text: a.innerText.trim()}))
        .filter(a => a.text.length > 20).slice(0, 300)
}))()"""


def get_json(endpoint):
    with urlopen(endpoint, timeout=3) as response:
        return json.load(response)


async def command(connection, method, params=None):
    await connection.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
    while True:
        message = json.loads(await asyncio.wait_for(connection.recv(), 10))
        if message.get("id") == 1:
            if "error" in message:
                raise RuntimeError(message["error"]["message"])
            return message.get("result", {})


def describe(snapshot):
    text = (snapshot["title"] + " " + snapshot["visible_text"]).lower()
    if "sorry, you have been blocked" in text or "access denied" in text:
        snapshot["access"] = "explicit_denial"
    elif "just a moment" in text or "verify you are human" in text:
        snapshot["access"] = "challenge"
    elif snapshot.get("document_status", 0) >= 400:
        snapshot["access"] = "http_error"
    elif len(snapshot["visible_text"]) > 500 and snapshot["links"]:
        snapshot["access"] = "publisher_content_candidate_requires_visual_check"
    else:
        snapshot["access"] = "inconclusive"
    return snapshot


async def before_attach(target, label):
    async with connect(target["webSocketDebuggerUrl"], max_size=8_000_000) as connection:
        result = await command(connection, "Runtime.evaluate", {
            "expression": SNAPSHOT, "returnByValue": True,
        })
        snapshot = describe(result["result"]["value"])
        screenshot = await command(connection, "Page.captureScreenshot", {"format": "png"})
        path = OUTPUT / f"cdp-{label}-before.png"
        path.write_bytes(base64.b64decode(screenshot["data"]))
        snapshot["screenshot"] = str(path)
        return snapshot


async def run(args):
    OUTPUT.mkdir(parents=True, exist_ok=True)
    profile = Path(tempfile.mkdtemp(prefix="cdp-access-profile-", dir=OUTPUT))
    chrome_paths = [
        Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        Path("C:/Program Files (x86)/Google/Chrome/Application/chrome.exe"),
    ]
    chrome = next(path for path in chrome_paths if path.is_file())
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    endpoint = f"http://127.0.0.1:{port}"
    launch = [str(chrome), f"--user-data-dir={profile}",
              f"--remote-debugging-port={port}", "--remote-debugging-address=127.0.0.1",
              "--no-first-run", "--no-default-browser-check"]
    report = {"diagnostic_only": True, "ad_evidence": False,
              "personal_profile_used": False, "profile": str(profile),
              "launch_arguments": launch[1:], "observations": []}
    process = subprocess.Popen(launch + [args.url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    version = None
    try:
        for _ in range(40):
            try:
                version = await asyncio.to_thread(get_json, endpoint + "/json/version")
                break
            except OSError:
                await asyncio.sleep(0.5)
        if version is None:
            raise RuntimeError("Chrome debugging endpoint did not become available")
        report["browser_version"] = version["Browser"]
        await asyncio.sleep(10)
        targets = await asyncio.to_thread(get_json, endpoint + "/json/list")
        home = next(target for target in targets if target["type"] == "page"
                    and urlsplit(target["url"]).hostname == urlsplit(args.url).hostname)
        baseline = await before_attach(home, "home")
        report["observations"].append({"stage": "home_before_playwright", **baseline})
        article_url = args.article_url
        if not article_url:
            for link in baseline["links"]:
                parsed = urlsplit(link["url"])
                if parsed.hostname == urlsplit(args.url).hostname and re.search(r"/\d{5,}/?$", parsed.path):
                    article_url = link["url"]
                    break
        owned_targets = [("home", home)]
        if article_url:
            if urlsplit(article_url).hostname != urlsplit(args.url).hostname:
                raise ValueError("Article must belong to the same publisher host")
            subprocess.run(launch + ["--new-tab", article_url], timeout=10,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            await asyncio.sleep(10)
            targets = await asyncio.to_thread(get_json, endpoint + "/json/list")
            article = next(target for target in targets if target["type"] == "page"
                           and target["id"] != home["id"]
                           and urlsplit(target["url"]).hostname == urlsplit(args.url).hostname)
            baseline_article = await before_attach(article, "article")
            report["observations"].append({"stage": "article_before_playwright", **baseline_article})
            owned_targets.append(("article", article))
        else:
            report["article_skip_reason"] = "No article URL supplied or discovered in accessible homepage"

        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(endpoint, timeout=10000)
            context = browser.contexts[0]
            for label, target in owned_targets:
                page = None
                for candidate in context.pages:
                    session = await context.new_cdp_session(candidate)
                    info = await session.send("Target.getTargetInfo")
                    await session.detach()
                    if info["targetInfo"]["targetId"] == target["id"]:
                        page = candidate
                        break
                if page is None:
                    raise RuntimeError("Original diagnostic tab was not retained")
                attached = describe(await page.evaluate(SNAPSHOT))
                report["observations"].append({"stage": label + "_attached_without_navigation", **attached})
                documents = []

                def observe(response):
                    if response.request.is_navigation_request() and response.frame == page.main_frame:
                        documents.append({"url": response.url, "status": response.status,
                                          "cf_mitigated": response.headers.get("cf-mitigated"),
                                          "ray_id": response.headers.get("cf-ray")})

                page.on("response", observe)
                error = None
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=25000)
                except Exception as failure:
                    error = type(failure).__name__
                await asyncio.sleep(5)
                after = describe(await page.evaluate(SNAPSHOT))
                path = OUTPUT / f"cdp-{label}-after.png"
                await page.screenshot(path=str(path), timeout=10000)
                report["observations"].append({"stage": label + "_playwright_reload",
                                                "documents": documents, "navigation_error": error,
                                                "screenshot": str(path), **after})
                page.remove_listener("response", observe)
            await browser.close()
    finally:
        # This endpoint belongs only to the dedicated process created above.
        if version:
            try:
                async with connect(version["webSocketDebuggerUrl"]) as connection:
                    await connection.send(json.dumps({"id": 1, "method": "Browser.close"}))
            except OSError:
                pass
        path = OUTPUT / "cdp-access-report.json"
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print("Diagnostic report:", path, flush=True)
        for item in report["observations"]:
            print(item["stage"], item.get("document_status"), item["access"], flush=True)


async def launch_control(args):
    """Compare a normal headed Playwright launch on the same two URLs."""
    OUTPUT.mkdir(parents=True, exist_ok=True)
    report = {"diagnostic_only": True, "ad_evidence": False, "observations": []}
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome", headless=False)
        try:
            context = await browser.new_context(no_viewport=True)
            report["browser_version"] = browser.version
            for label, url in [("home", args.url), ("article", args.article_url)]:
                if not url:
                    continue
                page = await context.new_page()
                response = await page.goto(url, wait_until="domcontentloaded", timeout=25000)
                await asyncio.sleep(5)
                snapshot = describe(await page.evaluate(SNAPSHOT))
                path = OUTPUT / f"cdp-control-{label}.png"
                await page.screenshot(path=str(path), timeout=10000)
                headers = response.headers if response else {}
                report["observations"].append({"stage": label, **snapshot,
                    "response_status": response.status if response else None,
                    "cf_mitigated": headers.get("cf-mitigated"),
                    "ray_id": headers.get("cf-ray"), "screenshot": str(path)})
        finally:
            await browser.close()
    path = OUTPUT / "cdp-launch-control-report.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Control report:", path, flush=True)
    for item in report["observations"]:
        print(item["stage"], item["response_status"], item["access"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("--article-url")
    parser.add_argument("--launch-control", action="store_true")
    arguments = parser.parse_args()
    if urlsplit(arguments.url).scheme != "https":
        parser.error("Supply a public HTTPS publisher URL")
    asyncio.run(launch_control(arguments) if arguments.launch_control else run(arguments))
