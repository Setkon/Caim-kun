"""Loaded by every Python process of these runs, children included: denies name lookups and connections that leave this computer, and logs each attempt.
Lookups of numeric addresses and everything on the loopback stay allowed. ffmpeg and other native programs only get local files here."""
import ipaddress, os, socket, sys

LOG = os.environ.get("NETDENY_LOG")


def local(host):
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host in (None, "", "localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return False
    return ip.is_loopback or ip.is_unspecified


def numeric(host):
    try:
        ipaddress.ip_address(host.decode() if isinstance(host, bytes) else host)
        return True
    except ValueError:
        return False


def deny(what, target, error):
    if LOG:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"{os.getpid()} {what} {target!r}\n")
    raise error


def hook(event, args):
    if event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"):
        if not (local(args[0]) or numeric(args[0])):
            deny(event, args[0], socket.gaierror(11001, "name lookups are denied in this run"))
    elif event in ("socket.connect", "socket.sendto"):
        address = args[1]
        if isinstance(address, tuple) and not local(address[0]):
            deny(event, address, OSError(10051, "connections to other computers are denied in this run"))


sys.addaudithook(hook)


class Proactor:
    """asyncio's event loop of Windows connects without an audit event, so its connect() is wrapped when it is imported."""

    def find_spec(self, name, path=None, target=None):
        if name != "asyncio.windows_events":
            return None
        sys.meta_path.remove(self)
        import importlib.util
        spec = importlib.util.find_spec(name)
        run = spec.loader.exec_module

        def exec_module(module):
            run(module)
            connect = module.IocpProactor.connect

            def checked(self, conn, address):
                if isinstance(address, tuple) and not local(address[0]):
                    deny("proactor.connect", address, OSError(10051, "connections to other computers are denied in this run"))
                return connect(self, conn, address)
            module.IocpProactor.connect = checked
        spec.loader.exec_module = exec_module
        return spec


sys.meta_path.insert(0, Proactor())
