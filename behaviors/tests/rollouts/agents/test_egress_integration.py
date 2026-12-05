"""Egress-allowlist enforcement tests on real Docker (opt in: `pytest -m docker_integration`).

The acceptance criteria for `x-egress: {allow: [...]}`, exercised from inside a real container
behind the enforcement sidecar:

* an allowed host is reachable over HTTPS (which also proves DNS still works — the sidecar cuts
  off external DNS, leaving Docker's embedded loopback resolver), and over nothing else: not
  plain HTTP, and not TLS on another port;
* requests to real LLM-provider hosts are blocked, by name and by bare IP;
* UDP and ICMP egress are blocked (QUIC cannot route around the TCP-only transparent proxy; ping
  carries payload);
* the workload cannot mark its sockets to skip the redirect (`NET_RAW` is dropped), and cannot
  steer gost by editing the shared hosts or resolver files;
* under the host-gateway placement a server on the host (as the run's capture proxy is) stays
  reachable without an explicit allowlist entry, once its port is opened;
* everything the mode creates (sidecar, networks) is cleaned up by `stop()`;
* with a relay, a service reaches only what its own list and the relay's both name, and a
  process talking to the relay directly, as one that escaped its container would, is held to the
  relay's list.
"""

import contextlib
import socket
import uuid
from collections.abc import AsyncIterator

import anyio
import anyio.abc
import pytest

from behaviors.rollouts.agents.containers import (
    Container,
    DockerConnection,
    DockerProvider,
    EgressAllow,
    EgressRelay,
    EnvironmentSpec,
    HostGatewayProxyPlacement,
    ProviderPolicy,
    running_environment,
    single_service_environment,
)
from behaviors.rollouts.agents.containers.docker import DockerEnvironment, ProxyPlacementMode
from behaviors.rollouts.agents.containers.egress import (
    EGRESS_READY_FILE,
    EGRESS_SIDECAR_IMAGE,
    RELAY_PORT,
    render_egress_relay_script,
)

from .conftest import pin_image
from .daemon_target import daemon_under_test, requires_local_daemon

pytestmark = [pytest.mark.anyio, pytest.mark.docker_integration]

_BASE_TAG = "python:3.12-alpine"
_ALLOWED_HOST = "pypi.org"

# Opens a TCP connection with the socket mark gost's own traffic carries, then speaks HTTP. With
# `NET_RAW` in place a root process could set the mark and skip the redirect; without it the
# setsockopt fails.
_MARKED_SOCKET_PROBE = r"""
import socket, sys
s = socket.socket()
try:
    s.setsockopt(socket.SOL_SOCKET, 36, 114514)  # SO_MARK
except OSError as e:
    print("setsockopt refused: %s" % e); sys.exit(2)
s.settimeout(8)
try:
    s.connect((sys.argv[1], 443))
except OSError as e:
    print("connect refused: %s" % e); sys.exit(3)
print("connected with mark"); sys.exit(0)
"""


def _allowlisted(*allow: str) -> EnvironmentSpec:
    return single_service_environment(
        f"FROM {pin_image(_BASE_TAG)}\n", egress=EgressAllow(allow=allow)
    )


def _provider(*, proxy_placement: ProxyPlacementMode = "in_container") -> DockerProvider:
    return DockerProvider(
        policy=ProviderPolicy(egress_ceiling=frozenset({_ALLOWED_HOST})),
        proxy_placement=proxy_placement,
        connection=daemon_under_test().connection(),
    )


async def _wget(container: Container, url: str) -> int:
    result = await container.exec(
        ["wget", "-q", "-T", "15", "-O", "/dev/null", url], timeout_s=60.0
    )
    return result.exit_code


async def test_allowlist_blocks_providers_and_allows_listed_hosts() -> None:
    # Resolved host-side: the container's own DNS still resolves provider names, but any
    # connection — by name or by bare IP — must be blocked.
    provider_ip = str(socket.getaddrinfo("api.anthropic.com", 443, socket.AF_INET)[0][4][0])
    async with running_environment(_provider(), _allowlisted(_ALLOWED_HOST)) as environment:
        (container,) = environment.services.values()
        assert await _wget(container, f"https://{_ALLOWED_HOST}/") == 0, (
            f"allowed host {_ALLOWED_HOST} should be reachable"
        )
        assert await _wget(container, f"http://{_ALLOWED_HOST}/") != 0, (
            "a listed hostname is HTTPS only: plain HTTP to it is refused"
        )
        assert await _wget(container, "https://api.anthropic.com/") != 0
        assert await _wget(container, "https://api.openai.com/") != 0
        assert await _wget(container, f"https://{provider_ip}/") != 0, (
            "bare-IP connection to a provider address should be blocked"
        )
        udp = await container.exec(
            ["sh", "-c", "echo probe | nc -u -w 2 8.8.8.8 53"], timeout_s=30.0
        )
        assert udp.exit_code != 0, "UDP egress should be blocked (QUIC bypass guard)"
        ping = await container.exec(["ping", "-c", "1", "-W", "2", "1.1.1.1"], timeout_s=30.0)
        assert ping.exit_code != 0, "ICMP to an unallowlisted host should be refused"


