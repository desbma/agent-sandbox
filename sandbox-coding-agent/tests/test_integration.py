"""Start real bubblewrap sandboxes to exercise the sandbox-coding-agent launcher."""

import collections.abc
import concurrent.futures
import contextlib
import dataclasses
import errno
import grp
import json
import os
import pwd
import random
import re
import select
import shutil
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Self

from sandbox_probe import SERVER_GREETING, Op, OpKind

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "sandbox-coding-agent"
PROBE_SOURCE = Path(__file__).resolve().parent / "sandbox_probe.py"
INTEGRATION_ENV_VAR = "SANDBOX_CODING_AGENT_INTEGRATION"
INTEGRATION_ENABLED = os.environ.get(INTEGRATION_ENV_VAR) is not None
SKIP_REASON = f"Set {INTEGRATION_ENV_VAR} to start real sandboxes for these tests"
LAUNCH_TIMEOUT_SECONDS = 60.0
BASE_INSTRUCTIONS = "# itest base instructions\n"
AGENT_INSTRUCTIONS = "# itest agent instructions\n"
EXTRA_AGENT_INSTRUCTIONS = "# itest extra agent instructions\n"
TEST_TERM = "xterm-itest"
# the group names the launcher copies from the host (its GROUPS constant)
COPIED_GROUPS = ("kvm", "nobody", "nogroup")
EXECUTABLE_STUB = "#!/bin/sh\nexit 0\n"
# real jj, skipping the read-only wrapper an enclosing agent sandbox puts on PATH
JJ_BIN = shutil.which(
    "jj",
    path=os.pathsep.join(entry for entry in os.get_exec_path() if entry != "/run/bin"),
)
SYS_CPU_ONLINE = Path("/sys/devices/system/cpu/online")
PACMAN_DB_DIR = Path("/var/lib/pacman")
# sandbox path of the host hax state dir under an auth profile
HAX_PROFILE_STATE_DIR = Path("/run/sandbox-coding-agent/hax-state")
# the port the launcher forwards to agent-proxy (its PROXY_PORT constant)
PROXY_PORT = 8085
# the sandbox ports the launcher forwards from host loopback (its FORWARDED_PORTS constant)
FORWARDED_PORTS = range(18000, 18100)
# ports pasta's default automatic forwarding covers, outside the launcher's forwarded ones
UNFORWARDED_PORTS = range(20000, 30000)
POLL_SECONDS = 0.1
# claude's files kept apart per auth profile
CLAUDE_ACCOUNT_FILES = (".credentials.json", ".claude.json")
AGENT_PROXY_PATH = Path(__file__).resolve().parents[2] / "agent-proxy/agent-proxy"
# address the microVM setup puts on host loopback, for the host proxy stand-in
HOST_PROXY_ADDRESS = "192.0.2.2"
# tunnel target no route leads to, which only the host proxy stand-in answers for
UNROUTED_TARGET = "192.0.2.1:443"
# plain HTTP URL on the same unrouted address
UNROUTED_URL = "http://192.0.2.1/"
# sandbox loopback port no server listens on
CLOSED_PORT = 9
# proxy answer establishing a tunnel
ESTABLISHED = b"HTTP/1.1 200 Connection established\r\n\r\n"


def setUpModule() -> None:
    """Skip the module's tests unless integration tests are enabled."""
    if not INTEGRATION_ENABLED:
        raise unittest.SkipTest(SKIP_REASON)


@dataclasses.dataclass(frozen=True, slots=True)
class SandboxFixture:
    """Synthetic host directory tree backing one launcher run."""

    root: Path
    home: Path
    config_home: Path
    cache_home: Path
    data_home: Path
    state_home: Path
    runtime_dir: Path
    project_dir: Path
    probe_dir: Path
    tools_dir: Path

    @classmethod
    def create(cls, root: Path) -> Self:
        """Build the fixture paths rooted at root."""
        return cls(
            root=root,
            home=root / "home",
            config_home=root / "config",
            cache_home=root / "cache",
            data_home=root / "data",
            state_home=root / "state",
            runtime_dir=root / "runtime",
            project_dir=root / "project",
            probe_dir=root / "probe-bin",
            tools_dir=root / "tools",
        )

    def env(self) -> dict[str, str]:
        """Return the base launcher environment for this fixture."""
        return {
            "HOME": str(self.home),
            "XDG_CACHE_HOME": str(self.cache_home),
            "XDG_CONFIG_HOME": str(self.config_home),
            "XDG_DATA_HOME": str(self.data_home),
            "XDG_RUNTIME_DIR": str(self.runtime_dir),
            "XDG_STATE_HOME": str(self.state_home),
            "PATH": str(self.tools_dir),
            "EDITOR": "true",
            "TERM": TEST_TERM,
        }

    def project_slug(self) -> str:
        """Return the slug the launcher derives for the project."""
        return "-".join(p.lower() for p in (self.root.name, "project"))

    def create_proxy_ca_bundle(self) -> Path:
        """Create the agent-proxy CA bundle the launcher checks for, and return its path."""
        bundle = self.runtime_dir / "agent-proxy/ca-bundle.crt"
        bundle.parent.mkdir()
        bundle.write_text("FAKE CA")
        return bundle

    def exchange_dir(self) -> Path:
        """Return the exchange directory path the launcher derives for the project."""
        return self.runtime_dir / "agents" / self.project_slug()

    def review_dir(self) -> Path:
        """Return the sandbox review directory path the launcher derives for the project."""
        return self.home / ".local/state/agents/reviews" / self.project_slug()

    def host_review_dir(self) -> Path:
        """Return the host directory backing the sandbox review directory."""
        return self.state_home / "agents/reviews" / self.project_slug()

    def handoff_dir(self) -> Path:
        """Return the sandbox handoff directory path the launcher derives for the project."""
        return self.home / ".local/state/agents/handoff" / self.project_slug()

    def host_handoff_dir(self) -> Path:
        """Return the host directory backing the sandbox handoff directory."""
        return self.state_home / "agents/handoff" / self.project_slug()

    def sandbox_path(self) -> str:
        """Return the PATH value the launcher sets inside the sandbox."""
        return ":".join(
            (
                "/run/bin",
                str(self.home / ".local/libexec/agents"),
                str(self.home / ".cargo/bin"),
                str(self.home / ".local/bin"),
                "/usr/bin",
            )
        )


def bind_free_port(
    host: str,
    ports: range,
    *,
    family: socket.AddressFamily = socket.AF_INET,
    kind: socket.SocketKind = socket.SOCK_STREAM,
) -> socket.socket:
    """Return a socket bound to host on a random free port among ports."""
    for port in random.sample(ports, len(ports)):
        sock = socket.socket(family, kind)
        try:
            sock.bind((host, port))
        except OSError as exc:
            sock.close()
            if exc.errno != errno.EADDRINUSE:
                raise
        else:
            return sock
    raise RuntimeError(f"No free port in {ports}")


def default_gateway() -> str:
    """Return the host's default IPv4 gateway."""
    for line in Path("/proc/net/route").read_text().splitlines()[1:]:
        _interface, destination, gateway, *_ = line.split()
        if destination == "00000000":
            return socket.inet_ntoa(int(gateway, 16).to_bytes(4, "little"))
    raise RuntimeError("No default IPv4 route on the host")


def read_greeting(
    port: int, probe: concurrent.futures.Future[dict[str, object]]
) -> bytes | None:
    """Connect to a host loopback port until a server listens there while the probe runs, and return what it sends, or None if nothing listened."""
    while not probe.done():
        try:
            with socket.create_connection(
                ("127.0.0.1", port), timeout=LAUNCH_TIMEOUT_SECONDS
            ) as client:
                return client.recv(len(SERVER_GREETING))
        except ConnectionRefusedError:
            time.sleep(POLL_SECONDS)
    return None


def tunnel_greeting(target: str) -> str:
    """Return what the host proxy stand-in sends through a tunnel to target."""
    return f"tunnel to {target}\n"


def request_greeting(target: str) -> str:
    """Return the body the host proxy stand-in answers a plain HTTP request for the target URL with."""
    return f"request for {target}\n"


class HostProxyStandIn(socketserver.ThreadingTCPServer):
    """Host proxy answering every proxy request itself, and recording their targets."""

    daemon_threads = True

    def __init__(self) -> None:
        """Listen on a free port of the host proxy address."""
        super().__init__((HOST_PROXY_ADDRESS, 0), Greeter)
        self.targets: list[str] = []

    def url(self) -> str:
        """Return the proxy URL of the stand-in."""
        return f"http://{HOST_PROXY_ADDRESS}:{self.server_address[1]}"


class Greeter(socketserver.StreamRequestHandler):
    """Answer of the host proxy stand-in to one proxy request."""

    def handle(self) -> None:
        """Record the target of the request, then establish the tunnel and greet the client through it, or greet the client in the response body."""
        server = self.server
        assert isinstance(server, HostProxyStandIn)
        method, target, _version = self.rfile.readline().decode().split()
        while self.rfile.readline() not in (b"\r\n", b""):
            pass
        server.targets.append(target)
        if method == "CONNECT":
            self.wfile.write(ESTABLISHED + tunnel_greeting(target).encode())
        else:
            body = request_greeting(target).encode()
            self.wfile.write(
                f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                + body
            )


@contextlib.contextmanager
def running_host_proxy() -> collections.abc.Generator[HostProxyStandIn]:
    """Run the host proxy stand-in until the context exits."""
    with HostProxyStandIn() as proxy:
        thread = threading.Thread(target=proxy.serve_forever)
        thread.start()
        try:
            yield proxy
        finally:
            proxy.shutdown()
            thread.join()


@contextlib.contextmanager
def running_agent_proxy(
    fixture: SandboxFixture, parent_url: str
) -> collections.abc.Generator[None]:
    """Run agent-proxy with its state in the fixture, chained to the parent proxy at parent_url, until the context exits."""
    runtime_dir = fixture.runtime_dir / "agent-proxy"
    credentials_dir = fixture.root / "credentials"
    runtime_dir.mkdir()
    credentials_dir.mkdir()
    env = {
        "PATH": os.environ["PATH"],
        "XDG_DATA_HOME": str(fixture.data_home),
        "RUNTIME_DIRECTORY": str(runtime_dir),
        "CREDENTIALS_DIRECTORY": str(credentials_dir),
        "https_proxy": parent_url,
    }
    with subprocess.Popen(
        [AGENT_PROXY_PATH],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=None,
    ) as proxy:
        try:
            deadline = time.monotonic() + LAUNCH_TIMEOUT_SECONDS
            while not (runtime_dir / "ca-bundle.crt").is_file():
                if (proxy.poll() is not None) or (time.monotonic() > deadline):
                    raise RuntimeError(
                        f"No CA bundle published by agent-proxy (exit status {proxy.returncode})"
                    )
                time.sleep(POLL_SECONDS)
            yield
        finally:
            proxy.terminate()


