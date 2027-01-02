"""/captions and /serverembed must never cost other servers their settings."""

import copy
import errno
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

SERVER = 300  # The commands are used here; the other servers must not notice.
# The file, with entries that this version doesn't know, and what the bot makes of it.
SAVED = {
    "300": {
        "caption_position": "above",
        "autoembed_policy": "force_off",
        "future_key": {"mode": 2},
    },
    "1001": {"caption_position": "above", "autoembed_policy": "force_off"},
    "1002": {"caption_position": "above", "extra": 123},
    "1003": {"new_setting": True},
    "1004": {"caption_position": "typo"},
}
KNOWN = {
    SERVER: {"caption_position": "above", "autoembed_policy": "force_off"},
    1001: {"caption_position": "above", "autoembed_policy": "force_off"},
    1002: {"caption_position": "above"},
}
CHANGES = {
    "!captions": {"caption_position": "below"},
    "/captions": {"caption_position": "below"},
    "!captions below": {"caption_position": "below"},
    "/captions below": {"caption_position": "below"},
    "!serverembed respect": {"autoembed_policy": "respect"},
    "/serverembed respect": {"autoembed_policy": "respect"},
}
VIEWS = ("!serverembed", "/serverembed")
TOGGLES = ("!captions", "/captions")
FAILED = (
    "I couldn't read or save the server settings, so I left them as they are. "
    "The details are in my log."
)
UNKNOWN = (
    "I don't know the value that's saved for this server, so I left it as it is. "
    "Choose one of the command's options to replace it. The details are in my log."
)

real_read_text = Path.read_text


def saved_with(setting, value):
    """Returns the saved JSON with one different setting of SERVER."""
    saved = copy.deepcopy(SAVED)
    saved[str(SERVER)][setting] = value
    return saved


def read_fails(number=1):
    """Another program blocks one read only. Every other read and write works."""
    calls = []

    def read_text(path, *args, **kwargs):
        calls.append(path)
        if len(calls) == number:
            raise PermissionError(errno.EACCES, "Permission denied", str(path.absolute()))
        return real_read_text(path, *args, **kwargs)

    return patch.object(Path, "read_text", read_text)


def after_first_read(change):
    """Another program changes the file right after the command has read it once."""
    changes = [change]

    def read_text(path, *args, **kwargs):
        try:
            return real_read_text(path, *args, **kwargs)
        finally:
            if changes:
                changes.pop()()

    return patch.object(Path, "read_text", read_text)


def replacement_fails():
    def replace(source, target):
        source, target = Path(source).absolute(), Path(target).absolute()
        raise PermissionError(errno.EACCES, "Access is denied", str(source), None, str(target))

    return patch("os.replace", replace)


