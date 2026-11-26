"""Dismiss only the observed publisher ad modal's own close button."""
import asyncio
import re



async def dismiss_known_ad_overlay(page):
    attempted = False
    try:
        async with asyncio.timeout(2):
            modal = page.locator("#welcomeModal.show")
            if not await modal.is_visible():
                return "not_present"
            evidence = await modal.evaluate("""element => ({
                text:element.innerText.slice(0,1000),
                media:!!element.querySelector('img,iframe,video'),
                form:!!element.querySelector('form,input'),
            })""")
            # Do not confuse authentication, consent or human verification with an ad.
            if evidence["form"] or not evidence["media"] or re.search(
                r"captcha|verify|verification|consent|cookie|privacy|sign in|log.?in|\u09b8\u09ae\u09cd\u09ae\u09a4\u09bf|\u0997\u09cb\u09aa\u09a8\u09c0\u09af\u09bc|\u09b2\u0997\u0987\u09a8",
                evidence["text"], re.I,
            ):
                return "protected_interface"
            close = modal.locator("button.btn-close")
            if await close.count() != 1 or not await close.is_visible():
                return "close_unavailable"
            handler = await close.get_attribute("onclick") or ""
            if re.search(r"window\s*\.\s*close|self\s*\.\s*close", handler, re.I):
                return "unsafe_close_handler"
            attempted = True
            await close.click(timeout=1000, no_wait_after=True)
            await modal.wait_for(state="hidden", timeout=700)
            return "dismissed"
    except Exception:
        if attempted:
            # A click can finish just as its action deadline fires. Confirm the DOM state,
            # never assume that issuing the click actually dismissed the overlay.
            try:
                async with asyncio.timeout(0.25):
                    if not await page.locator("#welcomeModal.show").is_visible():
                        return "dismissed"
            except Exception:
                pass
            return "close_unconfirmed"
        # An obstructed/missing control is not permission to force a click or close Chrome.
        return "close_unavailable"