class SandboxTestCase(unittest.TestCase):
    """Test case driving real launcher runs against synthetic host environments."""

    def setUp(self) -> None:
        """Create a synthetic home, XDG tree, and project for one launcher run."""
        # rooted outside /tmp so the launcher keeps the exchange directory
        # (its CWD-under-/tmp check); the runtime dir is writable even when
        # home is not.
        root = Path(
            tempfile.mkdtemp(
                prefix="sandbox-coding-agent-itest-",
                dir=os.environ.get("XDG_RUNTIME_DIR") or Path.home(),
            )
        ).resolve()
        assert not root.is_relative_to("/tmp"), (
            f"integration fixture must live outside /tmp, got {root}"
        )
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.fixture = SandboxFixture.create(root)
        for directory in (
            self.fixture.home,
            self.fixture.config_home,
            self.fixture.cache_home,
            self.fixture.data_home,
            self.fixture.state_home,
            self.fixture.runtime_dir,
            self.fixture.project_dir,
            self.fixture.probe_dir,
            self.fixture.tools_dir,
        ):
            directory.mkdir()
        # the real systemd user manager socket, which systemd-run looks up under XDG_RUNTIME_DIR
        (self.fixture.runtime_dir / "systemd").mkdir()
        (self.fixture.runtime_dir / "systemd/private").symlink_to(
            f"/run/user/{os.getuid()}/systemd/private"
        )
        (self.fixture.config_home / "agents").mkdir()
        (self.fixture.config_home / "agents/AGENTS.md").write_text(BASE_INSTRUCTIONS)
        (self.fixture.config_home / "claude").mkdir()
        (self.fixture.config_home / "claude/.claude.json").write_text("{}")
        git = shutil.which("git")
        assert git is not None
        (self.fixture.tools_dir / "git").symlink_to(git)

    def make_executable(self, path: Path) -> Path:
        """Create an executable shell stub at path and return it."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(EXECUTABLE_STUB)
        path.chmod(0o755)
        return path

    def make_project_jj_repo(self) -> None:
        """Turn the fixture project into a jj repository, with jj reachable from the launcher."""
        assert JJ_BIN is not None
        (self.fixture.tools_dir / "jj").symlink_to(JJ_BIN)
        subprocess.run(
            [JJ_BIN, "git", "init", str(self.fixture.project_dir)],
            env=self.fixture.env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )

    def run_launcher(  # noqa: PLR0913
        self,
        ops: collections.abc.Sequence[Op] = (),
        *,
        agent: str,
        agent_args: collections.abc.Sequence[str] = (),
        extra_env: dict[str, str] | None = None,
        cwd: Path | None = None,
        exit_code: int = 0,
    ) -> subprocess.CompletedProcess[str]:
        """Install the probe as agent and run the launcher with a JSON plan."""
        probe = self.fixture.probe_dir / agent
        shutil.copy(PROBE_SOURCE, probe)
        probe.chmod(0o755)
        plan = json.dumps(
            {
                "ops": [
                    {"label": op.label, "kind": op.kind.name, "arg": str(op.arg)}
                    for op in ops
                ],
                "exit_code": exit_code,
            }
        )
        return subprocess.run(
            [sys.executable, str(SCRIPT_PATH), str(probe), *agent_args, plan],
            cwd=cwd or self.fixture.project_dir,
            env=self.fixture.env() | (extra_env or {}),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=LAUNCH_TIMEOUT_SECONDS,
        )

    def run_probe(
        self,
        ops: collections.abc.Sequence[Op],
        *,
        agent: str,
        extra_env: dict[str, str] | None = None,
        cwd: Path | None = None,
    ) -> dict[str, object]:
        """Run the launcher, check it wrote nothing to stderr, and return the probe's JSON report."""
        result = self.run_launcher(ops, agent=agent, extra_env=extra_env, cwd=cwd)
        if result.returncode != 0:
            raise RuntimeError(
                f"Launcher failed ({result.returncode}): {result.stderr}"
            )
        self.assertEqual(result.stderr, "")
        report = json.loads(result.stdout)
        assert isinstance(report, dict)
        return report

    def report_str(self, report: dict[str, object], key: str) -> str:
        """Return a probe report entry known to be a string."""
        value = report[key]
        assert isinstance(value, str)
        return value


class FilesystemTests(SandboxTestCase):
    """Tests of the filesystem view inside the sandbox."""

    def test_home_is_tmpfs(self) -> None:
        """Hide host home content and discard writes to the sandbox home."""
        (self.fixture.home / "planted.txt").write_text("host secret")

        report = self.run_probe(
            [
                Op("planted_visible", OpKind.EXISTS, self.fixture.home / "planted.txt"),
                Op("write", OpKind.WRITE, self.fixture.home / "from-sandbox.txt"),
            ],
            agent="claude",
        )

        self.assertEqual(report["planted_visible"], False)
        self.assertEqual(report["write"], "ok")
        self.assertEqual(
            sorted(p.name for p in self.fixture.home.iterdir()), ["planted.txt"]
        )

    def test_tmp_is_empty_and_symlinks_exist(self) -> None:
        """Provide an empty /tmp and the usrmerge and /var/tmp symlinks."""
        report = self.run_probe(
            [
                Op("tmp_entries", OpKind.LISTDIR, "/tmp"),
                Op("bin_link", OpKind.READLINK, "/bin"),
                Op("lib_link", OpKind.READLINK, "/lib"),
                Op("var_tmp_link", OpKind.READLINK, "/var/tmp"),
            ],
            agent="claude",
        )

        self.assertEqual(report["tmp_entries"], [])
        self.assertEqual(report["bin_link"], "/usr/bin")
        self.assertEqual(report["lib_link"], "/usr/lib")
        self.assertEqual(report["var_tmp_link"], "/tmp")

    def test_usr_is_read_only(self) -> None:
        """Reject writes under /usr."""
        report = self.run_probe(
            [Op("write", OpKind.WRITE, "/usr/itest-canary")], agent="claude"
        )

        self.assertEqual(report["write"], "EROFS")

    @unittest.skipUnless(Path("/etc/localtime").exists(), "Host has no /etc/localtime")
    def test_etc_localtime_matches_host(self) -> None:
        """Expose the host's local time zone definition."""
        report = self.run_probe(
            [Op("localtime", OpKind.READ_HEX, "/etc/localtime")], agent="claude"
        )

        self.assertEqual(report["localtime"], Path("/etc/localtime").read_bytes().hex())

    def test_project_dir_is_read_write(self) -> None:
        """Start in the project directory with host content and write-through."""
        (self.fixture.project_dir / "input.txt").write_text("hello from host")

        report = self.run_probe(
            [
                Op("cwd", OpKind.CWD),
                Op("input", OpKind.READ, self.fixture.project_dir / "input.txt"),
                Op("write", OpKind.WRITE, self.fixture.project_dir / "output.txt"),
            ],
            agent="claude",
        )

        self.assertEqual(report["cwd"], str(self.fixture.project_dir))
        self.assertEqual(report["input"], "hello from host")
        self.assertEqual(report["write"], "ok")
        self.assertEqual(
            (self.fixture.project_dir / "output.txt").read_text(), "canary"
        )

    def test_project_git_dir_is_read_only(self) -> None:
        """Expose the project's .git read-only while the rest stays writable."""
        (self.fixture.project_dir / ".git").mkdir()
        (self.fixture.project_dir / ".git/marker").write_text("git data")

        report = self.run_probe(
            [
                Op("marker", OpKind.READ, self.fixture.project_dir / ".git/marker"),
                Op(
                    "git_write", OpKind.WRITE, self.fixture.project_dir / ".git/blocked"
                ),
                Op("project_write", OpKind.WRITE, self.fixture.project_dir / "ok.txt"),
            ],
            agent="claude",
        )

        self.assertEqual(report["marker"], "git data")
        self.assertEqual(report["git_write"], "EROFS")
        self.assertEqual(report["project_write"], "ok")

    def test_git_ignore_is_read_only(self) -> None:
        """Expose the host's global git ignore file read-only at its default path."""
        (self.fixture.config_home / "git").mkdir()
        (self.fixture.config_home / "git/ignore").write_text("*.swp\n")
        ignore = self.fixture.home / ".config/git/ignore"

        report = self.run_probe(
            [
                Op("ignore", OpKind.READ, ignore),
                Op("ignore_write", OpKind.WRITE, ignore),
            ],
            agent="claude",
        )

        self.assertEqual(report["ignore"], "*.swp\n")
        self.assertEqual(report["ignore_write"], "EROFS")

    def test_microvm_images_are_read_only(self) -> None:
        """Expose agent-microvm's guest images read-only to every sandbox."""
        image = self.fixture.cache_home / "agent-microvm/build/usr.squashfs"
        image.parent.mkdir(parents=True)
        image.write_text("original")
        cache = self.fixture.home / ".cache/agent-microvm"

        report = self.run_probe(
            [
                Op("image", OpKind.READ, cache / "build/usr.squashfs"),
                Op("image_write", OpKind.WRITE, cache / "build/usr.squashfs"),
                Op("cache_write", OpKind.WRITE, cache / "current"),
            ],
            agent="claude",
        )

        self.assertEqual(report["image"], "original")
        self.assertEqual(report["image_write"], "EROFS")
        self.assertEqual(report["cache_write"], "EROFS")
        self.assertEqual(image.read_text(), "original")

    def test_overlayfs_discards_writes(self) -> None:
        """Inherit overlay source content but keep writes out of the host."""
        cargo_home = self.fixture.root / "cargo"
        (cargo_home / "bin").mkdir(parents=True)
        (cargo_home / "bin/marker.txt").write_text("cargo marker")
        venv = self.fixture.project_dir / ".venv"
        venv.mkdir()
        (venv / "marker.txt").write_text("venv marker")

        report = self.run_probe(
            [
                Op(
                    "cargo_marker",
                    OpKind.READ,
                    self.fixture.home / ".cargo/bin/marker.txt",
                ),
                Op("cargo_write", OpKind.WRITE, self.fixture.home / ".cargo/added.txt"),
                Op("venv_marker", OpKind.READ, venv / "marker.txt"),
                Op("venv_write", OpKind.WRITE, venv / "added.txt"),
            ],
            agent="claude",
            extra_env={"CARGO_HOME": str(cargo_home)},
        )

        self.assertEqual(report["cargo_marker"], "cargo marker")
        self.assertEqual(report["cargo_write"], "ok")
        self.assertEqual(report["venv_marker"], "venv marker")
        self.assertEqual(report["venv_write"], "ok")
        self.assertFalse((cargo_home / "added.txt").exists())
        self.assertFalse((venv / "added.txt").exists())

    def test_link_at_mount_target_aborts_launch(self) -> None:
        """Abort the launch when a project mount target links to the host ~/.ssh."""
        ssh = self.fixture.home / ".ssh"
        ssh.mkdir()
        for name in (".venv", ".git"):
            with self.subTest(name=name):
                link = self.fixture.project_dir / name
                link.symlink_to(ssh)

                result = self.run_launcher(agent="claude")
                link.unlink()

                self.assertEqual(result.returncode, 1)
                self.assertIn(str(link), result.stderr)

    def test_cargo_target_dir_is_shared_overlay(self) -> None:
        """Expose the host Cargo target directory but keep writes out of it."""
        (self.fixture.project_dir / "Cargo.toml").write_text('[package]\nname = "x"\n')
        target = self.fixture.project_dir / "target"
        target.mkdir()
        (target / "artifact.txt").write_text("host build")

        report = self.run_probe(
            [
                Op("target_entries", OpKind.LISTDIR, target),
                Op("artifact", OpKind.READ, target / "artifact.txt"),
                Op("write", OpKind.WRITE, target / "built.txt"),
            ],
            agent="claude",
        )

        self.assertEqual(report["target_entries"], ["artifact.txt"])
        self.assertEqual(report["artifact"], "host build")
        self.assertEqual(report["write"], "ok")
        self.assertEqual([p.name for p in target.iterdir()], ["artifact.txt"])

    def test_cargo_target_dir_created_when_absent(self) -> None:
        """Create the target directory and overlay it when the host lacks one."""
        (self.fixture.project_dir / "Cargo.toml").write_text('[package]\nname = "x"\n')
        target = self.fixture.project_dir / "target"

        report = self.run_probe(
            [Op("write", OpKind.WRITE, target / "built.txt")],
            agent="claude",
        )

        self.assertEqual(report["write"], "ok")
        self.assertTrue(target.is_dir())
        self.assertEqual(list(target.iterdir()), [])

    def test_dev_kvm_is_exposed(self) -> None:
        """Expose /dev/kvm as a character device."""
        report = self.run_probe(
            [Op("kvm_is_char_device", OpKind.IS_CHAR_DEVICE, "/dev/kvm")],
            agent="claude",
        )

        self.assertEqual(report["kvm_is_char_device"], True)


