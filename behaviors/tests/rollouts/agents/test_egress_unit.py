"""Unit tests for the egress-allowlist sidecar pieces that don't need a Docker daemon."""

import pytest

from behaviors.rollouts.agents.containers import DEFAULT_CODING_ALLOWED_HOSTS
from behaviors.rollouts.agents.containers.egress import (
    EGRESS_READY_FILE,
    GOST_PORT,
    RELAY_PORT,
    EgressRelay,
    render_direct_host_gateway_rule,
    render_egress_relay_script,
    render_egress_sidecar_script,
    render_uplink_sidecar_script,
    validate_allowlist_entry,
)


def _listed(script: str) -> list[str]:
    """The rules a script writes to gost's allowlist file."""
    return (
        script.split("allowlist.txt <<'ALLOWLIST_EOF'\n")[1]
        .split("\nALLOWLIST_EOF")[0]
        .splitlines()
    )


def test_script_embeds_every_allowlist_entry_and_ready_file() -> None:
    """A hostname with its one port, an address as it is (any port)."""
    script = render_egress_sidecar_script(
        ("pypi.org", "*.githubusercontent.com", "10.0.0.0/8", "1.1.1.1")
    )
    assert _listed(script) == [
        "pypi.org:443",
        "*.githubusercontent.com:443",
        "10.0.0.0/8",
        "1.1.1.1",
    ]
    assert EGRESS_READY_FILE in script


def test_a_hostname_is_held_to_port_443_and_an_address_to_none() -> None:
    """gost applies the port of a hostname's rule to plain HTTP but matches a TLS server name
    on any port, so the ruleset holds gost's own connections too: past the private space, a
    listed address on any port, and otherwise port 443 and nothing else."""
    script = render_egress_sidecar_script(
        ("pypi.org", "1.1.1.1", "10.9.1.0/24"), internal_cidrs=("172.20.0.0/16",)
    )
    private = "169.254.0.0/16, 172.20.0.0/16 } reject"
    addresses = "meta mark 114514 ip daddr { 1.1.1.1/32, 10.9.1.0/24 } accept"
    port = "meta mark 114514 tcp dport 443 accept"
    assert script.index(private) < script.index(addresses) < script.index(port)
    assert script.index(port) < script.index("meta mark 114514 reject\n")
    assert "meta mark 114514 accept" not in script, "no connection of gost's own on another port"
    names_only = render_egress_sidecar_script(("pypi.org",))
    assert "meta mark 114514 ip daddr {  }" not in names_only
    assert port in names_only


def test_script_installs_enforcement_before_starting_gost() -> None:
    # Fail-closed startup: with rules in place first, TCP is redirected to a not-yet-listening
    # port (refused) rather than leaving a window of unfiltered egress.
    script = render_egress_sidecar_script(("example.com",))
    assert script.index("nft --file") < script.index("/bin/gost")
    assert script.index("/bin/gost") < script.index("touch")


def test_gost_resolves_through_docker_dns_only() -> None:
    script = render_egress_sidecar_script(("example.com",))
    assert "resolver: docker-dns" in script
    assert "addr: 127.0.0.11" in script
    assert "hosts:" not in script.split("resolvers:")[1]


def test_icmp_and_non_tcp_are_dropped_or_rejected() -> None:
    script = render_egress_sidecar_script(("example.com",))
    assert "ip protocol icmp drop" in script
    assert "meta l4proto != tcp reject" in script
    assert "icmp accept" not in script


def test_marked_traffic_may_not_enter_private_space_unless_listed() -> None:
    script = render_egress_sidecar_script(
        ("example.com", "10.9.1.0/24"), internal_cidrs=("172.20.0.0/16",)
    )
    reject = "meta mark 114514 ip daddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16, 172.20.0.0/16 } reject"  # noqa: E501 - one nft rule
    accept = "meta mark 114514 ip daddr 10.9.1.0/24 accept"
    assert reject in script and accept in script
    assert script.index(accept) < script.index(reject)
    assert script.index(reject) < script.index("meta mark 114514 tcp dport 443 accept")


def test_internal_cidrs_bypass_gost_for_unmarked_traffic() -> None:
    script = render_egress_sidecar_script(
        ("example.com",), internal_cidrs=("172.20.0.0/16", "172.21.0.0/16")
    )
    for cidr in ("172.20.0.0/16", "172.21.0.0/16"):
        assert f"ip daddr {cidr} return" in script
        assert f"\n    ip daddr {cidr} accept" in script
    # Peers reach the workload's own listeners, but not gost's port or the proxy listener's.
    assert (
        f'iifname != "lo" tcp dport {{ {GOST_PORT}, 8971 }} reject'
        in render_egress_sidecar_script(("example.com",), local_only_ports=(8971,))
    )


def test_no_internal_networks_gives_the_single_container_form() -> None:
    assert render_egress_sidecar_script(("pypi.org",)) == render_egress_sidecar_script(
        ("pypi.org",), internal_cidrs=(), local_only_ports=()
    )


