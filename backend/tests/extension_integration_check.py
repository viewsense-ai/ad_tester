"""Real unpacked-extension test with controlled publisher responses and real MinIO.

Uses a separate test Chrome profile and a temporary API on port 8002. Never
installs into personal Chrome or changes the running project API.
"""
import asyncio
import argparse
import base64
import json
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
from zipfile import ZipFile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

import httpx
from playwright.async_api import async_playwright, expect
import uvicorn

from app.config import Settings
from app.main import create_app
from app.services.chrome_search_session import ChromeSearchSession, browser_endpoint, installed_chrome
from app.services.storage_service import StorageService
from app.services.url_safety import validate_public_url
from tests.test_ad_search import IMAGE, LOADER, document
from tests.test_spreadsheet_capture import tag, workbook


ROOT = Path(__file__).resolve().parents[2]


async def run(live_url=None, publisher_id="24", slot_id="167", extension_source=None, spreadsheet=False, recording=False):
    directory = ROOT / ".data" / "diagnostics"
    directory.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="extension-test-", dir=directory))
    extension = work / "extension"
    shutil.copytree(Path(extension_source) if extension_source else ROOT / "extension" / "viewsense-capture", extension)
    background = extension / "background.js"
    background.write_text(background.read_text(encoding="utf-8").replace(
        "http://127.0.0.1:8000/api/extension-searches/", "http://127.0.0.1:8002/api/extension-searches/"), encoding="utf-8")

    async def public_fixture(url):
        if urlsplit(url).hostname in ("publisher.example", "www.publisher.example"):
            return
        await validate_public_url(url)

    search_calls = []

    async def failed_search(request):
        search_calls.append(request)
        return {"status": "blocked", "requested_url": request.url, "homepage_url": request.url,
            "publisher_id": request.publisher_id, "slot_id": request.slot_id, "found_page_type": None,
            "final_url": None, "captured_at": None, "screenshot": None, "evidence": None,
            "attempts": [], "warnings": ["Controlled test: both browser methods failed."],
            "browser_fallback": {"attempted": True}}, None

    settings = Settings()
    extractor = None
    if spreadsheet:
        # Real Gemini extraction is verified separately with the supplied workbook.
        placements = [{"url": "https://publisher.example/", "publisher_id": "24", "slot_id": str(slot),
                       "size": "300x250", "source": f"Ads!C{index + 1}"}
                      for index, slot in enumerate((168, 167, 169, 101))]
        extractor = SimpleNamespace(extract=AsyncMock(return_value=placements))
    app = create_app(settings, capture_service=AsyncMock(), storage_service=StorageService(settings),
                     ad_search_service=SimpleNamespace(search=failed_search), workbook_extractor=extractor)
    if recording:
        @app.middleware("http")
        async def save_fixture_recording(request, call_next):
            if request.url.path.endswith("/finish"):
                payload = json.loads(await request.body())
                video = payload.get("recording")
                if isinstance(video, str) and video.startswith("data:video/webm;base64,"):
                    (directory / "extension-raw-recording.webm").write_bytes(base64.b64decode(video.split(",", 1)[1]))
            return await call_next(request)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=8002, log_level="error", access_log=False))
    owned = ChromeSearchSession()
    with patch("app.main.validate_public_url", public_fixture), \
         patch("app.services.extension_capture.validate_public_url", public_fixture), \
         patch("app.services.spreadsheet_capture.validate_public_url", public_fixture):
        task = asyncio.create_task(server.serve())
        try:
            for _ in range(40):
                if server.started:
                    break
                await asyncio.sleep(0.1)
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            owned.process = subprocess.Popen([str(installed_chrome()), f"--user-data-dir={work / 'profile'}",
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
            if not endpoint:
                raise RuntimeError("Test Chrome did not start")
            owned.playwright = await async_playwright().start()
            browser = owned.browser = await owned.playwright.chromium.connect_over_cdp(endpoint)
            cdp = await browser.new_browser_cdp_session()
            loaded = await cdp.send("Extensions.loadUnpacked", {"path": str(extension)})
            print("Unpacked extension loaded into isolated test Chrome.", flush=True)
            context = owned.context = browser.contexts[0]

            async def publisher(route):
                if urlsplit(route.request.url).path == "/frame":
                    from urllib.parse import parse_qs
                    slot = parse_qs(urlsplit(route.request.url).query).get("slot", ["167"])[0]
                    body = document(IMAGE, slot=slot)
                else:
                    body = '<!doctype html><title>Controlled publisher</title><h1>Publisher fixture</h1><iframe src="/frame" width="900" height="300" style="border:0"></iframe>'
                    if spreadsheet:
                        body = '<!doctype html><title>Controlled publisher</title><h1>Publisher fixture</h1>' + ''.join(
                            f'<iframe src="/frame?slot={slot}" style="width:1000px;height:180px;border:0"></iframe>'
                            for slot in (168, 167, 169))
                    if recording:
                        body += '<style>body{min-height:2200px}iframe{margin-top:100px}</style>'
                await route.fulfill(status=200, content_type="text/html", body=body)

            async def sdk(route):
                if route.request.url.split("?", 1)[0].endswith(".js"):
                    await route.fulfill(status=200, content_type="application/javascript", body=LOADER)
                else:
                    await route.fulfill(status=200, content_type="application/json", body='{"request_uid":"fixture-request"}')

            if not live_url:
                await context.route("https://publisher.example/**", publisher)
                await context.route("https://delivery.viewsense.ai/**", sdk)
            async with httpx.AsyncClient(timeout=30) as client:
                completed = []
                async def proxy_api(route):
                    response = await client.request(route.request.method,
                        route.request.url.replace("http://localhost:8000", "http://127.0.0.1:8002"),
                        content=route.request.post_data_buffer,
                        headers={key: value for key, value in route.request.headers.items() if key.lower() in ("authorization", "content-type")})
                    if (recording and route.request.method == "GET" and "/api/spreadsheet-searches/" in route.request.url
                            and response.headers.get("content-type", "").startswith("application/json")):
                        value = response.json()
                        if isinstance(value.get("items"), list):
                            report = [{"slot": item["slot_id"], "state": item["state"], "message": item["message"],
                                       "status": (item.get("result") or {}).get("status"),
                                       "warnings": (item.get("result") or {}).get("warnings"),
                                       "attempts": (item.get("result") or {}).get("attempts"),
                                       "screenshot": bool((item.get("result") or {}).get("screenshot")),
                                       "recording": bool((item.get("result") or {}).get("recording"))} for item in value["items"]]
                            (directory / "extension-recording-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
                    if live_url and route.request.method == "GET":
                        value = response.json()
                        if value.get("state") == "completed":
                            completed.append(value["result"])
                    await route.fulfill(status=response.status_code, body=response.content,
                        headers={"Content-Type": response.headers.get("content-type", "application/octet-stream"), "Access-Control-Allow-Origin": "http://localhost:3000"})

                await context.route("http://localhost:8000/api/**", proxy_api)
                page = await context.new_page()
                await page.goto("http://localhost:3000/sites")
                page.set_default_timeout(30000)
                if recording and not spreadsheet:
                    for mode in ("video_only", "both", "cancelled", "target_changed"):
                        await page.bring_to_front()
                        response = await client.post("http://127.0.0.1:8002/api/extension-searches", json={
                            "url": "https://publisher.example/", "publisher_id": "24", "slot_id": "167",
                            "capture_screenshot": mode != "video_only", "capture_recording": True,
                        })
                        assert response.status_code == 200
                        ticket = response.json()
                        await page.evaluate('''job => new Promise((resolve,reject) => {
                          const id=crypto.randomUUID();
                          const listener=event=>{
                            if(event.source!==window||event.data?.channel!=="viewsense-extension"||event.data.id!==id)return;
                            window.removeEventListener("message",listener);
                            if(event.data.ok)resolve();else reject(new Error("Extension did not start"));
                          };
                          window.addEventListener("message",listener);
                          window.postMessage({channel:"viewsense-app",id,action:"start",job},location.origin);
                        })''', ticket)
                        intervened = False
                        for poll in range(300):
                            state = (await client.get("http://127.0.0.1:8002/api/extension-searches/" + ticket["id"],
                                                     headers={"Authorization": "Bearer " + ticket["token"]})).json()
                            if state.get("state") == "completed":
                                break
                            worker = next((item for item in context.service_workers if item.url == f"chrome-extension://{loaded['id']}/background.js"), None)
                            active = await worker.evaluate("!!activeJob?.recordingActive") if worker else False
                            if active and not intervened:
                                intervened = True
                                if mode == "cancelled":
                                    await worker.evaluate("chrome.debugger.detach({tabId:activeJob.tabId})")
                                elif mode == "target_changed":
                                    await asyncio.sleep(1.5)
                                    publisher_page = [item for item in context.pages if item.url.startswith("https://publisher.example/")][-1]
                                    await publisher_page.frame_locator("iframe").locator("#target").evaluate("element=>element.style.display='none'")
                            await asyncio.sleep(0.2)
                        assert state.get("state") == "completed", mode
                        result = state["result"]
                        print("Recording fixture", mode, result["status"], "PNG", bool(result.get("screenshot")), "MP4", bool(result.get("recording")), result.get("warnings"), flush=True)
                        if result["status"] != "found" or (mode in ("video_only", "both") and not result.get("recording")):
                            print("Recording fixture diagnostics:", result.get("attempts"), flush=True)
                        assert result["status"] == "found", mode
                        if mode in ("video_only", "both"):
                            assert result.get("recording"), mode
                            assert result["recording"]["duration_seconds"] == 8
                            assert urlsplit(result["recording"]["preview_url"]).path.endswith(".mp4")
                            video = await client.get(result["recording"]["preview_url"])
                            assert video.status_code == 200 and video.content[4:8] == b"ftyp"
                            assert video.headers["content-type"] == "video/mp4"
                            (directory / "extension-recording-test.mp4").write_bytes(video.content)
                            assert (await client.get(result["recording"]["preview_url"].split("?", 1)[0])).status_code == 403
                            assert bool(result.get("screenshot")) == (mode == "both")
                        else:
                            assert result.get("screenshot") and not result.get("recording"), mode
                        for _ in range(60):
                            if await worker.evaluate("!activeJob"):
                                break
                            await asyncio.sleep(0.1)
                    print("PASS: automatic owned-tab debugger recording -> verified scrolling -> 8.0s MP4 -> private MinIO; no toolbar action; video-only, both, debugger cancellation and changed target checked.", flush=True)
                    return
                await expect(page.locator("form button[type=submit]")).to_have_count(2)
                await expect(page.get_by_role("button", name="Search with Attached Chrome", exact=True)).to_have_count(0)
                await page.get_by_label("Website URL", exact=True).fill(live_url or "https://publisher.example/")
                await page.get_by_label("Publisher ID", exact=True).fill(publisher_id)
                await page.get_by_label("Slot ID", exact=True).fill(slot_id)
                if live_url:
                    await page.get_by_role("button", name="Search with Chrome Extension", exact=True).click()
                    await page.wait_for_function("document.querySelector('section[aria-label=\"Placement search result\"] h2')", timeout=230000)
                    result = completed[-1]
                    report = {key: value for key, value in result.items() if key != "screenshot"}
                    report["has_screenshot"] = bool(result.get("screenshot"))
                    report["isolated_profile"] = True
                    label = "before" if extension_source else "after"
                    (directory / f"itv-extension-{label}.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                    print("Live extension result:", result["status"], flush=True)
                    for attempt in result.get("attempts", []):
                        print(attempt["page_type"], attempt["outcome"], attempt["reason"], attempt.get("diagnostics"), flush=True)
                    if result.get("screenshot"):
                        image = await client.get(result["screenshot"]["preview_url"])
                        (directory / f"itv-extension-{label}.png").write_bytes(image.content)
                    return
                if not (recording and spreadsheet):
                    for label, method in (("Search with Playwright", "playwright"),):
                        selected = page.get_by_role("button", name=label, exact=True)
                        async with page.expect_response(lambda response: response.url == "http://localhost:8000/api/ad-screenshots"):
                            await selected.click()
                        await expect(selected).to_be_enabled()
                        assert search_calls[-1].method == method
                    assert len(search_calls) == 1
                    search_calls.clear()
                    print("PASS: only Playwright and Extension buttons are available; Playwright submits its own method.", flush=True)
                    button = page.get_by_role("button", name="Search with Chrome Extension", exact=True)
                    await expect(button).to_be_visible()
                    await button.click()
                    await expect(page.get_by_role("heading", name="Verified placement captured and saved.")).to_be_visible(timeout=90000)
                    await page.wait_for_function("document.querySelector('section img')?.naturalWidth > 100")
                    targets = (await cdp.send("Target.getTargets"))["targetInfos"]
                    app_target = next(target for target in targets if target["type"] == "page" and target["url"] == "http://localhost:3000/sites")
                    publisher_target = next(target for target in targets if target["type"] == "page" and target["url"] == "https://publisher.example/")
                    app_window = await cdp.send("Browser.getWindowForTarget", {"targetId": app_target["targetId"]})
                    publisher_window = await cdp.send("Browser.getWindowForTarget", {"targetId": publisher_target["targetId"]})
                    assert app_window["windowId"] == publisher_window["windowId"]
                    print("PASS: extension publisher tab and project tab share the same Chrome window.", flush=True)
                    image_url = await page.locator("section img").get_attribute("src")
                    image = await client.get(image_url)
                    assert image.status_code == 200 and image.content.startswith(b"\x89PNG\r\n\x1a\n")
                    (directory / "extension-controlled-capture.png").write_bytes(image.content)
                    assert (await client.get(image_url.split("?", 1)[0])).status_code == 403
                    download_url = await page.get_by_role("link", name="Download Screenshot").get_attribute("href")
                    download = await client.get(download_url)
                    assert download.content == image.content
                    assert "attachment" in download.headers["content-disposition"]
                    assert not search_calls, "Direct extension search must not run either automatic browser method."
                    print("PASS: direct extension button -> nested-frame exact placement/network -> captureVisibleTab -> private MinIO -> UI preview, with no automatic browser search.", flush=True)

                if spreadsheet:
                    await page.bring_to_front()
                    form = page.get_by_role("form", name="Manual placement search")
                    spreadsheet_file = {
                        "name": "publisher.example.xlsx", "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        "buffer": workbook(["publisher.example"] + [tag(slot) for slot in (168, 167, 169, 101)]),
                    }
                    await form.get_by_label("Upload placement spreadsheet").set_input_files(spreadsheet_file)
                    await expect(form.get_by_text("4 placements ready.", exact=False)).to_be_visible()
                    if recording:
                        await form.get_by_role("checkbox", name="Screen record (8s)", exact=True).check()
                    await form.get_by_role("button", name="Search with Chrome Extension", exact=True).click()
                    await expect(page.get_by_role("button", name="Search with Playwright", exact=True)).to_be_disabled()
                    await expect(form.get_by_text("Search finished.", exact=False)).to_be_visible(timeout=200000)
                    panel = page.get_by_role("region", name="Spreadsheet capture results")
                    await expect(panel.get_by_role("button", name="Download PNG", exact=True)).to_have_count(3)
                    if recording:
                        await expect(panel.get_by_role("button", name="Download Recording", exact=True)).to_have_count(3)
                    await expect(panel.get_by_text("4/4 finished", exact=False)).to_be_visible()
                    # This Chrome was launched independently, so use its actual download directory.
                    downloads = work / "downloads"
                    downloads.mkdir()
                    await cdp.send("Browser.setDownloadBehavior", {
                        "behavior": "allowAndName", "downloadPath": str(downloads), "eventsEnabled": True,
                    })

                    async def download_file(button):
                        completed = asyncio.get_running_loop().create_future()

                        def progress(event):
                            if event["state"] == "completed" and not completed.done():
                                completed.set_result(downloads / event["guid"])

                        cdp.on("Browser.downloadProgress", progress)
                        try:
                            await button.click()
                            return await asyncio.wait_for(completed, 30)
                        finally:
                            cdp.remove_listener("Browser.downloadProgress", progress)

                    zip_path = await download_file(panel.get_by_role("button", name="Download all captures (ZIP)"))
                    with ZipFile(zip_path) as archive:
                        assert len(archive.namelist()) == (6 if recording else 3)
                        for name in archive.namelist():
                            content = archive.read(name)
                            assert content.startswith(b"\x89PNG\r\n\x1a\n") if name.endswith(".png") else content[4:8] == b"ftyp"
                            if name.endswith(".mp4"):
                                (directory / "extension-recording-test.mp4").write_bytes(archive.read(name))
                        assert not any("slot-101" in name for name in archive.namelist())
                    single_path = await download_file(panel.get_by_role("button", name="Download PNG", exact=True).first)
                    assert single_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
                    await panel.screenshot(path=str(directory / "spreadsheet-extension-ui.png"))
                    assert not search_calls
                    print("PASS: XLSX upload -> 4 real extension searches -> 3 private MinIO PNGs, missing fourth retained, individual and ZIP downloads.", flush=True)
                    if recording:
                        print("PASS: autonomous extension tab frames -> eight-second MP4 -> private MinIO -> ZIP, without toolbar actions.", flush=True)
                        await form.get_by_role("checkbox", name="Screen record (8s)", exact=True).uncheck()

                    # The same two buttons handle spreadsheet and manual input, without another method selector.
                    await form.get_by_role("button", name="Remove spreadsheet", exact=True).click()
                    await expect(form.get_by_label("Website URL", exact=True)).to_be_enabled()
                    await form.get_by_label("Website URL", exact=True).fill("")
                    await form.get_by_label("Publisher ID", exact=True).fill("")
                    await form.get_by_label("Slot ID", exact=True).fill("")
                    await form.get_by_label("Upload placement spreadsheet").set_input_files(spreadsheet_file)
                    await expect(form.get_by_text("4 placements ready.", exact=False)).to_be_visible()
                    await form.get_by_role("button", name="Search with Playwright", exact=True).click()
                    await expect(form.get_by_text("Search finished.", exact=False)).to_be_visible(timeout=30000)
                    assert len(search_calls) == 4 and all(call.method == "playwright" for call in search_calls)
                    assert [call.slot_id for call in search_calls] == ["168", "167", "169", "101"]
                    await form.get_by_role("button", name="Remove spreadsheet", exact=True).click()
                    await expect(form.get_by_label("Website URL", exact=True)).to_be_enabled()
                    await form.get_by_label("Website URL", exact=True).fill("https://publisher.example/")
                    await form.get_by_label("Publisher ID", exact=True).fill("24")
                    await form.get_by_label("Slot ID", exact=True).fill("167")
                    await form.get_by_role("button", name="Search with Playwright", exact=True).click()
                    await expect(form.get_by_role("button", name="Search with Playwright", exact=True)).to_be_enabled()
                    assert len(search_calls) == 5 and search_calls[-1].slot_id == "167"
                    await form.screenshot(path=str(directory / "shared-capture-controls.png"))
                    print("PASS: left form/right upload, two shared search buttons; spreadsheet Playwright works with blank manual inputs; removing XLSX restores manual search.", flush=True)

                # Manifest disallows incognito, providing a real missing-extension case.
                isolated = await browser.new_context()
                try:
                    await isolated.route("http://localhost:8000/api/**", proxy_api)
                    missing = await isolated.new_page()
                    await missing.goto("http://localhost:3000/sites")
                    await missing.get_by_label("Website URL", exact=True).fill("https://publisher.example/")
                    await missing.get_by_label("Publisher ID", exact=True).fill("24")
                    await missing.get_by_label("Slot ID", exact=True).fill("167")
                    await missing.get_by_role("button", name="Search with Chrome Extension", exact=True).click()
                    await expect(missing.locator("p[role=alert]")).to_contain_text("Install or reload", timeout=10000)
                    await expect(missing.get_by_role("link", name="Download Screenshot")).to_have_count(0)
                    print("PASS: missing extension shows setup guidance and never claims a screenshot.", flush=True)
                finally:
                    await isolated.close()
        finally:
            await owned.close()
            server.should_exit = True
            await asyncio.wait_for(task, 10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url")
    parser.add_argument("--publisher-id", default="24")
    parser.add_argument("--slot-id", default="167")
    parser.add_argument("--extension-source")
    parser.add_argument("--spreadsheet", action="store_true")
    parser.add_argument("--recording", action="store_true")
    args = parser.parse_args()
    asyncio.run(run(args.url, args.publisher_id, args.slot_id, args.extension_source, args.spreadsheet, args.recording))