class GeneratedFileTests(SandboxTestCase):
    """Tests of the files the launcher synthesizes inside the sandbox."""

    def test_etc_passwd(self) -> None:
        """Generate a stripped /etc/passwd with the current user forced to bash."""
        report = self.run_probe(
            [
                Op("passwd", OpKind.READ, "/etc/passwd"),
                Op("mode", OpKind.MODE, "/etc/passwd"),
            ],
            agent="claude",
        )

        entry = pwd.getpwuid(os.getuid())
        expected_first = ":".join(
            [
                entry.pw_name,
                entry.pw_passwd,
                str(entry.pw_uid),
                str(entry.pw_gid),
                entry.pw_gecos,
                entry.pw_dir,
                "/usr/bin/bash",
            ]
        )
        expected_names = [entry.pw_name]
        for name in COPIED_GROUPS:
            try:
                expected_names.append(pwd.getpwnam(name).pw_name)
            except KeyError:
                continue
        lines = self.report_str(report, "passwd").splitlines()
        self.assertEqual(lines[0], expected_first)
        self.assertEqual([line.split(":")[0] for line in lines], expected_names)
        self.assertEqual(report["mode"], "0o600")

    def test_launcher_copy(self) -> None:
        """Expose a read-only copy of the launcher script."""
        report = self.run_probe(
            [
                Op("launcher", OpKind.READ, "/run/sandbox-coding-agent/launcher"),
                Op("mode", OpKind.MODE, "/run/sandbox-coding-agent/launcher"),
                Op("write", OpKind.WRITE, "/run/sandbox-coding-agent/launcher"),
            ],
            agent="claude",
        )

        self.assertEqual(self.report_str(report, "launcher"), SCRIPT_PATH.read_text())
        self.assertEqual(report["mode"], "0o600")
        self.assertEqual(report["write"], "EROFS")

    def test_etc_group(self) -> None:
        """Generate a stripped /etc/group led by the current primary group."""
        report = self.run_probe(
            [
                Op("group", OpKind.READ, "/etc/group"),
                Op("mode", OpKind.MODE, "/etc/group"),
            ],
            agent="claude",
        )

        entry = grp.getgrgid(os.getgid())
        expected_first = ":".join(
            [
                entry.gr_name,
                entry.gr_passwd or "",
                str(entry.gr_gid),
                ",".join(entry.gr_mem),
            ]
        )
        lines = self.report_str(report, "group").splitlines()
        self.assertEqual(lines[0], expected_first)
        self.assertEqual(report["mode"], "0o600")

    def test_etc_nsswitch(self) -> None:
        """Generate an nsswitch.conf resolving users from files and hosts via DNS."""
        report = self.run_probe(
            [Op("nsswitch", OpKind.READ, "/etc/nsswitch.conf")], agent="claude"
        )

        self.assertEqual(
            report["nsswitch"], "passwd: files\ngroup: files\nhosts: files dns\n"
        )

    @unittest.skipUnless(PACMAN_DB_DIR.is_dir(), "Host has no pacman database")
    def test_etc_pacman_conf(self) -> None:
        """Generate a pacman.conf over the read-only host package database."""
        report = self.run_probe(
            [
                Op("conf", OpKind.READ, "/etc/pacman.conf"),
                Op("local", OpKind.ISDIR, PACMAN_DB_DIR / "local"),
                Op("write", OpKind.WRITE, PACMAN_DB_DIR / "sync/itest-canary"),
            ],
            agent="claude",
        )

        self.assertTrue(self.report_str(report, "conf"))
        self.assertEqual(report["local"], True)
        self.assertEqual(report["write"], "EROFS")

    @unittest.skipUnless(JJ_BIN is not None, "jj is not installed")
    def test_jj_wrapper(self) -> None:
        """Provision the jj wrapper and advertise it, with the real binary, inside a jj repository."""
        self.make_project_jj_repo()

        report = self.run_probe(
            [
                Op("mode", OpKind.MODE, "/run/bin/jj"),
                Op(
                    "instructions",
                    OpKind.READ,
                    self.fixture.home / ".claude/CLAUDE.md",
                ),
            ],
            agent="claude",
        )

        self.assertEqual(report["mode"], "0o700")
        instructions = self.report_str(report, "instructions")
        self.assertIn("use it for read-only queries in this repository", instructions)
        self.assertIn(f"`{self.fixture.tools_dir / 'jj'}`", instructions)

    @unittest.skipUnless(JJ_BIN is not None, "jj is not installed")
    def test_no_jj_hint_outside_jj_repo(self) -> None:
        """Omit the jj hint outside a jj repository even when jj is available."""
        assert JJ_BIN is not None
        (self.fixture.tools_dir / "jj").symlink_to(JJ_BIN)

        report = self.run_probe(
            [Op("instructions", OpKind.READ, self.fixture.home / ".claude/CLAUDE.md")],
            agent="claude",
        )

        self.assertNotIn(
            "wrapper adding `--ignore-working-copy`",
            self.report_str(report, "instructions"),
        )

    @unittest.skipUnless(
        SYS_CPU_ONLINE.is_file(), "host sysfs CPU topology is unavailable"
    )
    def test_cpu_topology(self) -> None:
        """Share the host CPU counts and the guest vCPU pin map for the microvm launcher."""
        report = self.run_probe(
            [
                Op("topology", OpKind.READ, "/run/sandbox-coding-agent/cpu-topology"),
                Op("mode", OpKind.MODE, "/run/sandbox-coding-agent/cpu-topology"),
            ],
            agent="claude",
        )

        counts_line, pin_line = self.report_str(report, "topology").splitlines()
        counts = re.fullmatch(
            r"sockets=([1-9]\d*),cores=([1-9]\d*),threads=([1-9]\d*)", counts_line
        )
        assert counts is not None
        self.assertRegex(pin_line, r"^pin=\d+(,\d+)*$")
        pin = pin_line.removeprefix("pin=").split(",")
        sockets, cores, threads = (int(group) for group in counts.groups())
        self.assertEqual(len(set(pin)), sockets * cores * threads)
        self.assertEqual(report["mode"], "0o600")


