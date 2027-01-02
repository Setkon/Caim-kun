"""Shared paths, logging setup, persistent JSON config helpers, and cached cookie loading."""

import json
import logging
import os
import secrets
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

CONFIG_DIR = Path("config")
LOGS_DIR = Path("logs")
LOG_FILE = LOGS_DIR / "caim.log"
MAINTENANCE_FILE = CONFIG_DIR / "maintenance.json"
IGNORED_CHANNELS_FILE = CONFIG_DIR / "ignored_channels.json"
USER_PREFS_FILE = CONFIG_DIR / "user_prefs.json"
GUILD_SETTINGS_FILE = CONFIG_DIR / "guild_settings.json"
COOKIES_FILE = CONFIG_DIR / "cookies.txt"
GDL_CONFIG_FILE = CONFIG_DIR / "gallery-dl.json"
VALID_CAPTION_POSITIONS = ("below", "above")
VALID_AUTOEMBED_POLICIES = ("respect", "force_on", "force_off")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

logger = logging.getLogger("caim.state")

# Cache parsed Netscape cookies by (resolved_path, mtime_ns)
_COOKIE_CACHE: dict[Path, tuple[int, list[tuple[str, str, str]]]] = {}


class _ConsoleFormatter(logging.Formatter):
    """Escapes characters the stream cannot encode, which would otherwise lose the whole line."""

    def __init__(self, fmt: str, stream) -> None:
        super().__init__(fmt)
        self.stream = stream

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        encoding = getattr(self.stream, "encoding", None) or "utf-8"
        return text.encode(encoding, "backslashreplace").decode(encoding)


def setup_logging() -> logging.Logger:
    """Idempotently configures the root 'caim' logger and discord.py warning file logging."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    caim_logger = logging.getLogger("caim")
    caim_logger.setLevel(logging.INFO)
    caim_logger.propagate = False

    has_file = any(
        isinstance(h, RotatingFileHandler) for h in caim_logger.handlers
    )
    has_stream = any(
        type(h) is logging.StreamHandler for h in caim_logger.handlers
    )

    file_handler: RotatingFileHandler | None = None
    if not has_file:
        file_handler = RotatingFileHandler(
            LOG_FILE,
            maxBytes=512 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        caim_logger.addHandler(file_handler)
    else:
        for h in caim_logger.handlers:
            if isinstance(h, RotatingFileHandler):
                file_handler = h
                break

    if not has_stream:
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(_ConsoleFormatter("%(message)s", sys.stdout))
        caim_logger.addHandler(stream_handler)

    if file_handler is not None:
        # Both loggers share one handler: a second one would keep caim.log open, and
        # Windows cannot rename an open file, so rotation would fail and lose records.
        file_handler.addFilter(_only_discord_warnings)
        discord_logger = logging.getLogger("discord")
        if not any(
            isinstance(h, RotatingFileHandler) for h in discord_logger.handlers
        ):
            discord_logger.addHandler(file_handler)

    return caim_logger


def _only_discord_warnings(record: logging.LogRecord) -> bool:
    """Keeps discord.py records below WARNING out of the shared log file."""
    return record.levelno >= logging.WARNING or not record.name.startswith("discord")


def load_json_file(path: Path, default):
    """Reads JSON from disk, logging a warning and returning default on error."""
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            logger.warning(f"Failed to load JSON from {path}: {type(e).__name__}: {e}")
    return default


def load_json_for_update(path: Path, default):
    """Reads settings that are about to be changed and saved.

    Returns default only if there is no file yet. If the file can't be read, this raises:
    saving default plus the change would delete all other settings.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except ValueError as e:
        raise ValueError(f"{path} is damaged, correct or delete it: {e}") from e
    if not isinstance(data, type(default)):
        raise ValueError(f"{path} is damaged, correct or delete it")
    return data


def load_maintenance_state(for_update: bool = False) -> dict:
    """Loads the bot's maintenance mode flag and notice message."""
    load = load_json_for_update if for_update else load_json_file
    data = load(MAINTENANCE_FILE, {})
    if for_update and not (
        isinstance(data.get("enabled", False), bool) and isinstance(data.get("reason", ""), str)
    ):
        raise ValueError(
            f"{MAINTENANCE_FILE} is damaged, correct it: enabled must be true or false, reason a text"
        )
    if isinstance(data, dict):
        return {
            "enabled": bool(data.get("enabled", False)),
            "reason": str(data.get("reason") or ""),
        }
    return {"enabled": False, "reason": ""}


