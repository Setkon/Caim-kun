"""Stops the real bot while a real yt-dlp and its ffmpeg download through the bot's proxy.

Runs in the folder of the bot, offline: the login is left out and the website is a slow
local server, the only local address the proxy lets through here. On Linux and macOS the
bot runs in a terminal of its own, and the signals come from outside: Ctrl+C is typed, the
terminal is closed, or the bot gets SIGTERM. Windows has no such signals between programs,
so there the bot raises them itself.

"cancel" and "timeout" stop only the download; the bot has to go on without it.
"""

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

WINDOWS = os.name == "nt"
LIMIT = 20
PLAYLIST = b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:30\n#EXTINF:30,\n/segment.ts\n"


def programs(marker):
    """Running programs whose command line contains marker, apart from the bot itself."""
    if WINDOWS:
        script = "Get-CimInstance Win32_Process | ForEach-Object { \"$($_.ProcessId) run $($_.CommandLine)\" }"
        cmd = ["powershell", "-NoProfile", "-Command", script]
    else:
        cmd = ["ps", "-axww", "-o", "pid=,stat=,args="]
    listing = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=60).stdout
    found = {}
    # A command line can have line breaks, as ffmpeg's has in its -headers.
    for entry in re.split(r"^(?=\s*\d+ +[A-Za-z?]\S* )", listing, flags=re.MULTILINE):
        pid, state, args = (entry.split(None, 2) + ["", "", ""])[:3]
        if marker in args and " --bot " not in args and not state.startswith("Z"):
            found[int(pid)] = "yt-dlp" if "yt_dlp" in args else "ffmpeg" if "ffmpeg" in args.lower() else args[:80]
    return found


# --- the bot ---------------------------------------------------------------------------


def run_bot(kind, how, folder):
    sys.path[0] = os.getcwd()
    import dotenv

    import media.state

    dotenv.load_dotenv = media.state.setup_logging = lambda: None
    os.environ["DISCORD_TOKEN"] = "placeholder"
    import gallery_dl

    import bot
    from media import network, process

    public = network.is_public_ip
    network.is_public_ip = lambda ip: ip == "127.0.0.1" or public(ip)
    gallery_dl.extractor.find = lambda url: None  # straight to yt-dlp
    report = {}
    requests = []
    website = []
    spawn = asyncio.create_subprocess_exec

    async def with_known_post(*cmd, **options):
        # Only the lookup of the post is replaced, as there is no website.
        return await spawn(*cmd[:-1], "--ignore-config", "--load-info-json", str(folder / "post.json"), **options)

    process.asyncio.create_subprocess_exec = with_known_post
    if how == "timeout":
        run = process.run_process
        process.run_process = lambda cmd, timeout, **options: run(cmd, 12, **options)  # the cogs import it later

    async def site(reader, writer):
        path = (await reader.readline()).split()[1].decode()
        requests.append(path)
        if path.endswith("m3u8"):
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/vnd.apple.mpegurl\r\n")
            writer.write(b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(PLAYLIST) + PLAYLIST)
            writer.close()
            return
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: video/mp4\r\nContent-Length: 90000000\r\n\r\n")
        try:
            while True:
                writer.write(b"G" * 1000)
                await writer.drain()
                await asyncio.sleep(0.1)
        except (OSError, asyncio.CancelledError):
            writer.transport.abort()

    async def wait_for_go():
        async with asyncio.timeout(120):  # ends by itself if the check outside fails
            while not (folder / "go").exists():
                await asyncio.sleep(0.02)

    async def start(self, *args, **kwargs):
        server = await asyncio.start_server(site, "127.0.0.1", 0)
        website.append(server)
        path, ending = ("live.m3u8", "/segment.ts") if kind == "m3u8" else ("video.mp4", "/video.mp4")
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/{path}"
        post = dict(id="1", title="t", ext="mp4", extractor="x", extractor_key="X", webpage_url="https://x.com/")
        post.update(is_live=kind == "m3u8", formats=[dict(url=url, format_id="1", ext="mp4", protocol=kind)])
        (folder / "post.json").write_text(json.dumps(post))
        await self.setup_hook()
        target = folder / "download"
        target.mkdir()
        self.job = asyncio.create_task(
            self.get_cog("MediaCog").fallback_cli_download("https://x.com/a/status/1", target, 10)
        )
        async with asyncio.timeout(LIMIT):
            while ending not in requests:
                if self.job.done():
                    self.job.result()
                    raise RuntimeError("the download ended by itself")
                await asyncio.sleep(0.05)
        await asyncio.sleep(0.5)
        report.update(cogs=len(self.cogs), proxied=self.egress_proxy is not None and len(self.egress_proxy._connections))
        (folder / "ready").touch()

        if how in ("cancel", "timeout"):
            await wait_for_go()
            began = time.monotonic()
            if how == "cancel":
                self.job.cancel()
            done, _ = await asyncio.wait({self.job}, timeout=LIMIT)
            report["seconds"] = time.monotonic() - began
            report["ended"] = "not at all" if not done else "cancelled" if self.job.cancelled() else repr(self.job.exception())
            report["left"] = await asyncio.to_thread(programs, folder.name)
            return
        await wait_for_go()
        if WINDOWS:
            asyncio.get_running_loop().call_soon(signal.raise_signal, getattr(signal, how))
        await asyncio.sleep(60)
        report["ended"] = "the signal did not stop the bot"

    bot.PersonalBot.start = start
    close = bot.PersonalBot.close

    async def recorded_close(self):
        proxy = self.egress_proxy
        await close(self)
        website[0].close()  # ours, so it must not count as left open by the bot
        report["closed"] = True
        if proxy is not None:
            report["proxy left"] = len(proxy._connections)

    bot.PersonalBot.close = recorded_close
    try:
        bot.main()
    finally:
        (folder / "report.json").write_text(json.dumps(report))