class EnvironmentTests(SandboxTestCase):
    """Tests of environment clearing, setting, and forwarding."""

    def test_env_set_cleared_and_forwarded(self) -> None:
        """Clear host env, set the sandbox env, and forward the allowed vars, a forwarded value winning."""
        report = self.run_probe(
            [
                Op("PS1", OpKind.ENV, "PS1"),
                Op("UV_LINK_MODE", OpKind.ENV, "UV_LINK_MODE"),
                Op("PATH", OpKind.ENV, "PATH"),
                Op("TERM", OpKind.ENV, "TERM"),
                Op("EDITOR", OpKind.ENV, "EDITOR"),
                Op("HOME", OpKind.ENV, "HOME"),
                Op("CLAUDE_CODE_SHELL", OpKind.ENV, "CLAUDE_CODE_SHELL"),
                Op("secret", OpKind.ENV, "SECRET_CANARY"),
                Op("gh_token", OpKind.ENV, "GH_TOKEN"),
            ],
            agent="claude",
            extra_env={"SECRET_CANARY": "leak", "CLAUDE_CODE_SHELL": "/bin/sh"},
        )

        self.assertEqual(report["PS1"], "claude-sandbox$ ")
        self.assertEqual(report["UV_LINK_MODE"], "copy")
        self.assertEqual(report["PATH"], self.fixture.sandbox_path())
        self.assertEqual(report["TERM"], TEST_TERM)
        self.assertEqual(report["EDITOR"], "true")
        self.assertEqual(report["HOME"], str(self.fixture.home))
        self.assertEqual(report["CLAUDE_CODE_SHELL"], "/bin/sh")
        self.assertIsNone(report["secret"])
        self.assertIsNone(report["gh_token"])

    def test_agent_env_follows_provisioned_agents(self) -> None:
        """Set and forward the env vars of the provisioned agents only."""
        self.make_executable(self.fixture.home / ".local/libexec/pi/pi")
        # the launcher holds codex back while its selected profile is empty
        profile = self.fixture.config_home / "codex/auth-pro.json"
        profile.parent.mkdir()
        profile.write_text('{"OPENAI_API_KEY": "fixture-api-key"}')

        report = self.run_probe(
            [
                Op("codex_visible", OpKind.ENV, "CODEX_VISIBLE"),
                Op("pi_visible", OpKind.ENV, "PI_VISIBLE"),
                Op("claude_visible", OpKind.ENV, "CLAUDE_VISIBLE"),
                Op("codex_auth", OpKind.ENV, "SANDBOX_AGENT_CODEX_AUTH"),
                Op("pi_auth", OpKind.ENV, "SANDBOX_AGENT_PI_AUTH"),
                Op("claude_auth", OpKind.ENV, "SANDBOX_AGENT_CLAUDE_AUTH"),
                Op("auth_lookalike", OpKind.ENV, "SANDBOX_AGENT_CODEX_AUTH_EXTRA"),
                Op("pi_offline", OpKind.ENV, "PI_OFFLINE"),
                Op("claude_config_dir", OpKind.ENV, "CLAUDE_CONFIG_DIR"),
            ],
            agent="codex",
            extra_env={
                "CODEX_VISIBLE": "yes",
                "PI_VISIBLE": "yes",
                "CLAUDE_VISIBLE": "yes",
                "SANDBOX_AGENT_CODEX_AUTH": "pro",
                "SANDBOX_AGENT_PI_AUTH": "work",
                "SANDBOX_AGENT_CLAUDE_AUTH": "pro",
                "SANDBOX_AGENT_CODEX_AUTH_EXTRA": "canary",
            },
        )

        self.assertEqual(report["codex_visible"], "yes")
        self.assertEqual(report["pi_visible"], "yes")
        self.assertIsNone(report["claude_visible"])
        self.assertEqual(report["codex_auth"], "pro")
        self.assertEqual(report["pi_auth"], "work")
        self.assertIsNone(report["claude_auth"])
        self.assertIsNone(report["auth_lookalike"])
        self.assertEqual(report["pi_offline"], "1")
        self.assertIsNone(report["claude_config_dir"])

    def test_proxy_routing_when_ca_bundle_present(self) -> None:
        """Route gh through the auth proxy when its CA bundle exists."""
        bundle = self.fixture.create_proxy_ca_bundle()

        report = self.run_probe(
            [
                Op("GH_TOKEN", OpKind.ENV, "GH_TOKEN"),
                Op("HTTPS_PROXY", OpKind.ENV, "HTTPS_PROXY"),
                Op("NO_PROXY", OpKind.ENV, "NO_PROXY"),
                Op("SSL_CERT_FILE", OpKind.ENV, "SSL_CERT_FILE"),
                Op("bundle", OpKind.READ, bundle),
                Op("bundle_write", OpKind.WRITE, bundle),
                Op("claude_md", OpKind.READ, self.fixture.home / ".claude/CLAUDE.md"),
            ],
            agent="claude",
        )

        self.assertEqual(report["GH_TOKEN"], "agent-proxy-placeholder")
        self.assertEqual(report["HTTPS_PROXY"], f"http://127.0.0.1:{PROXY_PORT}")
        self.assertEqual(report["NO_PROXY"], "127.0.0.1,localhost,0.0.0.0,::1,::")
        self.assertEqual(report["SSL_CERT_FILE"], str(bundle))
        self.assertEqual(report["bundle"], "FAKE CA")
        self.assertEqual(report["bundle_write"], "EROFS")
        self.assertIn(
            "`gh` is available and authenticated",
            self.report_str(report, "claude_md"),
        )


class NetworkTests(SandboxTestCase):
    """Tests of what the sandbox reaches on the network, and what reaches it."""

    def test_host_loopback_unreachable(self) -> None:
        """Keep host loopback TCP, UDP and abstract unix listeners out of reach, even through the gateway address."""
        abstract_name = f"\0{self.fixture.root.name}"
        with (
            bind_free_port("127.0.0.1", UNFORWARDED_PORTS) as tcp4,
            bind_free_port("::1", UNFORWARDED_PORTS, family=socket.AF_INET6) as tcp6,
            bind_free_port(
                "127.0.0.1", UNFORWARDED_PORTS, kind=socket.SOCK_DGRAM
            ) as udp,
            socket.socket(socket.AF_UNIX) as unix,
        ):
            unix.bind(abstract_name)
            for listener in (tcp4, tcp6, unix):
                listener.listen()
            tcp4_port = tcp4.getsockname()[1]

            self.run_probe(
                [
                    Op("tcp4", OpKind.TCP_CONNECT, f"127.0.0.1:{tcp4_port}"),
                    Op("tcp6", OpKind.TCP_CONNECT, f"::1:{tcp6.getsockname()[1]}"),
                    Op(
                        "gateway",
                        OpKind.TCP_CONNECT,
                        f"{default_gateway()}:{tcp4_port}",
                    ),
                    Op("udp", OpKind.UDP_SEND, f"127.0.0.1:{udp.getsockname()[1]}"),
                    Op("unix", OpKind.UNIX_CONNECT, abstract_name),
                ],
                agent="claude",
            )
            readable, _, _ = select.select([tcp4, tcp6, udp, unix], [], [], 0)

        self.assertEqual(readable, [])

    def test_dns_port_and_internet_reachable(self) -> None:
        """Reach the DNS port of host loopback, and internet hosts by name."""
        report = self.run_probe(
            [
                Op("dns", OpKind.TCP_CONNECT, "127.0.0.53:53"),
                Op("internet", OpKind.TCP_CONNECT, "example.com:443"),
            ],
            agent="claude",
        )

        self.assertEqual(report["dns"], "ok")
        self.assertEqual(report["internet"], "ok")

    def test_proxy_port_reachable_when_ca_bundle_present(self) -> None:
        """Reach the agent-proxy port of host loopback when its CA bundle exists."""
        self.fixture.create_proxy_ca_bundle()
        try:
            proxy = socket.create_server(("127.0.0.1", PROXY_PORT))
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            self.skipTest(
                f"Host loopback port {PROXY_PORT} is taken, as by agent-proxy"
            )

        with proxy:
            report = self.run_probe(
                [Op("proxy", OpKind.TCP_CONNECT, f"127.0.0.1:{PROXY_PORT}")],
                agent="claude",
            )
            readable, _, _ = select.select([proxy], [], [], LAUNCH_TIMEOUT_SECONDS)

        self.assertEqual(report["proxy"], "ok")
        self.assertEqual(readable, [proxy])

    def serve_in_sandbox(
        self, ports: range, ops: collections.abc.Sequence[Op] = ()
    ) -> tuple[str, bytes | None]:
        """Run ops then a sandbox server on a port among ports, and return its outcome and what host loopback reads from that port."""
        with bind_free_port("127.0.0.1", ports) as free:
            port = free.getsockname()[1]

        with concurrent.futures.ThreadPoolExecutor() as executor:
            probe = executor.submit(
                self.run_probe,
                [*ops, Op("serve", OpKind.SERVE, f"127.0.0.1:{port}")],
                agent="claude",
            )
            greeting = read_greeting(port, probe)

        return self.report_str(probe.result(), "serve"), greeting

    def test_sandbox_server_reachable_from_host_loopback(self) -> None:
        """Forward host loopback connections to a server on the same sandbox loopback port, among the forwarded ones."""
        self.assertEqual(
            self.serve_in_sandbox(FORWARDED_PORTS), ("ok", SERVER_GREETING)
        )

    def test_sandbox_server_outside_forwarded_ports_unreachable(self) -> None:
        """Keep a sandbox server on a port outside the forwarded ones out of reach from host loopback."""
        self.assertEqual(self.serve_in_sandbox(UNFORWARDED_PORTS), ("timed out", None))

    def test_sandbox_server_reachable_past_busy_forwarded_port(self) -> None:
        """Forward a sandbox server even when the host already uses a lower forwarded port the sandbox listens on too."""
        with bind_free_port("127.0.0.1", FORWARDED_PORTS[:50]) as busy:
            busy.listen()
            busy_address = f"127.0.0.1:{busy.getsockname()[1]}"
            outcome = self.serve_in_sandbox(
                FORWARDED_PORTS[50:], [Op("listen", OpKind.LISTEN, busy_address)]
            )

        self.assertEqual(outcome, ("ok", SERVER_GREETING))


class HostProxyTests(SandboxTestCase):
    """Tests of the sandbox's traffic through the host's proxy, directly or chained by agent-proxy."""

    def test_host_proxy_used_without_agent_proxy(self) -> None:
        """Tunnel through the host's proxy, keeping loopback off it, when agent-proxy does not run."""
        with running_host_proxy() as proxy:
            report = self.run_probe(
                [
                    Op("tunnel", OpKind.PROXY_TUNNEL, UNROUTED_TARGET),
                    Op("no_proxy", OpKind.ENV, "no_proxy"),
                ],
                agent="claude",
                extra_env={"https_proxy": proxy.url(), "no_proxy": "internal.test"},
            )

        self.assertEqual(report["tunnel"], tunnel_greeting(UNROUTED_TARGET))
        self.assertEqual(
            report["no_proxy"],
            "internal.test,127.0.0.1,localhost,0.0.0.0,::1,::",
        )
        self.assertEqual(proxy.targets, [UNROUTED_TARGET])

    def test_agent_proxy_chains_to_host_proxy(self) -> None:
        """Tunnel through agent-proxy, which chains to the host's proxy, the sandbox only seeing agent-proxy."""
        with (
            running_host_proxy() as proxy,
            running_agent_proxy(self.fixture, proxy.url()),
        ):
            report = self.run_probe(
                [
                    Op("tunnel", OpKind.PROXY_TUNNEL, UNROUTED_TARGET),
                    Op("HTTPS_PROXY", OpKind.ENV, "HTTPS_PROXY"),
                    Op("https_proxy", OpKind.ENV, "https_proxy"),
                ],
                agent="claude",
                extra_env={"https_proxy": proxy.url()},
            )

        self.assertEqual(report["tunnel"], tunnel_greeting(UNROUTED_TARGET))
        self.assertEqual(report["HTTPS_PROXY"], f"http://127.0.0.1:{PROXY_PORT}")
        self.assertIsNone(report["https_proxy"])
        self.assertEqual(proxy.targets, [UNROUTED_TARGET])

    def test_agent_proxy_forwards_plain_http_to_host_proxy(self) -> None:
        """Send plain HTTP through agent-proxy, which forwards it to the host's proxy as a proxy request naming its full target, the sandbox ignoring the host's HTTP proxy."""
        other = "http://192.0.2.1:8081/index?q=1"
        with (
            running_host_proxy() as proxy,
            running_agent_proxy(self.fixture, proxy.url()),
        ):
            report = self.run_probe(
                [
                    Op("get", OpKind.HTTP_GET, UNROUTED_URL),
                    Op("other", OpKind.HTTP_GET, other),
                    Op("http_proxy", OpKind.ENV, "http_proxy"),
                ],
                agent="claude",
                extra_env={"http_proxy": proxy.url()},
            )

        forwarded = "http://192.0.2.1:80/"
        self.assertEqual(report["get"], request_greeting(forwarded))
        self.assertEqual(report["other"], request_greeting(other))
        self.assertEqual(report["http_proxy"], f"http://127.0.0.1:{PROXY_PORT}")
        self.assertEqual(proxy.targets, [forwarded, other])

    def test_loopback_http_kept_off_agent_proxy(self) -> None:
        """Send plain HTTP through agent-proxy when the host names no HTTP proxy, except to sandbox loopback names, sent directly."""
        urls = [
            f"http://{host}:{CLOSED_PORT}/"
            for host in ("127.0.0.1", "localhost", "0.0.0.0")
        ]
        with (
            running_host_proxy() as proxy,
            running_agent_proxy(self.fixture, proxy.url()),
        ):
            report = self.run_probe(
                [
                    Op("get", OpKind.HTTP_GET, UNROUTED_URL),
                    *(Op(url, OpKind.HTTP_GET, url) for url in urls),
                ],
                agent="claude",
            )

        forwarded = "http://192.0.2.1:80/"
        self.assertEqual(
            report,
            {"get": request_greeting(forwarded)} | dict.fromkeys(urls, "ECONNREFUSED"),
        )
        self.assertEqual(proxy.targets, [forwarded])

    def test_host_proxy_on_loopback_refused(self) -> None:
        """Refuse to launch when the host's proxy is on host loopback and agent-proxy does not run."""
        result = self.run_launcher(
            agent="claude", extra_env={"https_proxy": "http://127.0.0.1:8080"}
        )

        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            result.stderr,
            "sandbox-coding-agent: Sandbox cannot reach host loopback proxy (https_proxy)\n",
        )


