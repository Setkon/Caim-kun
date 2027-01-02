import asyncio
import contextlib
import os
import socket
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from media import network

BODY = b"x" * 1_000_000


def proxy_tasks():
    """Running tasks with code of media/network.py."""
    return [t for t in asyncio.all_tasks() if t.get_coro().cr_code.co_filename == network.__file__]


class ProxyShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Stands in for the websites. Its side of each connection, by the request's path.
        self.sites = {}
        self.arrived = asyncio.Condition()
        self.writers = []
        self.server = await asyncio.start_server(self.site, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

        async def resolve(host, port):
            if host == "slow.test":
                await asyncio.Event().wait()
            return "127.0.0.1"  # only here; the real check refuses it

        resolving = patch.object(network, "_resolve_public_target", resolve)
        resolving.start()
        self.addCleanup(resolving.stop)
        self.proxy = network.LocalSSRFProxy(port=0)
        await self.proxy.start()

    async def asyncTearDown(self):
        for writer in self.writers:
            network._abort(writer)
        self.server.close()
        await asyncio.sleep(0.05)  # the sockets close

    async def site(self, reader, writer):
        self.writers.append(writer)
        name = (await reader.readline()).split()[1].decode().strip("/")
        async with self.arrived:
            self.sites[name] = reader, writer
            self.arrived.notify_all()

    async def connect(self, request):
        reader, writer = await asyncio.open_connection("127.0.0.1", self.proxy.port)
        self.writers.append(writer)
        writer.write(request)
        return reader, writer

    async def get(self, name):
        url = f"http://site.test:{self.port}/{name}"
        client = await self.connect(f"GET {url} HTTP/1.1\r\n\r\n".encode())
        async with asyncio.timeout(5), self.arrived:
            await self.arrived.wait_for(lambda: name in self.sites)
        return client

    async def tunnel(self, name):
        request = f"CONNECT site.test:{self.port} HTTP/1.1\r\n\r\n"
        reader, writer = await self.connect(request.encode())
        self.assertIn(b"200", await reader.readuntil(b"\r\n\r\n"))
        writer.write(f"GET /{name} HTTP/1.1\r\n".encode())
        async with asyncio.timeout(5), self.arrived:
            await self.arrived.wait_for(lambda: name in self.sites)
        return reader, writer

    async def fill(self, writer):
        """Sends until nothing gets through any more, as the other end does not read."""
        with self.assertRaises(TimeoutError):
            while True:
                writer.write(BODY)
                await asyncio.wait_for(writer.drain(), 0.3)

    async def assert_ended(self, reader):
        async with asyncio.timeout(5):
            try:
                while await reader.read(1 << 20):
                    pass
            except ConnectionError:
                pass

    async def test_close_ends_every_connection_and_its_task(self):
        clients = {
            "download": await self.get("download"),
            "tunnel": await self.tunnel("tunnel"),
            "stalled download": await self.get("stalled"),
            "stalled upload": await self.tunnel("upload"),
            "address lookup": await self.connect(b"CONNECT slow.test:443 HTTP/1.1\r\n\r\n"),
            "half a request": await self.connect(b"CONNECT site.test:443 HT"),
        }
        await asyncio.gather(
            self.fill(self.sites["stalled"][1]), self.fill(clients["stalled upload"][1])
        )
        self.assertGreater(len(proxy_tasks()), 6)
        clients["just connected"] = await self.connect(b"")

        port = self.proxy.port
        async with asyncio.timeout(3):
            await self.proxy.close()

        self.assertEqual(proxy_tasks(), [])
        for name, (reader, _) in clients.items():
            with self.subTest(name, side="downloader"):
                await self.assert_ended(reader)
        for name, (reader, _) in self.sites.items():
            with self.subTest(name, side="website"):
                await self.assert_ended(reader)
        with self.assertRaises(OSError):
            await asyncio.open_connection("127.0.0.1", port)

    async def test_transfers_are_complete_and_leave_nothing_behind(self):
        for _ in range(2):  # the second time after a restart
            reader, _ = await self.get("file")
            site = self.sites.pop("file")[1]
            site.write(BODY)
            site.close()
            async with asyncio.timeout(5):
                self.assertEqual(len(await reader.read()), len(BODY))
                while proxy_tasks():
                    await asyncio.sleep(0.01)
            await self.proxy.close()
            await self.proxy.start()
        await self.proxy.close()

    async def test_unexpected_errors_are_not_hidden(self):
        await self.get("download")
        [writers] = self.proxy._connections.values()
        transport = MagicMock(**{"is_closing.return_value": False})
        transport.abort.side_effect = AttributeError("something else")
        for broken in (SimpleNamespace(transport=None), SimpleNamespace(transport=transport)):
            writers.insert(0, broken)
            with self.assertRaises(AttributeError):
                await self.proxy.close()
            writers.remove(broken)
        await self.proxy.close()
        self.assertEqual(proxy_tasks(), [])


class LastDataTests(unittest.TestCase):
    """The website has sent everything and left. The last data waits in the proxy for a slow downloader."""

    LOOPS = [asyncio.SelectorEventLoop]  # the one of Linux and macOS
    if os.name == "nt":
        LOOPS.append(asyncio.ProactorEventLoop)

    def test_close_while_the_last_data_is_waiting(self):
        self.run_with_each_connection(self.close_while_waiting)

    def test_close_right_after_the_last_data_was_sent(self):
        self.run_with_each_connection(self.close_right_after)

    def run_with_each_connection(self, check):
        for loop in self.LOOPS:
            for request in ("GET http://site.test:{}/ HTTP/1.1", "CONNECT site.test:{} HTTP/1.1"):
                with (
                    self.subTest(request.split()[0], loop=loop.__name__),
                    asyncio.Runner(loop_factory=loop) as runner,
                ):
                    runner.run(self.close_with_last_data(request, check))

    async def close_with_last_data(self, request, check):
        loop = asyncio.get_running_loop()
        connected = loop.create_future()
        # Ends whatever was set up before a failure, the last one first.
        async with contextlib.AsyncExitStack() as cleanup, asyncio.timeout(10):
            cleanup.push_async_callback(asyncio.sleep, 0.05)  # the sockets close

            def accept(reader, writer):
                cleanup.callback(network._abort, writer)
                connected.set_result(writer)

            site = await asyncio.start_server(accept, "127.0.0.1", 0)
            cleanup.callback(site.close)
            proxy = network.LocalSSRFProxy(port=0)
            cleanup.push_async_callback(proxy.close)
            await proxy.start()
            downloader = cleanup.enter_context(socket.socket())
            # Small buffers, so that data soon waits in the proxy.
            downloader.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            proxy._server.sockets[0].setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            downloader.connect(("127.0.0.1", proxy.port))
            downloader.setblocking(False)
            port = site.sockets[0].getsockname()[1]
            with patch.object(
                network, "_resolve_public_target", AsyncMock(return_value="127.0.0.1")
            ):
                await loop.sock_sendall(downloader, f"{request.format(port)}\r\n\r\n".encode())
                website = await connected

            [(client, *_)] = proxy._connections.values()
            while not client.transport.get_write_buffer_size():
                website.write(BODY[:8000])
                await asyncio.sleep(0.001)
            website.close()
            while not client.is_closing():
                await asyncio.sleep(0.001)
            self.assertGreater(client.transport.get_write_buffer_size(), 0)

            await check(client, downloader)
            connection = client.get_extra_info("socket")
            self.assertTrue(proxy._connections, "close() came too late for this test")
            async with asyncio.timeout(3):
                await proxy.close()
                while connection.fileno() != -1:
                    await asyncio.sleep(0.01)
            self.assertEqual(proxy_tasks(), [])

    async def close_while_waiting(self, client, downloader):
        """The downloader reads nothing, so without an abort this would never end."""

    async def close_right_after(self, client, downloader):
        ended = asyncio.ensure_future(client.wait_closed())
        while not ended.done():
            with contextlib.suppress(BlockingIOError):
                downloader.recv(65536)
            await asyncio.sleep(0)
        ended.result()


if __name__ == "__main__":
    unittest.main()
