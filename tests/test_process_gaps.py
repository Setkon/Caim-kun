"""How the bot calls its helper programs, and rare moments while it stops them."""

import asyncio
import contextlib
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

from cogs import admin
from cogs.media import MediaCog
from media import network, process, transcode

# The bot on a system that has no SIGHUP, such as Windows.
NO_SIGHUP = """
import signal
import dotenv, media.state
dotenv.load_dotenv = media.state.setup_logging = lambda: None
if hasattr(signal, "SIGHUP"):
    del signal.SIGHUP
import bot
bot.handle_stop_signals()
try:
    signal.raise_signal(signal.SIGTERM)
except KeyboardInterrupt:
    print("stopped")
"""
# A downloader that answers with a large gallery, more than the pipes hold, and an error text.
ANSWER = """
import json, sys
print(json.dumps([[3, f"https://example.com/{n}.jpg", {}] for n in range(20000)]))
sys.stderr.write("cookies expired")
sys.exit(int(sys.argv[1]))
"""
HANG = [sys.executable, "-I", "-S", "-c", "import time; time.sleep(8)"]
URL = "https://example.com/post"
spawn = asyncio.create_subprocess_exec


class ProcessGapTests(unittest.IsolatedAsyncioTestCase):
    def test_stop_signals_without_sighup(self):
        result = subprocess.run(
            [sys.executable, "-W", "ignore", "-c", NO_SIGHUP], capture_output=True, text=True,
            cwd=Path(process.__file__).parent.parent, timeout=60,
        )
        self.assertEqual(result.stdout.split(), ["stopped"], result.stderr)

    async def test_callers_use_the_right_output_and_the_exit_code(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        media = MediaCog.__new__(MediaCog)
        media.gdl_config = media.cookies_file = Path(folder.name) / "missing"
        media.bot = SimpleNamespace(egress_proxy=SimpleNamespace(proxy_url="http://127.0.0.1:9"))
        media.notify_cookie_expiry = AsyncMock()
        exit_code = 0

        async def launch(*_, **options):
            return await spawn(sys.executable, "-I", "-c", ANSWER, str(exit_code), **options)

        with patch.object(asyncio, "create_subprocess_exec", launch):
            self.assertEqual(len((await media.resolve_gallery_dl(URL))[0]), 20000)
            with (
                patch("gallery_dl.extractor.find", return_value=object()),
                contextlib.suppress(RuntimeError),  # nothing was downloaded
            ):
                await media.fallback_cli_download(URL, Path(folder.name), 10)
            # Told by resolve, gallery-dl and yt-dlp.
            self.assertEqual(
                media.notify_cookie_expiry.await_args_list, [call(URL, "cookies expired")] * 3
            )
            exit_code = 3
            self.assertEqual(await media.resolve_gallery_dl(URL), ([], None, None))
            self.assertEqual(await transcode._run_proc(["ffmpeg"]), (3, "cookies expired"))
            self.assertEqual(await transcode._run_proc(["ffmpeg"], 0.01), (-1, "timed out"))

    @unittest.skipUnless(os.name == "nt", "only Windows needs taskkill")
    async def test_shutdown_while_taskkill_hangs(self):
        run, begun, procs = subprocess.run, threading.Event(), []

        async def launch(*cmd, **options):
            procs.append(await spawn(*cmd, **options))
            return procs[-1]

        def hang(cmd, **options):
            begun.set()
            return run(HANG, **options)

        with (
            patch.object(asyncio, "create_subprocess_exec", launch),
            patch("media.process.subprocess.run", hang),
            patch.object(process, "CLEANUP_TIMEOUT", 0.5),
            self.assertLogs("caim.process", "WARNING"),
        ):
            task = asyncio.create_task(process.run_process(HANG, 60))
            try:
                async with asyncio.timeout(10):
                    while not procs:
                        await asyncio.sleep(0.01)
                    task.cancel()
                    while not begun.is_set():
                        await asyncio.sleep(0.01)
            finally:
                task.cancel()
                done, _ = await asyncio.wait({task}, timeout=5)
        self.assertTrue(done and task.cancelled(), "still waiting for taskkill")
        self.assertIsNotNone(procs[0].returncode, "the downloader still runs")


class ProxyGapTests(unittest.IsolatedAsyncioTestCase):
    async def test_close_repeats_a_cancellation_that_was_missed(self):
        connected = asyncio.Event()

        async def resolve(host, port):
            connected.set()
            with contextlib.suppress(asyncio.CancelledError):  # as Python 3.11 can do
                await asyncio.Event().wait()
            await asyncio.Event().wait()

        proxy = network.LocalSSRFProxy(port=0)
        await proxy.start()
        with patch.object(network, "_resolve_public_target", resolve):
            _, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
            self.addCleanup(writer.transport.abort)
            writer.write(b"CONNECT slow.test:443 HTTP/1.1\r\n\r\n")
            await asyncio.wait_for(connected.wait(), 5)
            await asyncio.wait_for(proxy.close(), 10)
        left = [t for t in asyncio.all_tasks() if t.get_coro().cr_code.co_filename == network.__file__]
        self.assertEqual(left, [])


class ReloadTests(unittest.TestCase):
    def test_reload_covers_every_media_module(self):
        modules = {f"media.{path.stem}" for path in Path(process.__file__).parent.glob("[!_]*.py")}
        self.assertEqual(set(admin._MEDIA_SUBMODULES), modules)


if __name__ == "__main__":
    unittest.main()
