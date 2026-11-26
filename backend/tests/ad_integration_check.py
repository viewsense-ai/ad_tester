"""Manual controlled-publisher integration check. Requires MinIO and Next.js.

Publisher responses are intercepted test fixtures, not a claimed live publisher.
The real search controller, new API handler, Chrome capture and MinIO storage are used.
"""
import asyncio
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from playwright.async_api import expect

from app.config import Settings
from app.main import create_app
from app.services.storage_service import StorageService
from tests.test_ad_search import AdSearchFixtureTests, IMAGE, document


async def check(fixture):
    storage = StorageService(Settings())
    fixture.pages["/"] = document(IMAGE)

    async def fixture_search(request):
        return await fixture.search(url=request.url)

    app = create_app(fixture.settings, fixture.manager, storage, SimpleNamespace(search=fixture_search))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture-api") as client:
        with patch("app.main.validate_public_url", AsyncMock()):
            response = await client.post("/api/ad-screenshots", json={
                "url": "https://publisher.example/story", "publisher_id": "24", "slot_id": "167",
            })
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["status"] == "found", {
            "status": result["status"],
            "attempts": [(a["page_type"], a["outcome"]) for a in result["attempts"]],
        }
        assert fixture.visits == ["/"]
        assert result["browser_mode"] == "playwright"
        assert "browser_fallback" not in result
    async with httpx.AsyncClient(timeout=20) as client:
        preview = await client.get(result["screenshot"]["preview_url"])
        download = await client.get(result["screenshot"]["download_url"])
        assert preview.status_code == download.status_code == 200
        assert preview.content == download.content
        assert preview.content[:8] == b"\x89PNG\r\n\x1a\n"
        assert struct.unpack(">II", preview.content[16:24]) == (1440, 900)
        assert "attachment" in download.headers["content-disposition"]
        assert (await client.get(result["screenshot"]["preview_url"].split("?", 1)[0])).status_code == 403

    browser = await fixture.manager.get_browser()
    page = await browser.new_page()
    page.set_default_timeout(20000)
    try:
        await page.goto("http://localhost:3000/sites")
        await expect(page.get_by_label("Website URL", exact=True)).to_be_visible()
        await page.get_by_label("Website URL", exact=True).fill("https://publisher.example/story")
        await page.get_by_label("Publisher ID", exact=True).fill("24")
        await page.get_by_label("Slot ID", exact=True).fill("167")

        async def verified_result(route):
            await route.fulfill(status=200, json=result, headers={"Access-Control-Allow-Origin": "http://localhost:3000"})

        # The UI receives the result just produced by the real API and fixture search.
        await page.route("http://localhost:8000/api/ad-screenshots", verified_result)
        await page.get_by_role("button", name="Search with Playwright", exact=True).click()
        await expect(page.get_by_role("heading", name="Verified placement captured and saved.")).to_be_visible()
        await page.wait_for_function("document.querySelector('section img')?.naturalWidth === 1440")
        async with page.expect_download() as pending:
            await page.get_by_role("link", name="Download Screenshot").click()
        downloaded = await pending.value
        image = Path(await downloaded.path()).read_bytes()
        assert image[:8] == b"\x89PNG\r\n\x1a\n"
        assert struct.unpack(">II", image[16:24]) == (1440, 900)
        print("PASS: controlled placement fixture -> real search/API -> Chrome PNG -> private MinIO -> UI preview and attachment download.")
    finally:
        await page.close()


def main():
    AdSearchFixtureTests.setUpClass()
    fixture = AdSearchFixtureTests("test_home_match_stops_without_discovery_or_gemini")
    fixture.setUp()
    try:
        fixture.runner.run(check(fixture))
    finally:
        AdSearchFixtureTests.tearDownClass()


if __name__ == "__main__":
    main()