def save_maintenance_state(enabled: bool, reason: str = "") -> None:
    """Persists maintenance mode state to config/maintenance.json."""
    _atomic_write_json(MAINTENANCE_FILE, {"enabled": enabled, "reason": reason})


def load_ignored_channels(for_update: bool = False) -> set[int]:
    """Loads the set of channel IDs where auto-embedding is disabled."""
    load = load_json_for_update if for_update else load_json_file
    data = load(IGNORED_CHANNELS_FILE, [])
    if for_update:
        # Below, "typo" would be dropped, and true or 222.5 would become channel 1 or 222.
        wrong = [cid for cid in data if not str(cid).isdecimal()]
        if wrong:
            raise ValueError(
                f"{IGNORED_CHANNELS_FILE} is damaged, correct these channel IDs: {wrong}"
            )
    if isinstance(data, list):
        result: set[int] = set()
        for cid in data:
            try:
                result.add(int(cid))
            except (TypeError, ValueError):
                continue
        return result
    return set()


def save_ignored_channels(channel_ids: set[int]) -> None:
    """Persists ignored channel IDs to config/ignored_channels.json."""
    _atomic_write_json(IGNORED_CHANNELS_FILE, sorted(channel_ids))


def _create_private_file(path: Path) -> tuple[int, Path]:
    """Creates and opens a new file next to path that only the bot's user can read.

    tempfile.mkstemp isn't used because on Windows, Python 3.11 and 3.12 retry it
    practically forever if the folder doesn't accept new files.
    """
    for _ in range(10):
        tmp = path.with_name(f".{path.stem}_{secrets.token_hex(8)}.tmp")
        try:
            return os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), tmp
        except FileExistsError:
            continue
    raise FileExistsError(f"Found no unused temporary file name for {path}")


def _atomic_write_json(path: Path, payload: dict | list) -> None:
    """Atomically writes JSON to disk so partial writes never corrupt state files."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2)
    fd, tmp = _create_private_file(path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_user_prefs(path: Path = USER_PREFS_FILE) -> dict[int, set[str]]:
    """Loads per-user disabled auto-embed platforms (default ON for missing users/platforms)."""
    from media.urls import PLATFORM_LABELS

    data = load_json_file(path, {})
    if not isinstance(data, dict):
        return {}

    result: dict[int, set[str]] = {}
    for uid_raw, entry in data.items():
        try:
            uid = int(uid_raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        disabled_raw = entry.get("disabled_platforms")
        if not isinstance(disabled_raw, list):
            continue
        disabled = {
            item
            for item in disabled_raw
            if isinstance(item, str) and item in PLATFORM_LABELS
        }
        if disabled:
            result[uid] = disabled
    return result


def save_user_prefs(
    prefs: dict[int, set[str]], path: Path = USER_PREFS_FILE
) -> None:
    """Persists per-user disabled platforms, omitting users with empty disabled sets."""
    payload = {
        str(uid): {"disabled_platforms": sorted(platforms)}
        for uid, platforms in sorted(prefs.items())
        if platforms
    }
    _atomic_write_json(path, payload)


def is_user_platform_enabled(
    prefs: dict[int, set[str]], user_id: int, platform: str
) -> bool:
    """Returns True if auto-embedding is enabled for user_id on platform (default ON)."""
    return platform not in prefs.get(user_id, set())


def set_user_platform_enabled(
    prefs: dict[int, set[str]],
    user_id: int,
    platform: str,
    enabled: bool,
    path: Path = USER_PREFS_FILE,
) -> dict[int, set[str]]:
    """Updates a user's platform auto-embed toggle and persists changes."""
    from media.urls import PLATFORM_LABELS

    if platform not in PLATFORM_LABELS:
        raise ValueError(f"Unknown platform key: {platform}")

    if enabled:
        existing = prefs.get(user_id)
        if existing is not None:
            existing.discard(platform)
            if not existing:
                prefs.pop(user_id, None)
    else:
        prefs.setdefault(user_id, set()).add(platform)

    save_user_prefs(prefs, path)
    return prefs


