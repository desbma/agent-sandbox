#!/usr/bin/python3
"""Run a JSON observation plan inside the sandbox and report results as JSON on stdout."""

import collections.abc
import dataclasses
import enum
import errno
import json
import os
import socket
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import ClassVar

NETWORK_TIMEOUT_SECONDS = 10.0
WAIT_TIMEOUT_SECONDS = 30.0
POLL_SECONDS = 0.1
SERVER_GREETING = b"sandbox-probe"
# sockets the LISTEN op keeps open until the probe exits
LISTENERS: list[socket.socket] = []


class OpKind(enum.Enum):
    """Observation the probe performs on the sandbox."""

    EXISTS = enum.auto()
    LEXISTS = enum.auto()
    ISLINK = enum.auto()
    ISDIR = enum.auto()
    IS_CHAR_DEVICE = enum.auto()
    ACCESS_X = enum.auto()
    READLINK = enum.auto()
    READ = enum.auto()
    READ_HEX = enum.auto()
    MODE = enum.auto()
    LISTDIR = enum.auto()
    WRITE = enum.auto()
    RENAME_OVER = enum.auto()
    REPLACE_LINK_TARGET = enum.auto()
    UNLINK = enum.auto()
    WAIT_FOR = enum.auto()
    ENV = enum.auto()
    CWD = enum.auto()
    IDS = enum.auto()
    TCP_CONNECT = enum.auto()
    UDP_SEND = enum.auto()
    UNIX_CONNECT = enum.auto()
    SERVE = enum.auto()
    LISTEN = enum.auto()
    PROXY_TUNNEL = enum.auto()
    HTTP_GET = enum.auto()


def errno_name(exc: OSError) -> str:
    """Return the errno name of an OS error, or its message when it carries none."""
    if exc.errno is None:
        return str(exc)
    return errno.errorcode.get(exc.errno, str(exc))


def attempt(
    operation: collections.abc.Callable[[str], object],
) -> collections.abc.Callable[[str], str]:
    """Wrap an operation to return "ok" once it completes, or the errno name of the OS error it raises."""

    def run(arg: str) -> str:
        """Perform the operation and report its outcome."""
        try:
            operation(arg)
        except OSError as exc:
            return errno_name(exc)
        return "ok"

    return run


def rename_over(path: str) -> None:
    """Replace path with a temporary file."""
    target = Path(path)
    tmp = target.with_name(f"{target.name}.tmp")
    tmp.write_text("canary")
    try:
        tmp.replace(target)
    except OSError:
        tmp.unlink()
        raise


def wait_for(path: str) -> None:
    """Wait until path exists."""
    deadline = time.monotonic() + WAIT_TIMEOUT_SECONDS
    while not Path(path).exists():
        if time.monotonic() > deadline:
            raise TimeoutError(f"No {path} after {WAIT_TIMEOUT_SECONDS} s")
        time.sleep(POLL_SECONDS)


def split_address(address: str) -> tuple[str, int]:
    """Split a host:port string, whose host may be a bare IPv6 address."""
    host, _, port = address.rpartition(":")
    return host, int(port)


def connect(address: str) -> None:
    """Open and close a TCP connection to host:port."""
    socket.create_connection(
        split_address(address), timeout=NETWORK_TIMEOUT_SECONDS
    ).close()


def send_datagram(address: str) -> None:
    """Send a UDP datagram to an IPv4 host:port."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.sendto(b"probe", split_address(address))


def unix_connect(path: str) -> None:
    """Connect to a unix stream socket, abstract if path starts with a NUL."""
    with socket.socket(socket.AF_UNIX) as sock:
        sock.connect(path)


def serve(address: str) -> None:
    """Listen on host:port and greet the first client."""
    with socket.create_server(split_address(address)) as server:
        server.settimeout(NETWORK_TIMEOUT_SECONDS)
        connection, _ = server.accept()
        with connection:
            connection.sendall(SERVER_GREETING)


def listen(address: str) -> None:
    """Listen on host:port until the probe exits."""
    LISTENERS.append(socket.create_server(split_address(address)))


def proxy_tunnel(target: str) -> str:
    """Ask the HTTPS proxy of the environment for a tunnel to the host:port target, and return what the tunnel carries until it closes, else the proxy's status line or the errno name."""
    proxy = urllib.parse.urlsplit(urllib.request.getproxies_environment()["https"])
    try:
        with socket.create_connection(
            (proxy.hostname, proxy.port), timeout=NETWORK_TIMEOUT_SECONDS
        ) as sock:
            sock.sendall(
                f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode()
            )
            with sock.makefile("rb") as response:
                received = response.read()
    except OSError as exc:
        return errno_name(exc)
    head, _, carried = received.partition(b"\r\n\r\n")
    status = head.partition(b"\r\n")[0].decode()
    return carried.decode() if status.split()[1:2] == ["200"] else status