class InstructionsTests(SandboxTestCase):
    """Tests of the dynamically generated global instructions file."""

    def test_claude_instructions_content(self) -> None:
        """Generate CLAUDE.md from the base file plus the live mount layout."""
        report = self.run_probe(
            [
                Op("claude_md", OpKind.READ, self.fixture.home / ".claude/CLAUDE.md"),
                Op("mode", OpKind.MODE, self.fixture.home / ".claude/CLAUDE.md"),
            ],
            agent="claude",
        )

        content = self.report_str(report, "claude_md")
        self.assertTrue(
            content.startswith(
                f"{BASE_INSTRUCTIONS.strip()}\n\n## Sandbox environment\n"
            )
        )
        self.assertIn("You are running in a `bwrap` based sandbox", content)
        lines = content.splitlines()
        tmpfs_line = next(line for line in lines if "tmpfs filesystems" in line)
        self.assertIn(f"`{self.fixture.home}`", tmpfs_line)
        self.assertIn(f"`{self.fixture.runtime_dir}`", tmpfs_line)
        ro_line = next(line for line in lines if "read-only bind mounts" in line)
        self.assertIn("`/usr`", ro_line)
        rw_line = next(line for line in lines if "normal bind mounts" in line)
        self.assertIn(f"`{self.fixture.project_dir}`", rw_line)
        self.assertIn(f"`{self.fixture.exchange_dir()}`", rw_line)
        self.assertIn(f"place them under `{self.fixture.exchange_dir()}`", content)
        self.assertIn(f"`{self.fixture.review_dir()}`", rw_line)
        self.assertIn(f"Code reviews are in `{self.fixture.review_dir()}`", content)
        self.assertIn(f"`{self.fixture.handoff_dir()}`", rw_line)
        self.assertIn(
            "persist across sessions (handoff notes, plan files, etc.) are in "
            f"`{self.fixture.handoff_dir()}`",
            content,
        )
        self.assertNotIn("overlayfs filesystems", content)
        self.assertNotIn("`xdg-open` is available", content)
        self.assertNotIn("`gh`", content)
        self.assertEqual(report["mode"], "0o600")

    def test_instructions_include_agent_file(self) -> None:
        """Inline the agent's own instructions file between the base and the sandbox section."""
        (self.fixture.config_home / "agents/AGENTS.claude.md").write_text(
            AGENT_INSTRUCTIONS
        )

        report = self.run_probe(
            [Op("claude_md", OpKind.READ, self.fixture.home / ".claude/CLAUDE.md")],
            agent="claude",
        )

        content = self.report_str(report, "claude_md")
        self.assertTrue(
            content.startswith(
                f"{BASE_INSTRUCTIONS.strip()}\n\n{AGENT_INSTRUCTIONS.strip()}\n\n"
                "## Sandbox environment\n"
            )
        )

    def test_instructions_of_extra_agent_use_its_own_file(self) -> None:
        """Give an always-provisioned extra agent its own instructions file, not the launched one's."""
        self.make_executable(self.fixture.home / ".local/libexec/pi/pi")
        (self.fixture.config_home / "agents/AGENTS.claude.md").write_text(
            AGENT_INSTRUCTIONS
        )
        (self.fixture.config_home / "agents/AGENTS.pi.md").write_text(
            EXTRA_AGENT_INSTRUCTIONS
        )

        report = self.run_probe(
            [
                Op("claude_md", OpKind.READ, self.fixture.home / ".claude/CLAUDE.md"),
                Op("pi_md", OpKind.READ, self.fixture.home / ".pi/agent/AGENTS.md"),
            ],
            agent="claude",
        )

        claude_md = self.report_str(report, "claude_md")
        pi_md = self.report_str(report, "pi_md")
        self.assertIn(AGENT_INSTRUCTIONS.strip(), claude_md)
        self.assertNotIn(EXTRA_AGENT_INSTRUCTIONS.strip(), claude_md)
        self.assertIn(EXTRA_AGENT_INSTRUCTIONS.strip(), pi_md)
        self.assertNotIn(AGENT_INSTRUCTIONS.strip(), pi_md)

    def test_instructions_without_base_file(self) -> None:
        """Generate only the sandbox section when the user has no base file."""
        (self.fixture.config_home / "agents/AGENTS.md").unlink()

        report = self.run_probe(
            [Op("claude_md", OpKind.READ, self.fixture.home / ".claude/CLAUDE.md")],
            agent="claude",
        )

        content = self.report_str(report, "claude_md")
        self.assertTrue(content.startswith("## Sandbox environment\n"))

    def test_unknown_agent_gets_no_instructions(self) -> None:
        """Start an agent without a known instructions path and generate none."""
        report = self.run_probe(
            [
                Op(
                    "claude_md_exists",
                    OpKind.EXISTS,
                    self.fixture.home / ".claude/CLAUDE.md",
                ),
                Op("ps1", OpKind.ENV, "PS1"),
            ],
            agent="myagent",
        )

        self.assertEqual(report["claude_md_exists"], False)
        self.assertEqual(report["ps1"], "myagent-sandbox$ ")

    def test_exchange_dir_round_trips(self) -> None:
        """Create the exchange directory and reflect sandbox writes on the host."""
        exchange = self.fixture.exchange_dir()

        report = self.run_probe(
            [
                Op("is_dir", OpKind.ISDIR, exchange),
                Op("write", OpKind.WRITE, exchange / "note.txt"),
            ],
            agent="claude",
        )

        self.assertEqual(report["is_dir"], True)
        self.assertEqual(report["write"], "ok")
        self.assertEqual((exchange / "note.txt").read_text(), "canary")

    def test_review_dir_round_trips(self) -> None:
        """Create the review directory and reflect sandbox writes on the host."""
        review = self.fixture.review_dir()

        report = self.run_probe(
            [
                Op("is_dir", OpKind.ISDIR, review),
                Op("write", OpKind.WRITE, review / "note.txt"),
            ],
            agent="claude",
        )

        self.assertEqual(report["is_dir"], True)
        self.assertEqual(report["write"], "ok")
        self.assertEqual(
            (self.fixture.host_review_dir() / "note.txt").read_text(), "canary"
        )

    def test_handoff_dir_round_trips(self) -> None:
        """Create the handoff directory and reflect sandbox writes on the host."""
        handoff = self.fixture.handoff_dir()

        report = self.run_probe(
            [
                Op("is_dir", OpKind.ISDIR, handoff),
                Op("write", OpKind.WRITE, handoff / "note.txt"),
            ],
            agent="claude",
        )

        self.assertEqual(report["is_dir"], True)
        self.assertEqual(report["write"], "ok")
        self.assertEqual(
            (self.fixture.host_handoff_dir() / "note.txt").read_text(), "canary"
        )

    def test_no_shared_dirs_for_project_under_tmp(self) -> None:
        """Skip the exchange, review and handoff directories when the project lives under /tmp."""
        project = Path(tempfile.mkdtemp(dir="/tmp")).resolve()
        self.addCleanup(shutil.rmtree, project, ignore_errors=True)

        report = self.run_probe(
            [
                Op("cwd", OpKind.CWD),
                Op("runtime_entries", OpKind.LISTDIR, self.fixture.runtime_dir),
                Op("claude_md", OpKind.READ, self.fixture.home / ".claude/CLAUDE.md"),
            ],
            agent="claude",
            cwd=project,
        )

        self.assertEqual(report["cwd"], str(project))
        self.assertEqual(report["runtime_entries"], [])
        content = self.report_str(report, "claude_md")
        self.assertNotIn('"exchange" directory', content)
        self.assertNotIn('"review" directory', content)
        self.assertNotIn('"handoff" directory', content)
        self.assertFalse((self.fixture.runtime_dir / "agents").exists())
        self.assertFalse((self.fixture.state_home / "agents").exists())

    def test_unjail_tools_expose_xdg_open(self) -> None:
        """Expose xdg-open in the sandbox when the unjail tools are on PATH."""
        for name in ("unjail-xdg-open", "unjail"):
            self.make_executable(self.fixture.tools_dir / name)
        unjaild_socket = self.fixture.runtime_dir / "unjaild/xdg-open"
        unjaild_socket.parent.mkdir()
        unjaild_socket.touch()

        report = self.run_probe(
            [
                Op("xdg_open", OpKind.ACCESS_X, "/run/bin/xdg-open"),
                Op("unjail", OpKind.ACCESS_X, "/run/bin/unjail"),
                Op("socket_exists", OpKind.EXISTS, unjaild_socket),
                Op("claude_md", OpKind.READ, self.fixture.home / ".claude/CLAUDE.md"),
            ],
            agent="claude",
        )

        self.assertEqual(report["xdg_open"], True)
        self.assertEqual(report["unjail"], True)
        self.assertEqual(report["socket_exists"], True)
        self.assertIn("`xdg-open` is available", self.report_str(report, "claude_md"))


