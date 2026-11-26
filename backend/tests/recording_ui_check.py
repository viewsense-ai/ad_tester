"""UI option-routing check using controlled API responses and a real eight-second clip."""

import asyncio
import base64
from pathlib import Path

from playwright.async_api import expect

from app.config import Settings
from app.services.screenshot_service import ScreenshotService
from tests.test_extension_capture import png


async def check():
    service = ScreenshotService(Settings())
    directory = Path(__file__).resolve().parents[2] / ".data" / "diagnostics"
    video = "data:video/mp4;base64," + base64.b64encode((directory / "playwright-recording-test.mp4").read_bytes()).decode()
    image = "data:image/png;base64," + base64.b64encode(png()).decode()
    submitted = []
    try:
        browser = await service.get_browser()
        page = await browser.new_page(viewport={"width": 1440, "height": 1000})

        async def capture(route):
            options = route.request.post_data_json
            submitted.append(options)
            result = {"status": "found", "publisher_id": options["publisher_id"], "slot_id": options["slot_id"],
                      "requested_url": options["url"], "homepage_url": options["url"], "attempts": [], "warnings": [],
                      "final_url": options["url"], "captured_at": "2026-11-22T00:00:00Z", "found_page_type": "home",
                      "evidence": {"identity_match": True, "viewsense_network_seen": True, "rendered_element_verified": True},
                      "screenshot": None, "recording": None}
            if options["capture_screenshot"]:
                result["screenshot"] = {"preview_url": image, "download_url": image, "width": 320, "height": 200, "expires_at": "2026-11-22T23:00:00Z"}
            if options["capture_recording"]:
                result["recording"] = {"preview_url": video, "download_url": video, "duration_seconds": 8, "width": 1440, "height": 900}
            await route.fulfill(status=200, json=result, headers={"Access-Control-Allow-Origin": "http://localhost:3000"})

        await page.route("http://localhost:8000/api/ad-screenshots", capture)
        await page.goto("http://localhost:3000/sites")
        form = page.get_by_role("form", name="Manual placement search")
        screenshot = form.get_by_role("checkbox", name="Screenshot", exact=True)
        recording = form.get_by_role("checkbox", name="Screen record (8s)", exact=True)
        await expect(screenshot).to_be_checked()
        await expect(recording).not_to_be_checked()
        await expect(form.locator("button[type=submit]")).to_have_count(2)
        box = await form.locator("[aria-label='Spreadsheet upload']").bounding_box()
        check_box = await screenshot.bounding_box()
        assert check_box["y"] >= box["y"] + box["height"]
        await form.get_by_label("Website URL", exact=True).fill("https://publisher.example/")
        await form.get_by_label("Publisher ID", exact=True).fill("24")
        await form.get_by_label("Slot ID", exact=True).fill("167")
        button = form.get_by_role("button", name="Search with Playwright", exact=True)
        for screenshots, videos in ((True, False), (False, True), (True, True)):
            await screenshot.set_checked(screenshots)
            await recording.set_checked(videos)
            await button.click()
            result = page.get_by_role("region", name="Placement search result")
            await expect(result.get_by_role("link", name="Download Screenshot", exact=True)).to_have_count(int(screenshots))
            await expect(result.get_by_role("link", name="Download Recording", exact=True)).to_have_count(int(videos))
            if videos:
                await page.wait_for_function("document.querySelector('video')?.duration === 8")
            assert submitted[-1]["capture_screenshot"] is screenshots and submitted[-1]["capture_recording"] is videos
            await expect(button).to_be_enabled()
        await screenshot.uncheck()
        await recording.uncheck()
        await expect(form.get_by_role("button", name="Search with Playwright", exact=True)).to_be_disabled()
        await expect(form.get_by_role("button", name="Search with Chrome Extension", exact=True)).to_be_disabled()
        assert len(submitted) == 3
        await screenshot.check()
        await recording.check()
        await form.screenshot(path=str(directory / "recording-controls.png"))
        # An older extension must provide a useful update instruction before creating a job.
        await page.evaluate('''() => window.addEventListener('message',event=>{
          if(event.source===window&&event.data?.channel==='viewsense-app')
            window.postMessage({channel:'viewsense-extension',id:event.data.id,ok:true,recording_supported:true,automatic_recording:false},location.origin);
        })''')
        await form.get_by_role("button", name="Search with Chrome Extension", exact=True).click()
        await expect(page.get_by_role("alert").filter(has_text="Reload the ViewSense extension")).to_be_visible()
        print("PASS: checkboxes under XLSX; screenshot-only, recording-only and both route correctly; video plays for 8s; neither disables both buttons; old extension requests reload.")
    finally:
        await service.close()


if __name__ == "__main__":
    asyncio.run(check())