class UnknownSettingError(ValueError):
    """A saved setting has a value that this version of the bot doesn't know."""


class GuildSettings(dict):
    """The known settings by guild ID, with the file's text that they come from (None: no file)."""

    def __init__(self, known: dict[int, dict[str, str]], text: str | None):
        super().__init__(known)
        self.text = text


def _read_guild_settings(path: Path) -> tuple[str | None, dict]:
    """Returns the file's text (None: no file) and its JSON. Raises if either can't be used."""
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
    except FileNotFoundError:
        return None, {}
    except ValueError as e:
        raise ValueError(f"{path} is damaged, correct it or restore a backup: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"{path} is damaged, correct it or restore a backup")
    return text, data


def _guild_entry(data: dict, guild_id: int, path: Path) -> dict:
    """Returns the part of the saved JSON that belongs to one guild."""
    entry = data.setdefault(str(guild_id), {})
    if not isinstance(entry, dict):
        raise ValueError(f"{path} is damaged, correct the entry of server {guild_id}")
    return entry


def _known_guild_settings(data: dict) -> dict[int, dict[str, str]]:
    """Returns the part of the saved JSON that this version knows, by guild ID."""
    result: dict[int, dict[str, str]] = {}
    for gid_raw, entry in data.items():
        try:
            gid = int(gid_raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        guild_entry: dict[str, str] = {}
        pos = entry.get("caption_position")
        if isinstance(pos, str) and pos.lower() in VALID_CAPTION_POSITIONS:
            guild_entry["caption_position"] = pos.lower()
        policy = entry.get("autoembed_policy")
        if isinstance(policy, str) and policy.lower() in VALID_AUTOEMBED_POLICIES:
            guild_entry["autoembed_policy"] = policy.lower()
        if guild_entry:
            result[gid] = guild_entry
    return result


def load_guild_settings(
    path: Path = GUILD_SETTINGS_FILE,
    for_update: bool = False,
    needed: tuple[int, str] | None = None,
    live: dict[int, dict[str, str]] | None = None,
) -> dict[int, dict[str, str]]:
    """Loads per-guild configuration (such as caption placement and auto-embed policy).

    for_update=True is for settings that are about to be changed and saved. It raises if
    the file can't be read: saving without its contents would delete the settings of all
    other guilds. The same goes for a missing file if the bot still has settings (live).
    Without any, this is the first run.

    needed is the (guild ID, setting) that the caller relies on. If its saved value is
    unknown, this raises UnknownSettingError, so that it isn't mistaken for a missing one.
    """
    if not for_update:
        data = load_json_file(path, {})
        return _known_guild_settings(data) if isinstance(data, dict) else {}

    text, data = _read_guild_settings(path)
    if text is None and live:
        raise ValueError(
            f"{path} is missing, but the bot still uses the settings of {len(live)} servers. "
            "Restore a backup before you restart the bot"
        )
    result = GuildSettings(_known_guild_settings(data), text)
    if needed is not None:
        guild_id, setting = needed
        entry = _guild_entry(data, guild_id, path)
        if setting in entry and setting not in result.get(guild_id, {}):
            raise UnknownSettingError(
                f"{path}: server {guild_id} has an unknown {setting}: {entry[setting]!r}"
            )
    return result


def _save_guild_setting(
    settings: dict[int, dict[str, str]], path: Path, guild_id: int, setting: str, value: str
) -> dict[int, dict[str, str]]:
    """Changes one setting in the file and keeps the rest, also what this version doesn't know.

    Returns the settings that are saved now. Raises if the file isn't the one anymore that
    settings were loaded from with for_update. A change after this check goes unnoticed.
    """
    text, data = _read_guild_settings(path)
    if isinstance(settings, GuildSettings) and text != settings.text:
        raise ValueError(f"{path} was changed in the meantime. It was left as it is now, try again")
    _guild_entry(data, guild_id, path)[setting] = value
    _atomic_write_json(path, data)
    return _known_guild_settings(data)


def save_guild_settings(
    settings: dict[int, dict[str, str]], path: Path = GUILD_SETTINGS_FILE
) -> None:
    """Persists per-guild configuration to disk."""
    payload = {
        str(gid): entry
        for gid, entry in sorted(settings.items())
        if isinstance(entry, dict) and entry
    }
    _atomic_write_json(path, payload)


def get_guild_caption_position(
    settings: dict[int, dict[str, str]], guild_id: int | None
) -> str:
    """Returns 'above' or 'below' (defaulting to 'below' for unconfigured guilds and DMs)."""
    if guild_id is None:
        return "below"
    entry = settings.get(guild_id)
    if isinstance(entry, dict):
        pos = entry.get("caption_position")
        if isinstance(pos, str) and pos in VALID_CAPTION_POSITIONS:
            return pos
    return "below"


def set_guild_caption_position(
    settings: dict[int, dict[str, str]],
    guild_id: int,
    position: str,
    path: Path = GUILD_SETTINGS_FILE,
) -> dict[int, dict[str, str]]:
    """Updates a guild's caption_position on disk and returns the settings that are saved now."""
    pos = position.lower()
    if pos not in VALID_CAPTION_POSITIONS:
        raise ValueError(
            f"Invalid caption_position {position!r}; expected one of {VALID_CAPTION_POSITIONS}"
        )
    return _save_guild_setting(settings, path, guild_id, "caption_position", pos)


def get_guild_autoembed_policy(
    settings: dict[int, dict[str, str]], guild_id: int | None
) -> str:
    """Returns 'respect', 'force_on', or 'force_off' (defaulting to 'respect')."""
    if guild_id is None:
        return "respect"
    entry = settings.get(guild_id)
    if isinstance(entry, dict):
        policy = entry.get("autoembed_policy")
        if isinstance(policy, str) and policy in VALID_AUTOEMBED_POLICIES:
            return policy
    return "respect"


def set_guild_autoembed_policy(
    settings: dict[int, dict[str, str]],
    guild_id: int,
    policy: str,
    path: Path = GUILD_SETTINGS_FILE,
) -> dict[int, dict[str, str]]:
    """Updates a guild's autoembed_policy on disk and returns the settings that are saved now."""
    normalized = policy.lower()
    if normalized not in VALID_AUTOEMBED_POLICIES:
        raise ValueError(
            f"Invalid autoembed_policy {policy!r}; expected one of {VALID_AUTOEMBED_POLICIES}"
        )
    return _save_guild_setting(settings, path, guild_id, "autoembed_policy", normalized)


def _load_cookie_entries(cookies_path: Path) -> list[tuple[str, str, str]]:
    """Parses Netscape-format cookies into (domain, name, value) tuples, cached by mtime."""
    if not cookies_path.exists():
        _COOKIE_CACHE.pop(cookies_path.resolve(), None)
        return []

    resolved = cookies_path.resolve()
    try:
        mtime_ns = cookies_path.stat().st_mtime_ns
    except OSError:
        return []

    cached = _COOKIE_CACHE.get(resolved)
    if cached is not None and cached[0] == mtime_ns:
        return cached[1]

    entries: list[tuple[str, str, str]] = []
    try:
        for line in cookies_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 7:
                continue
            domain = parts[0].lstrip(".").lower()
            entries.append((domain, parts[5], parts[6]))
    except OSError as e:
        logger.warning(f"Failed to read cookies from {cookies_path}: {e}")
        return []

    _COOKIE_CACHE[resolved] = (mtime_ns, entries)
    return entries


def load_cookies_for_host(cookies_path: Path, host: str) -> dict[str, str]:
    """Returns matching Netscape-format cookies for a given hostname."""
    host = host.lower()
    cookies: dict[str, str] = {}
    for domain, name, value in _load_cookie_entries(cookies_path):
        if host == domain or host.endswith(f".{domain}"):
            cookies[name] = value
    return cookies


def list_cookie_domains(cookies_path: Path) -> set[str]:
    """Returns the unique domains present in a Netscape cookies file."""
    return {domain for domain, _, _ in _load_cookie_entries(cookies_path)}