class AgentSpecificTests(SandboxTestCase):
    """Tests of per-agent mounts, generated configs, and symlinks."""

    def test_claude_config_round_trips(self) -> None:
        """Create an empty claude config on first launch, exposed read-write at its sandbox locations."""
        shutil.rmtree(self.fixture.config_home / "claude")
        claude_json = self.fixture.home / ".claude/.claude.json"

        report = self.run_probe(
            [
                Op("config_dir", OpKind.ENV, "CLAUDE_CONFIG_DIR"),
                Op("claude_json", OpKind.READ, claude_json),
                Op("config_write", OpKind.WRITE, claude_json),
                Op("write", OpKind.WRITE, self.fixture.home / ".claude/state.txt"),
            ],
            agent="claude",
        )

        self.assertEqual(report["config_dir"], str(self.fixture.home / ".claude"))
        self.assertEqual(report["claude_json"], "{}")
        self.assertEqual(report["config_write"], "ok")
        self.assertEqual(report["write"], "ok")
        self.assertEqual(
            (self.fixture.config_home / "claude/.claude.json").read_text(), "canary"
        )
        self.assertEqual(
            (self.fixture.config_home / "claude/state.txt").read_text(), "canary"
        )

    def test_auth_profile_swaps_account_files(self) -> None:
        """Expose the selected profile's empty account files, leaving the default ones alone."""
        for name in CLAUDE_ACCOUNT_FILES:
            with self.subTest(name):
                file = self.fixture.config_home / "claude" / name
                file.write_text('{"account": "default"}')
                sandbox_file = self.fixture.home / ".claude" / name

                report = self.run_probe(
                    [
                        Op("file", OpKind.READ, sandbox_file),
                        Op("atomic_write", OpKind.RENAME_OVER, sandbox_file),
                        Op("write", OpKind.WRITE, sandbox_file),
                    ],
                    agent="claude",
                    extra_env={"SANDBOX_AGENT_CLAUDE_AUTH": "pro"},
                )

                self.assertEqual(report["file"], "{}")
                # claude rewrites the file in place when the rename replacing it hits the mount
                self.assertEqual(report["atomic_write"], "EBUSY")
                self.assertEqual(report["write"], "ok")
                # the agent's writes reach the profile file only
                profile_file = file.with_stem(f"{file.stem}-pro")
                self.assertEqual(profile_file.read_text(), "canary")
                self.assertEqual(file.read_text(), '{"account": "default"}')

    def test_default_account_files_written_in_place(self) -> None:
        """Mount the default account files, refusing their replacement but keeping them writable."""
        for name in CLAUDE_ACCOUNT_FILES:
            with self.subTest(name):
                file = self.fixture.config_home / "claude" / name
                file.write_text('{"account": "default"}')
                sandbox_file = self.fixture.home / ".claude" / name

                report = self.run_probe(
                    [
                        Op("atomic_write", OpKind.RENAME_OVER, sandbox_file),
                        Op("write", OpKind.WRITE, sandbox_file),
                    ],
                    agent="claude",
                )

                self.assertEqual(report["atomic_write"], "EBUSY")
                self.assertEqual(report["write"], "ok")
                self.assertEqual(file.read_text(), "canary")

    def test_auth_profile_outlives_default_writes(self) -> None:
        """Keep a profiled sandbox on its account files when another sandbox tries to replace the default ones."""
        for name in CLAUDE_ACCOUNT_FILES:
            with self.subTest(name):
                file = self.fixture.config_home / "claude" / name
                file.write_text('{"account": "default"}')
                file.with_stem(f"{file.stem}-pro").write_text('{"account": "pro"}')
                sandbox_file = self.fixture.home / ".claude" / name
                started = self.fixture.project_dir / f"profiled-started{name}"
                replaced = self.fixture.project_dir / f"default-replaced{name}"

                with concurrent.futures.ThreadPoolExecutor() as executor:
                    profiled = executor.submit(
                        self.run_probe,
                        [
                            Op("started", OpKind.WRITE, started),
                            Op("replaced", OpKind.WAIT_FOR, replaced),
                            Op("file", OpKind.READ, sandbox_file),
                        ],
                        agent="claude",
                        extra_env={"SANDBOX_AGENT_CLAUDE_AUTH": "pro"},
                    )
                    while not (started.exists() or profiled.done()):
                        time.sleep(POLL_SECONDS)
                    self.run_probe(
                        [Op("replace", OpKind.RENAME_OVER, sandbox_file)],
                        agent="claude",
                    )
                    replaced.touch()

                report = profiled.result()
                self.assertEqual(report["replaced"], "ok")
                self.assertEqual(self.report_str(report, "file"), '{"account": "pro"}')

    def test_auth_profile_creates_missing_agent_config(self) -> None:
        """Create the config directory and credentials of a profile of an unconfigured agent, and usable default ones."""
        auth = self.fixture.home / ".pi/agent/auth.json"
        report = self.run_probe(
            [
                Op("credentials", OpKind.READ, auth),
                Op("login", OpKind.WRITE, auth),
            ],
            agent="pi",
            extra_env={"SANDBOX_AGENT_PI_AUTH": "perso"},
        )

        self.assertEqual(report["credentials"], "{}")
        self.assertEqual(report["login"], "ok")
        self.assertEqual(
            (self.fixture.config_home / "pi/agent/auth-perso.json").read_text(),
            "canary",
        )
        report = self.run_probe(
            [
                Op("credentials", OpKind.READ, auth),
                Op("login", OpKind.WRITE, auth),
            ],
            agent="pi",
        )
        self.assertEqual(report, {"credentials": "{}", "login": "ok"})

    def test_auth_profile_applies_to_extra_agent(self) -> None:
        """Select the profile credentials of an always-provisioned extra agent."""
        self.make_executable(self.fixture.home / ".local/libexec/pi/pi")
        credentials = self.fixture.config_home / "pi/agent/auth.json"
        credentials.parent.mkdir(parents=True)
        credentials.write_text('{"token": "default"}')

        report = self.run_probe(
            [
                Op(
                    "credentials",
                    OpKind.READ,
                    self.fixture.home / ".pi/agent/auth.json",
                )
            ],
            agent="claude",
            extra_env={"SANDBOX_AGENT_PI_AUTH": "work"},
        )

        self.assertEqual(report["credentials"], "{}")
        self.assertEqual((credentials.parent / "auth-work.json").read_text(), "{}")
        self.assertEqual(credentials.read_text(), '{"token": "default"}')

    def test_auth_profile_of_codex_holds_it_back_until_its_login(self) -> None:
        """Hold codex back until its own login command has filled the selected profile."""
        credentials = self.fixture.config_home / "codex/auth.json"
        profile = self.fixture.config_home / "codex/auth.d/auth-pro.json"
        sandbox_credentials = self.fixture.home / ".codex/auth.json"

        logged_out = self.run_launcher(
            agent="codex", extra_env={"SANDBOX_AGENT_CODEX_AUTH": "pro"}
        )

        self.assertEqual(logged_out.returncode, 1)
        self.assertIn("SANDBOX_AGENT_CODEX_AUTH=pro codex login", logged_out.stderr)
        self.assertEqual(logged_out.stdout, "")

        login = self.run_launcher(
            [
                Op("credentials", OpKind.READ, sandbox_credentials),
                # codex's login removes its credentials, then saves through their link chain
                Op("logout", OpKind.UNLINK, sandbox_credentials),
                Op("save", OpKind.REPLACE_LINK_TARGET, sandbox_credentials),
            ],
            agent="codex",
            agent_args=["login"],
            extra_env={"SANDBOX_AGENT_CODEX_AUTH": "pro"},
        )

        self.assertEqual(login.returncode, 0)
        self.assertEqual(
            json.loads(login.stdout),
            {"credentials": "{}", "logout": "EBUSY", "save": "ok"},
        )
        # the login the message asks for must reach the profile, not the default account
        self.assertEqual(profile.read_text(), "canary")
        # the default account stays a link to credentials no login has written yet
        self.assertEqual(credentials.readlink(), Path("auth.d/auth.json"))
        self.assertFalse(credentials.exists())

        profile.write_text('{"OPENAI_API_KEY": "fixture-api-key"}')
        logged_in = self.run_launcher(
            agent="codex", extra_env={"SANDBOX_AGENT_CODEX_AUTH": "pro"}
        )

        self.assertEqual(logged_in.returncode, 0)
        self.assertNotIn("codex login", logged_in.stderr)

    def test_claude_symlinks_created_for_project_files(self) -> None:
        """Expose AGENTS.md and .agents/skills through persistent links, down to the maximum depth."""
        project = self.fixture.project_dir
        docs = project / "docs"
        deep = project / "src/lib/inner"
        for directory in (project, docs, deep):
            skill = directory / ".agents/skills/probe"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(f"{directory.name} skill")
            (directory / "AGENTS.md").write_text(f"{directory.name} instructions")
        (docs / ".claude").mkdir()

        report = self.run_probe(
            [
                Op("root_md", OpKind.READ, project / "CLAUDE.md"),
                Op(
                    "root_skill", OpKind.READ, project / ".claude/skills/probe/SKILL.md"
                ),
                Op("docs_md", OpKind.READ, docs / "CLAUDE.md"),
                Op("docs_skill", OpKind.READ, docs / ".claude/skills/probe/SKILL.md"),
                Op("deep_md_exists", OpKind.LEXISTS, deep / "CLAUDE.md"),
                Op("deep_claude_exists", OpKind.LEXISTS, deep / ".claude"),
            ],
            agent="claude",
        )

        self.assertEqual(report["root_md"], f"{project.name} instructions")
        self.assertEqual(report["root_skill"], f"{project.name} skill")
        self.assertEqual(report["docs_md"], "docs instructions")
        self.assertEqual(report["docs_skill"], "docs skill")
        self.assertEqual(report["deep_md_exists"], False)
        self.assertEqual(report["deep_claude_exists"], False)
        # the symlinks are created on the bind-mounted project, so they persist
        for directory in (project, docs):
            self.assertEqual((directory / "CLAUDE.md").readlink(), Path("AGENTS.md"))
            self.assertEqual(
                (directory / ".claude/skills").readlink(), Path("../.agents/skills")
            )

    def test_no_claude_md_symlink_without_agents_md(self) -> None:
        """Create no CLAUDE.md symlink when the project has no AGENTS.md."""
        report = self.run_probe(
            [
                Op(
                    "claude_md_exists",
                    OpKind.LEXISTS,
                    self.fixture.project_dir / "CLAUDE.md",
                )
            ],
            agent="claude",
        )

        self.assertEqual(report["claude_md_exists"], False)

    def test_codex_trusts_launch_dir_keeping_user_config_writable(self) -> None:
        """Trust the launch directory from the system layer, leaving the user config writable."""
        (self.fixture.config_home / "codex").mkdir()
        (self.fixture.config_home / "codex/config.toml").write_text('model = "test"\n')

        report = self.run_probe(
            [
                Op("config", OpKind.READ, self.fixture.home / ".codex/config.toml"),
                Op(
                    "config_write",
                    OpKind.WRITE,
                    self.fixture.home / ".codex/config.toml",
                ),
                Op("system_config", OpKind.READ, Path("/etc/codex/config.toml")),
                Op(
                    "agents_md_exists",
                    OpKind.EXISTS,
                    self.fixture.home / ".codex/AGENTS.md",
                ),
            ],
            agent="codex",
        )

        self.assertEqual(report["config"], 'model = "test"\n')
        self.assertEqual(report["config_write"], "ok")
        self.assertEqual(
            report["system_config"],
            f'[projects."{self.fixture.project_dir}"]\ntrust_level = "trusted"\n',
        )
        self.assertEqual(report["agents_md_exists"], True)
        self.assertEqual(
            (self.fixture.config_home / "codex/config.toml").read_text(), "canary"
        )

    def test_codex_creates_user_config_on_first_write(self) -> None:
        """Persist codex's user config to the host when it does not exist yet."""
        report = self.run_probe(
            [Op("write", OpKind.WRITE, self.fixture.home / ".codex/config.toml")],
            agent="codex",
        )

        self.assertEqual(report["write"], "ok")
        self.assertEqual(
            (self.fixture.config_home / "codex/config.toml").read_text(), "canary"
        )

    def test_codex_credentials_link_survives_a_login(self) -> None:
        """Persist a codex login through the default credentials link, keeping the link in place."""
        sandbox_credentials = self.fixture.home / ".codex/auth.json"

        report = self.run_probe(
            [
                Op("replace", OpKind.RENAME_OVER, sandbox_credentials),
                Op("logout", OpKind.UNLINK, sandbox_credentials),
                Op("save", OpKind.REPLACE_LINK_TARGET, sandbox_credentials),
            ],
            agent="codex",
        )

        self.assertEqual(report, {"replace": "EBUSY", "logout": "EBUSY", "save": "ok"})
        self.assertEqual(
            (self.fixture.config_home / "codex/auth.json").readlink(),
            Path("auth.d/auth.json"),
        )
        self.assertEqual(
            (self.fixture.config_home / "codex/auth.d/auth.json").read_text(), "canary"
        )

    def test_codex_code_mode_host_stays_executable(self) -> None:
        """Expose the codex code-mode host helper executable beside the codex binary."""
        helper = self.make_executable(
            self.fixture.home / ".local/libexec/codex-code-mode-host"
        )

        report = self.run_probe(
            [Op("helper_executable", OpKind.ACCESS_X, helper)],
            agent="codex",
        )

        self.assertEqual(report["helper_executable"], True)

    def test_pi_gets_instructions(self) -> None:
        """Generate pi's instructions."""
        report = self.run_probe(
            [
                Op(
                    "agents_md_exists",
                    OpKind.EXISTS,
                    self.fixture.home / ".pi/agent/AGENTS.md",
                ),
            ],
            agent="pi",
        )

        self.assertEqual(report["agents_md_exists"], True)

    def test_amp_dirs_round_trip(self) -> None:
        """Expose the amp state and config dirs read-write at their locations."""
        report = self.run_probe(
            [
                Op("state_write", OpKind.WRITE, self.fixture.home / ".amp/state.txt"),
                Op(
                    "config_write",
                    OpKind.WRITE,
                    self.fixture.home / ".config/amp/conf.txt",
                ),
                Op(
                    "agents_md",
                    OpKind.READ,
                    self.fixture.home / ".config/amp/AGENTS.md",
                ),
            ],
            agent="amp",
        )

        self.assertEqual(report["state_write"], "ok")
        self.assertEqual(report["config_write"], "ok")
        self.assertIn("## Sandbox environment", self.report_str(report, "agents_md"))
        self.assertEqual(
            (self.fixture.cache_home / "amp/state.txt").read_text(), "canary"
        )
        self.assertEqual(
            (self.fixture.config_home / "amp/conf.txt").read_text(), "canary"
        )
        # the generated content lives in a memfd; only the empty file bwrap
        # created as mount point leaks to the bind-mounted host config dir
        self.assertEqual((self.fixture.config_home / "amp/AGENTS.md").read_text(), "")

    def test_hax_dirs_round_trip(self) -> None:
        """Expose the hax config, state and cache dirs read-write at their locations."""
        report = self.run_probe(
            [
                Op(
                    "config_write",
                    OpKind.RENAME_OVER,
                    self.fixture.home / ".config/hax/config.json",
                ),
                Op(
                    "state_write",
                    OpKind.RENAME_OVER,
                    self.fixture.home / ".local/state/hax/auth.json",
                ),
                Op(
                    "cache_write",
                    OpKind.WRITE,
                    self.fixture.home / ".cache/hax/catalog.json",
                ),
                Op(
                    "agents_md",
                    OpKind.READ,
                    self.fixture.home / ".config/hax/AGENTS.md",
                ),
            ],
            agent="hax",
        )

        # hax replaces its config and credentials with a staged file
        self.assertEqual(report["config_write"], "ok")
        self.assertEqual(report["state_write"], "ok")
        self.assertEqual(report["cache_write"], "ok")
        self.assertIn("## Sandbox environment", self.report_str(report, "agents_md"))
        self.assertEqual(
            (self.fixture.config_home / "hax/config.json").read_text(), "canary"
        )
        self.assertEqual(
            (self.fixture.state_home / "hax/auth.json").read_text(), "canary"
        )
        self.assertEqual(
            (self.fixture.cache_home / "hax/catalog.json").read_text(), "canary"
        )

    def test_hax_auth_profile_swaps_credentials(self) -> None:
        """Link the hax credentials to the profile's, leaving the default ones alone."""
        state_dir = self.fixture.state_home / "hax"
        state_dir.mkdir()
        (state_dir / "auth.json").write_text('{"token": "default"}')
        credentials = self.fixture.home / ".local/state/hax/auth.json"

        report = self.run_probe(
            [
                Op("credentials", OpKind.READ, credentials),
                Op("link", OpKind.READLINK, credentials),
                # hax stages its credentials beside the file the link resolves to
                Op(
                    "login", OpKind.RENAME_OVER, HAX_PROFILE_STATE_DIR / "auth-pro.json"
                ),
            ],
            agent="hax",
            extra_env={"SANDBOX_AGENT_HAX_AUTH": "pro"},
        )

        self.assertEqual(report["credentials"], "{}")
        self.assertEqual(report["link"], str(HAX_PROFILE_STATE_DIR / "auth-pro.json"))
        self.assertEqual(report["login"], "ok")
        self.assertEqual((state_dir / "auth-pro.json").read_text(), "canary")
        self.assertEqual((state_dir / "auth.json").read_text(), '{"token": "default"}')

    def test_hax_auth_profile_keeps_state_on_host(self) -> None:
        """Send the hax state and sessions of a profile launch to the host state dir."""
        state_dir = self.fixture.state_home / "hax"
        sandbox_state_dir = self.fixture.home / ".local/state/hax"

        report = self.run_probe(
            [
                Op("state", OpKind.WRITE, sandbox_state_dir / "state.json"),
                Op("session", OpKind.WRITE, sandbox_state_dir / "sessions/new.jsonl"),
                # hax skips pruning a symlinked session dir
                Op("sessions_link", OpKind.ISLINK, sandbox_state_dir / "sessions"),
            ],
            agent="hax",
            extra_env={"SANDBOX_AGENT_HAX_AUTH": "pro"},
        )

        self.assertEqual(
            report, {"state": "ok", "session": "ok", "sessions_link": False}
        )
        self.assertEqual((state_dir / "state.json").read_text(), "canary")
        self.assertEqual((state_dir / "sessions/new.jsonl").read_text(), "canary")
        # the links live in the sandbox home, never in the host state dir
        self.assertEqual(
            sorted(p.name for p in state_dir.iterdir()),
            ["auth-pro.json", "sessions", "state.json"],
        )

    def test_hax_auth_profile_launched_above_state_dir(self) -> None:
        """Keep the profile links off the host state dir the launch dir bind exposes."""
        local_dir = self.fixture.home / ".local"
        local_dir.mkdir()
        state_dir = local_dir / "state/hax"

        report = self.run_probe(
            [Op("link", OpKind.READLINK, state_dir / "auth.json")],
            agent="hax",
            extra_env={
                "SANDBOX_AGENT_HAX_AUTH": "pro",
                "XDG_STATE_HOME": str(local_dir / "state"),
            },
            cwd=local_dir,
        )

        self.assertEqual(report["link"], str(HAX_PROFILE_STATE_DIR / "auth-pro.json"))
        self.assertEqual(
            sorted(p.name for p in state_dir.iterdir()), ["auth-pro.json", "sessions"]
        )

    @unittest.skipIf(os.access("/usr/bin/hax", os.X_OK), "System hax takes precedence")
    def test_hax_extra_agent_stays_executable(self) -> None:
        """Expose the hax binary and wrapper executable beside the launched agent."""
        binary = self.make_executable(self.fixture.home / ".local/libexec/hax")
        wrapper = self.make_executable(self.fixture.home / ".local/bin/hax")

        report = self.run_probe(
            [
                Op("binary_executable", OpKind.ACCESS_X, binary),
                Op("wrapper_executable", OpKind.ACCESS_X, wrapper),
            ],
            agent="claude",
        )

        self.assertEqual(report["binary_executable"], True)
        self.assertEqual(report["wrapper_executable"], True)

    def test_hax_auth_profile_applies_to_extra_agent(self) -> None:
        """Link the profile credentials of hax provisioned beside the launched agent."""
        self.make_executable(self.fixture.home / ".local/libexec/hax")
        report = self.run_probe(
            [
                Op(
                    "link",
                    OpKind.READLINK,
                    self.fixture.home / ".local/state/hax/auth.json",
                )
            ],
            agent="claude",
            extra_env={"SANDBOX_AGENT_HAX_AUTH": "pro"},
        )

        self.assertEqual(report["link"], str(HAX_PROFILE_STATE_DIR / "auth-pro.json"))

    def test_launch_inside_skill_dir_stays_writable(self) -> None:
        """Keep the launch dir writable when it is the agent's read-only skill dir."""
        (self.fixture.config_home / "agents/skills").mkdir(parents=True)
        cwd = self.fixture.home / ".config/agents/skills"
        cwd.mkdir(parents=True)

        report = self.run_probe(
            [Op("write", OpKind.WRITE, cwd / "new-skill.txt")],
            agent="amp",
            cwd=cwd,
        )

        self.assertEqual(report["write"], "ok")
        self.assertEqual((cwd / "new-skill.txt").read_text(), "canary")

    def test_first_launch_creates_missing_agent_dirs(self) -> None:
        """Create missing read-write mount sources on the host at first launch."""
        shutil.rmtree(self.fixture.config_home / "claude")

        self.assertEqual(self.run_launcher(agent="claude").returncode, 0)

        self.assertTrue((self.fixture.config_home / "claude").is_dir())