class TestGuildSettingsCommands(unittest.IsolatedAsyncioTestCase):
    """Runs the real commands on real files; only Discord's HTTP calls are replaced."""

    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)
        self.file = state.GUILD_SETTINGS_FILE
        self.file.parent.mkdir()
        self.restore()
        self.assertEqual(self.media_cog.guild_settings, KNOWN)

        self.bot = commands.Bot("!", intents=discord.Intents.none(), owner_id=1)
        self.bot.dispatch = MagicMock()
        self.bot._connection.user = MagicMock(id=999)
        self.bot._connection.create_message = MagicMock()
        self.bot.http.send_message = AsyncMock(side_effect=self.record)
        await admin.setup(self.bot)
        get_cog = self.bot.get_cog
        self.bot.get_cog = lambda name: self.media_cog if name == "MediaCog" else get_cog(name)

    def restore(self, saved=SAVED):
        """Puts the settings of all servers on disk and into the running bot."""
        self.file.write_text(json.dumps(saved), encoding="utf-8")
        self.media_cog = MagicMock(guild_settings=state.load_guild_settings())

    async def record(self, channel_id, *, params):
        self.replies.append(params.payload["content"])

    async def run_command(self, text):
        """Runs "!name value" or "/name value" in SERVER and returns the only reply."""
        self.replies = []
        owner = {"id": "1", "username": "u", "discriminator": "0", "avatar": None}
        connection = self.bot._connection
        if text.startswith("!"):
            message = MagicMock(content=text, _state=connection)
            message.author = discord.User(state=connection, data=owner)
            message.guild.id = SERVER
            message.channel.id = 333
            message.to_message_reference_dict.return_value = {"message_id": 1}
            await self.bot.process_commands(message)
        else:
            name, _, value = text[1:].partition(" ")
            option = {"captions": "position", "serverembed": "policy"}[name]
            options = [{"name": option, "type": 3, "value": value}] if value else []
            interaction = discord.Interaction(
                state=connection,
                data={
                    "id": str(discord.utils.time_snowflake(discord.utils.utcnow())),
                    "application_id": "999",
                    "type": 2,
                    "token": "synthetic",
                    "version": 1,
                    "attachment_size_limit": 10485760,
                    "guild_id": str(SERVER),
                    "channel": {"id": "333", "type": 0, "name": "c", "position": 0},
                    "member": {"user": owner, "roles": [], "permissions": "0", "flags": 0},
                    "data": {"id": "5", "name": name, "type": 1, "options": options},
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

    async def assert_rejected(self, command, expected=FAILED):
        """The command changes nothing, neither on disk nor in the bot, and says so."""
        before = self.file.read_bytes()
        known = copy.deepcopy(self.media_cog.guild_settings)
        with self.assertLogs("caim.admin", "ERROR") as logs:
            reply = await self.run_command(command)
        self.assertEqual(reply, expected)
        self.assertIn(self.file.name, logs.output[0])
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual([path.name for path in self.file.parent.iterdir()], [self.file.name])
        self.assertEqual(self.media_cog.guild_settings, known)

    async def assert_changed(self, command, change=None):
        """The command changes only its own setting of its own server."""
        change = change or CHANGES[command]
        # Not read with load_guild_settings(), which hides entries that were lost.
        saved = json.loads(self.file.read_bytes())
        saved[str(SERVER)].update(change)
        known = copy.deepcopy(self.media_cog.guild_settings)
        known[SERVER].update(change)
        await self.run_command(command)
        self.assertEqual(json.loads(self.file.read_bytes()), saved)
        self.assertEqual(self.media_cog.guild_settings, known)

    async def test_only_the_own_setting_changes(self):
        for command in CHANGES:
            with self.subTest(command):
                self.restore()
                await self.assert_changed(command)

    async def test_nothing_is_lost_if_the_file_could_not_be_read(self):
        for command in CHANGES:
            with self.subTest(command):
                self.restore()
                # The second read is the one right before the change is saved.
                for number in (1, 2):
                    with read_fails(number):
                        await self.assert_rejected(command)
                # The file can be read again, so the same command now works.
                await self.assert_changed(command)

    async def test_nothing_is_lost_if_the_file_could_not_be_replaced(self):
        for command in CHANGES:
            with self.subTest(command):
                self.restore()
                with replacement_fails():
                    await self.assert_rejected(command)
                await self.assert_changed(command)

    async def test_a_damaged_file_is_left_alone(self):
        good = json.dumps(SAVED).encode()
        for content in (b"", good[:-9], b"\xef\xbb\xbf" + good, b"[" + good + b"]", b"\xff" + good):
            for command in CHANGES:
                with self.subTest(command, content=content):
                    self.restore()
                    self.file.write_bytes(content)
                    await self.assert_rejected(command)

    async def test_a_damaged_entry_of_this_server_is_left_alone(self):
        for entry in ("above", None, []):
            self.restore({**SAVED, str(SERVER): entry})
            for command in (*CHANGES, *VIEWS):
                with self.subTest(command, entry=entry):
                    await self.assert_rejected(command)

    async def test_an_unknown_value_is_not_mistaken_for_the_default(self):
        for value in ("force_offf", None, 3):
            for command in VIEWS:
                with self.subTest(command, value=value):
                    self.restore(saved_with("autoembed_policy", value))
                    await self.assert_rejected(command, UNKNOWN)
                    # It doesn't matter for the other command, and choosing a value corrects it.
                    await self.assert_changed(f"{command[0]}captions")
                    await self.assert_changed(f"{command} respect")
            for command in TOGGLES:
                with self.subTest(command, value=value):
                    self.restore(saved_with("caption_position", value))
                    await self.assert_rejected(command, UNKNOWN)
                    await self.assert_changed(f"{command} below")

    async def test_the_policy_is_shown_only_if_it_is_certain(self):
        for command in VIEWS:
            with self.subTest(command):
                self.restore()
                self.assertIn("**`force_off`**", await self.run_command(command))
                with read_fails():
                    await self.assert_rejected(command)
                self.restore({**SAVED, str(SERVER): {"caption_position": "above"}})
                self.assertIn("**`respect`**", await self.run_command(command))

    async def test_the_first_setting_creates_the_file(self):
        for command, change in CHANGES.items():
            if command.endswith("captions"):
                change = {"caption_position": "above"}  # Switches from the default, below.
            with self.subTest(command):
                self.file.unlink()
                self.media_cog.guild_settings = {}
                await self.run_command(command)
                self.assertEqual(json.loads(self.file.read_bytes()), {str(SERVER): change})
                self.assertEqual(self.media_cog.guild_settings, {SERVER: change})

    async def test_a_missing_file_is_no_first_run_if_the_bot_has_settings(self):
        for command in (*CHANGES, *VIEWS):
            with self.subTest(command):
                self.restore()
                self.file.unlink()
                with self.assertLogs("caim.admin", "ERROR") as logs:
                    self.assertEqual(await self.run_command(command), FAILED)
                self.assertIn(f"{self.file.name} is missing", logs.output[0])
                self.assertEqual(list(self.file.parent.iterdir()), [])
                self.assertEqual(self.media_cog.guild_settings, KNOWN)
                # Somebody put the file back, so the same command now works.
                self.file.write_text(json.dumps(SAVED), encoding="utf-8")
                if command in CHANGES:
                    await self.assert_changed(command)
                else:
                    self.assertIn("**`force_off`**", await self.run_command(command))

    async def test_a_missing_file_is_a_first_run_if_the_bot_has_no_settings(self):
        self.file.unlink()
        self.media_cog.guild_settings = {}
        for command in VIEWS:  # test_the_first_setting_creates_the_file has the changes.
            with self.subTest(command):
                self.assertIn("**`respect`**", await self.run_command(command))
                self.assertEqual(list(self.file.parent.iterdir()), [])

    async def test_an_empty_object_is_not_a_missing_file(self):
        for command, change in CHANGES.items():
            if command.endswith("captions"):
                change = {"caption_position": "above"}  # Switches from the default, below.
            with self.subTest(command):
                self.restore()
                self.file.write_text("{}", encoding="utf-8")
                self.assertIn("**`respect`**", await self.run_command("!serverembed"))
                await self.run_command(command)
                self.assertEqual(json.loads(self.file.read_bytes()), {str(SERVER): change})
                self.assertEqual(self.media_cog.guild_settings, {SERVER: change})

    async def test_a_file_that_changed_since_it_was_read_is_left_alone(self):
        newer = saved_with("caption_position", "future_option")
        newer["1001"]["autoembed_policy"] = "force_on"
        content = json.dumps(newer).encode()

        for mode in ("removed", "edited", "created"):
            for command, change in CHANGES.items():
                with self.subTest(command, mode=mode):
                    self.restore()
                    if mode == "created":
                        self.file.unlink()
                        self.media_cog.guild_settings = {}
                    before = copy.deepcopy(self.media_cog.guild_settings)
                    if mode == "removed":
                        other_program = after_first_read(self.file.unlink)
                    else:
                        other_program = after_first_read(lambda: self.file.write_bytes(content))
                    with other_program, self.assertLogs("caim.admin", "ERROR") as logs:
                        self.assertEqual(await self.run_command(command), FAILED)
                    self.assertIn("was changed in the meantime", logs.output[0])
                    self.assertEqual(self.media_cog.guild_settings, before)
                    if mode == "removed":
                        self.assertEqual(list(self.file.parent.iterdir()), [])
                        continue
                    self.assertEqual(self.file.read_bytes(), content)

                    # The next try is based on the newer file. The bot then also uses what
                    # changed there for the other servers.
                    if command in TOGGLES:
                        await self.assert_rejected(command, UNKNOWN)
                        continue
                    await self.run_command(command)
                    saved = copy.deepcopy(newer)
                    saved[str(SERVER)].update(change)
                    self.assertEqual(json.loads(self.file.read_bytes()), saved)
                    known = copy.deepcopy(KNOWN)
                    known[1001]["autoembed_policy"] = "force_on"
                    del known[SERVER]["caption_position"]
                    known[SERVER].update(change)
                    self.assertEqual(self.media_cog.guild_settings, known)

    async def test_the_loader_still_accepts_these_damaged_files_at_startup(self):
        for content in (b"{", b"[]"):
            self.file.write_bytes(content)
            with self.subTest(content=content), patch.object(state.logger, "warning"):
                self.assertEqual(state.load_guild_settings(), {})


if __name__ == "__main__":
    unittest.main()
