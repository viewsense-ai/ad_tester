"""Controlled Playwright batch with real Chrome screenshots and private MinIO."""

import asyncio
import argparse
from io import BytesIO
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit
from zipfile import ZipFile

import httpx

from app.config import Settings
from app.main import create_app
from app.services.ad_search_service import AdSearchService
from app.services.screenshot_service import ScreenshotService
from app.services.storage_service import StorageService
from tests.test_ad_search import IMAGE, LOADER, document


async def check(recording=False):
    settings = Settings(gemini_enabled=False, screenshot_render_delay_ms=100,
                        ad_scroll_pause_ms=20, ad_max_scroll_steps=2,
                        ad_page_timeout_seconds=8, ad_search_timeout_seconds=60 if recording else 20)
    browser = ScreenshotService(settings)
    storage = StorageService(settings)
    service = AdSearchService(settings, browser)
    placements = [{"url": "https://publisher.example/", "publisher_id": "24", "slot_id": str(slot),
                   "size": "300x250", "source": f"Ads!C{index + 1}"}
                  for index, slot in enumerate((168, 167, 169, 101))]

    async def search(request):
        async def route_fixture(route):
            host = urlsplit(route.request.url).hostname
            if host == "publisher.example":
                await route.fulfill(status=200, content_type="text/html", body=document(
                    IMAGE, slot=request.slot_id, placement=request.slot_id != "101",
                    metadata='<style>body{min-height:2200px}#target{margin-top:360px}</style>' if recording else ""))
            elif host == "delivery.viewsense.ai":
                if urlsplit(route.request.url).path.endswith(".js"):
                    await route.fulfill(status=200, content_type="application/javascript", body=LOADER)
                else:
                    await route.fulfill(status=200, content_type="application/json", body='{"request_uid":"fixture-request"}')
            else:
                await route.abort()

        async def install(navigator):
            await navigator.page.route("**/*", route_fixture)

        # Only this isolated fixture test bypasses public DNS validation/intercepts resources.
        with patch("app.services.ad_search_service.validate_public_url", AsyncMock()), \
             patch("app.services.safe_navigation.validate_public_url", AsyncMock()), \
             patch("app.services.safe_navigation.SafeNavigator.install", install):
            return await service.search(request)

    app = create_app(settings, browser, storage, SimpleNamespace(search=search),
                     SimpleNamespace(extract=AsyncMock(return_value=placements)))
    try:
        with patch("app.main.validate_public_url", AsyncMock()):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=30) as client:
                uploaded = (await client.post("/api/spreadsheet-searches?filename=fixture.xlsx", content=b"fixture")).json()
                path = "/api/spreadsheet-searches/" + uploaded["id"]
                headers = {"Authorization": "Bearer " + uploaded["token"]}
                for index in range(4):
                    response = await client.post(path + f"/items/{index}/run", headers=headers, json={"method": "playwright", "capture_recording": recording})
                    assert response.status_code == 200
                items = response.json()["batch"]["items"]
                assert [item["result"]["status"] for item in items] == ["found", "found", "found", "not_found"]
                archive = await client.get(path + "/zip", headers=headers)
                assert archive.status_code == 200
                with ZipFile(BytesIO(archive.content)) as zipped:
                    assert len(zipped.namelist()) == (6 if recording else 3)
                    for name in zipped.namelist():
                        if name.endswith(".png"):
                            assert struct.unpack(">II", zipped.read(name)[16:24]) == (1440, 900)
                        else:
                            assert zipped.read(name)[4:8] == b"ftyp"
                single = await client.get(path + "/items/0/image", headers=headers)
                assert single.status_code == 200
                assert struct.unpack(">II", single.content[16:24]) == (1440, 900)
                unsigned = items[0]["result"]["screenshot"]["preview_url"].split("?", 1)[0]
                async with httpx.AsyncClient() as network:
                    assert (await network.get(unsigned)).status_code == 403
                print("PASS: 4 real Playwright fixture searches -> 3 exact verified Chrome PNGs -> private MinIO -> ZIP and single downloads; missing fourth preserved.")
                if recording:
                    for item in items[:3]:
                        assert item["result"]["recording"]["duration_seconds"] == 8
                        assert abs(item["result"]["recording"]["scroll_distance_pixels"]) >= 8
                    downloaded = await client.get(path + "/items/0/recording", headers=headers)
                    assert downloaded.status_code == 200 and downloaded.headers["content-type"] == "video/mp4"
                    assert downloaded.content[4:8] == b"ftyp"
                    request = {"url": "https://publisher.example/", "publisher_id": "24", "slot_id": "167", "capture_screenshot": False, "capture_recording": True}
                    video_only = await client.post("/api/ad-screenshots", json=request)
                    result = video_only.json()
                    assert video_only.status_code == 200, result
                    assert result["screenshot"] is None and result["recording"]["duration_seconds"] == 8
                    from pathlib import Path
                    (Path(__file__).resolve().parents[2] / ".data/diagnostics/playwright-recording-test.mp4").write_bytes(downloaded.content)
                    print("PASS: PNG + 8.0s MP4 in ZIP, scroll displacement retained, video-only capture has no PNG, and individual MP4 download works.")
    finally:
        await browser.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recording", action="store_true")
    asyncio.run(check(parser.parse_args().recording))