class ScratchModeTests(SandboxTestCase):
    """Tests of the throwaway sandbox built for a launch directory under /tmp."""

    def setUp(self) -> None:
        """Add a project under /tmp and a host session history for the claude agent."""
        super().setUp()
        self.tmp_project = Path(tempfile.mkdtemp(dir="/tmp")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp_project, ignore_errors=True)
        self.host_sessions = self.fixture.config_home / "claude/projects"
        self.sandbox_sessions = self.fixture.home / ".claude/projects"

    def session_dirs(self) -> dict[str, tuple[Path, Path]]:
        """Map each supported agent to its host and sandbox session directories."""
        return {
            "amp": (
                self.fixture.data_home / "amp/threads",
                self.fixture.home / ".local/share/amp/threads",
            ),
            "claude": (self.host_sessions, self.sandbox_sessions),
            "codex": (
                self.fixture.config_home / "codex/sessions",
                self.fixture.home / ".codex/sessions",
            ),
            "hax": (
                self.fixture.state_home / "hax/sessions",
                self.fixture.home / ".local/state/hax/sessions",
            ),
            "pi": (
                self.fixture.config_home / "pi/agent/sessions",
                self.fixture.home / ".pi/agent/sessions",
            ),
        }

    def plant_host_session(self, host_dir: Path) -> None:
        """Write a session history entry in the host directory the agent reads from."""
        # an earlier launch may have left the dir behind as an empty tmpfs mount point
        host_dir.mkdir(parents=True, exist_ok=True)
        (host_dir / "old.jsonl").write_text("host session")

    def session_ops(self, sandbox_dir: Path) -> list[Op]:
        """Return the ops listing the agent's session dir and writing an entry to it."""
        return [
            Op("entries", OpKind.LISTDIR, sandbox_dir),
            Op("write", OpKind.WRITE, sandbox_dir / "new.jsonl"),
        ]

    def test_session_dir_hides_host_history_and_discards_writes(self) -> None:
        """Empty the agent's session dir and keep its writes off the host."""
        for agent, (host_dir, sandbox_dir) in self.session_dirs().items():
            with self.subTest(agent=agent):
                self.plant_host_session(host_dir)

                report = self.run_probe(
                    self.session_ops(sandbox_dir), agent=agent, cwd=self.tmp_project
                )

                self.assertEqual(report["entries"], [])
                self.assertEqual(report["write"], "ok")
                self.assertEqual([p.name for p in host_dir.iterdir()], ["old.jsonl"])

    def test_session_dir_mounted_when_absent_from_host(self) -> None:
        """Mount the session tmpfs even when the host has no session dir yet."""
        report = self.run_probe(
            self.session_ops(self.sandbox_sessions),
            agent="claude",
            cwd=self.tmp_project,
        )

        self.assertEqual(report["entries"], [])
        self.assertEqual(report["write"], "ok")
        # bwrap creates the mount point in the bind-mounted host config dir; it stays
        # empty, as the sandbox writes land on the tmpfs mounted over it
        self.assertTrue(self.host_sessions.is_dir())
        self.assertEqual(list(self.host_sessions.iterdir()), [])

    def test_extra_agent_session_dir_isolated(self) -> None:
        """Hide the session history of an always-provisioned extra agent too."""
        self.make_executable(self.fixture.home / ".local/libexec/pi/pi")
        host_dir, sandbox_dir = self.session_dirs()["pi"]
        self.plant_host_session(host_dir)

        report = self.run_probe(
            self.session_ops(sandbox_dir), agent="claude", cwd=self.tmp_project
        )

        self.assertEqual(report["entries"], [])
        self.assertEqual(report["write"], "ok")
        self.assertEqual([p.name for p in host_dir.iterdir()], ["old.jsonl"])

    def test_hax_auth_profile_session_dir_isolated(self) -> None:
        """Hide the session history of a hax profile launch too."""
        host_dir, sandbox_dir = self.session_dirs()["hax"]
        self.plant_host_session(host_dir)

        report = self.run_probe(
            self.session_ops(sandbox_dir),
            agent="hax",
            extra_env={"SANDBOX_AGENT_HAX_AUTH": "pro"},
            cwd=self.tmp_project,
        )

        self.assertEqual(report["entries"], [])
        self.assertEqual(report["write"], "ok")
        self.assertEqual([p.name for p in host_dir.iterdir()], ["old.jsonl"])

    def test_session_dir_advertised_as_tmpfs(self) -> None:
        """List the session dir among the tmpfs mounts of the generated instructions."""
        report = self.run_probe(
            [Op("claude_md", OpKind.READ, self.fixture.home / ".claude/CLAUDE.md")],
            agent="claude",
            cwd=self.tmp_project,
        )

        lines = self.report_str(report, "claude_md").splitlines()
        tmpfs_line = next(line for line in lines if "tmpfs filesystems" in line)
        self.assertIn(f"`{self.sandbox_sessions}`", tmpfs_line)

    def test_project_dir_stays_host_backed(self) -> None:
        """Keep the launch dir readable and its writes on the host under the /tmp tmpfs."""
        (self.tmp_project / "input.txt").write_text("host input")

        report = self.run_probe(
            [
                Op("input", OpKind.READ, self.tmp_project / "input.txt"),
                Op("write", OpKind.WRITE, self.tmp_project / "output.txt"),
            ],
            agent="claude",
            cwd=self.tmp_project,
        )

        self.assertEqual(report["input"], "host input")
        self.assertEqual(report["write"], "ok")
        self.assertEqual((self.tmp_project / "output.txt").read_text(), "canary")

    def test_session_dir_persists_outside_tmp(self) -> None:
        """Keep the session dir bound to the host for a project outside /tmp."""
        self.plant_host_session(self.host_sessions)

        report = self.run_probe(self.session_ops(self.sandbox_sessions), agent="claude")

        self.assertEqual(report["entries"], ["old.jsonl"])
        self.assertEqual(report["write"], "ok")
        self.assertEqual(
            sorted(p.name for p in self.host_sessions.iterdir()),
            ["new.jsonl", "old.jsonl"],
        )


