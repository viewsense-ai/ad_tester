"""Search-only loopback proxy: check and pin the destination of every connection.

This also protects worker traffic that Playwright page routes cannot intercept.
It is never exposed as an application endpoint or an unrestricted storage proxy.
"""
import asyncio
from contextlib import suppress
from urllib.parse import urlsplit

from app.services.url_safety import check_address, parse_public_url
from app.services.cleanup import bounded_close, observe_cleanup


class PublicNetworkProxy:
    def __init__(self):
        self.server = None
        self.tasks = set()
        self.writers = set()
        self.blocked = False

    async def start(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0, limit=32768)
        port = self.server.sockets[0].getsockname()[1]
        return {"server": f"http://127.0.0.1:{port}", "bypass": "<-loopback>"}

    async def connect(self, raw):
        hostname, port = parse_public_url(raw)
        addresses = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(hostname, port, type=1), 5,
        )
        if not addresses:
            raise OSError("No destination addresses")
        for address in addresses:
            check_address(address[4][0])
        # The socket uses the checked IP, not a second DNS lookup.
        for address in addresses:
            try:
                return await asyncio.wait_for(asyncio.open_connection(address[4][0], port), 5)
            except OSError:
                continue
        raise OSError("Destination connection failed")

    async def pump(self, reader, writer):
        while True:
            data = await asyncio.wait_for(reader.read(65536), 30)
            if not data:
                break
            writer.write(data)
            await writer.drain()

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        if len(self.tasks) >= 64:
            writer.close()
            return
        self.tasks.add(task)
        self.writers.add(writer)
        upstream = None
        pumps = []
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            first, *headers = header.decode("latin-1").split("\r\n")
            method, target, version = first.split(" ", 2)
            if method == "CONNECT":
                upstream_reader, upstream = await self.connect("https://" + target)
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            else:
                url = urlsplit(target)
                if url.scheme != "http":
                    raise ValueError("Proxy requires absolute HTTP URL")
                upstream_reader, upstream = await self.connect(target)
                path = url.path or "/"
                if url.query:
                    path += "?" + url.query
                safe_headers = [line for line in headers if line and line.split(":", 1)[0].lower() not in
                                ("proxy-authorization", "proxy-connection", "connection")]
                request = f"{method} {path} {version}\r\n" + "\r\n".join(safe_headers) + "\r\nConnection: close\r\n\r\n"
                upstream.write(request.encode("latin-1"))
                await upstream.drain()
            self.writers.add(upstream)
            await writer.drain()
            pumps = [asyncio.create_task(self.pump(reader, upstream)),
                     asyncio.create_task(self.pump(upstream_reader, writer))]
            done, pending = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
            for finished in done:
                finished.result()
        except asyncio.CancelledError:
            raise
        except Exception:
            self.blocked = True
            with suppress(Exception):
                writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
        finally:
            # Close sockets before waiting on pumps, so backpressure cannot stall cleanup.
            if upstream:
                upstream.close()
                self.writers.discard(upstream)
            writer.close()
            self.writers.discard(writer)
            for pump in pumps:
                pump.cancel()
                pump.add_done_callback(observe_cleanup)
            if pumps:
                await asyncio.wait(pumps, timeout=1)
            self.tasks.discard(task)
    async def close(self):
        if self.server:
            self.server.close()
        for writer in list(self.writers):
            writer.close()
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
            task.add_done_callback(observe_cleanup)
        if tasks:
            # asyncio.wait_for/gather can themselves wait forever for a cancelled task.
            await asyncio.wait(tasks, timeout=2)
        # Python waits for active client transports here. Close/cancel them first.
        if self.server:
            await bounded_close(self.server.wait_closed(), 1)