# --- outside the bot -------------------------------------------------------------------


class Started:
    """The bot, on Linux and macOS as the only program of a new terminal."""

    def __init__(self, cmd, log):
        self.terminal = None
        if WINDOWS:
            self.process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
            self.pid = self.process.pid
            return
        import pty

        self.pid, self.terminal = pty.fork()
        if self.pid == 0:
            try:
                for name in ("SIGINT", "SIGTERM", "SIGHUP"):
                    signal.signal(getattr(signal, name), signal.SIG_DFL)
                os.dup2(log.fileno(), 2)  # errors stay readable when the terminal is gone
                os.execv(cmd[0], cmd)
            finally:
                os._exit(99)

    def ended(self):
        """The exit code, or None as long as the bot runs."""
        if WINDOWS:
            return self.process.poll()
        import select

        if self.terminal is not None and select.select([self.terminal], [], [], 0)[0]:
            try:
                sys.stdout.write(os.read(self.terminal, 65536).decode(errors="replace"))
            except OSError:
                pass  # Linux reports the end of the bot this way
        pid, status = os.waitpid(self.pid, os.WNOHANG)
        return os.waitstatus_to_exitcode(status) if pid else None

    def stop(self, how):
        if how == "Ctrl+C":
            os.write(self.terminal, b"\x03")
        elif how == "terminal closed":
            os.close(self.terminal)
            self.terminal = None
        elif how == "SIGTERM" and not WINDOWS:
            os.kill(self.pid, signal.SIGTERM)

    def kill(self):
        if WINDOWS:
            self.process.kill()
        else:
            os.kill(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)


