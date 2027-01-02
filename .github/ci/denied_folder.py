"""Windows only: saves a setting while the config folder really refuses new files. Run it in the folder of the bot."""

import getpass
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, os.getcwd())
from media import state

user = f"{os.environ['USERDOMAIN']}\\{getpass.getuser()}"
with tempfile.TemporaryDirectory() as folder:
    config = Path(folder) / "config"
    state.IGNORED_CHANNELS_FILE = file = config / "ignored_channels.json"
    state.save_ignored_channels({111, 222})
    before, results = file.read_bytes(), []

    def save():
        began = time.monotonic()
        try:
            state.save_ignored_channels({333})
            results.append("saved")
        except OSError as error:
            results.append(f"{type(error).__name__} after {time.monotonic() - began:.2f} s")

    subprocess.run(["icacls", config, "/deny", f"{user}:(WD)"], check=True, capture_output=True)
    try:
        thread = threading.Thread(target=save, daemon=True)
        thread.start()
        thread.join(10)
        result = list(results)  # before the folder accepts files again
    finally:
        subprocess.run(["icacls", config, "/remove:d", user], check=True, capture_output=True)
    kept = file.read_bytes() == before and [path.name for path in config.iterdir()] == [file.name]
    ok = bool(result) and result[0].startswith("PermissionError") and kept
    print(f"Python {sys.version.split()[0]}: {result or 'still trying after 10 s'}, old file kept: {kept}", flush=True)
    os._exit(not ok)
