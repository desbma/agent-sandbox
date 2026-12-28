<!-- rumdl-disable MD033 -->

# Agent Sandbox

Opinionated solution for sandboxing coding agents on Linux.

_There are many agent sandboxes, but this one is mine_

---

**This repository contains personal tools that I publish for sharing, documentation and convenience. They may or may not work for your use case, and little effort has been made to support systems and workflows other than the ones I use.**

---

## Design

### Rationale & philosophy

Coding agents involve allowing a stochastic model to run unpredictable commands on your system: RCE by design. This is not a side effect of how they work, but is the core of their architecture, and what makes them efficient.

Built-in solutions in existing agents either involve a simplistic permission system, that everyone bypasses in practice because of approval fatigue, or internal "security theater" sandboxes that the model can bypass on demand.

Instead of adding complexity like some [other](https://github.com/earendil-works/gondolin) third-party solutions, I think a better approach is to run the agent process inside a constrained environment, using a proven solution, to follow the minimum privilege principle.

### Security model

- **Protected:** the host filesystem. Only the paths the agent needs are exposed, at a fine granularity, each with the least access that works: either read-only, writable with changes not reflected on the host, writable on the host, or not mounted.
- **Best effort:** reduced kernel attack surface. The agent runs without privileges, in its own namespaces and with minimal device access.
- **Out of scope:** the files of the local repository, and outbound network filtering, both kept open for agentic efficiency.
- **Convenience, not security:** isolation between projects, and between agent and user VCS state.

## Content

This is made from 4 parts:

- [`sandbox-coding-agent`](#sandbox-coding-agent): a [Bubblewrap](https://github.com/containers/bubblewrap) based wrapper, that runs coding agents in an isolated environment, sharing some directories only.
- [`agent-proxy`](#agent-proxy): an optional host-side [mitmproxy](https://mitmproxy.org/) user service that lets [`gh`](https://github.com/cli/cli) reach the GitHub API from inside the sandbox without exposing the token to the agent.
- [`agent-microvm`](#agent-microvm): a [skill](https://agentskills.io/) the agent can use to spawn a throwaway microVM and run privileged commands in it, completely isolated from the host.
- [`agent-worker`](#agent-worker): a launcher starting a coding agent non-interactively, with restricted tools, skills and instructions, for multi-agent workflows.

<a href="docs/components-light.svg">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="docs/components-light.svg">
    <img src="docs/components-dark.svg" alt="The four components">
  </picture>
</a>

The sandbox and microVM scripts were preceded by experiments with different container ([Firejail](https://github.com/netblue30/firejail), [systemd-nspawn](https://www.freedesktop.org/software/systemd/man/latest/systemd-nspawn.html)) and VMM ([CrosVM](https://github.com/google/crosvm), [cloud-hypervisor](https://github.com/cloud-hypervisor/cloud-hypervisor), [Firecracker](https://firecracker-microvm.github.io/), [systemd-vmspawn](https://www.freedesktop.org/software/systemd/man/latest/systemd-vmspawn.html)) solutions, and were then refined during months of daily use.

## `sandbox-coding-agent`

### Features

- Supported agents: [Amp](https://ampcode.com/), [Claude Code](https://claude.com/product/claude-code), [Codex CLI](https://developers.openai.com/codex/cli), [hax](https://usehax.dev/), [Pi](https://pi.dev/)
- Startup overhead <150ms
- Unshares **all** namespaces (cgroup, IPC, mount, network, PID, user, UTS)
- Builds a filesystem tailored for the agent:
  - shared read-write: the current directory, and per-project handoff, review and exchange directories
  - read-only: system directories (`/usr`, an allowlist of `/etc`...), agent instructions, a few tool configs, the `agent-microvm` guest images, and the `.git`/`.jj` VCS directories
  - overlayfs, with writes kept in the sandbox: development caches (`cargo`, `uv`...) and build directories (Rust `target/`, Python `.venv`)
  - shadowed by an empty tmpfs, with only an allowlist mounted back: `$HOME`, `/run`, `/tmp`..., and in scratch mode (launch directory under `/tmp`) each agent's session history
- Gives the agent its own network through [pasta](https://passt.top/): outgoing connections are allowed except to the host's loopback, where only DNS and the optional [`agent-proxy`](#agent-proxy) are reachable, and the ports the agent listens on in 18000-18099 are reachable from the host's loopback
- Sends the agent's HTTP and HTTPS traffic through `agent-proxy` when it runs, else through the host's proxy (`http_proxy`, `https_proxy` and `no_proxy`), trusting the CA bundle the host's `SSL_CERT_FILE` names
- Exposes `/dev/kvm` and the host CPU topology
- Caps the sandbox's RAM and swap usage, in a transient systemd scope in the low-priority `background.slice`
- Injects a prompt describing the sandbox, appended to the global instructions
- Auth profiles switching an agent to another account: `SANDBOX_AGENT_<AGENT>_AUTH=<profile>`
- Quality of life: [Jujutsu](https://jj-vcs.github.io/jj/) support, secondary workspaces included, [XDG](https://specifications.freedesktop.org/basedir/latest/) agent directories, hax and Pi available as subagents, wrong launch directory detection, etc.

### Requirements

- [Bubblewrap](https://github.com/containers/bubblewrap) 0.13+ (`bwrap`)
- passt (`pasta`)
- Python 3.13+
- systemd 254+, with a user manager (`systemd-run --user`)

### Usage

Example for Claude Code:

1. Copy `sandbox-coding-agent/sandbox-coding-agent` in `~/.local/bin` or `/usr/local/bin`

2. Create a wrapper script in `~/.local/bin/claude` or `/usr/local/bin/claude`:

```sh
#!/bin/sh
exec sandbox-coding-agent /usr/bin/claude --dangerously-skip-permissions "$@"
```

Replace `/usr/bin/claude` by the location of the main Claude Code binary. Use `~/.local/libexec/claude` if you have manually downloaded the `claude` binary, to avoid running it outside of the sandbox by accident.

3. Just run `claude` as usual, it will go through the sandbox

## `agent-proxy`

### Features

- Authenticates [`gh`](https://github.com/cli/cli) to the GitHub API without the sandbox ever seeing the token, and passes other traffic unchanged
- Keeps the token encrypted at rest, as a systemd credential
- Detects silently dead upstream connections (ie. across a laptop suspend): clients get an error instead of hanging
- Chains HTTPS and plain HTTP alike to the host's `http://` proxy, named by `https_proxy` in its environment with its credentials, if any, except for the hosts, `host:port` pairs and CIDR networks `no_proxy` lists
- Can not be used to get around the sandbox's network isolation: connections to the host's loopback are refused, whatever the address spelling (`localhost`, `0.0.0.0`, `[::ffff:127.0.0.1]`, etc.). Through the host's proxy, this holds only if that proxy runs on another machine, as it resolves the names it connects to itself

### Requirements

- [mitmproxy](https://mitmproxy.org/) (`mitmdump`)
- Python 3.13+
- systemd 256+, for user-scoped encrypted credentials (`systemd-creds --user`)

### Usage

On the host:

```sh
install -Dm755 agent-proxy/agent-proxy ~/.local/bin/agent-proxy
install -Dm644 agent-proxy/agent-proxy.service ~/.config/systemd/user/agent-proxy.service

# Encrypt a GitHub token into the user credstore
install -d -m700 ~/.config/credstore.encrypted
printf 'GitHub token: '; stty -echo; read -r token; stty echo; echo
printf '%s' "$token" |
  systemd-creds --user encrypt --name=github_token - ~/.config/credstore.encrypted/github_token
unset token

systemctl --user daemon-reload
systemctl --user enable --now agent-proxy.service
```

To chain to the host's proxy, set its variables in the service environment, and `SSL_CERT_FILE` if it intercepts TLS with a CA missing from the system store, with `systemctl --user edit agent-proxy.service`:

```ini
[Service]
Environment=https_proxy=http://proxy.example:8080 no_proxy=internal.example
```

## `agent-microvm`

### Features

- Runs a light Alpine Linux distribution, with common developer packages installed
- Unprivileged guest user with passwordless `sudo`: real root in the VM, fully isolated from the host
- Current directory shared read-write at `/home/user/workspace`
- Persistent exchange directory shared at `/run/agent-microvm-exchange` in the guest, for artifacts that don't belong in the source tree
- Carries the host's proxy variables and CA bundle (`SSL_CERT_FILE`) into the guest, `sudo` included, so packages install behind a proxy, [`agent-proxy`](#agent-proxy) included
- A systemd service rebuilds the guest images weekly on the host with up-to-date packages
- Supported host distributions: Arch Linux, Debian
- Uses common tools: [`qemu`](https://www.qemu.org/) for virtualization and [`passt`](https://passt.top/) for networking
- Startup overhead <3s

### Requirements

Host packages (binaries the skill invokes):

- Arch Linux: `cpio openssh passt python qemu-system-x86 squashfs-tools virtiofsd`
- Debian: `cpio openssh-client passt python3 qemu-system-x86 squashfs-tools virtiofsd`

Access to `/dev/kvm` is required. Because the skill runs inside the Bubblewrap sandbox, which does not preserve supplementary groups, your user must own the device directly rather than rely on `kvm` group membership. A udev rule grants this:

```sh
printf 'KERNEL=="kvm", OWNER:="%s", GROUP:="kvm", MODE:="0660"\n' "$USER" | sudo tee /etc/udev/rules.d/99-local-kvm-owner.rules
sudo udevadm control --reload-rules && sudo udevadm trigger --name-match=kvm
```

### Usage

1. Install the `agent-microvm` skill for your agent of choice. Look up its documentation for the possible locations.
2. On the host, build the guest images now, then every week:

```sh
install -Dm644 -t ~/.config/systemd/user agent-microvm/agent-microvm-build.service agent-microvm/agent-microvm-build.timer
systemctl --user daemon-reload
systemctl --user start agent-microvm-build.service
systemctl --user enable --now agent-microvm-build.timer
```

3. Ask the agent to use the skill, or let it use it when it sees fit.

## `agent-worker`

### Features

- Starts [Claude Code](https://claude.com/product/claude-code), [hax](https://usehax.dev/) or [Pi](https://pi.dev/) non-interactively: tools run without asking for approval, the prompt comes from the arguments or stdin, and the final answer or JSON event stream goes to stdout
- One command line for all three harnesses, abstracting away most of their differences, and simpler than any of theirs: presets (`full`, `standard`, `read-only`, `lean`, `bare`) adjusted by arguments for tools, skills, extensions, instruction files and system prompt
- Trims the context: MCP servers and Claude Code's auto memory, git instructions and custom output styles are always off, whatever the user's configuration, and presets also drop extra tools, skills and extensions, then instruction files and the system prompt, down to a bare model call
- Picks the harness from the model and the constraints: Anthropic models go to Claude Code, GPT models to hax, or to Pi when hax can not satisfy the request
- Shows hax's stderr, written on every run, only when it fails

For example:

`agent-worker --preset read-only --tools +web --model opus --effort high --no-session --json --invoke-skill security-review -- change.diff`

runs:

`echo '/security-review change.diff' | claude --model opus --tools Read,Grep,Glob,WebFetch,WebSearch,Skill --strict-mcp-config --settings '{"outputStyle": "default", "env": {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS": "1", "CLAUDE_CODE_EFFORT_LEVEL": "high"}, "disableBundledSkills": true, "skillOverrides": {"agent-microvm": "off", "changelog": "off", "commit-message": "off", "docx": "off", "frontend-design": "off", "pdf": "off", "plugin-authoring": "off", "security-review": "on", "test-writer": "off"}}' --no-session-persistence --output-format stream-json --verbose --permission-mode bypassPermissions -p`

### Requirements

- Python 3.13+
- The harnesses to run, on `PATH`
- For web access on Pi, the [`pi-web-access`](https://github.com/nicobailon/pi-web-access) package, in Pi's user settings

### Usage

1. Copy `agent-worker/agent-worker` in `~/.local/bin`

2. Run it with a preset, adjusted by other arguments as needed:

```sh
# a bare model call, the prompt on stdin
{ echo 'Write a commit message for this diff:'; git diff; } |
  agent-worker --preset bare --model gpt-6-luna --effort none --no-session

# read and search tools only, for a review that does not change files
git diff > change.diff
agent-worker --preset read-only --model claude-fable-5-1 --effort xhigh -- \
  'Review the patch in change.diff for bugs, and the full content of all changed files'
```

## License

[GPL-3.0-only](LICENSE).