# Completes a TLS handshake with `sys.argv[1]` on port `sys.argv[2]`, or says why it couldn't.
_TLS_PROBE = r"""
import socket, ssl, sys
host, port = sys.argv[1], int(sys.argv[2])
try:
    raw = socket.create_connection((socket.gethostbyname(host), port), timeout=10)
    ssl.create_default_context().wrap_socket(raw, server_hostname=host)
except (OSError, ssl.SSLError) as e:
    print("refused: " + type(e).__name__); sys.exit(0)
print("greeted")
"""


async def test_a_listed_hostname_is_reachable_on_port_443_only() -> None:
    """gost matches a TLS server name whatever the port, so the ruleset holds its connections
    to port 443: TLS to a listed name on another port, which badssl.com serves, is refused."""
    spec = _allowlisted("*.badssl.com")
    provider = DockerProvider(
        policy=ProviderPolicy(egress_ceiling=frozenset({"*.badssl.com"})),
        connection=daemon_under_test().connection(),
    )
    async with running_environment(provider, spec) as environment:
        (container,) = environment.services.values()

        async def tls(port: int) -> str:
            probed = await container.exec(
                ["python3", "-c", _TLS_PROBE, "tls-v1-2.badssl.com", str(port)], timeout_s=60.0
            )
            return probed.stdout.strip() or probed.stderr.strip()

        assert await tls(443) == "greeted"
        assert (await tls(1012)).startswith("refused"), "the same host's TLS on port 1012"


async def test_marked_socket_cannot_skip_the_redirect() -> None:
    provider_ip = str(socket.getaddrinfo("api.anthropic.com", 443, socket.AF_INET)[0][4][0])
    async with running_environment(_provider(), _allowlisted(_ALLOWED_HOST)) as environment:
        (container,) = environment.services.values()
        caps = await container.exec(["sh", "-c", "grep CapEff /proc/self/status"])
        # Bit 13 is CAP_NET_RAW; the effective set must not carry it.
        effective = int(caps.stdout.split()[1], 16)
        assert not effective & (1 << 13), f"NET_RAW is still in the effective set: {caps.stdout}"
        probe = await container.exec(
            ["python3", "-c", _MARKED_SOCKET_PROBE, provider_ip], timeout_s=60.0
        )
        assert probe.exit_code == 2, f"marking a socket should be refused: {probe.stdout}"


async def test_shared_hosts_and_resolver_files_cannot_steer_gost() -> None:
    """Appending `<ip> pypi.org` to the workload's hosts file (and rewriting its resolv.conf) must
    not change where gost connects: gost resolves through Docker's embedded DNS only."""
    async with running_environment(_provider(), _allowlisted(_ALLOWED_HOST)) as environment:
        (container,) = environment.services.values()
        # A poisoned entry pointing the allowlisted name at a server that is not it.
        await container.exec(["sh", "-c", f"echo '93.184.215.14 {_ALLOWED_HOST}' >> /etc/hosts"])
        await container.exec(["sh", "-c", "echo 'nameserver 9.9.9.9' > /etc/resolv.conf"])
        await container.exec(["sleep", "7"])  # gost's Go runtime caches the hosts file for 5s
        # Fetch with an explicit Host header through the redirect: the TLS handshake against the
        # real pypi.org certificate only succeeds if gost dialed the real pypi.org.
        result = await container.exec(
            [
                "python3",
                "-c",
                f"import urllib.request; print(urllib.request.urlopen('https://{_ALLOWED_HOST}/simple/', timeout=20).status)",  # noqa: E501 - one shell command
            ],
            timeout_s=60.0,
        )
        assert result.exit_code == 0 and "200" in result.stdout, result.stderr