def test_uplink_sidecar_script_only_guards_the_loopback_only_ports() -> None:
    script = render_uplink_sidecar_script([8971, GOST_PORT])
    assert f'iifname != "lo" tcp dport {{ 8971, {GOST_PORT} }} reject' in script
    assert "gost" not in script and "redirect" not in script and "nat" not in script
    assert EGRESS_READY_FILE in script
    with pytest.raises(ValueError, match="at least one"):
        render_uplink_sidecar_script([])


def test_host_gateway_is_resolved_once_and_mapped_for_gost() -> None:
    script = render_egress_sidecar_script(("pypi.org",), host_gateway="host.docker.internal")
    # The name passes the bypass on any port (the mapping dials it); the others keep theirs.
    assert _listed(script) == ["pypi.org:443", "host.docker.internal"]
    assert "/etc/hosts" in script and '$2 == "host.docker.internal"' in script
    assert 'echo "$hg_ip" >> /opt/egress/allowlist.txt' in script
    assert "hosts: host-gateway" in script and "hostname: host.docker.internal" in script
    assert "meta mark 114514 ip daddr $hg_ip accept" in script


@pytest.mark.parametrize(
    "entry",
    [
        "example.com",
        "*.example.com",
        "sub-domain.example-site.org",
        "1.2.3.4",
        "10.0.0.0/8",
        "2606:4700::1111",
        "2606:4700::/32",
        "xn--bcher-kva.example",
    ],
)
def test_valid_allowlist_entries(entry: str) -> None:
    assert validate_allowlist_entry(entry) == entry


@pytest.mark.parametrize(
    "entry",
    [
        "",
        "two words",
        "host\nALLOWLIST_EOF",
        "$(reboot)",
        "back\\slash",
        "quo'te",
        "under_score",
        "a$b",
        # Forms gost would read as rules but the policy's coverage check does not model.
        ".example.com",
        "example.com.",
        "a..example.com",
        "*",
        "*example.com",
        "exa*mple.com",
        "example.com:443",
        "example.com/24",
        "1.2.3.4/33",
    ],
)
def test_invalid_allowlist_entries_are_rejected(entry: str) -> None:
    with pytest.raises(ValueError, match="allowlist entry"):
        validate_allowlist_entry(entry)


def test_invalid_entry_or_cidr_fails_script_rendering() -> None:
    with pytest.raises(ValueError, match="allowlist entry"):
        render_egress_sidecar_script(("fine.example.com", "not fine"))
    with pytest.raises(ValueError, match="internal CIDR"):
        render_egress_sidecar_script(("example.com",), internal_cidrs=("172.20.0.0/16; rm -rf /",))


def test_default_coding_allowlist_is_well_formed() -> None:
    assert DEFAULT_CODING_ALLOWED_HOSTS
    for host in DEFAULT_CODING_ALLOWED_HOSTS:
        assert validate_allowlist_entry(host) == host


def test_direct_host_gateway_rule_exempts_one_port() -> None:
    command = render_direct_host_gateway_rule("host.docker.internal", 53691)
    assert "host.docker.internal" in command
    assert "nft insert rule inet egress output" in command
    assert 'ip daddr "$gw" tcp dport 53691 return' in command


@pytest.mark.parametrize("port", [0, -1, 65536])
def test_direct_host_gateway_rule_rejects_bad_ports(port: int) -> None:
    with pytest.raises(ValueError):
        render_direct_host_gateway_rule("host.docker.internal", port)


def test_direct_host_gateway_rule_rejects_an_unsafe_hostname() -> None:
    with pytest.raises(ValueError):
        render_direct_host_gateway_rule("host.docker.internal; rm -rf /", 8080)


# --- a relay outside the machine --------------------------------------------------------------


def test_a_sidecar_with_a_relay_sends_everything_it_lets_through_to_the_relay() -> None:
    """gost names each destination to the relay and resolves nothing itself; its own
    connections may reach the relay and nothing else, whatever the allowlist names."""
    relay = EgressRelay("203.0.113.7", 4000)
    script = render_egress_sidecar_script(
        ("pypi.org", "10.9.1.0/24"), internal_cidrs=("172.20.0.0/16",), relay=relay
    )
    assert "      chain: relay\n" in script and "addr: 203.0.113.7:4000" in script
    assert "connector:\n              type: http" in script
    assert "sockopts:\n              mark: 114514" in script, "or the dial loops back into gost"
    assert "resolver" not in script and "127.0.0.11" not in script
    to_relay = "meta mark 114514 ip daddr 203.0.113.7 tcp dport 4000 accept"
    assert script.index(to_relay) < script.index("meta mark 114514 reject\n")
    assert "meta mark 114514 accept" not in script, "no other route for gost's own connections"
    assert "ip daddr 10.9.1.0/24 accept" not in script, "a listed private address goes there too"
    assert _listed(script) == ["pypi.org:443", "10.9.1.0/24"], "the service's own list first"
    assert "ip daddr 172.20.0.0/16 return" in script, "peers are still reached directly"


