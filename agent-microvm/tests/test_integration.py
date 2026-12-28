"""Boot real microVMs to exercise networking, package install, and shares."""

import concurrent.futures
import contextlib
import dataclasses
import importlib.machinery
import importlib.util
import os
import select
import shlex
import shutil
import signal
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.parse
import uuid
from collections.abc import Generator, Sequence
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "agent-microvm"
SCRIPT_LOADER = importlib.machinery.SourceFileLoader("agent_microvm", str(SCRIPT_PATH))
SPEC = importlib.util.spec_from_loader("agent_microvm", SCRIPT_LOADER)
assert SPEC is not None
agent_microvm = importlib.util.module_from_spec(SPEC)
sys.modules["agent_microvm"] = agent_microvm
SCRIPT_LOADER.exec_module(agent_microvm)

INTEGRATION_ENV_VAR = "AGENT_MICROVM_INTEGRATION"
INTEGRATION_ENABLED = os.environ.get(INTEGRATION_ENV_VAR) is not None
SKIP_REASON = f"Set {INTEGRATION_ENV_VAR} to boot a real VM for these tests"
GITHUB_HOSTED_RUNNER = os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
BUILD_TIMEOUT_SECONDS = 300.0
GUEST_RUN_TIMEOUT_SECONDS = 10.0
# leaves time for a slow package download
PACKAGE_INSTALL_RUN_TIMEOUT_SECONDS = 20.0
PEER_WAIT_TIMEOUT_SECONDS = 30.0
PEER_WAIT_INTERVAL_SECONDS = 0.2
DROPBEAR_START_DELAY_SECONDS = 2
APK_TEST_PACKAGE = "figlet"
PING_TARGET = "1.1.1.1"
DNS_TEST_HOSTNAME = "one.one.one.one"
LAUNCHER_STOP_SIGNALS = (signal.SIGTERM, signal.SIGKILL)
VM_EXIT_TIMEOUT_SECONDS = 15.0
PROCESS_POLL_SECONDS = 0.1
MIRROR_HOST = urllib.parse.urlsplit(agent_microvm.ALPINE_CDN).hostname
# the first package index apk update downloads
APK_INDEX_REQUEST = (
    f"GET /alpine/{agent_microvm.ALPINE_BRANCH}/main/{agent_microvm.ALPINE_ARCH}"
    "/APKINDEX.tar.gz HTTP/1.1"
)
# bound on a guest apk update, ending it before the launcher's timeout when it bypasses the proxy
APK_UPDATE_TIMEOUT_SECONDS = 5
# size of a full set of public CA certificates
CA_BUNDLE_MIN_BYTES = 256 * 1024
ESTABLISHED = b"HTTP/1.1 200 Connection established\r\n\r\n"
UNAVAILABLE = b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"


