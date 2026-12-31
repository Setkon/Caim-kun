"""Installs FFmpeg with the package manager of the runner, unless it is there already. Then
checks ffmpeg, ffprobe and the encoders Caim uses, and prints what the runner is like."""

import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def run(*cmd):
    return subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=60).stdout


INSTALL = {
    "Linux": "sudo apt-get update -qq && sudo apt-get install -y -qq --no-install-recommends ffmpeg",
    "macOS": "brew install --quiet ffmpeg",
    "Windows": "choco install ffmpeg -y --no-progress",
}


def installed():
    return shutil.which("ffmpeg") and shutil.which("ffprobe")


origin = "from the runner image"
for _ in range(3):
    if installed():
        break
    origin = "installed by the package manager"
    if subprocess.run(INSTALL[os.environ["RUNNER_OS"]], shell=True).returncode:
        time.sleep(15)
if not installed():
    sys.exit("::error title=CI environment::FFmpeg could not be installed")
listed = {line.split()[1] for line in run("ffmpeg", "-hide_banner", "-encoders").splitlines() if len(line.split()) > 1}
missing = {"libx264", "aac", "libmp3lame", "rawvideo"} - listed
if missing:
    sys.exit(f"::error title=CI environment::FFmpeg has no encoder {sorted(missing)}")

with tempfile.TemporaryDirectory() as folder:
    clip, sound = Path(folder) / "clip.mp4", Path(folder) / "sound.mp3"
    source = ["-f", "lavfi", "-i", "testsrc2=size=64x64:rate=10", "-f", "lavfi", "-i", "sine", "-t", "1"]
    quiet = ["ffmpeg", "-nostdin", "-v", "error"]
    run(*quiet, *source, "-pix_fmt", "yuv420p", "-c:v", "libx264", "-c:a", "aac", str(clip))
    run(*quiet, "-i", str(clip), "-vn", "-c:a", "libmp3lame", str(sound))
    codecs = [
        stream["codec_name"]
        for file in (clip, sound)
        for stream in json.loads(run("ffprobe", "-v", "error", "-show_streams", "-of", "json", str(file)))["streams"]
    ]
if codecs != ["h264", "aac", "mp3"]:
    sys.exit(f"::error title=CI environment::unexpected result of the encoders: {codecs}")

signals = {
    name: getattr(signal.getsignal(getattr(signal, name)), "name", "handler")
    for name in ("SIGINT", "SIGTERM", "SIGHUP")
    if hasattr(signal, name)
}
print(
    f"::notice title=Environment::{platform.platform()}, {platform.machine()}, Python {platform.python_version()}, "
    f"{run('ffmpeg', '-version').splitlines()[0][:40]} {origin}, encoded and read back: {' '.join(codecs)}, signals at start: {signals}"
)
