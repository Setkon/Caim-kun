"""Saving a setting must never cost the settings that were already saved."""

import errno
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from discord.ext import commands

from cogs import admin
from media import state

real_open = io.open
real_read_text = Path.read_text


def full_disk(file, mode="r", *args, **kwargs):
    """Opens files as usual, but writing stops partway, as on a full disk."""
    handle = real_open(file, mode, *args, **kwargs)
    if "w" in mode:
        write = handle.write

        def fail(text):
            write(text[: len(text) // 2])
            handle.flush()
            raise OSError(errno.ENOSPC, "No space left on device")

        handle.write = fail
    return handle


def failing_close(file, mode="r", *args, **kwargs):
    """Opens files as usual, but closing a written file reports an error, as a network drive may."""
    handle = real_open(file, mode, *args, **kwargs)
    if "w" in mode:
        close = handle.close

        def fail():
            close()
            raise OSError(errno.EIO, "Input/output error")

        handle.close = fail
    return handle


def first_read_fails():
    """Another program blocks the first read only. Every later read works."""
    calls = []

    def read_text(path, *args, **kwargs):
        calls.append(path)
        if len(calls) == 1:
            raise PermissionError(errno.EACCES, "Permission denied", str(path.absolute()))
        return real_read_text(path, *args, **kwargs)

    return patch.object(Path, "read_text", read_text)


class SettingsFiles:
    """Two saved settings files in a temporary config folder."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = Path(folder.name) / "config"
        for name, path in (
            ("CONFIG_DIR", self.config),
            ("MAINTENANCE_FILE", self.config / "maintenance.json"),
            ("IGNORED_CHANNELS_FILE", self.config / "ignored_channels.json"),
        ):
            patcher = patch.object(state, name, path)
            patcher.start()
            self.addCleanup(patcher.stop)
        # Also creates the missing config folder.
        state.save_ignored_channels({222, 111})
        state.save_maintenance_state(True, "Upgrading")
        self.saved = self.files()

    def files(self):
        return {path.name: path.read_bytes() for path in self.config.iterdir()}

    def assert_saves_fail(self, error):
        with self.assertRaises(error):
            state.save_ignored_channels({333})
        with self.assertRaises(error):
            state.save_maintenance_state(False)


class TestConfigSaves(SettingsFiles, unittest.TestCase):
    def test_settings_can_be_saved_and_changed(self):
        self.assertEqual(state.load_ignored_channels(), {111, 222})
        self.assertEqual(
            state.load_maintenance_state(), {"enabled": True, "reason": "Upgrading"}
        )
        self.assertEqual(
            state.IGNORED_CHANNELS_FILE.read_text(encoding="utf-8"), "[\n  111,\n  222\n]"
        )
        self.assertEqual(
            state.MAINTENANCE_FILE.read_text(encoding="utf-8"),
            '{\n  "enabled": true,\n  "reason": "Upgrading"\n}',
        )
        state.save_ignored_channels(set())
        state.save_maintenance_state(False)
        self.assertEqual(state.load_ignored_channels(), set())
        self.assertEqual(state.load_maintenance_state(), {"enabled": False, "reason": ""})
        self.assertEqual(self.files().keys(), self.saved.keys())

    def test_full_disk_keeps_the_saved_settings(self):
        with patch("io.open", full_disk):
            self.assert_saves_fail(OSError)
        self.assertEqual(self.files(), self.saved)

    def test_failed_close_keeps_the_saved_settings(self):
        with patch("io.open", failing_close):
            self.assert_saves_fail(OSError)
        self.assertEqual(self.files(), self.saved)

    def test_failed_replacement_keeps_the_saved_settings(self):
        with patch("os.replace", side_effect=PermissionError("in use")):
            self.assert_saves_fail(PermissionError)
        self.assertEqual(self.files(), self.saved)

    @unittest.skipUnless(os.name == "nt", "only Windows refuses to replace an open file")
    def test_file_in_use_keeps_the_saved_settings(self):
        with open(state.IGNORED_CHANNELS_FILE), open(state.MAINTENANCE_FILE):
            self.assert_saves_fail(PermissionError)
        self.assertEqual(self.files(), self.saved)

    def test_folder_without_write_access_fails_at_once(self):
        denied = PermissionError(errno.EACCES, "Permission denied")
        # A second attempt would end the save with the StopIteration of the used-up list.
        with patch("os.open", side_effect=[denied]):
            with self.assertRaises(PermissionError):
                state.save_ignored_channels({333})
        self.assertEqual(self.files(), self.saved)

    def test_temporary_files_of_others_are_left_alone(self):
        for mode in (0o666, 0o444):
            other = self.config / ".ignored_channels_taken.tmp"
            other.write_bytes(b"not ours")
            other.chmod(mode)
            with self.subTest(mode=oct(mode)):
                with patch.object(state.secrets, "token_hex", return_value="taken"):
                    with self.assertRaises(FileExistsError):
                        state.save_ignored_channels({333})
                self.assertEqual(self.files(), {**self.saved, other.name: b"not ours"})

                with patch.object(state.secrets, "token_hex", side_effect=["taken", "free"]):
                    state.save_ignored_channels({111, 222})
                self.assertEqual(self.files(), {**self.saved, other.name: b"not ours"})
            other.chmod(0o666)
            other.unlink()

    @unittest.skipIf(os.name == "nt", "Windows has no such file modes")
    def test_files_are_private(self):
        self.addCleanup(os.umask, os.umask(0o022))
        state.IGNORED_CHANNELS_FILE.chmod(0o644)
        state.MAINTENANCE_FILE.unlink()
        state.save_ignored_channels({333})
        state.save_maintenance_state(False)
        for path in self.config.iterdir():
            self.assertEqual(oct(path.stat().st_mode & 0o777), oct(0o600), path.name)


class TestSettingsCommands(SettingsFiles, unittest.IsolatedAsyncioTestCase):
    """Runs the real commands and their error handler; only Discord's HTTP calls are replaced."""

    COMMANDS = ("!ignore", "/ignore", "!maintenance", "/maintenance")

    async def asyncSetUp(self):
        self.bot = commands.Bot("!", intents=discord.Intents.none(), owner_id=1)
        self.bot.dispatch = MagicMock()
        self.bot.change_presence = AsyncMock()
        self.bot._connection.user = MagicMock(id=999)
        self.bot._connection.create_message = MagicMock()
        self.bot.http.send_message = AsyncMock(side_effect=self.record)
        await admin.setup(self.bot)
        self.media_cog = MagicMock(ignored_channels={111, 222})
        get_cog = self.bot.get_cog
        self.bot.get_cog = lambda name: self.media_cog if name == "MediaCog" else get_cog(name)

    async def record(self, channel_id, *, params):
        self.replies.append(params.payload["content"])

    async def run_command(self, text):
        """Runs !name or /name in channel 333 as the owner and returns the only reply."""
        self.replies = []
        owner = {"id": "1", "username": "u", "discriminator": "0", "avatar": None}
        connection = self.bot._connection
        if text.startswith("!"):
            message = MagicMock(content=text, _state=connection)
            message.author = discord.User(state=connection, data=owner)
            message.channel.id = 333
            message.to_message_reference_dict.return_value = {"message_id": 1}
            await self.bot.process_commands(message)
        else:
            interaction = discord.Interaction(
                state=connection,
                data={
                    "id": str(discord.utils.time_snowflake(discord.utils.utcnow())),
                    "application_id": "999",
                    "type": 2,
                    "token": "synthetic",
                    "version": 1,
                    "attachment_size_limit": 10485760,
                    "guild_id": "300",
                    "channel": {"id": "333", "type": 0, "name": "c", "position": 0},
                    "member": {"user": owner, "roles": [], "permissions": "0", "flags": 0},
                    "data": {"id": "5", "name": text[1:], "type": 1},
                },
            )
            with (
                patch.object(discord.InteractionResponse, "send_message", AsyncMock()) as respond,
                patch.object(discord.Interaction, "original_response", AsyncMock()),
            ):
                await self.bot.tree._call(interaction)
            self.assertEqual(self.replies, [], "a slash command must not post in the channel")
            respond.assert_awaited_once()
            self.assertIs(respond.await_args.kwargs["ephemeral"], True)
            self.replies = [respond.await_args.kwargs["content"]]
        self.assertEqual(len(self.replies), 1)
        return self.replies[0]

    async def assert_rejected(self, command):
        """The command fails, changes nothing, tells the user so, and logs the reason."""
        before = self.files()
        with self.assertLogs("caim.admin", "ERROR") as logs:
            reply = await self.run_command(command)
        self.assertEqual(
            reply, "Something went wrong, so I couldn't do that. The details are in my log."
        )
        name = "ignored_channels" if "ignore" in command else "maintenance"
        self.assertIn(f"{name}.json", "\n".join(logs.output))
        self.assertEqual(self.files(), before)
        self.assertEqual(self.media_cog.ignored_channels, {111, 222})
        self.bot.change_presence.assert_not_awaited()

    async def test_change_is_rejected_if_the_file_could_not_be_read(self):
        # The file can be read again when the setting is saved, but by then it's too late:
        # the change was made to an empty list.
        for command in self.COMMANDS:
            with self.subTest(command), first_read_fails():
                await self.assert_rejected(command)

    async def test_change_is_rejected_if_the_file_is_damaged(self):
        for content in (b"", b"[111, 222,]", b'"text"', b"\xff", b"\xef\xbb\xbf[111, 222]"):
            state.IGNORED_CHANNELS_FILE.write_bytes(content)
            state.MAINTENANCE_FILE.write_bytes(content)
            for command in self.COMMANDS:
                with self.subTest(command, content=content):
                    await self.assert_rejected(command)

    async def test_change_is_rejected_if_an_entry_is_damaged(self):
        # None of these may be dropped, or turned into a channel ID or into true.
        for command, file, contents in (
            (
                "ignore",
                state.IGNORED_CHANNELS_FILE,
                ([111, "typo", 222], [111, 222.5, True, None], [True], [None], [222.0], ["1.5"]),
            ),
            (
                "maintenance",
                state.MAINTENANCE_FILE,
                ({"enabled": "false", "reason": 3}, {"enabled": 1}, {"enabled": None}, {"reason": 3}),
            ),
        ):
            for content in contents:
                file.write_text(json.dumps(content), encoding="utf-8")
                for prefix in "!/":
                    with self.subTest(prefix + command, content=content):
                        await self.assert_rejected(prefix + command)

    async def test_numbers_as_text_and_missing_fields_are_still_accepted(self):
        for prefix in "!/":
            with self.subTest(prefix):
                state.IGNORED_CHANNELS_FILE.write_text('["111", 222]', encoding="utf-8")
                await self.run_command(f"{prefix}ignore")
                self.assertEqual(
                    json.loads(state.IGNORED_CHANNELS_FILE.read_bytes()), [111, 222, 333]
                )
                for content, enabled in (("{}", True), ('{"enabled": true}', False)):
                    state.MAINTENANCE_FILE.write_text(content, encoding="utf-8")
                    await self.run_command(f"{prefix}maintenance")
                    self.assertIs(json.loads(state.MAINTENANCE_FILE.read_bytes())["enabled"], enabled)

    async def test_change_is_rejected_if_it_cannot_be_saved(self):
        def replace(source, target):
            raise PermissionError(errno.EACCES, "Access is denied", str(source), None, str(target))

        for command in self.COMMANDS:
            with self.subTest(command), patch("os.replace", replace):
                await self.assert_rejected(command)

    async def test_changes_take_effect_at_once_and_are_saved(self):
        for command, channels in (("!ignore", {111, 222, 333}), ("/ignore", {111, 222})):
            self.assertIn("Auto-embedding is now", await self.run_command(command))
            self.assertEqual(self.media_cog.ignored_channels, channels)
            self.assertEqual(state.load_ignored_channels(), channels)
        for command, enabled in (("!maintenance", False), ("/maintenance", True)):
            self.assertIn("Maintenance Mode", await self.run_command(command))
            self.assertIs(state.load_maintenance_state()["enabled"], enabled)
        self.assertEqual(self.bot.change_presence.await_count, 2)

    async def test_missing_files_are_created(self):
        for prefix in "!/":
            state.IGNORED_CHANNELS_FILE.unlink()
            state.MAINTENANCE_FILE.unlink()
            with self.subTest(prefix):
                self.assertIn("**disabled**", await self.run_command(f"{prefix}ignore"))
                self.assertEqual(state.load_ignored_channels(), {333})
                self.assertIn("**enabled**", await self.run_command(f"{prefix}maintenance"))
                self.assertTrue(state.load_maintenance_state()["enabled"])

    async def test_wrong_input_is_still_explained(self):
        reply = await self.run_command("!logs many")
        self.assertEqual(reply, 'Error: `Converting to "int" failed for parameter "lines".`')


if __name__ == "__main__":
    unittest.main()
