import asyncio
import time
import unittest

from app.services.cleanup import bounded_close
from app.services.public_proxy import PublicNetworkProxy


class CleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_close_returns_without_waiting_for_cancellation_acknowledgement(self):
        started = asyncio.Event()
        release = asyncio.Event()
        tasks = []

        async def slow_shutdown():
            tasks.append(asyncio.current_task())
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()

        start = time.monotonic()
        try:
            result = await bounded_close(slow_shutdown(), 0.02)
            self.assertFalse(result)
            self.assertLess(time.monotonic() - start, 0.5)
        finally:
            release.set()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    async def test_proxy_close_does_not_wait_forever_for_a_connection(self):
        proxy = PublicNetworkProxy()
        release = asyncio.Event()
        started = asyncio.Event()

        async def slow_connection():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()

        task = asyncio.create_task(slow_connection())
        await started.wait()
        proxy.tasks.add(task)
        start = time.monotonic()
        try:
            await proxy.close()
            self.assertLess(time.monotonic() - start, 3)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)

    async def test_proxy_closes_idle_clients_before_waiting_for_server(self):
        proxy = PublicNetworkProxy()
        settings = await proxy.start()
        port = int(settings["server"].rsplit(":", 1)[1])
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await asyncio.sleep(0)
        start = time.monotonic()
        try:
            await asyncio.wait_for(proxy.close(), timeout=3)
            self.assertLess(time.monotonic() - start, 2.5)
        finally:
            writer.close()