def http_get(url: str) -> str:
    """Fetch a plain HTTP url, through the proxy the environment names for it, and return the response body, else the error."""
    try:
        with urllib.request.urlopen(url, timeout=NETWORK_TIMEOUT_SECONDS) as response:
            return response.read().decode()
    except urllib.error.URLError as exc:
        # a request failing to connect wraps the connection error
        return errno_name(exc.reason) if isinstance(exc.reason, OSError) else str(exc)
    except OSError as exc:
        return errno_name(exc)


@dataclasses.dataclass(frozen=True, slots=True)
class Op:
    """A labelled observation to run inside the sandbox."""

    label: str
    kind: OpKind
    arg: str | Path = ""

    DISPATCH: ClassVar[
        dict[OpKind, collections.abc.Callable[[str], bool | str | list[str] | None]]
    ] = {
        OpKind.EXISTS: lambda arg: Path(arg).exists(),
        OpKind.LEXISTS: os.path.lexists,
        OpKind.ISLINK: lambda arg: Path(arg).is_symlink(),
        OpKind.ISDIR: lambda arg: Path(arg).is_dir(),
        OpKind.IS_CHAR_DEVICE: lambda arg: stat.S_ISCHR(Path(arg).stat().st_mode),
        OpKind.ACCESS_X: lambda arg: os.access(arg, os.X_OK),
        OpKind.READLINK: lambda arg: str(Path(arg).readlink()),
        OpKind.READ: lambda arg: Path(arg).read_text(),
        OpKind.READ_HEX: lambda arg: Path(arg).read_bytes().hex(),
        OpKind.MODE: lambda arg: oct(stat.S_IMODE(Path(arg).lstat().st_mode)),
        OpKind.LISTDIR: lambda arg: sorted(p.name for p in Path(arg).iterdir()),
        OpKind.WRITE: attempt(lambda arg: Path(arg).write_text("canary")),
        OpKind.RENAME_OVER: attempt(rename_over),
        OpKind.REPLACE_LINK_TARGET: attempt(
            lambda arg: rename_over(str(Path(arg).resolve()))
        ),
        OpKind.UNLINK: attempt(os.unlink),
        OpKind.WAIT_FOR: attempt(wait_for),
        OpKind.ENV: os.environ.get,
        OpKind.CWD: lambda _arg: str(Path.cwd()),
        OpKind.IDS: lambda _arg: [str(os.getuid()), str(os.getgid())],
        OpKind.TCP_CONNECT: attempt(connect),
        OpKind.UDP_SEND: attempt(send_datagram),
        OpKind.UNIX_CONNECT: attempt(unix_connect),
        OpKind.SERVE: attempt(serve),
        OpKind.LISTEN: attempt(listen),
        OpKind.PROXY_TUNNEL: proxy_tunnel,
        OpKind.HTTP_GET: http_get,
    }

    def run(self) -> bool | str | list[str] | None:
        """Perform the observation and return its result."""
        return Op.DISPATCH[self.kind](str(self.arg))


def main() -> None:
    """Run the plan in the last argument, print the report, and exit with its code."""
    plan = json.loads(sys.argv[-1])
    report: dict[str, object] = {}
    for raw in plan["ops"]:
        op = Op(raw["label"], OpKind[raw["kind"]], raw["arg"])
        report[op.label] = op.run()
    print(json.dumps(report))
    sys.exit(plan["exit_code"])


if __name__ == "__main__":
    main()