def test_a_sidecar_without_a_relay_is_unchanged_by_the_option() -> None:
    plain = render_egress_sidecar_script(("pypi.org",), internal_cidrs=("172.20.0.0/16",))
    assert plain == render_egress_sidecar_script(
        ("pypi.org",), internal_cidrs=("172.20.0.0/16",), relay=None
    )
    assert "chain: relay" not in plain and "chains:" not in plain
    assert "resolver: docker-dns" in plain
    assert "meta mark 114514 tcp dport 443 accept" in plain


def test_a_relay_is_an_address_and_a_port_and_excludes_a_host_gateway() -> None:
    assert EgressRelay("203.0.113.7").port == RELAY_PORT
    for address in ("relay.example", "2001:db8::1", "203.0.113.7/32", ""):
        with pytest.raises(ValueError):
            EgressRelay(address)
    for port in (0, 65536):
        with pytest.raises(ValueError, match="relay port"):
            EgressRelay("203.0.113.7", port)
    with pytest.raises(ValueError, match="no host gateway"):
        render_egress_sidecar_script(
            ("pypi.org",), host_gateway="host.docker.internal", relay=EgressRelay("203.0.113.7")
        )


def test_the_relay_carries_names_as_tls_on_443_and_addresses_on_any_port() -> None:
    """As a sidecar does: HTTPS to a listed name and no other port, plain HTTP included."""
    script = render_egress_relay_script(
        ["10.9.0.0/16", "1.1.1.1"], ["pypi.org", "*.pythonhosted.org"], port=4000
    )
    assert _listed(script) == [
        "pypi.org:443",
        "*.pythonhosted.org:443",
        "10.9.0.0/16",
        "1.1.1.1/32",
    ]
    assert 'addr: ":4000"' in script and "type: http" in script
    assert "sniffing: true" in script, "the name greeted inside a tunnel must be listed too"
    assert "whitelist: true" in script and EGRESS_READY_FILE in script
    assert script.index("nft --file") < script.index("/bin/gost"), "filtered before it listens"


def test_the_relay_does_not_follow_a_listed_name_into_private_space() -> None:
    """Private and link-local space is closed to the relay's own connections unless the
    allowlist names the address; answers to its clients and queries to the machine's resolvers
    are let through first."""
    script = render_egress_relay_script(["10.9.0.0/16", "1.1.1.1"], ["pypi.org"])
    reject = "ip daddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16 } reject"
    listed = "ip daddr 10.9.0.0/16 accept"
    assert listed in script and "ip daddr 1.1.1.1/32 accept" not in script
    assert script.index("ct state established,related accept") < script.index(listed)
    assert script.index("$dns_rule") < script.index(listed) < script.index(reject)
    assert "th dport 53 accept" in script and "/etc/resolv.conf" in script


@pytest.mark.parametrize(
    ("cidrs", "domains"),
    [
        (["2001:db8::/32"], []),
        (["not-an-address"], []),
        ([], ["10.0.0.1"]),
        ([], [".pypi.org"]),
        ([], ["pypi.org:8443"]),
        ([], ["py pi.org"]),
    ],
)
def test_the_relay_refuses_entries_it_could_not_enforce_as_meant(
    cidrs: list[str], domains: list[str]
) -> None:
    with pytest.raises(ValueError):
        render_egress_relay_script(cidrs, domains)
    with pytest.raises(ValueError, match="relay port"):
        render_egress_relay_script([], ["pypi.org"], port=0)


def test_a_relay_that_resolves_is_the_sidecars_resolver_and_dns_may_reach_it() -> None:
    """A workload resolves a name before it connects. Where the machine's own resolver answers
    for nothing, the relay does, and the container's resolver forwards to it from the sidecar's
    namespace: not redirected into gost, and let out although it is not gost's."""
    relay = EgressRelay("203.0.113.7", 4000, resolves=True)
    script = render_egress_sidecar_script(("pypi.org",), relay=relay)
    skip = "ip daddr 203.0.113.7 tcp dport 53 return"
    assert script.index(skip) < script.index("meta l4proto tcp redirect")
    accept = "ip daddr 203.0.113.7 meta l4proto { tcp, udp } th dport 53 accept"
    assert script.index(accept) < script.index("meta l4proto != tcp reject")
    plain = render_egress_sidecar_script(("pypi.org",), relay=EgressRelay("203.0.113.7", 4000))
    assert "dport 53" not in plain


def test_a_relay_can_answer_dns_for_the_names_it_carries_and_no_others() -> None:
    script = render_egress_relay_script(["1.1.1.1"], ["pypi.org", "*.python.org"], resolve=True)
    assert "\npypi.org\n*.python.org\nNAMES_EOF" in script, "the names, without the port"
    for mode in ("udp", "tcp"):
        assert f"name: egress-dns-{mode}" in script and f"mode: {mode}" in script
    assert script.count('addr: ":53"') == 2 and script.count("bypass: names") == 2
    assert "nodes:$forwarders" in script, "through the resolvers the machine is configured with"
    assert script.index("forwarders=") < script.index("cat > /opt/egress/gost.yaml")
    silent = render_egress_relay_script(["1.1.1.1"], ["pypi.org"])
    assert "egress-dns" not in silent and 'addr: ":53"' not in silent
