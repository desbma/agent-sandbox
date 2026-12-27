"""Time warm VM sessions to bound the agent-microvm launcher's startup time."""

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "agent-microvm"
PERFORMANCE_ENV_VAR = "AGENT_MICROVM_PERFORMANCE"
PERFORMANCE_ENABLED = os.environ.get(PERFORMANCE_ENV_VAR) is not None
SKIP_REASON = f"Set {PERFORMANCE_ENV_VAR} to time real VM sessions"
WARMUP_RUNS = 1
MAX_MEDIAN_SESSION_SECONDS = 5.0
BUILD_TIMEOUT_SECONDS = 300
BENCHMARK_TIMEOUT_SECONDS = 600
TERMINATION_GRACE_SECONDS = 5


@unittest.skipUnless(PERFORMANCE_ENABLED, SKIP_REASON)
class SessionTimeTests(unittest.TestCase):
    """Benchmarks of whole VM sessions."""

    @classmethod
    def setUpClass(cls) -> None:
        """Build the guest images in a private cache."""
        cache_home = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.enterClassContext(
            unittest.mock.patch.dict(os.environ, {"XDG_CACHE_HOME": cache_home})
        )
        result = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--build"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=BUILD_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            raise RuntimeError(f"Guest image build failed: {result.stderr}")

    def test_warm_session_time(self) -> None:
        """Boot a VM, run a trivial command and power off within a bounded wall time."""
        result = subprocess.run(
            [
                "timeout",
                "--verbose",
                "--signal=INT",
                f"--kill-after={TERMINATION_GRACE_SECONDS}s",
                f"{BENCHMARK_TIMEOUT_SECONDS}s",
                "hyperfine",
                "--warmup",
                str(WARMUP_RUNS),
                "--style=none",
                "--export-json=-",
                shlex.join([sys.executable, str(SCRIPT_PATH), "true"]),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"Hyperfine failed ({result.returncode}): {result.stderr}"
            )

        (run,) = json.loads(result.stdout)["results"]
        median = run["summary"]["time_wall_clock"]["median"]
        print(
            f"Median wall time of a warm VM session: {median * 1000:.1f} ms",
            file=sys.stderr,
        )
        self.assertLess(median, MAX_MEDIAN_SESSION_SECONDS)


if __name__ == "__main__":
    unittest.main()
