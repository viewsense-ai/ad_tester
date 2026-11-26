import asyncio
import unittest

from app.config import Settings
from app.services.ad_overlay import dismiss_known_ad_overlay
from app.services.screenshot_service import ScreenshotService


class AdOverlayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runner = asyncio.Runner()
        cls.manager = ScreenshotService(Settings(_env_file=None))
        cls.runner.run(cls.manager.get_browser())

    @classmethod
    def tearDownClass(cls):
        cls.runner.run(cls.manager.close())
        cls.runner.close()

    async def exercise(self, content, expected):
        browser = await self.manager.get_browser()
        context = await browser.new_context()
        try:
            page = await context.new_page()
            await page.set_content(content)
            result = await dismiss_known_ad_overlay(page)
            self.assertEqual(result, expected)
            self.assertFalse(page.is_closed())
            self.assertTrue(browser.is_connected())
            self.assertEqual(len(context.pages), 1)
            return await page.evaluate("window.dismissed || 0")
        finally:
            await context.close()

    def modal(self, text="Advertisement", handler="document.getElementById('welcomeModal').classList.remove('show');window.dismissed=1"):
        return ('<style>#welcomeModal{display:none}#welcomeModal.show{display:block}</style>'
                '<h1>Publisher content</h1><div id="welcomeModal" class="show">'
                '<img src="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7">'
                f'{text}<button class="btn-close" onclick="{handler}">Close ad</button></div>')

    def test_dismisses_only_ad_overlay_keeps_page_context_and_browser_open(self):
        self.assertEqual(self.runner.run(self.exercise(self.modal(), "dismissed")), 1)

    def test_consent_and_human_verification_are_not_clicked(self):
        for text in ("Cookie consent", "Verify you are human"):
            self.assertEqual(self.runner.run(self.exercise(self.modal(text), "protected_interface")), 0)

    def test_browser_close_handler_is_never_clicked(self):
        self.assertEqual(self.runner.run(self.exercise(self.modal(handler="window.close()"), "unsafe_close_handler")), 0)

    def test_unrelated_close_button_is_not_clicked(self):
        self.assertEqual(self.runner.run(self.exercise('<button class="btn-close" onclick="window.close()">Close</button>', "not_present")), 0)