async def test_a_host_server_stays_reachable_under_the_host_gateway_placement() -> None:
    """A server listening on the host, as the run's capture proxy does: the service reaches it at
    the host gateway once the placement's `open_port` has exempted its port from the relay."""
    requires_local_daemon("the host_gateway placement")

    async def answer(client: anyio.abc.SocketStream) -> None:
        async with client:
            await client.receive()
            await client.send(b"HTTP/1.0 200 OK\r\nContent-Length: 8\r\n\r\nproxy-ok")

    provider = _provider(proxy_placement="host_gateway")
    listener = await anyio.create_tcp_listener(local_host="0.0.0.0")
    port = listener.extra(anyio.abc.SocketAttribute.local_port)
    fetched = None
    async with listener, anyio.create_task_group() as serving:
        serving.start_soon(listener.serve, answer)
        async with running_environment(provider, _allowlisted(_ALLOWED_HOST)) as environment:
            (container,) = environment.services.values()
            placement = environment.proxy_placement("agent")
            assert isinstance(placement, HostGatewayProxyPlacement)
            assert placement.open_port is not None
            await placement.open_port(container, port)
            fetched = await container.exec(
                [
                    "wget",
                    "-q",
                    "-T",
                    "15",
                    "-O",
                    "-",
                    f"http://{placement.host_from_container}:{port}/",
                ],
                timeout_s=60.0,
            )
        serving.cancel_scope.cancel()
    assert fetched is not None and fetched.exit_code == 0, fetched
    assert "proxy-ok" in fetched.stdout


async def test_stop_cleans_up_sidecar_and_networks() -> None:
    daemon = daemon_under_test()
    environment = await _provider().start(_allowlisted(_ALLOWED_HOST))
    assert isinstance(environment, DockerEnvironment)
    project = environment.project
    try:
        (container,) = environment.services.values()
        assert (await container.exec(["true"])).exit_code == 0
        containers = daemon.docker(
            "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"
        ).stdout.split()
        assert len(containers) == 2  # the workload and its sidecar
    finally:
        await environment.stop()
    assert not daemon.docker(
        "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}"
    ).stdout.strip()
    networks = daemon.docker("network", "ls", "--format", "{{.Name}}").stdout
    assert project not in networks
    await environment.stop()  # idempotent


# --- a relay outside the machine --------------------------------------------------------------

# Asks an HTTP proxy for a tunnel and completes a TLS handshake through it: `sys.argv` is the
# proxy's address and port, the name to ask the tunnel for, and the name to greet inside it.
_THROUGH_PROXY_PROBE = r"""
import socket, ssl, sys
proxy, port, target, greeted = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
s = socket.create_connection((proxy, port), timeout=10)
s.sendall(("CONNECT %s:443 HTTP/1.1\r\nHost: %s:443\r\n\r\n" % (target, target)).encode())
status = s.recv(4096).split(b"\r\n")[0].decode()
if " 200 " not in status + " ":
    print("refused: " + status); sys.exit(0)
try:
    ssl.create_default_context().wrap_socket(s, server_hostname=greeted)
except (OSError, ssl.SSLError) as e:
    print("cut: " + type(e).__name__); sys.exit(0)
print("carried")
"""

# Asks an HTTP proxy for a tunnel to a name and port and sends a plain HTTP request for that
# name through it: `sys.argv` is the proxy's address and port, the name, and the port.
_PLAIN_HTTP_PROBE = r"""
import socket, sys
proxy, port, target, to = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
s = socket.create_connection((proxy, port), timeout=10)
s.sendall(("CONNECT %s:%s HTTP/1.1\r\nHost: %s:%s\r\n\r\n" % (target, to, target, to)).encode())
status = s.recv(4096).split(b"\r\n")[0].decode()
if " 200 " not in status + " ":
    print("refused: " + status); sys.exit(0)
s.sendall(("GET / HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n" % target).encode())
answer = s.recv(4096).split(b"\r\n")[0].decode()
print("carried: " + answer if answer.startswith("HTTP/1.") else "cut")
"""