def check(kind, how):
    problems = []
    folder = Path(tempfile.mkdtemp(prefix="caim_stop_"))
    log = open(folder.with_suffix(".log"), "w+", encoding="utf-8", errors="replace")
    script = str(Path(__file__).resolve())
    # Reports what the bot leaves open and where that was opened. On Linux, discord.py itself
    # leaves /proc/self/cgroup open in is_docker().
    warnings = ["-X", "tracemalloc=12", "-W", "always::ResourceWarning", "-W", "ignore::ResourceWarning:discord.utils"]
    cmd = [sys.executable, *warnings, script, "--bot", kind, how, str(folder)]
    bot = Started(cmd, log)

    def wait(for_what, seconds):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            code = bot.ended()
            if code is not None or (for_what and for_what.exists()):
                return code
            time.sleep(0.02)
        return "running"

    code = wait(folder / "ready", 60)
    before = programs(folder.name)
    if code is None:
        expected = {"yt-dlp", "ffmpeg"} if kind == "m3u8" else {"yt-dlp"}
        if set(before.values()) != expected:
            problems.append(f"expected {sorted(expected)} to run, found {before}")
        began = time.monotonic()
        (folder / "go").touch()
        bot.stop(how)
        code = wait(None, LIMIT + 20)
    else:
        problems.append("the download did not start")
        began = time.monotonic()
    took = time.monotonic() - began
    if code == "running":
        problems.append("the bot did not end")
        bot.kill()
    elif code != 0:
        problems.append(f"exit code {code}")
    left = programs(folder.name)
    report = json.loads((folder / "report.json").read_text()) if (folder / "report.json").exists() else {}
    if how in ("cancel", "timeout"):
        took = report.get("seconds", took)
        left.update({int(pid): name for pid, name in (report.get("left") or {}).items()})
        wanted = "cancelled" if how == "cancel" else "RuntimeError('Video download timed out after 2 minutes.')"
        if report.get("ended") != wanted:
            problems.append(f"the download ended with: {report.get('ended')}")
    elif took > 5:
        problems.append("took too long")
    if not report.get("closed"):
        problems.append("the shutdown was not completed")
    if not report.get("proxied"):
        problems.append("the download did not use the proxy")
    if report.get("proxy left"):
        problems.append(f"connections left in the proxy: {report['proxy left']}")
    if left:
        problems.append(f"still running: {left}")
        for pid in left:
            try:
                os.kill(pid, signal.SIGTERM if WINDOWS else signal.SIGKILL)
            except OSError:
                pass
    try:
        for file in sorted(folder.rglob("*"), reverse=True):
            file.rmdir() if file.is_dir() else file.unlink()
        folder.rmdir()
    except OSError as error:
        problems.append(f"file still in use: {error}")
    log.seek(0)
    errors = log.read()
    log.close()
    os.unlink(log.name)
    for sign in ("Traceback", "ResourceWarning", "never retrieved", "was destroyed"):
        if sign in errors:
            problems.append(f"{sign} in the output")
    if problems:
        print(f"--- output of the bot: {kind}, {how}\n{errors[-6000:]}\n---", flush=True)
    return (
        f"{kind}, {how}: {took:.1f} s, {report.get('cogs', 0)} cogs, before {sorted(before.values())}, "
        f"left {len(left)}: {'; '.join(problems) or 'ok'}",
        bool(problems),
    )


def main():
    stops = ("SIGINT", "SIGTERM") if WINDOWS else ("Ctrl+C", "terminal closed", "SIGTERM")
    cases = [(kind, how) for kind in ("m3u8", "http") for how in stops] + [("m3u8", "cancel"), ("m3u8", "timeout")]
    lines, failed = [], False
    for kind, how in cases:
        line, bad = check(kind, how)
        print(line, flush=True)
        lines.append(line)
        failed |= bad
    text = "\n".join(lines).replace("%", "%25").replace("\n", "%0A")
    print(f"::{'error' if failed else 'notice'} title=Stopping the bot with real downloads::{text}")
    sys.exit(failed)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--bot"]:
        run_bot(sys.argv[2], sys.argv[3], Path(sys.argv[4]))
    else:
        main()
