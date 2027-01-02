"""The folder of a post may only be deleted once nothing uses it any more, however the post ends."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from cogs.media import MediaCog


class Unexpected(BaseException):
    """Not an Exception, so it isn't handled like a video that can't be compressed."""


class TestCancelledPosts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        bot = MagicMock(spec=commands.Bot)
        bot.user = SimpleNamespace(id=999999, name="Caim-kun")
        bot.tree = MagicMock()
        bot.http_session = None
        bot.wait_until_ready = lambda: asyncio.Event().wait()
        with (
            patch("cogs.media.load_ignored_channels", return_value=set()),
            patch("cogs.media.load_user_prefs", return_value={}),
            patch("cogs.media.load_guild_settings", return_value={}),
            patch("cogs.media.load_json_file", return_value={}),
            patch("cogs.media.GDL_CONFIG_FILE", Path(folder.name) / "gdl.json"),
        ):
            self.cog = MediaCog(bot)
        self.addAsyncCleanup(self.cog.cog_unload)

    async def encode(self, path: Path, *limits):
        """Stands in for ffmpeg. Runs until the test ends it. The last two then take longer to clean up."""
        result = asyncio.get_running_loop().create_future()
        self.encodes.append((asyncio.current_task(), result))
        try:
            await result
            small = path.with_name(f"small-{path.name}")
            small.write_bytes(b"x")
            return small
        finally:
            if path.stem != "0":
                await asyncio.sleep(0.2)
            self.folder = path.parent
            self.folder_was_there.append(path.exists())

    async def upload(self, *args, files=(), **kwargs):
        self.uploaded += [file.filename for file in files]
        for file in files:
            file.close()
        return MagicMock(id=7001, edit=AsyncMock(), delete=AsyncMock())

    async def run_post(self, end):
        """Starts a post with three videos, lets end() decide their fate, and returns the ended post."""

        def download(entries, folder, tracker):
            files = [folder / f"{number}.mp4" for number in range(3)]
            for file in files:
                file.write_bytes(b"x" * 100)
            return files

        self.encodes, self.folder_was_there, self.uploaded = [], [], []
        message = MagicMock(spec=discord.Message, id=5001, guild=None)
        message.author = SimpleNamespace(id=1001, bot=False, display_name="User")
        message.channel = MagicMock(id=3001, send=self.upload)
        message.reply = self.upload
        entries = [(["https://files.catbox.moe/abc123"], {})]
        with (
            patch("cogs.media.validate_public_url", AsyncMock(return_value=True)),
            patch("cogs.media.DEFAULT_DM_UPLOAD_LIMIT", 10),
            patch.object(self.cog, "resolve_gallery_dl", AsyncMock(return_value=(entries, None, None))),
            patch.object(self.cog, "parallel_download_urls", AsyncMock(side_effect=download)),
            patch.object(self.cog, "record_bot_message", AsyncMock()),
            patch("cogs.media.compress_video_to_limit", self.encode),
            self.assertNoLogs("caim.media", "ERROR"),
        ):
            post = asyncio.create_task(
                self.cog.handle_url(message, "https://catbox.moe/c/abc123", False)
            )
            async with asyncio.timeout(10):
                while len(self.encodes) < 3:
                    await asyncio.sleep(0.01)
                end(post)
                await asyncio.wait({post})
                while len(self.folder_was_there) < 3:
                    await asyncio.sleep(0.01)
        self.assertEqual(self.folder_was_there, [True] * 3)
        self.assertFalse(self.folder.exists())
        return post

    def end_encodes(self, *results):
        """One result for each video: a cancellation, an error, or success (None)."""
        for (task, future), result in zip(self.encodes, results, strict=True):
            if result is asyncio.CancelledError:
                task.cancel()
            elif result is None:
                # Later than the others, so that an error must wait for this one.
                asyncio.get_running_loop().call_later(0.2, future.set_result, None)
            else:
                future.set_exception(result)

    async def test_cancelled_post(self):
        post = await self.run_post(lambda post: post.cancel())
        self.assertTrue(post.cancelled())
        self.assertEqual(self.uploaded, [])

    async def test_one_cancelled_video_cancels_the_post(self):
        post = await self.run_post(
            lambda _: self.end_encodes(asyncio.CancelledError, None, None)
        )
        self.assertTrue(post.cancelled())
        self.assertEqual(self.uploaded, [])

    async def test_unexpected_error_ends_the_post(self):
        error = Unexpected()
        post = await self.run_post(lambda _: self.end_encodes(None, error, None))
        self.assertIs(post.exception(), error)
        self.assertEqual(self.uploaded, [])

    async def test_cancellation_goes_before_an_error(self):
        for results in (
            (Unexpected(), None, asyncio.CancelledError),
            (asyncio.CancelledError, None, Unexpected()),
        ):
            with self.subTest(first=results[0]):
                post = await self.run_post(lambda _: self.end_encodes(*results))
                self.assertTrue(post.cancelled())
                self.assertEqual(self.uploaded, [])

    async def test_video_that_cannot_be_compressed_is_left_out(self):
        post = await self.run_post(lambda _: self.end_encodes(None, ValueError(), None))
        self.assertIsNone(post.exception())
        self.assertEqual(self.uploaded, ["small-0.mp4", "small-2.mp4"])

    async def test_successful_post(self):
        post = await self.run_post(lambda _: self.end_encodes(None, None, None))
        self.assertEqual(post.result(), "ok")
        self.assertEqual(self.uploaded, ["small-0.mp4", "small-1.mp4", "small-2.mp4"])


if __name__ == "__main__":
    unittest.main()