def run_guest(
    command: Sequence[str],
    cwd: Path | None = None,
    timeout: float = GUEST_RUN_TIMEOUT_SECONDS,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Boot a throwaway VM, run command in the guest, and return its result.

    Guest stdout arrives on the returned stdout; the launcher's own progress
    logs stay on stderr.
    """
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *command],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )


@dataclasses.dataclass(frozen=True, slots=True)
class GuestOutcome:
    """Exit status and launcher stderr of a guest run."""

    # None when the run timed out
    returncode: int | None
    stderr: str


def run_guest_outcome(command: Sequence[str], timeout: float) -> GuestOutcome:
    """Boot a throwaway VM, run command in the guest, and return its outcome, timeout included."""
    try:
        result = run_guest(command, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        # None when nothing reached stderr before the timeout
        return GuestOutcome(None, (error.stderr or b"").decode())
    return GuestOutcome(result.returncode, result.stderr)


class InterceptingProxy(socketserver.ThreadingTCPServer):
    """HTTPS proxy stand-in on loopback, recording the first request line of each tunnel it decrypts."""

    daemon_threads = True
    block_on_close = False

    def __init__(self, context: ssl.SSLContext) -> None:
        """Listen on an ephemeral loopback port, its tunnels decrypted with context."""
        super().__init__(("127.0.0.1", 0), InterceptingHandler)
        self.context = context
        self.requests: list[str] = []

    def handle_error(self, request: object, client_address: object) -> None:
        """Ignore a handler error, such as a client refusing the certificate."""


class InterceptingHandler(socketserver.StreamRequestHandler):
    """Answer of the intercepting proxy to one CONNECT tunnel request."""

    def handle(self) -> None:
        """Answer the CONNECT request, then decrypt the tunnel and read its first request line."""
        server = self.server
        assert isinstance(server, InterceptingProxy)
        while self.rfile.readline() not in {b"\r\n", b""}:
            pass
        self.wfile.write(ESTABLISHED)
        with server.context.wrap_socket(self.connection, server_side=True) as tunnel:
            server.requests.append(tunnel.makefile("rb").readline().decode().rstrip())
            tunnel.sendall(UNAVAILABLE)


@contextlib.contextmanager
def intercepting_proxy(work: Path) -> Generator[tuple[InterceptingProxy, Path]]:
    """Run an intercepting proxy stand-in holding a fresh certificate for the Alpine mirror, yielding it and the certificate."""
    certificate = work / "mirror.crt"
    key = work / "mirror.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-noenc",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
            "-days",
            "1",
            "-subj",
            f"/CN={MIRROR_HOST}",
            "-addext",
            f"subjectAltName=DNS:{MIRROR_HOST}",
        ],
        capture_output=True,
        check=True,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    with InterceptingProxy(context) as proxy:
        thread = threading.Thread(target=proxy.serve_forever)
        thread.start()
        try:
            yield proxy, certificate
        finally:
            proxy.shutdown()
            thread.join()


def parse_cpu_range_list(spec: str) -> set[int]:
    """Expand a sysfs CPU range list like "0-1,4" into a set of indices."""
    cpus: set[int] = set()
    for part in spec.split(","):
        if "-" in part:
            low, high = part.split("-")
            cpus.update(range(int(low), int(high) + 1))
        else:
            cpus.add(int(part))
    return cpus


def peer_wait_script(marker_path: Path, target_path: Path) -> str:
    """Return a shell script announcing a marker file then awaiting the peer's."""
    wait = (
        f"until [ -f {shlex.quote(str(target_path))} ]\n"
        "do\n"
        f"    sleep {PEER_WAIT_INTERVAL_SECONDS}\n"
        "done"
    )
    return (
        f"echo ready > {shlex.quote(str(marker_path))}\n"
        f"timeout {int(PEER_WAIT_TIMEOUT_SECONDS)} sh -c {shlex.quote(wait)}\n"
    )


def run_true_with_dropbear_shim(
    shim_body: str, timeout: float = GUEST_RUN_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str]:
    """Boot a throwaway VM from the cached artifacts, with dropbear shadowed by a shell function running shim_body, and run true."""
    source = agent_microvm.current_artifacts()
    shebang, body = agent_microvm.guest_init_script().split("\n", 1)
    with (
        tempfile.TemporaryDirectory(dir="/tmp") as cache_dir,
        tempfile.TemporaryDirectory() as overlay_dir,
        unittest.mock.patch.dict(
            os.environ,
            dict.fromkeys(("TMPDIR", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR"), cache_dir),
        ),
    ):
        target = agent_microvm.GuestArtifacts(
            agent_microvm.artifact_cache_dir() / agent_microvm.CURRENT_BUILD_LINK_NAME
        )
        target.build_dir.mkdir(parents=True)
        target.kernel_path.symlink_to(source.kernel_path)
        target.usr_squashfs_path.symlink_to(source.usr_squashfs_path)
        overlay_path = Path(overlay_dir)
        init_path = overlay_path / "init"
        init_path.write_text(
            f"{shebang}\ndropbear() {{ {shim_body}; }}\n{body}", encoding="utf-8"
        )
        init_path.chmod(0o755)
        # The appended archive's init replaces the cached one.
        shutil.copyfile(source.initramfs_path, target.initramfs_path)
        with target.initramfs_path.open("ab") as archive:
            archive.write(agent_microvm.pack_directory_initramfs(overlay_path))
        shutil.copyfile(source.prepare_marker_path, target.prepare_marker_path)
        return run_guest(("true",), timeout=timeout)


@dataclasses.dataclass(frozen=True, slots=True)
class ProcessEntry:
    """Parent id and command line of a live process."""

    ppid: int
    argv: tuple[str, ...]


def live_processes() -> dict[int, ProcessEntry]:
    """Map the id of every live, non-zombie process to its entry."""
    processes: dict[int, ProcessEntry] = {}
    for proc_path in Path("/proc").glob("[0-9]*"):
        try:
            stat = (proc_path / "stat").read_text(encoding="utf-8", errors="replace")
            cmdline = (proc_path / "cmdline").read_text(
                encoding="utf-8", errors="replace"
            )
        except (FileNotFoundError, ProcessLookupError):
            # The process exited during the scan.
            continue
        state, ppid = stat[stat.rindex(")") + 2 :].split()[:2]
        if state != "Z":
            processes[int(proc_path.name)] = ProcessEntry(
                int(ppid), tuple(cmdline.split("\0")[:-1])
            )
    return processes


def vm_processes(launcher_pid: int) -> dict[int, str]:
    """Map the id of each process serving a launcher's VM to its executable name."""
    processes = live_processes()
    vm_pids: set[int] = set()
    pending = [launcher_pid]
    while pending:
        parent_pid = pending.pop()
        children = [pid for pid, entry in processes.items() if entry.ppid == parent_pid]
        vm_pids.update(children)
        pending.extend(children)
    return {pid: Path(processes[pid].argv[0]).name for pid in vm_pids}


def surviving_processes(pids: dict[int, str], timeout: float) -> dict[int, str]:
    """Wait up to timeout for the processes to exit, returning those still alive."""
    deadline = time.monotonic() + timeout
    while True:
        alive = {pid: pids[pid] for pid in pids.keys() & live_processes().keys()}
        if not alive or time.monotonic() >= deadline:
            return alive
        time.sleep(PROCESS_POLL_SECONDS)


def kill_processes(pids: dict[int, str]) -> None:
    """Send SIGKILL to each of the processes still alive."""
    for pid in surviving_processes(pids, 0):
        os.kill(pid, signal.SIGKILL)


@unittest.skipUnless(INTEGRATION_ENABLED, SKIP_REASON)
class MicrovmIntegrationTests(unittest.TestCase):
    """Drive real VM boots through the agent-microvm launcher."""

    @classmethod
    def setUpClass(cls) -> None:
        """Build artifacts in a private cache and confirm a trivial boot before the test bodies."""
        cache_home = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.enterClassContext(
            unittest.mock.patch.dict(os.environ, {"XDG_CACHE_HOME": cache_home})
        )
        result = run_guest(("--build",), timeout=BUILD_TIMEOUT_SECONDS)
        if result.returncode != 0:
            raise RuntimeError(f"Guest image build failed: {result.stderr}")
        result = run_guest(("true",))
        if result.returncode != 0:
            raise RuntimeError(f"Warm-up boot failed: {result.stderr}")

    def test_boots_and_reports_alpine_version(self) -> None:
        """Boot the guest and read its Alpine release, matching the pinned branch, with the debug and boot trace reports on stderr."""
        result = run_guest(
            ("cat", "/etc/alpine-release"),
            env=os.environ
            | {"SANDBOX_AGENT_DEBUG": "1", agent_microvm.BOOT_TRACE_ENV_VAR: "1"},
        )

        self.assertEqual(result.returncode, 0)
        release = agent_microvm.ALPINE_BRANCH.removeprefix("v")
        self.assertTrue(result.stdout.strip().startswith(f"{release}."))
        self.assertIn(agent_microvm.GUEST_READY_MARKER, result.stderr)
        self.assertIn(agent_microvm.HOST_TRACE_BACKENDS_LAUNCHED, result.stderr)
        self.assertIn(agent_microvm.HOST_TRACE_BACKENDS_READY, result.stderr)
        self.assertIn("guest:workspace-ready", result.stderr)

    def test_exit_code_propagates(self) -> None:
        """Propagate the guest command's exit status back to the launcher."""
        result = run_guest(("sh", "-c", "exit 7"))

        self.assertEqual(result.returncode, 7)

    def test_passwordless_sudo_is_root(self) -> None:
        """Run a command through passwordless sudo as uid 0."""
        result = run_guest(("sudo", "id", "-u"))

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), "0")

    def test_guest_hyperthread_siblings_are_consecutive(self) -> None:
        """Confirm the guest numbers each core's hyperthreads as one aligned block.

        The interleaved host pin map relies on this: guest core k's vCPUs must be
        the consecutive indices [k*threads, k*threads + threads). Without an SMT
        topology the check holds vacuously with one thread per core.
        """
        script = (
            "for d in /sys/devices/system/cpu/cpu[0-9]*\n"
            "do\n"
            "    name=${d##*/}\n"
            '    printf "%s:%s\\n" "${name#cpu}" '
            '"$(cat "$d/topology/thread_siblings_list")"\n'
            "done\n"
        )
        result = run_guest(("sh", "-c", script))

        self.assertEqual(result.returncode, 0)
        for line in result.stdout.splitlines():
            index_text, siblings_text = line.split(":", 1)
            index = int(index_text)
            siblings = parse_cpu_range_list(siblings_text)
            thread_count = len(siblings)
            core_base = (index // thread_count) * thread_count
            self.assertEqual(siblings, set(range(core_base, core_base + thread_count)))

    def test_dev_fd_links_resolve(self) -> None:
        """Read through process substitution and /dev/stdin in the guest."""
        result = run_guest(
            ("bash", "-c", "cat <(echo fd) && echo stdin | cat /dev/stdin")
        )

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "fd\nstdin\n")

    def test_standard_kernel_filesystems_are_mounted(self) -> None:
        """Find shared memory, message queue and cgroup2 mounts in the guest."""
        script = (
            'awk \'$2 == "/dev/shm" || $2 == "/dev/mqueue" || $2 == "/sys/fs/cgroup"'
            " {print $2, $3}' /proc/self/mounts"
        )
        result = run_guest(("sh", "-c", script))

        self.assertEqual(result.returncode, 0)
        self.assertEqual(
            result.stdout,
            "/dev/shm tmpfs\n/dev/mqueue mqueue\n/sys/fs/cgroup cgroup2\n",
        )

    @unittest.skipIf(
        GITHUB_HOSTED_RUNNER, "GitHub-hosted runners drop inbound ICMP echo replies"
    )
    def test_unprivileged_user_can_ping(self) -> None:
        """Ping a public address as the unprivileged user without a raw socket."""
        result = run_guest(("ping", "-c1", "-W3", PING_TARGET))

        self.assertEqual(result.returncode, 0)

    def test_guest_resolves_dns(self) -> None:
        """Resolve a hostname in the guest through the passt DNS forward."""
        result = run_guest(
            (
                "python3",
                "-c",
                f"import socket; print(socket.gethostbyname({DNS_TEST_HOSTNAME!r}))",
            )
        )

        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout.strip())

    def test_apk_add_installs_and_runs_package(self) -> None:
        """Install a package at runtime with apk and run its binary."""
        script = f"sudo apk add --no-progress {APK_TEST_PACKAGE} >/dev/null && {APK_TEST_PACKAGE} hello"
        result = run_guest(
            ("sh", "-c", script), timeout=PACKAGE_INSTALL_RUN_TIMEOUT_SECONDS
        )

        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout.strip())

    def test_apk_goes_through_host_loopback_proxy_trusting_host_ca_bundle(self) -> None:
        """Run apk as root through an intercepting proxy on host loopback, with the host's CA bundle."""
        environment = {
            name: value
            for name, value in os.environ.items()
            if not name.lower().endswith("_proxy")
        }
        with (
            tempfile.TemporaryDirectory() as work_dir,
            intercepting_proxy(Path(work_dir)) as (proxy, certificate),
        ):
            pem = certificate.read_text(encoding="utf-8")
            bundle = Path(work_dir) / "bundle.crt"
            bundle.write_text(
                pem * (CA_BUNDLE_MIN_BYTES // len(pem) + 1), encoding="utf-8"
            )
            run_guest(
                ("timeout", str(APK_UPDATE_TIMEOUT_SECONDS), "sudo", "apk", "update"),
                env=environment
                | {
                    "HTTPS_PROXY": f"http://127.0.0.1:{proxy.server_address[1]}",
                    "SSL_CERT_FILE": str(bundle),
                },
            )

        self.assertIn(APK_INDEX_REQUEST, proxy.requests)

    def test_bwrap_switches_root_as_user_and_root(self) -> None:
        """Run bwrap, which pivots into a new root, as the user and under sudo."""
        bwrap = "bwrap --unshare-all --ro-bind / / --dev /dev --proc /proc true"
        script = (
            "sudo apk add --no-progress bubblewrap >/dev/null || exit\n"
            f"{bwrap}; echo user $?\n"
            f"sudo {bwrap}; echo root $?\n"
        )
        result = run_guest(
            ("sh", "-c", script), timeout=PACKAGE_INSTALL_RUN_TIMEOUT_SECONDS
        )

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.splitlines(), ["user 0", "root 0"])

    def test_workspace_share_round_trips(self) -> None:
        """Read a host file from the start directory and write one back with host ownership."""
        with tempfile.TemporaryDirectory() as host_dir:
            host_path = Path(host_dir)
            (host_path / "input.txt").write_text("hello from host\n", encoding="utf-8")

            result = run_guest(("cp", "input.txt", "output.txt"), cwd=host_path)

            self.assertEqual(result.returncode, 0)
            output_path = host_path / "output.txt"
            self.assertEqual(
                output_path.read_text(encoding="utf-8"), "hello from host\n"
            )
            self.assertEqual(output_path.stat().st_uid, os.getuid())

    def test_failed_share_mount_raises_guest_error(self) -> None:
        """Stop with the guest's mount error when the workspace share fails to mount."""
        qemu_virtiofs_args = agent_microvm.qemu_virtiofs_args

        def mistagged_virtiofs_args(share: agent_microvm.VirtiofsShare) -> list[str]:
            """Build a share's QEMU arguments, giving the workspace an unknown tag."""
            return [
                arg.replace(f",tag={agent_microvm.WORKSPACE_SHARE_TAG}", ",tag=unknown")
                for arg in qemu_virtiofs_args(share)
            ]

        with (
            tempfile.TemporaryDirectory() as runtime_dir,
            unittest.mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": runtime_dir}),
            unittest.mock.patch.object(
                agent_microvm, "qemu_virtiofs_args", mistagged_virtiofs_args
            ),
        ):
            with self.assertRaisesRegex(
                RuntimeError, "^Mounting the workspace share failed: "
            ) as raised:
                agent_microvm.run_microvm(("true",))

            [log_path] = Path(runtime_dir).resolve().glob("*.log")
            self.assertEqual(
                raised.exception.__notes__, [f"Guest console log: {log_path}"]
            )
            self.assertIn(str(raised.exception), log_path.read_text(encoding="utf-8"))

    def test_connects_once_late_dropbear_listens(self) -> None:
        """Run the session when dropbear binds its port well after the guest boots."""
        result = run_true_with_dropbear_shim(
            f'sleep {DROPBEAR_START_DELAY_SECONDS}; command dropbear "$@"',
            GUEST_RUN_TIMEOUT_SECONDS + DROPBEAR_START_DELAY_SECONDS,
        )

        with self.subTest(stderr=result.stderr):
            self.assertEqual(result.returncode, 0)

    def test_dropbear_exit_before_listening_raises_guest_error(self) -> None:
        """Stop with the guest's error when dropbear exits before binding its port."""
        result = run_true_with_dropbear_shim("return 1")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("RuntimeError: Dropbear exited before listening\n", result.stderr)

    def test_concurrent_vms_exchange_files(self) -> None:
        """Boot two VMs at once and have each read a file the other wrote."""
        host_dir = agent_microvm.exchange_dir() / f"itest-{uuid.uuid4().hex}"
        host_dir.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, host_dir, ignore_errors=True)
        guest_dir = agent_microvm.EXCHANGE_MOUNTPOINT / host_dir.name
        commands = [
            ("sh", "-c", peer_wait_script(guest_dir / "peer-a", guest_dir / "peer-b")),
            ("sh", "-c", peer_wait_script(guest_dir / "peer-b", guest_dir / "peer-a")),
        ]
        timeout = GUEST_RUN_TIMEOUT_SECONDS + PEER_WAIT_TIMEOUT_SECONDS
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(commands)) as pool:
            futures = [
                pool.submit(run_guest_outcome, command, timeout) for command in commands
            ]
            outcomes = [future.result() for future in futures]

        for outcome in outcomes:
            with self.subTest(stderr=outcome.stderr):
                self.assertEqual(outcome.returncode, 0)

    @contextlib.contextmanager
    def ready_launcher(
        self,
    ) -> Generator[tuple[subprocess.Popen[bytes], dict[int, str], Path]]:
        """Boot a VM idling in a guest command, yielding its launcher, VM processes and runtime directory, and kill them on exit."""
        with (
            tempfile.TemporaryDirectory(dir="/tmp") as runtime_dir,
            subprocess.Popen(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "sh",
                    "-c",
                    "printf x; exec sleep 600",
                ],
                env=os.environ
                | {"TMPDIR": runtime_dir, "XDG_RUNTIME_DIR": runtime_dir},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ) as launcher,
        ):
            try:
                assert launcher.stdout is not None
                readable, _, _ = select.select(
                    [launcher.stdout], [], [], GUEST_RUN_TIMEOUT_SECONDS
                )
                if not readable:
                    raise TimeoutError("Timed out waiting for the guest command")
                self.assertEqual(launcher.stdout.read(1), b"x")
                vm_pids = vm_processes(launcher.pid)
                self.addCleanup(kill_processes, vm_pids)
                yield launcher, vm_pids, Path(runtime_dir).resolve()
            finally:
                launcher.kill()

    def test_backend_death_stops_session(self) -> None:
        """Stop the VM with an error naming the dead backend and the console log."""
        for backend in ("passt", "virtiofsd"):
            with (
                self.subTest(backend=backend),
                self.ready_launcher() as (launcher, vm_pids, runtime_path),
            ):
                os.kill(
                    next(pid for pid, name in vm_pids.items() if name == backend),
                    signal.SIGKILL,
                )
                _, stderr = launcher.communicate(timeout=VM_EXIT_TIMEOUT_SECONDS)

                self.assertEqual(launcher.returncode, 1)
                self.assertRegex(
                    stderr.decode(),
                    rf"RuntimeError: .*{backend} exited with status -?\d+ during the session\n",
                )
                [log_path] = runtime_path.glob("*.log")
                self.assertIn(f"Guest console log: {log_path}\n", stderr.decode())
                self.assertEqual(
                    surviving_processes(vm_pids, VM_EXIT_TIMEOUT_SECONDS), {}
                )

    def test_guest_poweroff_ends_session_without_launcher_error(self) -> None:
        """End with the ssh client's status, and no launcher error, when the guest powers off."""
        result = run_guest(("sudo", "poweroff", "-f"))

        self.assertEqual(result.returncode, 255)
        self.assertNotIn("Traceback", result.stderr)

    def test_signaled_launcher_stops_vm(self) -> None:
        """Stop every VM process once the launcher dies from a signal, uncatchable ones included."""
        for signum in LAUNCHER_STOP_SIGNALS:
            with self.subTest(signal=signum.name):
                with self.ready_launcher() as (launcher, vm_pids, _):
                    launcher.send_signal(signum)
                    launcher.communicate(timeout=VM_EXIT_TIMEOUT_SECONDS)

                self.assertEqual(
                    surviving_processes(vm_pids, VM_EXIT_TIMEOUT_SECONDS), {}
                )

    def test_killed_launcher_stops_suspended_qemu(self) -> None:
        """Stop every VM process once the launcher is killed while QEMU is suspended."""
        with self.ready_launcher() as (launcher, vm_pids, _):
            [qemu_pid] = [
                pid for pid, name in vm_pids.items() if name == "qemu-system-x86_64"
            ]
            os.kill(qemu_pid, signal.SIGSTOP)
            launcher.kill()
            launcher.wait(timeout=VM_EXIT_TIMEOUT_SECONDS)

        self.assertEqual(surviving_processes(vm_pids, VM_EXIT_TIMEOUT_SECONDS), {})


if __name__ == "__main__":
    unittest.main()
