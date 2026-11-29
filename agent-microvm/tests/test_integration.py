"""Boot real microVMs to exercise networking, package install, and shares."""

import concurrent.futures
import dataclasses
import importlib.machinery
import importlib.util
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import uuid
from collections.abc import Sequence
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
# The warm-up boot builds all guest artifacts from scratch on a cold cache
# (downloads, rootfs assembly, squashfs); later per-command boots reuse them.
BUILD_TIMEOUT_SECONDS = 300.0
GUEST_RUN_TIMEOUT_SECONDS = 10.0
PEER_WAIT_TIMEOUT_SECONDS = 30.0
PEER_WAIT_INTERVAL_SECONDS = 0.2
DROPBEAR_START_DELAY_SECONDS = 2
APK_TEST_PACKAGE = "figlet"
PING_TARGET = "1.1.1.1"
DNS_TEST_HOSTNAME = "one.one.one.one"


def run_guest(
    command: Sequence[str],
    cwd: Path | None = None,
    timeout: float = GUEST_RUN_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Boot a throwaway VM, run command in the guest, and return its result.

    Guest stdout arrives on the returned stdout; the launcher's own progress
    logs stay on stderr.
    """
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *command],
        cwd=cwd,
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
        f"until [ -f {shlex.quote(str(target_path))} ]; "
        f"do sleep {PEER_WAIT_INTERVAL_SECONDS}; done"
    )
    return (
        f"echo ready > {shlex.quote(str(marker_path))}\n"
        f"timeout {int(PEER_WAIT_TIMEOUT_SECONDS)} sh -c {shlex.quote(wait)}\n"
    )


def run_true_with_dropbear_shim(
    shim_body: str, timeout: float = GUEST_RUN_TIMEOUT_SECONDS
) -> subprocess.CompletedProcess[str]:
    """Boot a throwaway VM from the cached artifacts, with dropbear shadowed by a shell function running shim_body, and run true."""
    source = agent_microvm.default_artifacts()
    shebang, body = agent_microvm.guest_init_script().split("\n", 1)
    with (
        tempfile.TemporaryDirectory() as cache_dir,
        tempfile.TemporaryDirectory() as overlay_dir,
        unittest.mock.patch.dict(os.environ, {"XDG_CACHE_HOME": cache_dir}),
    ):
        target = agent_microvm.default_artifacts()
        target.kernel_path.parent.mkdir(parents=True)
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


@unittest.skipUnless(INTEGRATION_ENABLED, SKIP_REASON)
class MicrovmIntegrationTests(unittest.TestCase):
    """Drive real VM boots through the agent-microvm launcher."""

    @classmethod
    def setUpClass(cls) -> None:
        """Build artifacts and confirm a trivial boot before the test bodies."""
        result = run_guest(("true",), timeout=BUILD_TIMEOUT_SECONDS)
        if result.returncode != 0:
            raise RuntimeError(f"Warm-up boot failed: {result.stderr}")

    def test_boots_and_reports_alpine_version(self) -> None:
        """Boot the guest and read its Alpine release, matching the pinned branch."""
        result = run_guest(("cat", "/etc/alpine-release"))

        self.assertEqual(result.returncode, 0)
        release = agent_microvm.ALPINE_BRANCH.removeprefix("v")
        self.assertTrue(result.stdout.strip().startswith(f"{release}."))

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
            "for d in /sys/devices/system/cpu/cpu[0-9]*; do "
            "name=${d##*/}; "
            'printf "%s:%s\\n" "${name#cpu}" '
            '"$(cat "$d/topology/thread_siblings_list")"; '
            "done"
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
        result = run_guest(("sh", "-c", script))

        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout.strip())

    def test_bwrap_switches_root_as_user_and_root(self) -> None:
        """Run bwrap, which pivots into a new root, as the user and under sudo."""
        bwrap = "bwrap --unshare-all --ro-bind / / --dev /dev --proc /proc true"
        script = (
            "sudo apk add --no-progress bubblewrap >/dev/null || exit\n"
            f"{bwrap}; echo user $?\n"
            f"sudo {bwrap}; echo root $?\n"
        )
        result = run_guest(("sh", "-c", script))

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
            unittest.mock.patch.object(
                agent_microvm, "qemu_virtiofs_args", mistagged_virtiofs_args
            ),
            self.assertRaisesRegex(
                RuntimeError, "^Mounting the workspace share failed: "
            ),
        ):
            agent_microvm.run_microvm(("true",))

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


if __name__ == "__main__":
    unittest.main()
