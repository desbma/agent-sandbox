"""Test the agent-proxy mitmproxy addon."""

import asyncio
import base64
import collections.abc
import contextlib
import importlib.machinery
import importlib.util
import os
import select
import socket
import subprocess
import sys
import tempfile
import types
import unittest
import unittest.mock
from pathlib import Path

from proxy_probe import Route, Scenario

AGENT_PROXY_PATH = Path(__file__).resolve().parent.parent / "agent-proxy"
PROBE_PATH = Path(__file__).resolve().parent / "proxy_probe.py"
INTEGRATION_ENV_VAR = "AGENT_PROXY_INTEGRATION"
INTEGRATION_ENABLED = os.environ.get(INTEGRATION_ENV_VAR) is not None
SKIP_REASON = f"Set {INTEGRATION_ENV_VAR} to run a real proxy for these tests"
# parent proxy answer establishing a tunnel
ESTABLISHED = b"HTTP/1.1 200 Connection established\r\n\r\n"


def load_agent_proxy() -> types.ModuleType:
    """Load the agent-proxy script as a module."""
    loader = importlib.machinery.SourceFileLoader("agent_proxy", str(AGENT_PROXY_PATH))
    spec = importlib.util.spec_from_loader("agent_proxy", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


agent_proxy = load_agent_proxy()


class UpstreamConnectionTests(unittest.IsolatedAsyncioTestCase):
    """Tests of the connections the proxy opens to upstream servers."""

    async def test_dead_peer_detection(self) -> None:
        """Enable keepalive probes and an unacknowledged data timeout on opened connections."""
        open_connection = agent_proxy.with_dead_peer_detection(asyncio.open_connection)
        with socket.create_server(("127.0.0.1", 0)) as listener:
            _reader, writer = await open_connection(*listener.getsockname())
            sock = writer.get_extra_info("socket")
            for level, option, expected in (
                (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
                (socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30),
                (socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10),
                (socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, 60_000),
            ):
                with self.subTest(option=option):
                    self.assertEqual(sock.getsockopt(level, option), expected)
            writer.close()
            await writer.wait_closed()

    async def test_loopback_refused(self) -> None:
        """Refuse opening connections to the host's loopback, leaving its listeners untouched."""
        with (
            socket.create_server(("127.0.0.1", 0)) as listener,
            unittest.mock.patch.object(
                asyncio, "open_connection", asyncio.open_connection
            ),
            proxy_environment({}),
        ):
            agent_proxy.load(unittest.mock.sentinel.loader)
            with self.assertRaises(PermissionError):
                await asyncio.open_connection(*listener.getsockname())
            readable, _, _ = select.select([listener], [], [], 0)
            self.assertEqual(readable, [])

    async def test_hosts_reaching_loopback_refused(self) -> None:
        """Refuse every spelling of a loopback or unspecified address without trying to connect."""
        open_connection = unittest.mock.AsyncMock()
        open_outward_connection = agent_proxy.with_loopback_refusal(open_connection)
        for host in (
            "127.0.0.1",
            "127.1.2.3",
            "2130706433",
            "localhost",
            "0.0.0.0",
            "::1",
            "::",
            "::ffff:127.0.0.1",
            "::ffff:0.0.0.0",
        ):
            with self.subTest(host=host), self.assertRaises(PermissionError):
                await open_outward_connection(host, 443)
        open_connection.assert_not_called()

    async def test_name_with_one_loopback_address_refused(self) -> None:
        """Refuse a name when any of its addresses reaches loopback, even after others."""
        open_connection = unittest.mock.AsyncMock()
        with (
            resolving(("192.0.2.1", 443), ("127.0.0.1", 443)),
            self.assertRaises(PermissionError),
        ):
            await agent_proxy.with_loopback_refusal(open_connection)(
                "upstream.test", 443
            )
        open_connection.assert_not_called()

    async def test_resolved_addresses_tried_in_order(self) -> None:
        """Connect to the resolved addresses in order until one accepts, passing other arguments through."""
        streams = (unittest.mock.sentinel.reader, unittest.mock.sentinel.writer)
        open_connection = unittest.mock.AsyncMock(
            side_effect=[ConnectionRefusedError("refused"), streams]
        )
        with resolving(
            ("2001:db8::1", 443, 0, 0), ("192.0.2.1", 443), ("192.0.2.2", 443)
        ):
            result = await agent_proxy.with_loopback_refusal(open_connection)(
                "upstream.test", 443, local_addr=None
            )
        self.assertEqual(result, streams)
        self.assertEqual(
            open_connection.await_args_list,
            [
                unittest.mock.call("2001:db8::1", 443, local_addr=None),
                unittest.mock.call("192.0.2.1", 443, local_addr=None),
            ],
        )

    async def test_every_failure_reported(self) -> None:
        """Report the failure of each resolved address when none accepts."""
        open_connection = unittest.mock.AsyncMock(
            side_effect=[ConnectionRefusedError("refused"), TimeoutError("timed out")]
        )
        with (
            resolving(("2001:db8::1", 443, 0, 0), ("192.0.2.1", 443)),
            self.assertRaisesRegex(OSError, "^refused; timed out$"),
        ):
            await agent_proxy.with_loopback_refusal(open_connection)(
                "upstream.test", 443
            )

    async def test_scoped_address_keeps_its_zone(self) -> None:
        """Connect to a link-local IPv6 address through the interface its scope id names."""
        open_connection = unittest.mock.AsyncMock()
        with resolving(("fe80::1", 443, 0, 1)):
            await agent_proxy.with_loopback_refusal(open_connection)("fe80::1%1", 443)
        open_connection.assert_awaited_once_with("fe80::1%1", 443)


class ParentProxyTests(unittest.IsolatedAsyncioTestCase):
    """Tests of the tunnels the proxy opens through the parent proxy the environment names."""

    async def test_tunnel_requested_by_name(self) -> None:
        """Ask the parent proxy for a tunnel to the host name, and hand over what follows its answer."""
        async with parent_proxy(ESTABLISHED + b"greeting") as (url, heads):
            with resolving(("192.0.2.1", 443)):
                reader, writer = await agent_proxy.with_parent_proxy(
                    asyncio.open_connection, {"https": url}
                )("api.test", 443)
            self.assertEqual(await reader.read(), b"greeting")
            writer.close()
        self.assertEqual(
            heads, [b"CONNECT api.test:443 HTTP/1.1\r\nHost: api.test:443\r\n\r\n"]
        )

    async def test_ipv6_target_bracketed(self) -> None:
        """Bracket an IPv6 address in the tunnel request."""
        async with parent_proxy(ESTABLISHED) as (url, heads):
            with resolving(("2001:db8::1", 443, 0, 0)):
                _reader, writer = await agent_proxy.with_parent_proxy(
                    asyncio.open_connection, {"https": url}
                )("2001:db8::1", 443)
            writer.close()
        self.assertEqual(
            heads,
            [b"CONNECT [2001:db8::1]:443 HTTP/1.1\r\nHost: [2001:db8::1]:443\r\n\r\n"],
        )

    async def test_unresolvable_name_left_to_parent(self) -> None:
        """Ask the parent proxy for a tunnel to a name this host does not resolve."""
        failure = unittest.mock.AsyncMock(side_effect=socket.gaierror("unknown"))
        async with parent_proxy(ESTABLISHED) as (url, heads):
            with unittest.mock.patch.object(
                asyncio.get_running_loop(), "getaddrinfo", failure
            ):
                _reader, writer = await agent_proxy.with_parent_proxy(
                    asyncio.open_connection, {"https": url}
                )("api.test", 443)
            writer.close()
        self.assertEqual(
            heads, [b"CONNECT api.test:443 HTTP/1.1\r\nHost: api.test:443\r\n\r\n"]
        )

    async def test_loopback_target_refused(self) -> None:
        """Refuse a host resolving to this host's loopback without contacting the parent proxy."""
        async with parent_proxy(ESTABLISHED) as (url, heads):
            with (
                resolving(("192.0.2.1", 443), ("127.0.0.1", 443)),
                self.assertRaises(PermissionError),
            ):
                await agent_proxy.with_parent_proxy(
                    asyncio.open_connection, {"https": url}
                )("api.test", 443)
        self.assertEqual(heads, [])

    async def test_refusal_reported(self) -> None:
        """Report the status line of a parent proxy refusing the tunnel."""
        async with parent_proxy(b"HTTP/1.1 403 Forbidden\r\n\r\n") as (url, _heads):
            with (
                resolving(("192.0.2.1", 443)),
                self.assertRaisesRegex(
                    ConnectionRefusedError,
                    "^Parent proxy refused CONNECT api.test:443: HTTP/1.1 403 Forbidden$",
                ),
            ):
                await agent_proxy.with_parent_proxy(
                    asyncio.open_connection, {"https": url}
                )("api.test", 443)

    async def test_close_before_answer_reported(self) -> None:
        """Report a parent proxy closing the connection before answering."""
        async with parent_proxy(b"") as (url, _heads):
            with (
                resolving(("192.0.2.1", 443)),
                self.assertRaisesRegex(
                    ConnectionResetError,
                    "^Parent proxy closed the connection before answering CONNECT api.test:443$",
                ),
            ):
                await agent_proxy.with_parent_proxy(
                    asyncio.open_connection, {"https": url}
                )("api.test", 443)

    async def test_unanswered_tunnel_request_abandoned(self) -> None:
        """Give up on a parent proxy leaving the tunnel request unanswered."""
        async with parent_proxy(None) as (url, heads):
            with (
                resolving(("192.0.2.1", 443)),
                unittest.mock.patch.object(agent_proxy, "CONNECT_TIMEOUT_SECONDS", 0.1),
                self.assertRaisesRegex(
                    TimeoutError,
                    "^Parent proxy left CONNECT api.test:443 unanswered for 0.1 seconds$",
                ),
            ):
                await agent_proxy.with_parent_proxy(
                    asyncio.open_connection, {"https": url}
                )("api.test", 443)
        self.assertEqual(
            heads, [b"CONNECT api.test:443 HTTP/1.1\r\nHost: api.test:443\r\n\r\n"]
        )

    async def test_parent_credentials_sent(self) -> None:
        """Authenticate to the parent proxy with the credentials its URL carries."""
        async with parent_proxy(ESTABLISHED) as (url, heads):
            with resolving(("192.0.2.1", 443)):
                _reader, writer = await agent_proxy.with_parent_proxy(
                    asyncio.open_connection,
                    {"https": url.replace("//", "//proxy-user:proxy%40password@")},
                )("api.test", 443)
            writer.close()
        credentials = base64.b64encode(b"proxy-user:proxy@password")
        self.assertEqual(
            heads,
            [
                b"CONNECT api.test:443 HTTP/1.1\r\nHost: api.test:443\r\n"
                b"Proxy-Authorization: Basic " + credentials + b"\r\n\r\n"
            ],
        )

    def test_unsupported_parent_scheme_rejected(self) -> None:
        """Refuse a parent proxy URL whose scheme is not http."""
        for url in ("https://proxy.example:8443", "socks5://proxy.example:1080"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                agent_proxy.with_parent_proxy(unittest.mock.AsyncMock(), {"https": url})

    async def test_no_proxy_host_connected_directly(self) -> None:
        """Connect directly to a host no_proxy exempts, passing other arguments through."""
        open_connection = unittest.mock.AsyncMock()
        await agent_proxy.with_parent_proxy(
            open_connection, {"https": "http://192.0.2.2:8080", "no": "internal.test"}
        )("git.internal.test", 443, local_addr=None)
        open_connection.assert_awaited_once_with(
            "git.internal.test", 443, local_addr=None
        )

    async def test_parent_proxy_on_loopback_refused(self) -> None:
        """Refuse tunnels through a parent proxy on this host's loopback without connecting anywhere."""
        open_connection = unittest.mock.AsyncMock()
        with (
            unittest.mock.patch.object(
                asyncio, "open_connection", asyncio.open_connection
            ),
            unittest.mock.patch.object(
                asyncio.streams, "open_connection", open_connection
            ),
            proxy_environment({"https_proxy": "http://127.0.0.1:8080"}),
        ):
            agent_proxy.load(unittest.mock.sentinel.loader)
            with self.assertRaises(PermissionError):
                await asyncio.open_connection("192.0.2.1", 443)
        open_connection.assert_not_called()


class ServiceTests(unittest.TestCase):
    """Tests of the trust the proxy service places in upstream servers and hands to its clients."""

    def test_upstream_trust_from_service_ca_bundle(self) -> None:
        """Verify upstream servers against the CA bundle the service's SSL_CERT_FILE names."""
        with (
            unittest.mock.patch.dict(os.environ, {"SSL_CERT_FILE": "/etc/host-ca.crt"}),
            unittest.mock.patch.object(os, "execvp") as execvp,
        ):
            agent_proxy.main()
        self.assertIn(
            "ssl_verify_upstream_trusted_ca=/etc/host-ca.crt", execvp.call_args.args[1]
        )

    def test_upstream_trust_defaults_to_system_bundle(self) -> None:
        """Verify upstream servers against the system CA bundle when the service names none."""
        with (
            unittest.mock.patch.dict(os.environ),
            unittest.mock.patch.object(os, "execvp") as execvp,
        ):
            os.environ.pop("SSL_CERT_FILE", None)
            agent_proxy.main()
        self.assertIn(
            f"ssl_verify_upstream_trusted_ca={agent_proxy.SYSTEM_CA_BUNDLE}",
            execvp.call_args.args[1],
        )

    def test_published_bundle_extends_service_trust(self) -> None:
        """Publish the CA bundle the service trusts, followed by the proxy's own CA."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            trusted = root / "host-ca.crt"
            trusted.write_text("HOST CA\n")
            own = root / "own-ca.pem"
            own.write_text("OWN CA\n")
            with (
                unittest.mock.patch.dict(
                    os.environ,
                    {"SSL_CERT_FILE": str(trusted), "RUNTIME_DIRECTORY": directory},
                ),
                unittest.mock.patch.object(agent_proxy, "CA_CERT", own),
            ):
                agent_proxy.running()
            self.assertEqual(
                (root / "ca-bundle.crt").read_text(), "HOST CA\n\nOWN CA\n"
            )


def resolving(
    *sockaddrs: tuple[str, int] | tuple[str, int, int, int],
) -> contextlib.AbstractContextManager[unittest.mock.AsyncMock]:
    """Make the running loop resolve any name to the given socket addresses, in order."""
    infos = [(0, 0, 0, "", sockaddr) for sockaddr in sockaddrs]
    return unittest.mock.patch.object(
        asyncio.get_running_loop(),
        "getaddrinfo",
        unittest.mock.AsyncMock(return_value=infos),
    )


def proxy_environment(
    proxies: dict[str, str],
) -> contextlib.AbstractContextManager[dict[str, str]]:
    """Replace the proxy variables of the environment by proxies."""
    kept = {
        name: value
        for name, value in os.environ.items()
        if not name.lower().endswith("_proxy")
    }
    return unittest.mock.patch.dict(os.environ, kept | proxies, clear=True)


@contextlib.asynccontextmanager
async def parent_proxy(
    answer: bytes | None,
) -> collections.abc.AsyncGenerator[tuple[str, list[bytes]]]:
    """Run a parent proxy on loopback sending answer to each request then closing, or with a None answer leaving it unanswered until the client closes, and yield its URL and the request heads it receives."""
    heads: list[bytes] = []

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Record the request head, then send the answer, or wait for the client to close, and close."""
        heads.append(await reader.readuntil(b"\r\n\r\n"))
        if answer is None:
            await reader.read()
        else:
            writer.write(answer)
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        host, port = server.sockets[0].getsockname()[:2]
        yield f"http://{host}:{port}", heads


def run_probe(scenario: Scenario, route: Route = Route.DIRECT) -> None:
    """Run a scenario of the agent-proxy probe, its upstream connections taking route, in private user, mount and network namespaces and raise if it fails."""
    result = subprocess.run(
        [
            "unshare",
            "-rnm",
            sys.executable,
            str(PROBE_PATH),
            str(AGENT_PROXY_PATH),
            agent_proxy.LISTEN_HOST,
            agent_proxy.LISTEN_PORT,
            scenario,
            route,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"Probe failed ({result.returncode}): {result.stderr}")


@unittest.skipUnless(INTEGRATION_ENABLED, SKIP_REASON)
class TunnelTests(unittest.TestCase):
    """Tests of tunnels through a real proxy."""

    def test_tunnels_to_loopback_refused(self) -> None:
        """Answer 502 to tunnels to any spelling of loopback without reaching it, while opening others."""
        run_probe(Scenario.LOOPBACK_REFUSAL)

    def test_server_greeting_relayed(self) -> None:
        """Relay a greeting the upstream sends before the client sends anything."""
        run_probe(Scenario.SERVER_GREETING)

    def test_github_api_request_intercepted(self) -> None:
        """Send a GitHub API request upstream with the token, streaming its body there and its response back."""
        run_probe(Scenario.INTERCEPTION)

    def test_healthy_tunnel_kept_open(self) -> None:
        """Keep a silent tunnel open while its upstream path stays alive."""
        run_probe(Scenario.HEALTHY)

    def test_waiting_tunnel_closed(self) -> None:
        """Close a tunnel waiting for an answer once its upstream path dies."""
        run_probe(Scenario.WAITING)

    def test_unacknowledged_tunnel_closed(self) -> None:
        """Close a tunnel whose bytes sent after its upstream path died stay unacknowledged."""
        run_probe(Scenario.UNACKNOWLEDGED)


@unittest.skipUnless(INTEGRATION_ENABLED, SKIP_REASON)
class ParentTunnelTests(unittest.TestCase):
    """Tests of tunnels through a real proxy chained to a parent proxy."""

    def test_tunnels_to_loopback_refused(self) -> None:
        """Answer 502 to tunnels to any spelling of loopback without asking the parent proxy, while opening others through it."""
        run_probe(Scenario.LOOPBACK_REFUSAL, Route.PARENT)

    def test_server_greeting_relayed(self) -> None:
        """Relay a greeting the upstream sends through the parent proxy before the client sends anything."""
        run_probe(Scenario.SERVER_GREETING, Route.PARENT)

    def test_github_api_request_intercepted(self) -> None:
        """Send a GitHub API request with the token through a tunnel the parent proxy opens by name."""
        run_probe(Scenario.INTERCEPTION, Route.PARENT)

    def test_waiting_tunnel_closed(self) -> None:
        """Close a tunnel waiting for an answer once the path to the parent proxy dies."""
        run_probe(Scenario.WAITING, Route.PARENT)


if __name__ == "__main__":
    unittest.main()
