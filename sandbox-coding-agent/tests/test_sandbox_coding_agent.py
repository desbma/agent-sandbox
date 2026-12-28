"""Test sandbox-coding-agent helpers without starting bubblewrap."""

import atexit
import collections.abc
import contextlib
import dataclasses
import errno
import grp
import importlib.machinery
import importlib.util
import io
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import unittest.mock
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "sandbox-coding-agent"
FIXTURE_ROOT = Path(tempfile.mkdtemp(prefix="sandbox-coding-agent-tests-")).resolve()
FAKE_HOME = FIXTURE_ROOT / "home"
FAKE_CONFIG_HOME = FIXTURE_ROOT / "config"
FAKE_RUNTIME_DIR = FIXTURE_ROOT / "runtime"
IMPORT_CWD = FIXTURE_ROOT / "cwd"
BYTES_PER_GIB = 1024**3
CLAUDE_MEMORY_OVERRIDE = "CLAUDE_COWORK_MEMORY_PATH_OVERRIDE"


def load_launcher(
    env_overrides: dict[str, str | None] | None = None,
    cwd: Path | None = None,
    agent: str = "claude",
) -> types.ModuleType:
    """Load the launcher script as a module under a controlled environment, directory and agent.

    A None value in env_overrides removes that variable from the environment.
    """
    for directory in (FAKE_HOME, FAKE_CONFIG_HOME, FAKE_RUNTIME_DIR, IMPORT_CWD):
        directory.mkdir(parents=True, exist_ok=True)
    loader = importlib.machinery.SourceFileLoader(
        "sandbox_coding_agent", str(SCRIPT_PATH)
    )
    spec = importlib.util.spec_from_loader("sandbox_coding_agent", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["sandbox_coding_agent"] = module
    saved_argv = sys.argv
    saved_cwd = Path.cwd()
    saved_environ = os.environ.copy()
    env: dict[str, str | None] = {
        "HOME": str(FAKE_HOME),
        "XDG_CACHE_HOME": str(FIXTURE_ROOT / "cache"),
        "XDG_CONFIG_HOME": str(FAKE_CONFIG_HOME),
        "XDG_DATA_HOME": str(FIXTURE_ROOT / "data"),
        "XDG_RUNTIME_DIR": str(FAKE_RUNTIME_DIR),
        "XDG_STATE_HOME": str(FIXTURE_ROOT / "state"),
        "CARGO_HOME": str(FIXTURE_ROOT / "cargo"),
        "RUSTUP_HOME": str(FIXTURE_ROOT / "rustup"),
        "EDITOR": "true",
        "SSL_CERT_FILE": None,
        **dict.fromkeys(name for name in os.environ if name.lower().endswith("_proxy")),
    }
    env.update(env_overrides or {})
    try:
        for key, value in env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        sys.argv = [str(SCRIPT_PATH), agent]
        os.chdir(cwd if cwd is not None else IMPORT_CWD)
        loader.exec_module(module)
    finally:
        sys.argv = saved_argv
        os.chdir(saved_cwd)
        os.environ.clear()
        os.environ.update(saved_environ)
    return module


launcher = load_launcher()
atexit.register(shutil.rmtree, FIXTURE_ROOT, ignore_errors=True)

# sandbox facts with every optional element absent, base for the instructions rendering tests
EMPTY_SANDBOX_FACTS = launcher.SandboxFacts(
    exchange_dir=None,
    review_dir=None,
    handoff_dir=None,
    dir_mounts={},
    has_unjaild=False,
    has_proxy=False,
    jj_bin=None,
    memory_caps=launcher.MemoryCaps(ram=8 * BYTES_PER_GIB, swap=0),
)


class TempDirTestCase(unittest.TestCase):
    """Test case providing self-cleaning temporary directories and git repositories."""

    def make_temp_dir(self) -> Path:
        """Create a self-cleaning temporary directory."""
        path = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, path, ignore_errors=True)
        return path

    def make_persistent_temp_dir(self) -> Path:
        """Create a self-cleaning temporary directory outside /tmp, where scratch mode is off."""
        path = Path(
            tempfile.mkdtemp(dir=os.environ.get("XDG_RUNTIME_DIR") or Path.home())
        ).resolve()
        self.addCleanup(shutil.rmtree, path, ignore_errors=True)
        return path

    def make_executable(self, path: Path) -> Path:
        """Create an executable file at path and return it."""
        path.write_text("")
        path.chmod(0o755)
        return path

    def make_git_repo(self) -> Path:
        """Create a self-cleaning temporary git repository."""
        repo = self.make_temp_dir()
        subprocess.run(
            ["git", "-C", str(repo), "init", "--quiet"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        return repo

    def make_jj_repo(self, root: Path) -> Path:
        """Initialize a jj repository at root, creating parents, and return it."""
        assert launcher.JJ_BIN is not None
        root.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [launcher.JJ_BIN, "git", "init", str(root)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        return root

    def add_jj_workspace(self, repo: Path, dest: Path) -> Path:
        """Add a jj workspace of repo at dest and return it."""
        assert launcher.JJ_BIN is not None
        subprocess.run(
            [launcher.JJ_BIN, "workspace", "add", str(dest)],
            cwd=str(repo),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        return dest


class MountTests(TempDirTestCase):
    """Tests of the Mount dataclass."""

    def test_target_defaults_to_source(self) -> None:
        """Use the source path as target when no remap is given."""
        mount = launcher.Mount(Path("/src"), launcher.MountKind.BIND_RO)

        self.assertEqual(mount.target, Path("/src"))

    def test_target_uses_remap(self) -> None:
        """Use the remapped destination as target when given."""
        mount = launcher.Mount(Path("/src"), launcher.MountKind.BIND_RO, Path("/dst"))

        self.assertEqual(mount.target, Path("/dst"))

    def test_bwrap_args_bind_ro(self) -> None:
        """Bind the source read-only at the remapped target."""
        mount = launcher.Mount(Path("/src"), launcher.MountKind.BIND_RO, Path("/dst"))

        self.assertEqual(mount.bwrap_args, ["--ro-bind", "/src", "/dst"])

    def test_bwrap_args_bind_rw(self) -> None:
        """Bind the source read-write at its own path when not remapped."""
        mount = launcher.Mount(Path("/src"), launcher.MountKind.BIND_RW)

        self.assertEqual(mount.bwrap_args, ["--bind", "/src", "/src"])

    def test_bwrap_args_tmpfs(self) -> None:
        """Mount a private tmpfs over the target."""
        mount = launcher.Mount(Path("/src"), launcher.MountKind.TMPFS)

        self.assertEqual(mount.bwrap_args, ["--perms", "0700", "--tmpfs", "/src"])

    def test_bwrap_args_overlayfs(self) -> None:
        """Overlay a throwaway upper layer over the source at the target."""
        mount = launcher.Mount(Path("/src"), launcher.MountKind.OVERLAYFS, Path("/dst"))

        self.assertEqual(
            mount.bwrap_args,
            ["--dir", "/dst", "--overlay-src", "/src", "--tmp-overlay", "/dst"],
        )

    def test_create_source_makes_a_directory(self) -> None:
        """Create the mount's host source as a directory."""
        source = self.make_temp_dir() / "agent-config"
        mount = launcher.Mount(source, launcher.MountKind.BIND_RW)

        mount.create_source()

        self.assertTrue(source.is_dir())

    def test_create_source_makes_missing_parents(self) -> None:
        """Create the source under an XDG base dir the account does not have yet."""
        source = self.make_temp_dir() / "cache/agent-microvm"
        mount = launcher.Mount(source, launcher.MountKind.BIND_RW)

        mount.create_source()

        self.assertTrue(source.is_dir())

    def test_create_source_tolerates_a_racing_launcher(self) -> None:
        """Leave the source alone when a concurrent launcher created it first."""
        source = self.make_temp_dir() / "agent-config"
        mount = launcher.Mount(source, launcher.MountKind.BIND_RW)
        mount.create_source()
        (source / "settings.json").write_text("{}")

        mount.create_source()

        self.assertEqual((source / "settings.json").read_text(), "{}")


class MountKindTests(unittest.TestCase):
    """Tests of the mount kind specifications."""

    def test_source_policies(self) -> None:
        """Drop a missing host source, except for the read-write binds creating theirs."""
        self.assertEqual(
            {kind: kind.spec.source_policy for kind in launcher.MountKind},
            {
                launcher.MountKind.TMPFS: launcher.SourcePolicy.NO_SOURCE,
                launcher.MountKind.OVERLAYFS: launcher.SourcePolicy.DROP_IF_MISSING,
                launcher.MountKind.BIND_RO: launcher.SourcePolicy.DROP_IF_MISSING,
                launcher.MountKind.BIND_RW: launcher.SourcePolicy.CREATE_IF_MISSING,
            },
        )

    def test_source_policies_match_bwrap_args(self) -> None:
        """Give a {src} placeholder to every kind drawing from a host path, and to no other."""
        self.assertEqual(
            {
                kind: any("{src}" in arg for arg in kind.spec.bwrap_args)
                for kind in launcher.MountKind
            },
            {
                kind: kind.spec.source_policy is not launcher.SourcePolicy.NO_SOURCE
                for kind in launcher.MountKind
            },
        )

    def test_descriptions_are_ordered_for_display(self) -> None:
        """Describe the kinds from the most to the least isolated from the host."""
        self.assertEqual(
            [kind.spec.agent_description.split(" ")[0] for kind in launcher.MountKind],
            ["tmpfs", "overlayfs", "read-only", "normal"],
        )


class ResolveMountsTests(unittest.TestCase):
    """Tests of mount deduplication, ordering, and launch-dir precedence."""

    def test_orders_parents_before_children(self) -> None:
        """Sort mounts so a parent target precedes any nested one."""
        child = launcher.Mount(Path("/a/b/c"), launcher.MountKind.BIND_RO)
        parent = launcher.Mount(Path("/a"), launcher.MountKind.BIND_RO)

        resolved = launcher.resolve_mounts([child, parent], Path("/cwd"))

        self.assertEqual(resolved, [parent, child])

    def test_drops_exact_duplicates(self) -> None:
        """Collapse identical mounts to a single entry."""
        mount = launcher.Mount(Path("/a"), launcher.MountKind.BIND_RO)

        resolved = launcher.resolve_mounts([mount, mount], Path("/cwd"))

        self.assertEqual(resolved, [mount])

    def test_launch_dir_stays_writable_over_read_only_collision(self) -> None:
        """Drop a read-only mount that resolves onto the writable launch directory."""
        cwd = Path("/home/user/.config/agents/skills")
        writable = launcher.Mount(cwd, launcher.MountKind.BIND_RW)
        skills = launcher.Mount(
            Path("/xdg/agents/skills"), launcher.MountKind.BIND_RO, cwd
        )

        resolved = launcher.resolve_mounts([writable, skills], cwd)

        self.assertEqual([m for m in resolved if m.target == cwd], [writable])


class HomeToolsTests(unittest.TestCase):
    """Tests of HOME_TOOLS construction from the environment."""

    def test_editor_unset(self) -> None:
        """Build HOME_TOOLS without an editor entry when EDITOR is unset."""
        module = load_launcher({"EDITOR": None})

        self.assertNotIn(None, module.HOME_TOOLS)

    def test_editor_set(self) -> None:
        """Include the EDITOR command in HOME_TOOLS when set."""
        module = load_launcher({"EDITOR": "myeditor"})

        self.assertIn("myeditor", module.HOME_TOOLS)


class AgentSpecsTests(unittest.TestCase):
    """Tests of agent-specific sandbox provisioning."""

    def test_skill_dirs_of_known_agents(self) -> None:
        """Expose the shared skill directory read-only where every supported agent reads it."""
        skill_dir = FAKE_CONFIG_HOME / "agents/skills"

        self.assertEqual(
            {
                name: [mount for mount in spec.mounts if mount.src == skill_dir]
                for name, spec in launcher.AGENTS.items()
            },
            {
                name: [launcher.Mount(skill_dir, launcher.MountKind.BIND_RO, dst)]
                for name, dst in {
                    "amp": FAKE_HOME / ".config/agents/skills",
                    "claude": FAKE_HOME / ".claude/skills",
                    "codex": FAKE_HOME / ".agents/skills",
                    "hax": FAKE_HOME / ".agents/skills",
                    "pi": FAKE_HOME / ".agents/skills",
                }.items()
            },
        )

    def test_codex_code_mode_host_is_exposed(self) -> None:
        """Expose codex's code-mode host helper read-only next to the codex binary."""
        self.assertIn(
            launcher.Mount(
                FAKE_HOME / ".local/libexec/codex-code-mode-host",
                launcher.MountKind.BIND_RO,
            ),
            launcher.AGENTS["codex"].mounts,
        )

    def test_hax_own_skill_dir_is_read_only(self) -> None:
        """Expose hax's own skill directory read-only inside its writable config directory."""
        self.assertIn(
            launcher.Mount(
                FAKE_CONFIG_HOME / "hax/skills",
                launcher.MountKind.BIND_RO,
                FAKE_HOME / ".config/hax/skills",
            ),
            launcher.AGENTS["hax"].mounts,
        )

    def test_always_provisioned_agents(self) -> None:
        """Name the binaries probed to provision an agent beside the launched one."""
        self.assertEqual(
            {name: spec.provision_always for name, spec in launcher.AGENTS.items()},
            {
                "amp": (),
                "claude": (),
                "codex": (),
                "hax": (Path("/usr/bin/hax"), FAKE_HOME / ".local/libexec/hax"),
                "pi": (Path("/usr/bin/pi"), FAKE_HOME / ".local/libexec/pi/pi"),
            },
        )

    def test_claude_config_lives_in_the_mounted_config_dir(self) -> None:
        """Keep claude.json inside the bind-mounted config directory, with no mount of its own."""
        spec = launcher.AGENTS["claude"]

        self.assertEqual(spec.env["CLAUDE_CONFIG_DIR"], str(FAKE_HOME / ".claude"))
        self.assertNotIn(
            FAKE_HOME / ".claude.json", [mount.target for mount in spec.mounts]
        )

    def test_claude_env(self) -> None:
        """Set the variables Claude Code needs in the sandbox."""
        self.assertEqual(
            launcher.AGENTS["claude"].env,
            {
                "CLAUDE_CONFIG_DIR": str(FAKE_HOME / ".claude"),
                "CLAUDE_CODE_SANDBOXED": "1",
                "CLAUDE_CODE_SHELL": "/usr/bin/bash",
                "DISABLE_AUTOUPDATER": "1",
                "DISABLE_INSTALLATION_CHECKS": "1",
            },
        )

    def test_pi_env(self) -> None:
        """Start pi in offline mode."""
        self.assertEqual(launcher.AGENTS["pi"].env, {"PI_OFFLINE": "1"})


class SessionTmpfsMountsTests(unittest.TestCase):
    """Tests of the tmpfs mounts hiding agent session history in scratch mode."""

    def test_session_dirs_of_known_agents(self) -> None:
        """Point every supported agent at the directory holding its session history."""
        self.assertEqual(
            {name: spec.session_dir for name, spec in launcher.AGENTS.items()},
            {
                "amp": FAKE_HOME / ".local/share/amp/threads",
                "claude": FAKE_HOME / ".claude/projects",
                "codex": FAKE_HOME / ".codex/sessions",
                "hax": FAKE_HOME / ".local/state/hax/sessions",
                "pi": FAKE_HOME / ".pi/agent/sessions",
            },
        )

    def test_covers_each_session_dir(self) -> None:
        """Mount a tmpfs over the session dir of every given agent."""
        specs = [launcher.AGENTS["claude"], launcher.AGENTS["codex"]]

        mounts = launcher.session_tmpfs_mounts(specs)

        self.assertEqual(
            mounts,
            [
                launcher.Mount(
                    FAKE_HOME / ".claude/projects", launcher.MountKind.TMPFS
                ),
                launcher.Mount(FAKE_HOME / ".codex/sessions", launcher.MountKind.TMPFS),
            ],
        )

    def test_skips_agent_without_session_dir(self) -> None:
        """Leave out an agent that declares no session dir."""
        self.assertEqual(launcher.session_tmpfs_mounts([launcher.AgentSpec()]), [])


class AuthProfilesTests(TempDirTestCase):
    """Tests of the agent specs exposing the files of the selected auth profile."""

    def setUp(self) -> None:
        """Build agent specs whose credentials live in temporary config and state directories."""
        config_dir = self.make_temp_dir()
        self.credentials = config_dir / ".credentials.json"
        self.profile = config_dir / ".credentials-pro.json"
        self.sandbox_path = Path("/home/user/.claude/.credentials.json")
        self.config = config_dir / ".claude.json"
        self.profile_config = config_dir / ".claude-pro.json"
        self.sandbox_config = Path("/home/user/.claude/.claude.json")
        # the agent's own entries, which its credentials add to
        own_mount = launcher.Mount(Path("/opt/agent"), launcher.MountKind.BIND_RO)
        self.spec = launcher.AgentSpec(
            credentials=launcher.Mount(
                self.credentials, launcher.MountKind.BIND_RW, self.sandbox_path
            ),
            mounts=(own_mount,),
        )
        self.state_dir = self.make_temp_dir() / "hax"
        self.sandbox_state_dir = Path("/home/user/.local/state/hax")
        self.linked_spec = launcher.AgentSpec(
            session_dir=self.sandbox_state_dir / "sessions",
            credentials=launcher.LinkedCredentials(
                launcher.Mount(
                    self.state_dir, launcher.MountKind.BIND_RW, self.sandbox_state_dir
                ),
                "auth.json",
                files=("state.json",),
                dirs=("sessions",),
            ),
            mounts=(own_mount,),
            symlinks=((Path("/opt/agent/bin/hax"), Path("/home/user/.local/bin/hax")),),
        )

    def resolve(
        self,
        agents: dict[str, launcher.AgentSpec],
        *,
        launched_agent: str = "claude",
        launched_args: collections.abc.Sequence[str] = (),
        **profiles: str,
    ) -> dict[str, launcher.AgentSpec]:
        """Apply the auth profiles of agents, with only the given profiles selected."""
        env = {
            f"SANDBOX_AGENT_{name.upper()}_AUTH": profile
            for name, profile in profiles.items()
        }
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            return launcher.apply_auth_profiles(agents, launched_agent, launched_args)

    def fail_report(
        self,
        agents: dict[str, launcher.AgentSpec],
        *,
        launched_agent: str = "claude",
        launched_args: collections.abc.Sequence[str] = (),
        **profiles: str,
    ) -> str:
        """Apply the auth profiles of agents, returning what the aborted launch reported."""
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            self.resolve(
                agents,
                launched_agent=launched_agent,
                launched_args=launched_args,
                **profiles,
            )
        return stderr.getvalue()

    def with_credentials(
        self, spec: launcher.AgentSpec, src: Path
    ) -> launcher.AgentSpec:
        """Return spec with src mounted at the credentials path after its own mounts."""
        mount = launcher.Mount(src, launcher.MountKind.BIND_RW, self.sandbox_path)
        return dataclasses.replace(spec, mounts=(*spec.mounts, mount))

    def with_profile_file(self, spec: launcher.AgentSpec) -> launcher.AgentSpec:
        """Return spec keeping its config apart per auth profile."""
        mount = launcher.Mount(
            self.config, launcher.MountKind.BIND_RW, self.sandbox_config
        )
        return dataclasses.replace(spec, profile_files=(mount,))

    def with_account_mounts(
        self, spec: launcher.AgentSpec, credentials: Path, config: Path
    ) -> launcher.AgentSpec:
        """Return spec with credentials then config mounted after its own mounts."""
        mount = launcher.Mount(config, launcher.MountKind.BIND_RW, self.sandbox_config)
        with_credentials = self.with_credentials(spec, credentials)
        return dataclasses.replace(
            with_credentials, mounts=(*with_credentials.mounts, mount)
        )

    def assert_seeded(self, *files: Path) -> None:
        """Assert each of files holds an empty profile file only its owner can access."""
        for file in files:
            self.assertEqual(file.read_text(), "{}")
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)

    def test_credentials_of_known_agents(self) -> None:
        """Point every agent supporting auth profiles at its credentials file."""
        self.assertEqual(
            {name: spec.credentials for name, spec in launcher.AGENTS.items()},
            {
                "amp": None,
                "claude": launcher.Mount(
                    FAKE_CONFIG_HOME / "claude/.credentials.json",
                    launcher.MountKind.BIND_RW,
                    FAKE_HOME / ".claude/.credentials.json",
                ),
                "codex": launcher.LinkedCredentials(
                    launcher.Mount(
                        FAKE_CONFIG_HOME / "codex/auth.d",
                        launcher.MountKind.BIND_RW,
                        FAKE_HOME / ".codex/auth.d",
                    ),
                    "auth.json",
                ),
                "hax": launcher.LinkedCredentials(
                    launcher.Mount(
                        FIXTURE_ROOT / "state/hax",
                        launcher.MountKind.BIND_RW,
                        FAKE_HOME / ".local/state/hax",
                    ),
                    "auth.json",
                    files=("state.json",),
                    dirs=("sessions",),
                ),
                "pi": launcher.Mount(
                    FAKE_CONFIG_HOME / "pi/agent/auth.json",
                    launcher.MountKind.BIND_RW,
                    FAKE_HOME / ".pi/agent/auth.json",
                ),
            },
        )

    def test_tolerates_a_concurrent_first_launch(self) -> None:
        """Keep the credentials a launcher racing on the same new profile seeded first."""
        self.credentials.write_text('{"token": "default"}')
        self.profile.write_text('{"token": "pro"}')

        # the racing launcher wins between this one's absence check and its own create
        with unittest.mock.patch.object(Path, "exists", return_value=False):
            specs = self.resolve({"claude": self.spec}, claude="pro")

        self.assertEqual(
            specs, {"claude": self.with_credentials(self.spec, self.profile)}
        )
        self.assertEqual(self.profile.read_text(), '{"token": "pro"}')

    def test_publishes_complete_profile_file(self) -> None:
        """Publish a seeded file only once its content is written."""
        hardlink_to = Path.hardlink_to
        published: list[str] = []

        def link_and_read(path: Path, target: str) -> None:
            """Link path to target, then read it as a racing launcher would."""
            hardlink_to(path, target)
            published.append(path.read_text())

        with unittest.mock.patch.object(Path, "hardlink_to", link_and_read):
            launcher.seed_profile_file(self.config)

        self.assertEqual(published, ["{}"])

    def test_profile_files_of_known_agents(self) -> None:
        """Keep the account state of every agent holding one apart per auth profile."""
        self.assertEqual(
            {name: spec.profile_files for name, spec in launcher.AGENTS.items()},
            {
                "amp": (),
                "claude": (
                    launcher.Mount(
                        FAKE_CONFIG_HOME / "claude/.claude.json",
                        launcher.MountKind.BIND_RW,
                        FAKE_HOME / ".claude/.claude.json",
                    ),
                ),
                "codex": (),
                "hax": (),
                "pi": (),
            },
        )

    def test_mounts_default_account_files_without_selected_profile(self) -> None:
        """Mount the default credentials and account state when no profile is selected."""
        self.credentials.write_text('{"token": "default"}')
        self.config.write_text('{"account": "default"}')
        spec = self.with_profile_file(self.spec)

        specs = self.resolve({"claude": spec})

        self.assertEqual(
            specs,
            {"claude": self.with_account_mounts(spec, self.credentials, self.config)},
        )
        self.assertEqual(self.credentials.read_text(), '{"token": "default"}')
        self.assertEqual(self.config.read_text(), '{"account": "default"}')
        self.assertFalse(self.profile.exists())
        self.assertFalse(self.profile_config.exists())

    def test_seeds_missing_default_account_files_without_selected_profile(
        self,
    ) -> None:
        """Create the empty default credentials and account state of an agent never launched."""
        spec = self.with_profile_file(self.spec)

        specs = self.resolve({"claude": spec})

        self.assertEqual(
            specs,
            {"claude": self.with_account_mounts(spec, self.credentials, self.config)},
        )
        self.assert_seeded(self.credentials, self.config)

    def test_seeds_new_profile_beside_default_files(self) -> None:
        """Create empty account files for a new profile, never copying the default ones."""
        self.credentials.write_text('{"token": "default"}')
        self.config.write_text('{"account": "default"}')
        spec = self.with_profile_file(self.spec)

        specs = self.resolve({"claude": spec}, claude="pro")

        self.assertEqual(
            specs,
            {
                "claude": self.with_account_mounts(
                    spec, self.profile, self.profile_config
                )
            },
        )
        self.assert_seeded(self.profile, self.profile_config)
        self.assertEqual(self.credentials.read_text(), '{"token": "default"}')
        self.assertEqual(self.config.read_text(), '{"account": "default"}')

    def test_keeps_existing_profile_files(self) -> None:
        """Select the account files of an already used profile without modifying them."""
        self.credentials.write_text('{"token": "default"}')
        self.config.write_text('{"account": "default"}')
        self.profile.write_text('{"token": "pro"}')
        self.profile_config.write_text('{"account": "pro"}')
        spec = self.with_profile_file(self.spec)

        specs = self.resolve({"claude": spec}, claude="pro")

        self.assertEqual(
            specs,
            {
                "claude": self.with_account_mounts(
                    spec, self.profile, self.profile_config
                )
            },
        )
        self.assertEqual(self.profile.read_text(), '{"token": "pro"}')
        self.assertEqual(self.profile_config.read_text(), '{"account": "pro"}')

    def test_seeds_new_profile_without_default_files(self) -> None:
        """Create a new profile's empty account files, and the default account state they mount over."""
        spec = self.with_profile_file(self.spec)

        specs = self.resolve({"claude": spec}, claude="pro")

        self.assertEqual(
            specs,
            {
                "claude": self.with_account_mounts(
                    spec, self.profile, self.profile_config
                )
            },
        )
        self.assert_seeded(
            self.profile, self.profile_config, self.credentials, self.config
        )

    def test_creates_missing_config_dir(self) -> None:
        """Create the config directory of an agent that was never launched."""
        credentials = self.make_temp_dir() / "codex/auth.json"
        spec = launcher.AgentSpec(
            credentials=launcher.Mount(credentials, launcher.MountKind.BIND_RW)
        )

        self.resolve({"codex": spec}, codex="pro")

        self.assertEqual((credentials.parent / "auth-pro.json").read_text(), "{}")

    def test_switches_each_agent_separately(self) -> None:
        """Switch only the agents whose profile env var is set."""
        self.credentials.write_text('{"token": "default"}')
        other = self.make_temp_dir() / "auth.json"
        other.write_text('{"token": "pi"}')
        pi_spec = launcher.AgentSpec(
            credentials=launcher.Mount(other, launcher.MountKind.BIND_RW)
        )

        specs = self.resolve({"claude": self.spec, "pi": pi_spec}, pi="perso")

        profile_mount = launcher.Mount(
            other.parent / "auth-perso.json", launcher.MountKind.BIND_RW
        )
        self.assertEqual(
            specs,
            {
                "claude": self.with_credentials(self.spec, self.credentials),
                "pi": dataclasses.replace(pi_spec, mounts=(profile_mount,)),
            },
        )

    def test_rejects_agent_without_credentials(self) -> None:
        """Fail when a profile is selected for an agent that keeps no credentials file."""
        report = self.fail_report({"amp": launcher.AgentSpec()}, amp="pro")

        self.assertIn("does not support auth profiles", report)

    def test_login_commands_of_known_agents(self) -> None:
        """Name a login command for the agents that refuse to start on empty credentials."""
        self.assertEqual(
            {name: spec.login_args for name, spec in launcher.AGENTS.items()},
            {
                "amp": None,
                "claude": None,
                "codex": ("login",),
                "hax": None,
                "pi": None,
            },
        )

    def test_refuses_to_start_the_launched_agent_on_an_empty_profile(self) -> None:
        """Fail before starting an agent that would only reject the empty credentials."""
        spec = dataclasses.replace(self.spec, login_args=("login",))

        report = self.fail_report({"codex": spec}, launched_agent="codex", codex="pro")

        # a login command missing the selector would overwrite the default credentials
        self.assertIn("`SANDBOX_AGENT_CODEX_AUTH=pro codex login`", report)
        # the seeding launch is not the only one to fail, the profile stays unusable until the
        # login writes credentials
        self.assertEqual(
            self.fail_report({"codex": spec}, launched_agent="codex", codex="pro"),
            report,
        )

    def test_starts_the_login_filling_an_empty_profile(self) -> None:
        """Expose the empty credentials to the login command meant to write them."""
        spec = dataclasses.replace(self.spec, login_args=("login",))

        specs = self.resolve(
            {"codex": spec},
            launched_agent="codex",
            launched_args=("login",),
            codex="pro",
        )

        self.assertEqual(specs, {"codex": self.with_credentials(spec, self.profile)})

    def test_starts_a_login_carrying_its_own_arguments(self) -> None:
        """Recognize the login command whatever arguments follow it."""
        spec = dataclasses.replace(self.spec, login_args=("login",))

        specs = self.resolve(
            {"codex": spec},
            launched_agent="codex",
            launched_args=("login", "--api-key", "secret"),
            codex="pro",
        )

        self.assertEqual(specs, {"codex": self.with_credentials(spec, self.profile)})

    def test_refuses_to_start_on_the_empty_profile_of_another_agent(self) -> None:
        """Fail on an empty profile selected for an agent that is provisioned but not launched."""
        spec = dataclasses.replace(self.spec, login_args=("login",))

        report = self.fail_report({"codex": spec}, launched_agent="claude", codex="pro")

        self.assertIn("`SANDBOX_AGENT_CODEX_AUTH=pro codex login`", report)

    def test_starts_a_login_behind_the_wrapper_flags(self) -> None:
        """Recognize the login command behind the flags the PATH wrapper inserts."""
        spec = dataclasses.replace(self.spec, login_args=("login",))

        specs = self.resolve(
            {"codex": spec},
            launched_agent="codex",
            launched_args=("--dangerously-bypass-approvals-and-sandbox", "login"),
            codex="pro",
        )

        self.assertEqual(specs, {"codex": self.with_credentials(spec, self.profile)})

    def test_starts_a_login_between_wrapper_flags_and_its_own_arguments(self) -> None:
        """Recognize the login command surrounded by wrapper flags and its own arguments."""
        spec = dataclasses.replace(self.spec, login_args=("login",))

        specs = self.resolve(
            {"codex": spec},
            launched_agent="codex",
            launched_args=("--yolo", "login", "--api-key", "secret"),
            codex="pro",
        )

        self.assertEqual(specs, {"codex": self.with_credentials(spec, self.profile)})

    def test_refuses_to_start_on_a_command_resembling_the_login(self) -> None:
        """Fail when the launched command only looks like the login one."""
        spec = dataclasses.replace(self.spec, login_args=("login",))

        report = self.fail_report(
            {"codex": spec},
            launched_agent="codex",
            launched_args=("--yolo", "logout"),
            codex="pro",
        )

        self.assertIn("`SANDBOX_AGENT_CODEX_AUTH=pro codex login`", report)

    def test_starts_on_a_logged_in_profile_without_the_login(self) -> None:
        """Expose the profile credentials once they hold a login, whatever the launched command."""
        spec = dataclasses.replace(self.spec, login_args=("login",))
        self.profile.write_text('{"token": "pro"}')

        specs = self.resolve({"codex": spec}, launched_agent="codex", codex="pro")

        self.assertEqual(specs, {"codex": self.with_credentials(spec, self.profile)})

    def test_binds_linked_state_dir_without_profile(self) -> None:
        """Expose the state dir holding linked credentials at its own location by default."""
        state_mount = launcher.Mount(
            self.state_dir, launcher.MountKind.BIND_RW, self.sandbox_state_dir
        )

        self.assertEqual(
            self.resolve({"hax": self.linked_spec}),
            {
                "hax": dataclasses.replace(
                    self.linked_spec, mounts=(*self.linked_spec.mounts, state_mount)
                )
            },
        )

    def test_mounts_profile_entries_back_from_moved_state_dir(self) -> None:
        """Move the state dir aside, bind its dirs and link its files back on a tmpfs."""
        self.state_dir.mkdir()
        (self.state_dir / "auth.json").write_text('{"token": "default"}')
        moved = Path("/run/sandbox-coding-agent/hax-state")

        specs = self.resolve({"hax": self.linked_spec}, hax="work")

        self.assertEqual(
            specs,
            {
                "hax": dataclasses.replace(
                    self.linked_spec,
                    mounts=(
                        *self.linked_spec.mounts,
                        launcher.Mount(
                            self.state_dir, launcher.MountKind.BIND_RW, moved
                        ),
                        launcher.Mount(
                            self.sandbox_state_dir, launcher.MountKind.TMPFS
                        ),
                        launcher.Mount(
                            self.state_dir / "sessions",
                            launcher.MountKind.BIND_RW,
                            self.sandbox_state_dir / "sessions",
                        ),
                    ),
                    symlinks=(
                        *self.linked_spec.symlinks,
                        (
                            moved / "auth-work.json",
                            self.sandbox_state_dir / "auth.json",
                        ),
                        (moved / "state.json", self.sandbox_state_dir / "state.json"),
                    ),
                )
            },
        )
        self.assertEqual((self.state_dir / "auth-work.json").read_text(), "{}")
        self.assertEqual(
            (self.state_dir / "auth.json").read_text(), '{"token": "default"}'
        )

    def test_links_codex_profile_credentials_from_a_tmpfs(self) -> None:
        """Expose a codex profile's credentials through a link into the moved auth dir."""
        auth_dir = FAKE_CONFIG_HOME / "codex/auth.d"
        self.addCleanup(shutil.rmtree, auth_dir.parent, ignore_errors=True)
        sandbox_auth_dir = FAKE_HOME / ".codex/auth.d"
        moved = Path("/run/sandbox-coding-agent/codex-state")
        spec = launcher.AGENTS["codex"]

        specs = self.resolve(
            {"codex": spec},
            launched_agent="codex",
            launched_args=("login",),
            codex="pro",
        )

        self.assertEqual(
            specs,
            {
                "codex": dataclasses.replace(
                    spec,
                    mounts=(
                        *spec.mounts,
                        launcher.Mount(auth_dir, launcher.MountKind.BIND_RW, moved),
                        launcher.Mount(sandbox_auth_dir, launcher.MountKind.TMPFS),
                    ),
                    symlinks=(
                        *spec.symlinks,
                        (moved / "auth-pro.json", sandbox_auth_dir / "auth.json"),
                    ),
                )
            },
        )
        self.assertEqual((auth_dir / "auth-pro.json").read_text(), "{}")


class LinkCodexAuthTests(TempDirTestCase):
    """Tests of the host layout keeping codex's credentials in their own dir."""

    def setUp(self) -> None:
        """Place a codex home in a temporary directory, without creating it."""
        self.home = self.make_temp_dir() / "codex"
        self.auth_dir = self.home / "auth.d"
        self.link = self.home / "auth.json"

    def test_moves_credentials_into_a_new_auth_dir(self) -> None:
        """Move every credentials file into the auth dir, and link the default one back."""
        self.home.mkdir()
        self.link.write_text('{"token": "default"}')
        (self.home / "auth-pro.json").write_text('{"token": "pro"}')
        (self.home / "config.toml").write_text("")

        launcher.link_codex_auth(self.auth_dir)

        self.assertEqual(
            sorted(path.name for path in self.home.iterdir()),
            ["auth.d", "auth.json", "config.toml"],
        )
        self.assertEqual(
            sorted(path.name for path in self.auth_dir.iterdir()),
            ["auth-pro.json", "auth.json"],
        )
        self.assertEqual(self.link.readlink(), Path("auth.d/auth.json"))
        self.assertEqual(self.link.read_text(), '{"token": "default"}')
        self.assertEqual(
            (self.auth_dir / "auth-pro.json").read_text(), '{"token": "pro"}'
        )

    def test_lays_out_a_never_used_codex_home(self) -> None:
        """Create the auth dir and a link the first login writes through."""
        launcher.link_codex_auth(self.auth_dir)

        self.assertEqual(list(self.auth_dir.iterdir()), [])
        self.assertEqual(self.link.readlink(), Path("auth.d/auth.json"))

    def test_moves_no_link_into_a_new_auth_dir(self) -> None:
        """Leave in place the link a launch racing on the new auth dir created."""
        self.home.mkdir()
        self.link.symlink_to("auth.d/auth.json")

        launcher.link_codex_auth(self.auth_dir)

        self.assertEqual(list(self.auth_dir.iterdir()), [])
        self.assertEqual(self.link.readlink(), Path("auth.d/auth.json"))

    def test_recreates_the_link_a_logout_deleted(self) -> None:
        """Link the default credentials back once a logout unlinked them."""
        self.auth_dir.mkdir(parents=True)
        (self.auth_dir / "auth.json").write_text('{"token": "default"}')

        launcher.link_codex_auth(self.auth_dir)

        self.assertEqual(self.link.readlink(), Path("auth.d/auth.json"))
        self.assertEqual(self.link.read_text(), '{"token": "default"}')

    def test_keeps_an_existing_link(self) -> None:
        """Leave the layout of an earlier launch untouched."""
        launcher.link_codex_auth(self.auth_dir)
        link_inode = self.link.lstat().st_ino

        launcher.link_codex_auth(self.auth_dir)

        self.assertEqual(self.link.lstat().st_ino, link_inode)
        self.assertEqual(self.link.readlink(), Path("auth.d/auth.json"))

    def test_pin_failures(self) -> None:
        """Report the first failed mount operation with its errno and link path."""
        for tree, error, move_calls in ((-1, errno.ENOENT, 0), (3, errno.EPERM, 1)):
            with (
                self.subTest(tree=tree),
                unittest.mock.patch.object(os, "unshare"),
                unittest.mock.patch.object(launcher, "ctypes") as ffi,
            ):
                libc = ffi.CDLL.return_value
                libc.open_tree.return_value = tree
                libc.move_mount.return_value = -1
                ffi.get_errno.return_value = error

                with self.assertRaises(OSError) as caught:
                    launcher.pin_link(self.link)

                ffi.CDLL.assert_called_once_with(None, use_errno=True)
                self.assertEqual(libc.move_mount.call_count, move_calls)
                self.assertEqual(caught.exception.errno, error)
                self.assertEqual(caught.exception.filename, str(self.link))

    def test_refuses_regular_credentials_beside_the_auth_dir(self) -> None:
        """Fail on default credentials a login wrote in place of the link."""
        self.auth_dir.mkdir(parents=True)
        self.link.write_text('{"token": "other"}')

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            launcher.link_codex_auth(self.auth_dir)

        self.assertIn(str(self.link), stderr.getvalue())
        self.assertEqual(self.link.read_text(), '{"token": "other"}')

    def test_refuses_a_link_to_other_credentials(self) -> None:
        """Fail on default credentials linked to another account's file."""
        self.auth_dir.mkdir(parents=True)
        self.link.symlink_to("auth.d/auth-pro.json")

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            launcher.link_codex_auth(self.auth_dir)

        self.assertIn(str(self.link), stderr.getvalue())
        self.assertEqual(self.link.readlink(), Path("auth.d/auth-pro.json"))


class MemfdDataTests(unittest.TestCase):
    """Tests of memfd creation."""

    def test_round_trips_data_from_start(self) -> None:
        """Read back the written data from offset zero."""
        fd = launcher.memfd_data(b"payload")
        self.addCleanup(os.close, fd)

        self.assertEqual(os.read(fd, 1024), b"payload")


class GenPasswdTests(unittest.TestCase):
    """Tests of /etc/passwd generation."""

    def test_current_user_entry_forces_bash(self) -> None:
        """Emit the current user first with the shell forced to bash."""
        entry = pwd.getpwuid(os.getuid())
        expected = ":".join(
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

        lines = launcher.gen_passwd([]).decode().splitlines()

        self.assertEqual(lines[0], expected)

    def test_lists_only_current_and_group_users(self) -> None:
        """Emit only the current user plus the users named after copied groups."""
        expected_names = [pwd.getpwuid(os.getuid()).pw_name]
        for name in launcher.GROUPS:
            with contextlib.suppress(KeyError):
                expected_names.append(pwd.getpwnam(name).pw_name)

        lines = launcher.gen_passwd(launcher.GROUPS).decode().splitlines()

        self.assertEqual([line.split(":")[0] for line in lines], expected_names)


class GenGroupTests(unittest.TestCase):
    """Tests of /etc/group generation."""

    def test_current_group_entry(self) -> None:
        """Emit the current primary group first with its members."""
        entry = grp.getgrgid(os.getgid())
        expected = ":".join(
            [
                entry.gr_name,
                entry.gr_passwd or "",
                str(entry.gr_gid),
                ",".join(entry.gr_mem),
            ]
        )

        lines = launcher.gen_group([]).decode().splitlines()

        self.assertEqual(lines[0], expected)

    def test_lists_only_current_and_copied_groups(self) -> None:
        """Emit only the primary group plus the groups copied from the host."""
        expected_names = [grp.getgrgid(os.getgid()).gr_name]
        for name in launcher.GROUPS:
            with contextlib.suppress(KeyError):
                expected_names.append(grp.getgrnam(name).gr_name)

        lines = launcher.gen_group(launcher.GROUPS).decode().splitlines()

        self.assertEqual([line.split(":")[0] for line in lines], expected_names)


class GenGlobalAgentsMdTests(unittest.TestCase):
    """Tests of the generation of the agent's global instructions file."""

    def setUp(self) -> None:
        """Ensure the base and per-agent AGENTS.md locations exist and start absent."""
        self.base_path = FAKE_CONFIG_HOME / "agents/AGENTS.md"
        self.agent_path = FAKE_CONFIG_HOME / "agents/AGENTS.claude.md"
        for path in (self.base_path, self.agent_path):
            path.parent.mkdir(parents=True, exist_ok=True)
            self.addCleanup(path.unlink, missing_ok=True)
            path.unlink(missing_ok=True)

    def render(self, agent: str = "claude", **facts: object) -> str:
        """Generate the instructions file content, overriding the given sandbox facts only."""
        return launcher.gen_global_agents_md(
            agent, dataclasses.replace(EMPTY_SANDBOX_FACTS, **facts)
        ).decode()

    def test_appends_section_to_base_file(self) -> None:
        """Append the sandbox section after the user's base instructions."""
        self.base_path.write_text("# my base\n")

        content = self.render()

        self.assertTrue(content.startswith("# my base\n\n## Sandbox environment\n"))

    def test_without_base_file(self) -> None:
        """Emit only the sandbox section when the base file is missing."""
        content = self.render()

        self.assertTrue(content.startswith("## Sandbox environment\n"))
        self.assertTrue(content.endswith("\n"))

    def test_launcher_copy_sentence(self) -> None:
        """Name the launcher's host path and the sandbox path of its copy."""
        content = self.render()

        self.assertIn(f"set up by the `{SCRIPT_PATH}` script on the host", content)
        self.assertIn(
            "`/run/sandbox-coding-agent/launcher` is a read-only copy", content
        )

    def test_forwarded_ports_range(self) -> None:
        """Name the range of sandbox ports reachable from host loopback."""
        self.assertIn("on a port in 18000-18099 ", self.render())

    def test_agent_file_between_base_and_section(self) -> None:
        """Insert the per-agent file after the base instructions, before the sandbox section."""
        self.base_path.write_text("# my base\n")
        self.agent_path.write_text("# claude only\n")

        content = self.render()

        self.assertTrue(
            content.startswith("# my base\n\n# claude only\n\n## Sandbox environment\n")
        )

    def test_agent_file_without_base_file(self) -> None:
        """Emit the per-agent file before the sandbox section when the base is missing."""
        self.agent_path.write_text("# claude only\n")

        content = self.render()

        self.assertTrue(content.startswith("# claude only\n\n## Sandbox environment\n"))

    def test_agent_file_of_another_agent_ignored(self) -> None:
        """Read the per-agent file of the rendered agent only."""
        self.agent_path.write_text("# claude only\n")

        content = self.render(agent="codex")

        self.assertNotIn("claude only", content)

    def test_filesystem_bullet_lists_mounts_by_kind(self) -> None:
        """List directory mounts grouped by kind, in display order."""
        dir_mounts: dict[object, list[Path]] = {
            launcher.MountKind.BIND_RW: [Path("/work")],
            launcher.MountKind.TMPFS: [Path("/tmp"), Path("/run")],
        }

        content = self.render(dir_mounts=dir_mounts)

        tmpfs_pos = content.index("tmpfs filesystems")
        bind_rw_pos = content.index("normal bind mounts")
        self.assertLess(tmpfs_pos, bind_rw_pos)
        self.assertIn("`/tmp`, `/run`", content)
        self.assertIn("`/work`", content)
        self.assertNotIn("overlayfs", content)
        self.assertNotIn("read-only bind mounts", content)

    def test_exchange_dir_bullet(self) -> None:
        """Mention the exchange directory only when one exists."""
        with_bullet = self.render(exchange_dir=Path("/run/user/1000/exchange"))
        without_bullet = self.render()

        self.assertIn("place them under `/run/user/1000/exchange`", with_bullet)
        self.assertNotIn("plan files", with_bullet)
        self.assertNotIn('"exchange" directory', without_bullet)

    def test_review_dir_bullet(self) -> None:
        """Mention the review directory only when one exists."""
        with_bullet = self.render(review_dir=Path("/home/x/.local/state/reviews/proj"))
        without_bullet = self.render()

        self.assertIn("`/home/x/.local/state/reviews/proj`", with_bullet)
        self.assertIn('"review" directory', with_bullet)
        self.assertNotIn('"review" directory', without_bullet)

    def test_handoff_dir_bullet(self) -> None:
        """Mention the handoff directory only when one exists."""
        with_bullet = self.render(
            handoff_dir=Path("/home/x/.local/state/agents/handoff/proj")
        )
        without_bullet = self.render()

        self.assertIn("`/home/x/.local/state/agents/handoff/proj`", with_bullet)
        self.assertIn('"handoff" directory', with_bullet)
        self.assertNotIn('"handoff" directory', without_bullet)

    def test_memory_caps_bullet(self) -> None:
        """State the sandbox memory caps in GiB."""
        caps = launcher.MemoryCaps(ram=63 * BYTES_PER_GIB // 2, swap=37 * BYTES_PER_GIB)

        content = self.render(memory_caps=caps)

        self.assertIn(
            "- Sandbox memory is capped at 31.5 GiB of RAM and 37.0 GiB of swap,",
            content,
        )

    def test_shared_dir_bullets_order(self) -> None:
        """List the handoff directory first, then the review one, then the exchange one."""
        content = self.render(
            exchange_dir=Path("/run/user/1000/exchange"),
            review_dir=Path("/home/x/.local/state/agents/reviews/proj"),
            handoff_dir=Path("/home/x/.local/state/agents/handoff/proj"),
        )

        self.assertLess(
            content.index('"handoff" directory'), content.index("Code reviews")
        )
        self.assertLess(
            content.index("Code reviews"), content.index('"exchange" directory')
        )

    def test_unjaild_bullet(self) -> None:
        """Mention xdg-open only when the unjail tools are available."""
        with_bullet = self.render(has_unjaild=True)
        without_bullet = self.render()

        self.assertIn("`xdg-open` is available", with_bullet)
        self.assertNotIn("`xdg-open` is available", without_bullet)

    def test_proxy_bullet(self) -> None:
        """Mention gh only when the auth proxy is running."""
        with_bullet = self.render(has_proxy=True)
        without_bullet = self.render()

        self.assertIn("`gh` is available and authenticated", with_bullet)
        self.assertNotIn("`gh`", without_bullet)

    def test_jj_wrapper_bullet(self) -> None:
        """Mention the jj wrapper and the real binary only inside a jj workspace."""
        with_bullet = self.render(jj_bin="/opt/bin/jj")
        without_bullet = self.render()

        self.assertIn(f"`{launcher.SANDBOX_BIN_DIR / 'jj'}`", with_bullet)
        self.assertIn("`/opt/bin/jj`", with_bullet)
        self.assertNotIn("wrapper adding `--ignore-working-copy`", without_bullet)


class ResolveExtraAgentsTests(TempDirTestCase):
    """Tests of the always-provisioned agents added beside the launched one."""

    @contextlib.contextmanager
    def agents(
        self, provision_always: tuple[Path, ...]
    ) -> collections.abc.Generator[None]:
        """Replace the agent table with a claude and a pi provisioned from the given paths."""
        table = {
            "claude": launcher.AgentSpec(agents_md=Path("/claude/CLAUDE.md")),
            "pi": launcher.AgentSpec(
                agents_md=Path("/pi/AGENTS.md"), provision_always=provision_always
            ),
        }
        with unittest.mock.patch.object(launcher, "AGENTS", table):
            yield

    def test_includes_installed_extra(self) -> None:
        """Map an installed extra agent to its resolved binary."""
        pi_bin = self.make_executable(self.make_temp_dir() / "pi")
        with self.agents((pi_bin,)):
            self.assertEqual(launcher.resolve_extra_agents("claude"), {"pi": pi_bin})

    def test_prefers_earliest_installed_binary(self) -> None:
        """Resolve an extra agent to the first of its executable binaries."""
        base = self.make_temp_dir()
        first = self.make_executable(base / "first")
        second = self.make_executable(base / "second")
        with self.agents((first, second)):
            self.assertEqual(launcher.resolve_extra_agents("claude"), {"pi": first})

    def test_skips_non_executable_binary(self) -> None:
        """Skip a binary that exists but is not executable."""
        base = self.make_temp_dir()
        plain = base / "plain"
        plain.write_text("")
        pi_bin = self.make_executable(base / "pi")
        with self.agents((plain, pi_bin)):
            self.assertEqual(launcher.resolve_extra_agents("claude"), {"pi": pi_bin})

    def test_excludes_uninstalled_extra(self) -> None:
        """Drop an extra agent whose binary is absent."""
        base = self.make_temp_dir()
        with self.agents((base / "pi",)):
            self.assertEqual(launcher.resolve_extra_agents("claude"), {})

    def test_excludes_agent_never_provisioned_beside_others(self) -> None:
        """Drop an agent with no always-provisioned binary path."""
        pi_bin = self.make_executable(self.make_temp_dir() / "pi")
        with self.agents((pi_bin,)):
            self.assertEqual(launcher.resolve_extra_agents("pi"), {})

    def test_excludes_entry_agent(self) -> None:
        """Skip the launched agent even when it is an always-provisioned one."""
        pi_bin = self.make_executable(self.make_temp_dir() / "pi")
        with self.agents((pi_bin,)):
            self.assertNotIn("pi", launcher.resolve_extra_agents("pi"))

    def test_provisions_every_installed_extra(self) -> None:
        """Provision every installed always-provisioned agent beside the launched one."""
        installed = {"hax": Path("/usr/bin/hax"), "pi": Path("/usr/bin/pi")}
        with unittest.mock.patch.object(
            launcher.os, "access", lambda path, _mode: path in installed.values()
        ):
            self.assertEqual(launcher.resolve_extra_agents("claude"), installed)


class AgentFilesTests(unittest.TestCase):
    """Tests of the per-agent generated config files."""

    def test_codex_config_trusts_the_launch_directory(self) -> None:
        """Trust the launch directory through codex's read-only system config layer."""
        files = launcher.AGENTS["codex"].files
        content = files[Path("/etc/codex/config.toml")].data.decode()

        self.assertEqual(
            content,
            f'[projects."{IMPORT_CWD}"]\ntrust_level = "trusted"\n',
        )


class ClaudeMemoryEnvTests(TempDirTestCase):
    """Tests of the Claude memory override keyed on the jj store holder."""

    @unittest.skipUnless(launcher.JJ_BIN is not None, "jj is not installed")
    def test_override_keyed_on_store_holder(self) -> None:
        """Point a secondary workspace's memory dir at the store holder's project slug."""
        base = self.make_temp_dir()
        repo = self.make_jj_repo(base / "default")
        workspace = self.add_jj_workspace(repo, base / "workspace")

        module = load_launcher(cwd=workspace)

        slug = launcher.claude_project_slug(repo)
        self.assertEqual(
            module.AGENTS["claude"].env[CLAUDE_MEMORY_OVERRIDE],
            str(FAKE_HOME / ".claude/projects" / slug / "memory"),
        )


class LauncherCopyFileTests(unittest.TestCase):
    """Tests of the provisioning of the launcher's read-only copy."""

    def test_copies_launcher_content(self) -> None:
        """Provision a copy of the launcher script's own content."""
        file = launcher.FILES[Path("/run/sandbox-coding-agent/launcher")]

        self.assertEqual(file.data, SCRIPT_PATH.read_bytes())


class JjWrapperFileTests(TempDirTestCase):
    """Tests of the provisioning of the read-only jj wrapper."""

    def test_absent_outside_jj_repo(self) -> None:
        """Provision no jj wrapper when the launch directory is outside a jj repository."""
        self.assertNotIn(launcher.SANDBOX_BIN_DIR / "jj", launcher.FILES)

    @unittest.skipUnless(launcher.JJ_BIN is not None, "jj is not installed")
    def test_provisioned_inside_jj_repo(self) -> None:
        """Provision the jj wrapper when the launch directory is inside a jj repository."""
        repo = self.make_jj_repo(self.make_temp_dir() / "repo")

        module = load_launcher(cwd=repo)

        self.assertIn(module.SANDBOX_BIN_DIR / "jj", module.FILES)

    def test_invokes_real_jj_with_ignore_working_copy(self) -> None:
        """Inject the read-only flag while preserving arguments for the next jj on PATH."""
        base = self.make_temp_dir()
        wrapper_dir = base / "wrapper"
        real_dir = base / "real"
        wrapper_dir.mkdir()
        real_dir.mkdir()
        wrapper = wrapper_dir / "jj"
        wrapper.write_bytes(launcher.JJ_WRAPPER.data)
        wrapper.chmod(0o755)
        real = real_dir / "jj"
        real.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        real.chmod(0o755)

        result = subprocess.run(
            [wrapper, "log", "-r", "@"],
            env={
                "PATH": os.pathsep.join((str(wrapper_dir), str(real_dir), os.defpath))
            },
            capture_output=True,
            text=True,
            check=True,
        )

        self.assertEqual(
            result.stdout.splitlines(), ["--ignore-working-copy", "log", "-r", "@"]
        )


class ProxyTests(unittest.TestCase):
    """Tests of the detection of the auth-injecting proxy."""

    def test_inactive_without_ca_bundle(self) -> None:
        """Detect no proxy when the CA bundle file is absent."""
        self.assertFalse(launcher.PROXY_ACTIVE)
        self.assertEqual(launcher.PROXY_MOUNTS, [])
        self.assertEqual(launcher.PROXY_ENV, {})

    def make_proxy_ca_bundle(self) -> Path:
        """Create the CA bundle agent-proxy publishes while it runs, removed when the test ends."""
        bundle = Path(launcher.PROXY_CA_BUNDLE)
        bundle.parent.mkdir(parents=True, exist_ok=True)
        bundle.write_text("FAKE CA")
        self.addCleanup(bundle.unlink)
        return bundle

    def test_mount_and_env_with_ca_bundle(self) -> None:
        """Expose the CA bundle and route HTTP, HTTPS and gh through the proxy when it runs, leaving the host's proxies to it."""
        bundle = self.make_proxy_ca_bundle()

        module = load_launcher(
            {
                "https_proxy": "http://127.0.0.1:8080",
                "http_proxy": "http://192.0.2.3:8080",
                "no_proxy": "internal.test",
                "SSL_CERT_FILE": "/etc/host-ca.crt",
            }
        )

        self.assertEqual(
            module.PROXY_MOUNTS,
            [module.Mount(bundle, module.MountKind.BIND_RO)],
        )
        self.assertEqual(
            module.PROXY_ENV,
            {
                "GH_TOKEN": "agent-proxy-placeholder",
                "http_proxy": "http://127.0.0.1:8085",
                "HTTPS_PROXY": "http://127.0.0.1:8085",
                "NO_PROXY": "127.0.0.1,localhost,0.0.0.0,::1,::",
                "SSL_CERT_FILE": str(bundle),
            },
        )
        self.assertEqual(
            module.PASTA_ARGS[module.PASTA_ARGS.index("-T") + 1], "53,8085"
        )

    def test_host_ca_bundle_trusted_without_proxy_ca_bundle(self) -> None:
        """Expose the CA bundle the host's SSL_CERT_FILE names when agent-proxy does not run."""
        module = load_launcher({"SSL_CERT_FILE": "/etc/host-ca.crt"})

        self.assertEqual(
            module.PROXY_MOUNTS,
            [module.Mount(Path("/etc/host-ca.crt"), module.MountKind.BIND_RO)],
        )
        self.assertEqual(module.PROXY_ENV, {"SSL_CERT_FILE": "/etc/host-ca.crt"})

    def test_host_proxies_forwarded_without_ca_bundle(self) -> None:
        """Send sandbox traffic through the host's HTTP and HTTPS proxies when agent-proxy does not run, keeping loopback off them."""
        module = load_launcher(
            {
                "https_proxy": "http://192.0.2.2:8080",
                "HTTP_PROXY": "http://192.0.2.3:8080",
                "no_proxy": "internal.test",
                "ftp_proxy": "http://192.0.2.4:8080",
            }
        )

        self.assertEqual(
            module.PROXY_ENV,
            {
                "https_proxy": "http://192.0.2.2:8080",
                "http_proxy": "http://192.0.2.3:8080",
                "no_proxy": "internal.test,127.0.0.1,localhost,0.0.0.0,::1,::",
            },
        )

    def test_host_no_proxy_defaults_to_loopback(self) -> None:
        """Keep loopback off the host's proxy when the host exempts no host."""
        self.assertEqual(
            launcher.host_proxy_env({"https": "http://192.0.2.2:8080"}),
            {
                "https_proxy": "http://192.0.2.2:8080",
                "no_proxy": "127.0.0.1,localhost,0.0.0.0,::1,::",
            },
        )

    def test_host_proxies_bypassed_for_every_host(self) -> None:
        """Set no proxy variable when the host exempts every host, without resolving its proxies."""
        self.assertEqual(
            launcher.host_proxy_env({"https": "http://proxy.invalid:8080", "no": "*"}),
            {},
        )

    def test_no_host_proxy(self) -> None:
        """Set no proxy variable when the host has no HTTP or HTTPS proxy."""
        self.assertEqual(launcher.host_proxy_env({"no": "internal.test"}), {})

    def test_loopback_no_proxy_unbracketed(self) -> None:
        """List loopback IPv6 addresses in no_proxy without brackets."""
        self.assertEqual(
            [
                entry
                for entry in launcher.LOOPBACK_NO_PROXY.split(",")
                if entry.startswith("[")
            ],
            [],
        )

    def test_host_proxy_on_loopback_refused(self) -> None:
        """Exit when a host proxy is on host loopback, which the sandbox does not reach."""
        for url in (
            "http://127.0.0.1:8080",
            "http://localhost:8080",
            "http://[::1]:8080",
            "http://0.0.0.0:8080",
        ):
            stderr = io.StringIO()
            with (
                self.subTest(url=url),
                self.assertRaises(SystemExit) as ctx,
                contextlib.redirect_stderr(stderr),
            ):
                launcher.host_proxy_env({"http": "http://192.0.2.2:8080", "https": url})
            self.assertEqual(ctx.exception.code, 1)
            self.assertEqual(
                stderr.getvalue(),
                "sandbox-coding-agent: Sandbox cannot reach host loopback proxy (https_proxy)\n",
            )


class NetworkTests(unittest.TestCase):
    """Tests of the sandbox network namespace setup."""

    def test_pasta_reaches_only_dns_on_host_loopback(self) -> None:
        """Cut the sandbox off from host loopback but its DNS port, and forward sandbox servers on dedicated ports back to it."""
        expected = (
            "pasta --config-net --quiet -t 127.0.0.1/~1-17999,~18100-65535,auto --host-lo-to-ns-lo "
            "-u none -T 53 -U 53 --no-map-gw --dns none"
        )
        self.assertEqual(launcher.PASTA_ARGS, expected.split())


class MemoryCapsTests(unittest.TestCase):
    """Tests of the sandbox memory caps derived from host memory."""

    def test_caps(self) -> None:
        """Cap RAM at half of host RAM, with a floor of 8 GiB or all of host RAM, whichever is lower, and swap at half of host swap."""
        # (MemTotal, SwapTotal) in GiB: (RAM cap, swap cap) in GiB
        cases = {
            (4, 0): (4, 0),
            (12, 2): (8, 1),
            (16, 16): (8, 8),
            (62, 74): (31, 37),
        }
        for (ram, swap), (ram_cap, swap_cap) in cases.items():
            meminfo = (
                f"MemTotal:       {ram * 1024**2} kB\n"
                "MemFree:        1024 kB\n"
                "HugePages_Total:       0\n"
                f"SwapTotal:      {swap * 1024**2} kB\n"
            )
            with self.subTest(ram=ram, swap=swap):
                self.assertEqual(
                    launcher.memory_caps(meminfo),
                    launcher.MemoryCaps(
                        ram=ram_cap * BYTES_PER_GIB, swap=swap_cap * BYTES_PER_GIB
                    ),
                )


class ScopedCommandTests(unittest.TestCase):
    """Tests of the command starting bwrap in a transient systemd scope."""

    def test_command(self) -> None:
        """Run bwrap in a background user scope holding the memory caps, its arguments passed verbatim."""
        caps = launcher.MemoryCaps(ram=8 * BYTES_PER_GIB, swap=4 * BYTES_PER_GIB)

        command = launcher.scoped_command(
            ["/usr/bin/bwrap", "--setenv", "A", "$B", "--", "claude"], caps
        )

        self.assertEqual(
            command,
            [
                "systemd-run",
                "--user",
                "--scope",
                "--quiet",
                "--collect",
                "--slice=background.slice",
                "--expand-environment=no",
                f"--description=claude sandbox in {launcher.CWD}",
                f"--property=MemoryMax={8 * BYTES_PER_GIB}",
                f"--property=MemorySwapMax={4 * BYTES_PER_GIB}",
                "--property=OOMPolicy=continue",
                "--",
                "/usr/bin/bwrap",
                "--setenv",
                "A",
                "$B",
                "--",
                "claude",
            ],
        )


class ToolPathsTests(TempDirTestCase):
    """Tests of the resolution of the host tools to expose."""

    def paths_for(self, tools: list[str], path: Path) -> list[object]:
        """Resolve the given tool names against a single PATH dir."""
        with (
            unittest.mock.patch.object(launcher, "HOME_TOOLS", tools),
            unittest.mock.patch.dict(os.environ, {"PATH": str(path)}),
        ):
            return launcher.tool_paths()

    def test_resolves_tool_on_path(self) -> None:
        """Resolve a tool named on PATH to its own path."""
        base = self.make_temp_dir()
        tool = self.make_executable(base / "mytool")

        self.assertEqual(self.paths_for(["mytool"], base), [tool])

    def test_accepts_absolute_tool_path(self) -> None:
        """Accept a tool given as an absolute path, as EDITOR may be."""
        base = self.make_temp_dir()
        tool = self.make_executable(base / "mytool")

        self.assertEqual(self.paths_for([str(tool)], self.make_temp_dir()), [tool])

    def test_skips_missing_tool(self) -> None:
        """Skip a tool that is not installed."""
        self.assertEqual(self.paths_for(["mytool"], self.make_temp_dir()), [])


class AlreadyExposedTests(unittest.TestCase):
    """Tests of the host paths the sandbox layout shows without a mount of their own."""

    def test_under_a_single_mount(self) -> None:
        """Classify a path under one enclosing mount by its source and kind."""
        cases = (
            (launcher.MountKind.BIND_RO, None, True),
            (launcher.MountKind.BIND_RW, None, True),
            (launcher.MountKind.OVERLAYFS, None, True),
            (launcher.MountKind.TMPFS, None, False),
            (launcher.MountKind.BIND_RO, Path("/elsewhere"), False),
        )
        for kind, dst, exposed in cases:
            mount = launcher.Mount(Path("/source"), kind, dst)
            with self.subTest(kind=kind, dst=dst):
                self.assertEqual(
                    launcher.already_exposed(mount.target / "tool", [mount]), exposed
                )

    def test_without_an_enclosing_mount(self) -> None:
        """Expose nothing when no mount covers the path."""
        mounts = [launcher.Mount(Path("/usr"), launcher.MountKind.BIND_RO)]

        self.assertFalse(launcher.already_exposed(Path("/opt/tool"), mounts))

    def test_deepest_mount_decides(self) -> None:
        """Follow the deepest mount, the one bwrap leaves visible at the path."""
        mounts = [
            launcher.Mount(Path("/usr"), launcher.MountKind.BIND_RO),
            launcher.Mount(Path("/usr/local"), launcher.MountKind.TMPFS),
        ]

        self.assertFalse(launcher.already_exposed(Path("/usr/local/bin/tool"), mounts))

    def test_last_of_equally_deep_mounts_decides(self) -> None:
        """Follow the last of two mounts on the same target, the one bwrap applies last."""
        mounts = [
            launcher.Mount(Path("/tmp"), launcher.MountKind.TMPFS),
            launcher.Mount(Path("/tmp"), launcher.MountKind.BIND_RW),
        ]

        self.assertTrue(launcher.already_exposed(Path("/tmp/tool"), mounts))


class SandboxDestTests(TempDirTestCase):
    """Tests of the translation of host paths through the symlinks the sandbox creates."""

    def test_translates_a_path_under_a_link(self) -> None:
        """Translate a path under a sandbox link to the path it resolves to."""
        with unittest.mock.patch.object(
            launcher, "SYMLINKS", {Path("/usr/bin"): Path("/bin")}
        ):
            self.assertEqual(
                launcher.sandbox_dest(Path("/bin/vi")), Path("/usr/bin/vi")
            )

    def test_leaves_an_unlinked_path_alone(self) -> None:
        """Translate nothing for a path no sandbox link covers."""
        with unittest.mock.patch.object(
            launcher, "SYMLINKS", {Path("/usr/bin"): Path("/bin")}
        ):
            self.assertIsNone(launcher.sandbox_dest(Path("/opt/vi")))

    def test_ignores_a_link_the_sandbox_skips(self) -> None:
        """Translate nothing through a link the launcher drops for a missing target."""
        missing = self.make_temp_dir() / "absent"
        with unittest.mock.patch.object(launcher, "SYMLINKS", {missing: Path("/bin")}):
            self.assertIsNone(launcher.sandbox_dest(Path("/bin/vi")))


class BinaryMountTests(TempDirTestCase):
    """Tests of the binds making host binaries reachable in the sandbox."""

    def layout_of(self, *directories: Path) -> list[object]:
        """Return a layout exposing each directory at its own path."""
        return [
            launcher.Mount(directory, launcher.MountKind.BIND_RW)
            for directory in directories
        ]

    def test_binds_a_binary_the_layout_hides(self) -> None:
        """Bind a binary at its own path when no mount shows it."""
        binary = self.make_executable(self.make_temp_dir() / "tool")

        self.assertEqual(
            launcher.binary_mount(binary, []),
            launcher.Mount(binary, launcher.MountKind.BIND_RO),
        )

    def test_skips_a_binary_the_layout_shows(self) -> None:
        """Bind nothing for a plain binary a mount already shows."""
        shown = self.make_temp_dir()
        binary = self.make_executable(shown / "tool")

        self.assertIsNone(launcher.binary_mount(binary, self.layout_of(shown)))

    def test_binds_the_relative_target_of_a_shown_link(self) -> None:
        """Bind the unexposed target of a shown relative symlink."""
        shown, hidden = self.make_temp_dir(), self.make_temp_dir()
        target = self.make_executable(hidden / "real")
        link = shown / "tool"
        link.symlink_to(os.path.relpath(target, link.parent))

        self.assertEqual(
            launcher.binary_mount(link, self.layout_of(shown)),
            launcher.Mount(target, launcher.MountKind.BIND_RO),
        )

    def test_binds_a_hidden_link_of_a_shown_chain(self) -> None:
        """Bind the first hidden link of a chain, even when its own target is shown."""
        shown, hidden = self.make_temp_dir(), self.make_temp_dir()
        target = self.make_executable(shown / "real")
        middle = hidden / "middle"
        middle.symlink_to(target)
        link = shown / "tool"
        link.symlink_to(middle)

        self.assertEqual(
            launcher.binary_mount(link, self.layout_of(shown)),
            launcher.Mount(middle, launcher.MountKind.BIND_RO),
        )

    def test_skips_a_link_resolving_inside_the_sandbox(self) -> None:
        """Bind nothing for a shown symlink whose target the layout shows too."""
        shown = self.make_temp_dir()
        target = self.make_executable(shown / "real")
        link = shown / "tool"
        link.symlink_to(target)

        self.assertIsNone(launcher.binary_mount(link, self.layout_of(shown)))

    def test_binds_a_binary_behind_a_shown_directory_link(self) -> None:
        """Bind the resolved binary when a shown directory link hides it."""
        shown, hidden = self.make_temp_dir(), self.make_temp_dir()
        binary = self.make_executable(hidden / "tool")
        (shown / "bin").symlink_to(hidden)

        self.assertEqual(
            launcher.binary_mount(shown / "bin/tool", self.layout_of(shown)),
            launcher.Mount(binary, launcher.MountKind.BIND_RO),
        )

    def test_skips_a_binary_shown_through_a_sandbox_link(self) -> None:
        """Bind nothing for a binary a sandbox link redirects to the same file."""
        shown = self.make_temp_dir()
        alias = self.make_temp_dir()
        self.make_executable(shown / "tool")
        (alias / "tool").symlink_to(shown / "tool")

        with unittest.mock.patch.object(launcher, "SYMLINKS", {shown: alias}):
            self.assertIsNone(
                launcher.binary_mount(alias / "tool", self.layout_of(shown))
            )

    def test_binds_a_binary_a_sandbox_link_redirects_elsewhere(self) -> None:
        """Bind at the translated path when the sandbox link leads to another file."""
        shown = self.make_temp_dir()
        alias = self.make_temp_dir()
        self.make_executable(shown / "tool")
        binary = self.make_executable(alias / "tool")

        with unittest.mock.patch.object(launcher, "SYMLINKS", {shown: alias}):
            self.assertEqual(
                launcher.binary_mount(binary, self.layout_of(shown)),
                launcher.Mount(binary, launcher.MountKind.BIND_RO, shown / "tool"),
            )

    def test_translates_a_link_target_through_a_sandbox_link(self) -> None:
        """Translate every target reached while following a shown link."""
        shown, target = self.make_temp_dir(), self.make_temp_dir()
        alias = self.make_temp_dir()
        self.make_executable(target / "tool")
        binary = self.make_executable(alias / "tool")
        wrapper = shown / "wrapper"
        wrapper.symlink_to(binary)

        with unittest.mock.patch.object(launcher, "SYMLINKS", {target: alias}):
            self.assertEqual(
                launcher.binary_mount(wrapper, self.layout_of(shown, target)),
                launcher.Mount(binary, launcher.MountKind.BIND_RO, target / "tool"),
            )

    def test_gives_up_on_a_cycle_of_links(self) -> None:
        """Bind nothing for shown links pointing at each other."""
        shown = self.make_temp_dir()
        (shown / "a").symlink_to(shown / "b")
        (shown / "b").symlink_to(shown / "a")

        self.assertIsNone(launcher.binary_mount(shown / "a", self.layout_of(shown)))


class CargoTargetMountsTests(TempDirTestCase):
    """Tests of the cargo target directory overlay."""

    def mounts_for(self, cwd: Path) -> list[object]:
        """Resolve the cargo target mounts for a launch directory."""
        with unittest.mock.patch.object(launcher, "CWD", cwd):
            return launcher.cargo_target_mounts()

    def test_overlays_target_dir_of_a_crate(self) -> None:
        """Overlay the target dir, creating it, when the launch dir is a crate."""
        cwd = self.make_temp_dir()
        (cwd / "Cargo.toml").write_text("")

        mounts = self.mounts_for(cwd)

        self.assertEqual(
            mounts, [launcher.Mount(cwd / "target", launcher.MountKind.OVERLAYFS)]
        )
        self.assertTrue((cwd / "target").is_dir())

    def test_no_mount_outside_a_crate(self) -> None:
        """Leave the launch dir alone when it holds no manifest."""
        cwd = self.make_temp_dir()

        self.assertEqual(self.mounts_for(cwd), [])
        self.assertFalse((cwd / "target").exists())


class AgentBinaryPathsTests(TempDirTestCase):
    """Tests of the resolution of the provisioned agents' binaries."""

    def test_resolves_binaries_and_wrappers(self) -> None:
        """Resolve the launched agent's binary, the extras' binaries, and every wrapper."""
        base = self.make_temp_dir()
        claude_bin = self.make_executable(base / "claude")
        pi_bin = self.make_executable(base / "pi")

        with unittest.mock.patch.object(sys, "argv", ["launcher", str(claude_bin)]):
            paths = launcher.agent_binary_paths(["claude", "pi"], {"pi": pi_bin})

        self.assertEqual(
            paths,
            [
                FAKE_HOME / ".local/bin/claude",
                FAKE_HOME / ".local/bin/pi",
                claude_bin,
                pi_bin,
            ],
        )


class VcsDirsTests(TempDirTestCase):
    """Tests of the VCS directories exposed in the sandbox."""

    def test_launch_dir_dirs(self) -> None:
        """Expose the launch dir's own VCS dirs when it is its own project root."""
        cwd = self.make_temp_dir()
        info = launcher.LaunchRoots(cwd, None)

        self.assertEqual(launcher.vcs_dirs(cwd, info), [cwd / ".git", cwd / ".jj"])

    def test_no_dirs_below_the_repo_root(self) -> None:
        """Expose no VCS dir when the launch dir sits below the repository root."""
        repo = self.make_temp_dir()
        subdir = repo / "nested"
        info = launcher.LaunchRoots(repo, repo)

        self.assertEqual(launcher.vcs_dirs(subdir, info), [])

    def test_adds_jj_store_holder_dirs(self) -> None:
        """Expose the store holder's VCS dirs when launched from another workspace."""
        base = self.make_temp_dir()
        holder = base / "main"
        ws = base / "ws1"
        info = launcher.LaunchRoots(ws, holder)

        self.assertEqual(
            launcher.vcs_dirs(ws, info),
            [ws / ".git", ws / ".jj", holder / ".git", holder / ".jj"],
        )

    def test_store_holder_dirs_are_not_duplicated(self) -> None:
        """Expose the VCS dirs once when launched from the store holder itself."""
        holder = self.make_temp_dir()
        info = launcher.LaunchRoots(holder, holder)

        self.assertEqual(
            launcher.vcs_dirs(holder, info),
            [holder / ".git", holder / ".jj"],
        )


class ParseCpuListTests(unittest.TestCase):
    """Tests of sysfs CPU range list expansion."""

    def test_expands_ranges_and_singletons(self) -> None:
        """Expand mixed ranges and single indices into a flat list."""
        self.assertEqual(
            launcher.parse_cpu_list("0-3,8,10-11"), [0, 1, 2, 3, 8, 10, 11]
        )

    def test_single_cpu(self) -> None:
        """Expand a lone index into a one-element list."""
        self.assertEqual(launcher.parse_cpu_list("0"), [0])


class GenCpuTopologyTests(TempDirTestCase):
    """Tests of host CPU topology extraction from sysfs."""

    def write_sysfs(self, layout: dict[int, tuple[int, int]]) -> Path:
        """Build a fake /sys/devices/system/cpu tree from a cpu -> (package, core) map."""
        cpu_root = self.make_temp_dir()
        online = ",".join(str(cpu) for cpu in sorted(layout))
        (cpu_root / "online").write_text(f"{online}\n")
        for cpu, (package, core) in layout.items():
            topology = cpu_root / f"cpu{cpu}" / "topology"
            topology.mkdir(parents=True)
            (topology / "physical_package_id").write_text(f"{package}\n")
            (topology / "core_id").write_text(f"{core}\n")
        return cpu_root

    def topology_for(self, layout: dict[int, tuple[int, int]]) -> bytes | None:
        """Run gen_cpu_topology against a fake sysfs tree built from the layout."""
        cpu_root = self.write_sysfs(layout)
        with unittest.mock.patch.object(launcher, "SYS_CPU_DIR", cpu_root):
            return launcher.gen_cpu_topology()

    def test_single_socket_with_smt(self) -> None:
        """Report one socket, two cores, two threads for a hyperthreaded quad."""
        layout = {0: (0, 0), 1: (0, 1), 2: (0, 0), 3: (0, 1)}

        self.assertEqual(
            self.topology_for(layout), b"sockets=1,cores=2,threads=2\npin=0,2,1,3"
        )

    def test_dual_socket_with_smt(self) -> None:
        """Report two sockets, two cores, two threads across two packages."""
        layout = {
            0: (0, 0),
            1: (0, 1),
            2: (0, 0),
            3: (0, 1),
            4: (1, 0),
            5: (1, 1),
            6: (1, 0),
            7: (1, 1),
        }

        self.assertEqual(
            self.topology_for(layout),
            b"sockets=2,cores=2,threads=2\npin=0,2,1,3,4,6,5,7",
        )

    def test_pin_groups_strided_hyperthread_siblings(self) -> None:
        """Order the pin map so each core's strided siblings become adjacent vCPUs."""
        layout = {cpu: (0, cpu % 4) for cpu in range(8)}

        self.assertEqual(
            self.topology_for(layout),
            b"sockets=1,cores=4,threads=2\npin=0,4,1,5,2,6,3,7",
        )

    def test_hybrid_host_exposes_one_thread_per_physical_core(self) -> None:
        """Drop hyperthreads on a heterogeneous host, pinning one CPU per core."""
        layout = {0: (0, 0), 4: (0, 0), 1: (0, 1), 5: (0, 1), 2: (0, 2), 3: (0, 3)}

        self.assertEqual(
            self.topology_for(layout),
            b"sockets=1,cores=4,threads=1\npin=0,1,2,3",
        )

    def test_returns_none_without_sysfs(self) -> None:
        """Report no topology when the online CPU file is absent."""
        with unittest.mock.patch.object(launcher, "SYS_CPU_DIR", self.make_temp_dir()):
            self.assertIsNone(launcher.gen_cpu_topology())


class GenPacmanConfTests(TempDirTestCase):
    """Tests of pacman configuration generation from the host package database."""

    def conf_for(self, db_dir: Path) -> bytes | None:
        """Run gen_pacman_conf against a fake pacman database directory."""
        with unittest.mock.patch.object(launcher, "PACMAN_DB_DIR", db_dir):
            return launcher.gen_pacman_conf()

    def test_declares_each_sync_database(self) -> None:
        """Declare one server-less section per sync database, ignoring other files."""
        db_dir = self.make_temp_dir()
        sync_dir = db_dir / "sync"
        sync_dir.mkdir()
        for name in ("extra.db", "core.db", "core.db.sig", "core.files"):
            (sync_dir / name).touch()

        self.assertEqual(
            self.conf_for(db_dir), b"[options]\nSigLevel = Never\n[core]\n[extra]\n"
        )

    def test_returns_none_without_database(self) -> None:
        """Generate no configuration when the host has no pacman database."""
        self.assertIsNone(self.conf_for(self.make_temp_dir() / "pacman"))


class PromptBoolTests(unittest.TestCase):
    """Tests of interactive boolean prompting."""

    def prompt(self, answers: list[str | EOFError], *, default: bool = False) -> bool:
        """Prompt on a fake tty feeding the given input answers."""
        with (
            unittest.mock.patch("sys.stdin") as stdin,
            unittest.mock.patch("builtins.input", side_effect=answers),
        ):
            stdin.isatty.return_value = True
            return launcher.prompt_bool("continue?", default=default)

    def test_non_tty_returns_default(self) -> None:
        """Return the default without prompting when stdin is not a tty."""
        with unittest.mock.patch("sys.stdin") as stdin:
            stdin.isatty.return_value = False
            self.assertFalse(launcher.prompt_bool("continue?"))
            self.assertTrue(launcher.prompt_bool("continue?", default=True))

    def test_explicit_answers(self) -> None:
        """Map y and n answers to True and False, ignoring case and spacing."""
        self.assertTrue(self.prompt(["y"]))
        self.assertTrue(self.prompt([" Y "]))
        self.assertFalse(self.prompt(["n"], default=True))

    def test_empty_answer_returns_default(self) -> None:
        """Return the default on an empty answer."""
        self.assertFalse(self.prompt([""]))
        self.assertTrue(self.prompt([""], default=True))

    def test_invalid_answer_reprompts(self) -> None:
        """Prompt again until a recognized answer is given."""
        self.assertTrue(self.prompt(["bogus", "y"]))

    def test_eof_returns_default(self) -> None:
        """Return the default when input is exhausted."""
        self.assertTrue(self.prompt([EOFError()], default=True))


class FatalErrorTests(unittest.TestCase):
    """Tests of fatal error reporting."""

    def test_writes_message_and_exits(self) -> None:
        """Write the prefixed message to stderr and exit with status 1."""
        stderr = io.StringIO()
        with (
            self.assertRaises(SystemExit) as ctx,
            contextlib.redirect_stderr(stderr),
        ):
            launcher.fatal_error("boom")

        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(stderr.getvalue(), "sandbox-coding-agent: boom\n")


class ResolveJjTests(TempDirTestCase):
    """Tests of the resolution of the real jj binary past the sandbox wrapper."""

    def make_jj_stub(self, directory: Path) -> Path:
        """Create an executable jj stub in directory and return the directory."""
        directory.mkdir(parents=True, exist_ok=True)
        stub = directory / "jj"
        stub.write_text("#!/bin/sh\n")
        stub.chmod(0o755)
        return directory

    def test_skips_wrapper_dir(self) -> None:
        """Skip the wrapper's jj and return the next one on PATH."""
        base = self.make_temp_dir()
        wrapper_dir = self.make_jj_stub(base / "run/bin")
        real_dir = self.make_jj_stub(base / "usr/bin")
        with (
            unittest.mock.patch.object(launcher, "SANDBOX_BIN_DIR", wrapper_dir),
            unittest.mock.patch.dict(
                os.environ,
                {"PATH": os.pathsep.join([str(wrapper_dir), str(real_dir)])},
            ),
        ):
            self.assertEqual(launcher.resolve_jj(), str(real_dir / "jj"))

    def test_returns_none_without_jj(self) -> None:
        """Return None when no jj is on PATH."""
        with unittest.mock.patch.dict(os.environ, {"PATH": str(self.make_temp_dir())}):
            self.assertIsNone(launcher.resolve_jj())

    def test_uses_default_path_when_path_is_unset(self) -> None:
        """Search the system default path for jj when PATH is absent."""
        real_dir = self.make_jj_stub(self.make_temp_dir() / "default-bin")

        with (
            unittest.mock.patch.object(os, "defpath", str(real_dir)),
            unittest.mock.patch.dict(os.environ, {}, clear=True),
        ):
            self.assertEqual(launcher.resolve_jj(), str(real_dir / "jj"))


class JjStoreHolderTests(TempDirTestCase):
    """Tests of the lookup of the workspace holding a jj repository's store."""

    def test_holder_resolves_to_itself(self) -> None:
        """Resolve the workspace holding the store to its own root."""
        holder = self.make_temp_dir()
        (holder / ".jj/repo").mkdir(parents=True)

        self.assertEqual(launcher.jj_store_holder(holder), holder)

    def test_sibling_follows_relative_store_path(self) -> None:
        """Resolve a workspace to the holder its relative store path points at."""
        base = self.make_temp_dir()
        holder = base / "proj/master"
        (holder / ".jj/repo").mkdir(parents=True)
        ws = base / "proj/ws"
        (ws / ".jj").mkdir(parents=True)
        (ws / ".jj/repo").write_text("../../master/.jj/repo")

        self.assertEqual(launcher.jj_store_holder(ws), holder)

    def test_sibling_follows_symlinked_store_dir(self) -> None:
        """Resolve a workspace whose store dir is a symlink to the holder it points into."""
        base = self.make_temp_dir()
        holder = base / "master"
        (holder / ".jj/repo").mkdir(parents=True)
        ws = base / "ws"
        (ws / ".jj").mkdir(parents=True)
        (ws / ".jj/repo").symlink_to(holder / ".jj/repo")

        self.assertEqual(launcher.jj_store_holder(ws), holder)

    def test_dangling_store_path_raises(self) -> None:
        """Fail on a workspace whose store path leads nowhere."""
        ws = self.make_temp_dir()
        (ws / ".jj").mkdir()
        (ws / ".jj/repo").write_text("../gone/.jj/repo")

        with self.assertRaises(FileNotFoundError):
            launcher.jj_store_holder(ws)


class QueryLaunchRootsTests(TempDirTestCase):
    """Tests of the resolution of the launch dir's project roots."""

    def test_launch_dir_outside_repo(self) -> None:
        """Root a launch dir outside any repository on itself."""
        cwd = self.make_temp_dir()

        self.assertEqual(
            launcher.query_launch_roots(cwd), launcher.LaunchRoots(cwd, None)
        )

    def test_git_repo_root(self) -> None:
        """Root a git repository subdir on the repository toplevel."""
        repo = self.make_git_repo()
        subdir = repo / "nested"
        subdir.mkdir()

        self.assertEqual(
            launcher.query_launch_roots(subdir), launcher.LaunchRoots(repo, None)
        )

    def test_launch_dir_without_git(self) -> None:
        """Root a git repository subdir on itself when git is not installed."""
        repo = self.make_git_repo()
        subdir = repo / "nested"
        subdir.mkdir()

        with unittest.mock.patch.dict(os.environ, {"PATH": "/nonexistent"}):
            roots = launcher.query_launch_roots(subdir)

        self.assertEqual(roots, launcher.LaunchRoots(subdir, None))

    def test_jj_ignored_without_jj(self) -> None:
        """Root a colocated repository through git when jj is not installed."""
        repo = self.make_git_repo()
        (repo / ".jj").mkdir()

        with unittest.mock.patch.object(launcher, "JJ_BIN", None):
            roots = launcher.query_launch_roots(repo)

        self.assertEqual(roots, launcher.LaunchRoots(repo, None))

    @unittest.skipUnless(launcher.JJ_BIN is not None, "jj is not installed")
    def test_jj_workspace_addition_keeps_the_store_holder(self) -> None:
        """Key jj workspaces on the store holder, rooting a nested one on its nearest workspace."""
        base = self.make_temp_dir()
        master = self.make_jj_repo(base / "proj/master")
        before = launcher.query_launch_roots(master)
        ws = self.add_jj_workspace(master, master / "ws")
        nested = ws / "nested"
        nested.mkdir()

        self.assertEqual(
            [
                before,
                launcher.query_launch_roots(master),
                launcher.query_launch_roots(nested),
            ],
            [
                launcher.LaunchRoots(master, master),
                launcher.LaunchRoots(master, master),
                launcher.LaunchRoots(ws, master),
            ],
        )


class ScratchModeTests(TempDirTestCase):
    """Tests of the detection of a throwaway launch directory."""

    def test_enabled_under_tmp(self) -> None:
        """Enter scratch mode when the launch dir is under /tmp."""
        module = load_launcher(cwd=self.make_temp_dir())

        self.assertTrue(module.SCRATCH_MODE)

    def test_disabled_outside_tmp(self) -> None:
        """Stay out of scratch mode for a launch dir outside /tmp."""
        module = load_launcher(cwd=self.make_persistent_temp_dir())

        self.assertFalse(module.SCRATCH_MODE)


class ProjectSlugTests(unittest.TestCase):
    """Tests of the slug naming the project's shared dirs."""

    def test_builds_slug_from_last_two_parts(self) -> None:
        """Build the slug from the identity's last two components."""
        self.assertEqual(
            launcher.project_slug(
                launcher.LaunchRoots(Path("/home/x/Projets/proj"), None)
            ),
            "projets-proj",
        )

    def test_lowercases_components(self) -> None:
        """Lowercase the identity components in the slug."""
        self.assertEqual(
            launcher.project_slug(
                launcher.LaunchRoots(Path("/home/x/Projets/AgentSandbox"), None)
            ),
            "projets-agentsandbox",
        )

    def test_identity_under_root(self) -> None:
        """Build the slug from the only component of an identity right under the root."""
        self.assertEqual(
            launcher.project_slug(launcher.LaunchRoots(Path("/etc"), None)), "etc"
        )

    def test_jj_workspace_keys_on_store_holder(self) -> None:
        """Build a jj workspace's slug from the workspace holding the repo store."""
        roots = launcher.LaunchRoots(Path("/w/proj/ws"), Path("/w/proj/master"))

        self.assertEqual(launcher.project_slug(roots), "proj-master")


class ClaudePathHashTests(unittest.TestCase):
    """Tests of the base36 path hash mirroring Claude Code's slug disambiguation."""

    def test_known_hashes(self) -> None:
        """Reproduce hashes computed by Claude Code's own algorithm."""
        self.assertEqual(
            launcher.claude_path_hash("/home/user/My Project (v2)!"), "gzll6s"
        )
        self.assertEqual(
            launcher.claude_path_hash("/srv/" + "nested/" * 40 + "repo"), "fn0i87"
        )

    def test_empty_path_hashes_to_zero(self) -> None:
        """Hash the empty path to the single zero digit."""
        self.assertEqual(launcher.claude_path_hash(""), "0")


class ClaudeProjectSlugTests(unittest.TestCase):
    """Tests of the per-project slug encoding mirroring Claude Code's LE()."""

    def test_replaces_non_alphanumeric_with_dash(self) -> None:
        """Map every non-alphanumeric character to a dash."""
        self.assertEqual(
            launcher.claude_project_slug(Path("/home/user/projects/my-repo")),
            "-home-user-projects-my-repo",
        )
        self.assertEqual(
            launcher.claude_project_slug(Path("/home/user/My Project (v2)!")),
            "-home-user-My-Project--v2--",
        )

    def test_long_path_truncated_with_hash_suffix(self) -> None:
        """Truncate slugs over the length cap and append the path hash."""
        slug = launcher.claude_project_slug(Path("/srv/" + "nested/" * 40 + "repo"))

        self.assertEqual(len(slug), launcher.CLAUDE_SLUG_MAX_LEN + len("-fn0i87"))
        self.assertTrue(slug.startswith("-srv-nested-nested-"))
        self.assertTrue(slug.endswith("-fn0i87"))


class ClaudeSymlinksTests(TempDirTestCase):
    """Tests of the link pairs exposing the project's agent-neutral files to Claude Code."""

    def make_agents_md(self, root: Path, relative: str) -> Path:
        """Create an AGENTS.md in a subdirectory of root, creating parents, and return it."""
        agents_md = root / relative / "AGENTS.md"
        agents_md.parent.mkdir(parents=True, exist_ok=True)
        agents_md.write_text("instructions")
        return agents_md

    def make_skills(self, root: Path, relative: str) -> None:
        """Create an .agents/skills in a subdirectory of root, creating parents."""
        (root / relative / ".agents/skills").mkdir(parents=True)

    def test_links_through_max_depth(self) -> None:
        """Pair both sources down to the maximum depth, beside an existing .claude or not."""
        cwd = self.make_temp_dir()
        expected: list[tuple[Path, Path]] = []
        for relative in (".", "docs", "src/lib"):
            self.make_agents_md(cwd, relative)
            self.make_skills(cwd, relative)
            expected += [
                (Path("AGENTS.md"), cwd / relative / "CLAUDE.md"),
                (Path("../.agents/skills"), cwd / relative / ".claude/skills"),
            ]
        self.make_agents_md(cwd, "src/lib/inner")
        self.make_skills(cwd, "src/lib/inner")
        (cwd / "docs/.claude").mkdir()

        self.assertCountEqual(launcher.claude_symlinks(cwd), expected)

    def test_no_link_source(self) -> None:
        """Pair nothing when the project holds no link source."""
        cwd = self.make_temp_dir()
        (cwd / "docs").mkdir()

        self.assertEqual(launcher.claude_symlinks(cwd), ())

    def test_agents_md_path_types(self) -> None:
        """Pair a symlinked AGENTS.md file, and no path that is not a file."""
        cwd = self.make_temp_dir()
        (cwd / "instructions.md").write_text("instructions")
        linked = cwd / "linked/AGENTS.md"
        linked.parent.mkdir()
        linked.symlink_to("../instructions.md")
        (cwd / "directory/AGENTS.md").mkdir(parents=True)

        self.assertEqual(
            launcher.claude_symlinks(cwd),
            ((Path("AGENTS.md"), cwd / "linked/CLAUDE.md"),),
        )

    def test_existing_claude_md(self) -> None:
        """Skip only the directory already holding a CLAUDE.md, down to a dangling symlink."""
        cwd = self.make_temp_dir()
        self.make_agents_md(cwd, "docs")
        self.make_agents_md(cwd, "docs/api")
        (cwd / "docs/CLAUDE.md").symlink_to(cwd / "docs/gone.md")

        self.assertEqual(
            launcher.claude_symlinks(cwd),
            ((Path("AGENTS.md"), cwd / "docs/api/CLAUDE.md"),),
        )

    def test_symlinked_dirs(self) -> None:
        """Skip symlinked subdirectories."""
        cwd = self.make_temp_dir()
        self.make_agents_md(cwd, ".")
        outside = self.make_agents_md(self.make_temp_dir(), "shared")
        (cwd / "linked").symlink_to(outside.parent)
        (cwd / "self").symlink_to(cwd)

        self.assertEqual(
            launcher.claude_symlinks(cwd), ((Path("AGENTS.md"), cwd / "CLAUDE.md"),)
        )

    def test_unreadable_dirs(self) -> None:
        """Skip subdirectories the user cannot list."""
        cwd = self.make_temp_dir()
        self.make_agents_md(cwd, ".")
        private = self.make_agents_md(cwd, "private").parent
        private.chmod(0o000)
        self.addCleanup(private.chmod, 0o700)

        self.assertEqual(
            launcher.claude_symlinks(cwd), ((Path("AGENTS.md"), cwd / "CLAUDE.md"),)
        )

    def test_unsearchable_dirs(self) -> None:
        """Skip subdirectories the user can list but not search."""
        cwd = self.make_temp_dir()
        self.make_agents_md(cwd, ".")
        private = self.make_agents_md(cwd, "private").parent
        private.chmod(0o400)
        self.addCleanup(private.chmod, 0o700)

        self.assertEqual(
            launcher.claude_symlinks(cwd), ((Path("AGENTS.md"), cwd / "CLAUDE.md"),)
        )

    def test_skills_path_types(self) -> None:
        """Pair a symlink to a skills directory but not a file or missing path."""
        cwd = self.make_temp_dir()
        (cwd / "empty/.agents").mkdir(parents=True)
        (cwd / "file/.agents").mkdir(parents=True)
        (cwd / "file/.agents/skills").touch()
        (cwd / "shared").mkdir()
        (cwd / ".agents").mkdir()
        (cwd / ".agents/skills").symlink_to("../shared")

        self.assertEqual(
            launcher.claude_symlinks(cwd),
            ((Path("../.agents/skills"), cwd / ".claude/skills"),),
        )

    def test_existing_claude_skills(self) -> None:
        """Skip only the directory already holding .claude/skills, down to a dangling symlink."""
        cwd = self.make_temp_dir()
        self.make_skills(cwd, ".")
        self.make_skills(cwd, "docs")
        self.make_skills(cwd, "docs/api")
        (cwd / ".claude/skills").mkdir(parents=True)
        (cwd / "docs/.claude").mkdir()
        (cwd / "docs/.claude/skills").symlink_to(cwd / "docs/gone")

        self.assertEqual(
            launcher.claude_symlinks(cwd),
            ((Path("../.agents/skills"), cwd / "docs/api/.claude/skills"),),
        )

    def test_symlinked_claude_dir(self) -> None:
        """Skip .claude symlinks regardless of their target."""
        for target in (self.make_temp_dir(), Path(".agents"), Path("missing")):
            with self.subTest(target=target):
                cwd = self.make_temp_dir()
                self.make_skills(cwd, ".")
                (cwd / ".claude").symlink_to(target)

                self.assertEqual(launcher.claude_symlinks(cwd), ())

    def test_project_links_by_entry_agent(self) -> None:
        """Expose both project links only when launching Claude."""
        cwd = self.make_temp_dir()
        self.make_agents_md(cwd, "docs")
        self.make_skills(cwd, "docs")
        links = (
            (Path("AGENTS.md"), cwd / "docs/CLAUDE.md"),
            (Path("../.agents/skills"), cwd / "docs/.claude/skills"),
        )

        for agent, expected in (("claude", links), ("codex", ())):
            with self.subTest(agent=agent):
                module = load_launcher(cwd=cwd, agent=agent)

                self.assertCountEqual(module.AGENTS["claude"].symlinks, expected)


class ConfirmCwdTests(TempDirTestCase):
    """Tests of startup directory confirmation."""

    def test_returns_cwd_outside_repo(self) -> None:
        """Keep the current directory when it is not inside a repository."""
        cwd = self.make_temp_dir()

        with contextlib.chdir(cwd):
            self.assertEqual(launcher.confirm_cwd(launcher.LaunchRoots(cwd, None)), cwd)

    def test_refuses_home(self) -> None:
        """Exit when started directly in the home directory."""
        home = self.make_temp_dir()
        with (
            unittest.mock.patch.dict(os.environ, {"HOME": str(home)}),
            contextlib.chdir(home),
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as ctx,
        ):
            launcher.confirm_cwd(launcher.LaunchRoots(home, None))

        self.assertEqual(ctx.exception.code, 1)

    def test_refuses_root(self) -> None:
        """Exit when started directly in the root directory."""
        with (
            contextlib.chdir("/"),
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as ctx,
        ):
            launcher.confirm_cwd(launcher.LaunchRoots(Path("/"), None))

        self.assertEqual(ctx.exception.code, 1)

    def test_prompt_accepted_moves_to_repo_root(self) -> None:
        """Move to the repository root when the user accepts the prompt."""
        repo = self.make_temp_dir()
        subdir = repo / "nested"
        subdir.mkdir()

        with (
            contextlib.chdir(subdir),
            unittest.mock.patch("sys.stdin") as stdin,
            unittest.mock.patch("builtins.input", side_effect=["y"]),
        ):
            stdin.isatty.return_value = True
            self.assertEqual(
                launcher.confirm_cwd(launcher.LaunchRoots(repo, None)), repo
            )

    def test_prompt_declined_stays_in_cwd(self) -> None:
        """Stay in the current directory when the prompt is declined."""
        repo = self.make_temp_dir()
        subdir = repo / "nested"
        subdir.mkdir()

        with (
            contextlib.chdir(subdir),
            unittest.mock.patch("sys.stdin") as stdin,
        ):
            stdin.isatty.return_value = False
            self.assertEqual(
                launcher.confirm_cwd(launcher.LaunchRoots(repo, None)), subdir
            )


if __name__ == "__main__":
    unittest.main()
