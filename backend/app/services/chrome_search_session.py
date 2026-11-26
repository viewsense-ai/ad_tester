"""One independently launched Chrome session, owned by one placement search."""

import asyncio
import json
import logging
import os
from contextlib import suppress
from pathlib import Path
import subprocess
import shutil
import tempfile
from urllib.request import urlopen

from playwright.async_api import async_playwright

from app.errors import ApiError


# Previous retained profile is kept only for diagnostic comparison, never reused.
PROFILE = Path(__file__).resolve().parents[3] / ".data" / "chrome-search-profile"
SESSION_ROOT = PROFILE.parent / "chrome-search-sessions"
logger = logging.getLogger(__name__)


def installed_chrome():
    paths = [
        Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        Path("C:/Program Files (x86)/Google/Chrome/Application/chrome.exe"),
    ]
    for path in paths:
        if path.is_file():
            return path
    raise ApiError(503, "BROWSER_NOT_INSTALLED", "Install Google Chrome to use Chrome attachment mode.")


def browser_endpoint(port):
    # This URL is constructed locally, never supplied by an API caller.
    with urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1) as response:
        return json.load(response)["webSocketDebuggerUrl"]


class ChromeSearchSession:
    def __init__(self):
        self.process = None
        self.playwright = None
        self.browser = None
        self.context = None
        self.profile = None

    async def start(self, proxy):
        SESSION_ROOT.mkdir(parents=True, exist_ok=True)
        # Match the successful isolated test: fresh state for each fallback,
        # but the same real context throughout that search. Never copy cookies.
        self.profile = Path(tempfile.mkdtemp(prefix="search-", dir=SESSION_ROOT))
        port_file = self.profile / "DevToolsActivePort"
        arguments = [str(installed_chrome()), f"--user-data-dir={self.profile}",
                     "--remote-debugging-port=0", "--remote-debugging-address=127.0.0.1",
                     "--no-first-run", "--no-default-browser-check",
                     f"--proxy-server={proxy['server']}", "--proxy-bypass-list=<-loopback>",
                     "--disable-quic", "about:blank"]
        self.process = subprocess.Popen(arguments, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        endpoint = None
        for _ in range(60):
            if self.process.poll() is not None:
                raise ApiError(503, "BROWSER_PROFILE_BUSY",
                               "Project Chrome could not start. Close any remaining project Chrome window and retry.")
            try:
                port = int(port_file.read_text(encoding="utf-8").splitlines()[0])
                endpoint = await asyncio.to_thread(browser_endpoint, port)
                break
            except (OSError, ValueError, KeyError, IndexError):
                await asyncio.sleep(0.2)
        if endpoint is None:
            raise ApiError(502, "BROWSER_FAILED", "Project Chrome did not expose its local attachment endpoint.")
        self.playwright = await async_playwright().start()
        self.browser = await self.playwright.chromium.connect_over_cdp(endpoint, timeout=10000)
        # Retain Chrome's actual default context; new_context() would discard it.
        self.context = self.browser.contexts[0]
        self.context.on("page", self.reject_downloads)
        for page in self.context.pages:
            self.reject_downloads(page)
        return self

    def reject_downloads(self, page):
        page.on("download", self.cancel_download)

    async def cancel_download(self, download):
        await download.cancel()

    async def close(self):
        # Browser.close over CDP disconnects the client. Explicitly stop only our
        # owned Chrome process before its safety proxy is closed.
        if self.browser and self.browser.is_connected():
            with suppress(Exception):
                session = await self.browser.new_browser_cdp_session()
                await asyncio.wait_for(session.send("Browser.close"), 2)
        if self.process:
            with suppress(subprocess.TimeoutExpired):
                await asyncio.to_thread(self.process.wait, timeout=3)
            if self.process.poll() is None:
                self.process.kill()
                with suppress(subprocess.TimeoutExpired):
                    await asyncio.to_thread(self.process.wait, timeout=2)
        if self.playwright:
            with suppress(Exception):
                await asyncio.wait_for(self.playwright.stop(), 2)
        if self.profile and (not self.process or self.process.poll() is not None):
            # Only remove the exact temporary directory created by this session.
            # The previous retained profile and personal Chrome data are untouched.
            profile = self.profile.resolve()
            if profile.parent == SESSION_ROOT.resolve() and profile.name.startswith("search-"):
                try:
                    await asyncio.wait_for(asyncio.to_thread(shutil.rmtree, profile), 2)
                    self.profile = None
                except (OSError, TimeoutError):
                    logger.warning("Temporary project Chrome profile cleanup did not complete.")
