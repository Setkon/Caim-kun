"""Runs another script in this same process, but only if the network guard is loaded here and in child processes, and works.

guarded.py SCRIPT ARGUMENTS ...      needs PYTHONPATH and NETDENY_LOG, as in the workflow
An empty log alone proves nothing: without the guard, it is empty too. So the log must be new at the start, the guard must
add exactly the probes below to it, and only these are removed. After that, every line is an attempt of the tests.
"""

import asyncio
import os
import runpy
import socket
import subprocess
import sys
from pathlib import Path

import sitecustomize

log = Path(os.environ["NETDENY_LOG"])
target = ("192.0.2.1", 9)  # reserved for documentation, leads nowhere


def stop(problem):
    sys.exit(f"::error title=Network guard::{problem}")


if log.exists() and log.read_text(encoding="utf-8"):
    stop(f"{log} already has entries. They were left there, and the tests were not started")
guard = Path(sitecustomize.__file__ or "").resolve()
if guard.parent != Path(os.environ["PYTHONPATH"]).resolve() or not hasattr(sitecustomize, "hook"):
    stop(f"not loaded, sitecustomize is {guard}")
child = "import sitecustomize; print(sitecustomize.__file__)"
found = subprocess.run([sys.executable, "-c", child], capture_output=True, text=True).stdout.strip()
if Path(found).resolve() != guard:
    stop(f"a child process has {found!r}")

# First only what Python announces before a lookup or connection. This sends nothing, even if the guard should fail.
probes = [
    ("socket.getaddrinfo", lambda: sys.audit("socket.getaddrinfo", "example.invalid", 80, 0, 0, 0)),
    ("socket.connect", lambda: sys.audit("socket.connect", None, target)),
    ("socket.sendto", lambda: sys.audit("socket.sendto", None, target)),
]
if sys.platform == "win32":  # asyncio connects without an announcement there
    from asyncio.windows_events import IocpProactor

    probes.append(("proactor.connect", lambda: IocpProactor.connect(None, None, target)))
# Then real attempts.
probes.append(("socket.getaddrinfo", lambda: socket.getaddrinfo("example.invalid", 80)))
probes.append(("socket.connect", lambda: socket.create_connection(target, 1)))
event = "proactor.connect" if sys.platform == "win32" else "socket.connect"
probes.append((event, lambda: asyncio.run(asyncio.open_connection(*target))))

for event, attempt in probes:
    try:
        attempt()
    except OSError:
        continue
    except AttributeError:  # IocpProactor.connect() itself, so the guard let the call through
        pass
    stop(f"{event} was not denied")
expected = [[str(os.getpid()), event] for event, _ in probes]
entries = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
if [entry.split(" ")[:2] for entry in entries] != expected:
    stop(f"the probes were not logged as expected, the log has {entries}")
log.write_text("", encoding="utf-8")  # only the probes were in it
print(f"::notice title=Network guard::loaded from {guard}, denies lookups and connections", flush=True)

sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