class LaunchPolicyTests(SandboxTestCase):
    """Tests of startup checks and launcher process behavior."""

    def test_refuses_to_start_in_home(self) -> None:
        """Exit with an error when started in the home directory."""
        result = self.run_launcher(agent="claude", cwd=self.fixture.home)

        self.assertEqual(result.returncode, 1)
        self.assertIn("Refusing to start in", result.stderr)

    def test_refuses_to_start_in_root(self) -> None:
        """Exit with an error when started in the root directory."""
        result = self.run_launcher(agent="claude", cwd=Path("/"))

        self.assertEqual(result.returncode, 1)
        self.assertIn("Refusing to start in '/'", result.stderr)

    def test_repo_root_prompt_defaults_to_cwd(self) -> None:
        """Stay in a repo subdirectory when stdin cannot answer the prompt."""
        subprocess.run(
            ["git", "-C", str(self.fixture.project_dir), "init", "--quiet"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        subdir = self.fixture.project_dir / "nested"
        subdir.mkdir()

        report = self.run_probe([Op("cwd", OpKind.CWD)], agent="claude", cwd=subdir)

        self.assertEqual(report["cwd"], str(subdir))

    def test_runs_as_host_user(self) -> None:
        """Run the agent with the host user and group ids."""
        report = self.run_probe([Op("ids", OpKind.IDS)], agent="claude")

        self.assertEqual(report["ids"], [str(os.getuid()), str(os.getgid())])

    def test_no_signal_blocked(self) -> None:
        """Start the agent with no signal blocked."""
        report = self.run_probe(
            [Op("status", OpKind.READ, "/proc/self/status")], agent="claude"
        )

        self.assertIn(
            "\nSigBlk:\t0000000000000000\n", self.report_str(report, "status")
        )

    def test_exit_code_propagates(self) -> None:
        """Propagate the agent's exit status back to the launcher caller."""
        result = self.run_launcher(agent="claude", exit_code=7)

        self.assertEqual(result.returncode, 7)

    def test_home_tools_and_editor_are_mounted(self) -> None:
        """Bind PATH-resolved home tools and an absolute EDITOR into the sandbox."""
        for name in ("uv", "fake-editor"):
            self.make_executable(self.fixture.tools_dir / name)
        editor = self.fixture.tools_dir / "fake-editor"

        report = self.run_probe(
            [
                Op("uv", OpKind.ACCESS_X, self.fixture.tools_dir / "uv"),
                Op("editor", OpKind.ACCESS_X, editor),
            ],
            agent="claude",
            extra_env={"EDITOR": str(editor)},
        )

        self.assertEqual(report["uv"], True)
        self.assertEqual(report["editor"], True)

    def test_symlinked_tool_in_the_launch_dir(self) -> None:
        """Expose a launch-directory tool with an unexposed symlink target."""
        target = self.make_executable(self.fixture.root / "opt/real-editor")
        editor = self.fixture.tools_dir / "fake-editor"
        editor.symlink_to(target)

        report = self.run_probe(
            [Op("editor", OpKind.ACCESS_X, editor)],
            agent="claude",
            extra_env={"EDITOR": str(editor)},
            cwd=self.fixture.tools_dir,
        )

        self.assertEqual(report["editor"], True)

    def test_tool_under_a_sandbox_symlink(self) -> None:
        """Expose an absolute tool path through the sandbox's /bin alias."""
        report = self.run_probe(
            [Op("editor", OpKind.ACCESS_X, Path("/bin/sh"))],
            agent="claude",
            extra_env={"EDITOR": "/bin/sh"},
        )

        self.assertEqual(report["editor"], True)

    def test_debug_mode_prints_sandbox_command(self) -> None:
        """Print the assembled pasta and scoped bwrap commands on stderr in debug mode."""
        result = self.run_launcher(
            agent="claude", extra_env={"SANDBOX_AGENT_DEBUG": "1"}
        )

        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stderr.startswith("pasta --config-net"))
        self.assertIn("\nsystemd-run --user --scope", result.stderr)
        self.assertIn(" -- /usr/bin/bwrap --unshare-all --share-net", result.stderr)
        self.assertIn("--clearenv", result.stderr)
        self.assertIn("--die-with-parent", result.stderr)


if __name__ == "__main__":
    unittest.main()