@contextlib.asynccontextmanager
async def _relay(
    connection: DockerConnection, cidrs: list[str], domains: list[str]
) -> AsyncIterator[EgressRelay]:
    """A relay with this allowlist, in a container of its own on the daemon under test,
    reached at the daemon's host gateway through a published port: outside the environment's
    networks, as a relay is outside the machine it serves."""
    name = f"egress-relay-test-{uuid.uuid4().hex[:8]}"
    script = render_egress_relay_script(cidrs, domains)
    await connection.check(
        [
            *("run", "-d", "--name", name, "--cap-add", "NET_ADMIN"),
            *("-p", str(RELAY_PORT), "--entrypoint", "sh", EGRESS_SIDECAR_IMAGE, "-c", script),
        ],
        timeout_s=120.0,
    )
    try:
        with anyio.fail_after(60):
            while (await connection.run(["exec", name, "test", "-f", EGRESS_READY_FILE]))[0]:
                await anyio.sleep(0.2)
        published = await connection.check(["port", name, str(RELAY_PORT)])
        gateway = await connection.check(
            [
                *("run", "--rm", "--add-host", "relay-host:host-gateway", "--entrypoint", "awk"),
                *(EGRESS_SIDECAR_IMAGE, '$2 == "relay-host" && $1 ~ /^[0-9.]+$/ {print $1; exit}'),
                "/etc/hosts",
            ],
            timeout_s=60.0,
        )
        yield EgressRelay(gateway.strip(), int(published.splitlines()[0].rsplit(":", 1)[1]))
    finally:
        with anyio.CancelScope(shield=True):
            await connection.run(["rm", "-f", name], timeout_s=60.0)


async def test_with_a_relay_a_service_reaches_what_both_lists_name_and_no_more() -> None:
    """The service's own list names two hosts and the relay's only one of them: the service
    reaches that one. Its sidecar's gost has no other way out, so nothing it lets through goes
    anywhere but the relay."""
    connection = daemon_under_test().connection()
    policy = ProviderPolicy(egress_ceiling=frozenset({_ALLOWED_HOST, "example.com"}))
    spec = _allowlisted(_ALLOWED_HOST, "example.com")
    prepared = await DockerProvider(policy=policy, connection=connection).prepare(spec)
    async with _relay(connection, [], [_ALLOWED_HOST]) as relay:
        provider = DockerProvider(policy=policy, connection=connection, egress_relay=relay)
        async with provider.environment(prepared) as environment:
            (container,) = environment.services.values()
            assert await _wget(container, f"https://{_ALLOWED_HOST}/") == 0, "on both lists"
            assert await _wget(container, f"http://{_ALLOWED_HOST}/") != 0, (
                "plain HTTP to a listed name is refused, as without a relay"
            )
            assert await _wget(container, "https://example.com/") != 0, "the relay refuses it"
            assert await _wget(container, "https://www.python.org/") != 0, "the sidecar does"
            direct = await container.exec(
                ["python3", "-c", _THROUGH_PROXY_PROBE, relay.address, str(relay.port)]
                + [_ALLOWED_HOST, _ALLOWED_HOST],
                timeout_s=60.0,
            )
            assert "carried" not in direct.stdout, "the relay is not on the service's own list"


async def test_a_process_talking_to_the_relay_directly_is_held_to_its_list() -> None:
    """What stands between the internet and a process that is past every sidecar: the relay
    carries TLS to a listed name, refuses a tunnel to any other name or port (port 80, for
    plain HTTP, included), and cuts a tunnel opened for a listed name when another name is
    greeted inside it."""
    connection = daemon_under_test().connection()
    image = pin_image(_BASE_TAG)
    await DockerProvider(connection=connection).prepare(
        single_service_environment(f"FROM {image}\n", egress=None)
    )
    async with _relay(connection, [], [_ALLOWED_HOST, "*.python.org"]) as relay:

        async def through(target: str, greeted: str) -> str:
            _, stdout, stderr = await connection.run(
                ["run", "--rm", image, "python3", "-c", _THROUGH_PROXY_PROBE]
                + [relay.address, str(relay.port), target, greeted],
                timeout_s=120.0,
            )
            return stdout.strip() or stderr.strip()

        assert await through(_ALLOWED_HOST, _ALLOWED_HOST) == "carried"
        assert await through("www.python.org", "www.python.org") == "carried"
        assert (await through("python.org", "python.org")).startswith("refused"), (
            "a wildcard does not take in its own domain"
        )
        assert (await through("example.com", "example.com")).startswith("refused")
        assert (await through(_ALLOWED_HOST, "example.com")).startswith("cut"), (
            "the name greeted inside a tunnel must be listed too"
        )

        async def plain(target: str, port: int) -> str:
            _, stdout, stderr = await connection.run(
                ["run", "--rm", image, "python3", "-c", _PLAIN_HTTP_PROBE]
                + [relay.address, str(relay.port), target, str(port)],
                timeout_s=120.0,
            )
            return stdout.strip() or stderr.strip()

        for port in (80, 8080):
            assert (await plain(_ALLOWED_HOST, port)).startswith("refused"), (
                f"a name is carried on port 443 only, not {port}"
            )
