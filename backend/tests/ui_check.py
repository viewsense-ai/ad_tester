"""Manual UI check against running Next.js, FastAPI and MinIO."""
import json

from playwright.sync_api import expect, sync_playwright

from app.config import Settings


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=Settings().screenshot_browser_channel)
        page = browser.new_page()
        page.set_default_timeout(30000)
        try:
            page.goto("http://localhost:3000/sites")
            expect(page.get_by_role("heading", name="ViewSense Placement Capture")).to_be_visible()
            expect(page.locator('input[type="url"], input[type="text"]')).to_have_count(3)
            expect(page.get_by_role("checkbox")).to_have_count(2)
            expect(page.locator("form button[type=submit]")).to_have_count(2)
            expect(page.get_by_role("button", name="Search with Attached Chrome", exact=True)).to_have_count(0)
            expect(page.get_by_role("button", name="Retry in visible browser")).to_have_count(0)
            expect(page.get_by_role("button", name="Search in this Chrome")).to_have_count(0)
            page.get_by_label("Website URL", exact=True).fill("https://example.com")
            page.get_by_label("Publisher ID", exact=True).fill("24")
            page.get_by_label("Slot ID", exact=True).fill("167")
            button = page.get_by_role("button", name="Search with Playwright", exact=True)
            endpoint = "http://localhost:8000/api/ad-screenshots"
            page.route(endpoint, lambda route: route.fulfill(
                status=503, content_type="application/json",
                headers={"Access-Control-Allow-Origin": "http://localhost:3000"},
                body=json.dumps({"error": {"code": "STORAGE_UNAVAILABLE", "message": "Screenshot storage is unavailable. Check MinIO."}}),
            ))
            button.click()
            expect(page.locator("p[role=alert]")).to_contain_text("Screenshot storage is unavailable")
            page.unroute(endpoint)
            page.route(endpoint, lambda route: route.abort())
            button.click()
            expect(page.locator("p[role=alert]")).to_contain_text("Could not reach the screenshot service")
            page.unroute(endpoint)
            button.click()
            expect(button).to_be_disabled()
            expect(page.get_by_role("status")).to_contain_text("searching homepage")
            expect(page.get_by_role("heading", name="No verified target observed within the configured search limits.")).to_be_visible(timeout=210000)
            expect(page.get_by_role("table")).to_be_visible()
            expect(page.get_by_role("link", name="Download Screenshot")).to_have_count(0)
            page.goto("http://localhost:3000/")
            expect(page.get_by_role("heading", name="ViewSense Ad Tag Taster")).to_be_visible()
            assert page.request.get("http://localhost:3000/api/runs").status == 200
            print("PASS: three-field UI, honest loading, readable errors, live bounded no-target search, attempt table, and Ad Tag Taster compatibility.")
        finally:
            browser.close()


if __name__ == "__main__":
    main()
