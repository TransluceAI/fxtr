"""Egress-allowlist enforcement for local Docker: a gost + nftables sidecar.

Mechanism (adapted from Harbor's docker egress-control sidecar — `harbor-framework/harbor`,
`src/harbor/environments/docker/harbor-docker-egress-control-sidecar/`, Apache-2.0; see
THIRD_PARTY_NOTICES.md): a workload container joins the network namespace of a sidecar container
that has CAP_NET_ADMIN, so all its traffic transits that namespace. Inside it, an nftables ruleset
redirects every locally-originated TCP connection to a transparent proxy (gost) that sniffs the TLS
SNI / HTTP Host of each connection and relays only those whose hostname matches the allowlist;
everything else is closed with zero bytes relayed. A listed hostname is reachable over HTTPS, on
port 443, and nothing else (`HOSTNAME_PORT`); a listed address on any port. Non-TCP egress is
rejected outright (so QUIC/UDP cannot route around the TCP redirect), ICMP included; loopback and
the internal networks the service is on are exempt from both the redirect and the rejection, so
peers are reached directly, kernel-routed, and Docker's embedded DNS resolver at 127.0.0.11 keeps
working (the sidecar must therefore run on a user-defined Docker network, where that resolver
exists).

Why this is fail-closed:

- An unlisted hostname is denied by default; a newly-introduced provider endpoint is blocked
  without anyone having to enumerate it.
- A bare-IP connection carries no SNI/Host to sniff; gost falls back to matching the literal
  destination address, which only passes if the allowlist contains that IP/CIDR.
- A faked SNI doesn't help: gost dials the *sniffed hostname*, not the original destination
  address, so claiming an allowed host's name while dialing a provider IP just connects to the
  allowed host.
- gost resolves that hostname through Docker's embedded DNS only, never through the namespace's
  `/etc/hosts` or `resolv.conf`: the workload shares those files with the sidecar and could
  otherwise point an allowlisted name at an address of its choosing. Resolution is IPv4-only,
  like the ruleset (Docker networks carry no IPv6 here, so an IPv6 answer would be unroutable).
- gost's own outbound connections (the marked traffic the redirect exempts) may not reach the
  internal networks, RFC 1918 space or link-local space unless the allowlist names that address:
  an allowlisted name that resolves to a private address cannot be used to reach a peer, the
  host or a metadata service through the sidecar.
- Protocols gost cannot sniff a hostname from (e.g. SSH) fall back to the destination address
  and are blocked; use HTTPS remotes for git.
- A hostname is held to port 443 twice over. Its rule in gost's list carries the port, which
  gost applies to a plain HTTP request (so HTTP to a listed name on port 80, or any other, is
  closed) but not to a TLS connection, whose server name it matches whatever the port. So the
  ruleset also holds gost's own connections to port 443 unless the destination is a listed
  address: TLS to a listed name on another port is dialed and refused there. Plain HTTP is
  left out on purpose: a provider's own allowlist of names carries TLS to 443 and nothing else
  (Modal's does), and a hostname grant should mean the same wherever the environment runs.
  Package managers that default to `http://` mirrors (`apt`) need `https://` sources, and
  the image needs CA certificates for them.
- The workload container runs without CAP_NET_ADMIN, so it cannot alter the ruleset even though
  it shares the namespace, and without CAP_NET_RAW, so it cannot set the socket mark that exempts
  gost's traffic (Linux lets a `NET_RAW` process do that since 5.17). If the sidecar dies, the
  namespace loses connectivity entirely rather than reverting to open egress.
- A peer sharing a network with the sidecar cannot dial gost's listener (or the run's proxy
  listener) to borrow the uplink: the input chain refuses those ports from any interface but
  loopback.

Modifications from Harbor (Apache-2.0 §4(b)): the allowlist is fixed at container start (no
hot-reload or runtime mode-switch machinery), the nftables ruleset is installed *before* gost
starts so there is no window of unfiltered egress, `fib daddr type local` is replaced with
`meta oifname "lo"` (locally-destined traffic routes via lo, and Docker Desktop's kernel lacks
the nft FIB module), ICMP is dropped, gost gets its own resolver, and the internal-network bypass,
the private-destination rule for marked traffic, the hostname's one port and the input-chain
rejects are additions.

One destination is exempted from the redirect after the fact: under the host-gateway proxy
placement, the capture proxy's port on the host gateway (`render_direct_host_gateway_rule`,
inserted by the environment once the proxy has bound). Relayed through gost, a model call would
outlive the harness that made it: gost's HTTP relay waits for the upstream response without
watching its own client, so the proxy could not learn that the harness had dropped the connection,
and stop the subject model, until the response ended. Direct TCP to that one port propagates the
close; every other destination stays behind gost and the allowlist. That placement is for
debugging, and it is not a boundary around the host: `render_egress_sidecar_script` allowlists
the gateway's name and address without a port (the one name not held to port 443), so the
workload reaches the host's other ports through gost, over plain HTTP too.

A sidecar is a boundary around a container, and a process that escapes its container is past it.
Where the machine the containers run on has no route of its own, the sidecars send what they let
through to a *relay* outside that machine (`EgressRelay`): gost names the destination to the relay
(an HTTP `CONNECT`) and resolves nothing itself, and its marked connections may go to the relay and
nowhere else. The relay is the same gost image run by `render_egress_relay_script` with the
allowlist of the whole machine: it resolves the name, refuses what is not listed (a name on any port
but 443), and reads the server name of each TLS connection it carries, so a tunnel opened for a
listed name can't be used to greet another. It is what an escaped process would have to get past, so
it runs where nothing untrusted does.
"""

import ipaddress
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

# The same digest-pinned image Harbor's sidecar builds on; it ships both gost and nft, so no
# custom sidecar image is needed — the entrypoint script below is passed inline.
EGRESS_SIDECAR_IMAGE = (
    "gogost/gost:3.2.7-nightly.20260602"
    "@sha256:afc0137758ab4ce399d47a299f9abbacbf522b52a17e59cbb4b4e7a1a66e9196"
)

# Touched by the sidecar only once enforcement is in place *and* gost is accepting connections;
# the sidecar's healthcheck tests for it, and workloads depend on the sidecar being healthy.
EGRESS_READY_FILE = "/tmp/egress-ready"

# A typical coding run's needs: package registries, apt mirrors for the Debian/Ubuntu-family images
# we use (all serve HTTPS, which is the only way a listed hostname is reached; the images' sources
# default to `http://`), and GitHub over HTTPS. Not a default anywhere: a spec lists exactly what it
# wants in its `x-egress`, and an operator may pass this as (part of) a provider policy's egress
# ceiling.
DEFAULT_CODING_ALLOWED_HOSTS: tuple[str, ...] = (
    # npm
    "registry.npmjs.org",
    # Python (pip/uv)
    "pypi.org",
    "files.pythonhosted.org",
    # apt (Debian and Ubuntu bases)
    "deb.debian.org",
    "security.debian.org",
    "archive.ubuntu.com",
    "security.ubuntu.com",
    "ports.ubuntu.com",
    # GitHub over HTTPS: remotes, API, archive downloads, raw/release asset CDNs
    "github.com",
    "api.github.com",
    "codeload.github.com",
    "*.githubusercontent.com",
)

GOST_PORT = 12345
_GOST_MARK = 114514
# The port a relay listens on unless told otherwise.
RELAY_PORT = 18080
# The one port on which a listed hostname is reachable: HTTPS. A sidecar and a relay both hold
# a name to it, as a provider's own allowlist of names does (Modal's lets through TLS to 443
# and nothing else), so a hostname grant means the same thing wherever an environment runs.
HOSTNAME_PORT = 443

# Address space gost's own connections may not enter unless the allowlist names the address:
# RFC 1918 private ranges and the link-local range (cloud metadata services live there).
PRIVATE_DESTINATIONS: tuple[str, ...] = (
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "169.254.0.0/16",
)

# Entries are gost bypass rules: a hostname (`example.com`), a wildcard domain
# (`*.example.com`), an IP, or a CIDR. The restricted charset (notably: no whitespace, quotes,
# dollar signs, or underscore) is also what makes embedding entries in the sidecar shell script
# safe — no entry can terminate the quoted heredoc or inject script text.
_ALLOWLIST_ENTRY_RE = re.compile(r"[A-Za-z0-9.*:/-]+")
# The two hostname forms, and nothing else gost would read as a rule: its matcher also takes
# `.example.com` (the domain and every subdomain) and free-form globs, which the policy's
# coverage check (`policy.entry_covered`) does not model.
_HOSTNAME_ENTRY_RE = re.compile(r"(\*\.)?[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*")

_IPV4_CIDR_RE = re.compile(r"[0-9]{1,3}(\.[0-9]{1,3}){3}/[0-9]{1,2}")
_HOSTNAME_RE = re.compile(r"[A-Za-z0-9.-]+")

# The sidecar's entire configuration, passed inline as `sh -c <script>` so the pinned upstream
# image can be used unmodified. The nftables ruleset is installed before gost starts, so there is
# no window of unfiltered egress: TCP redirected to a not-yet-listening port is refused.
_SIDECAR_SCRIPT_TEMPLATE = """\
set -eu
mkdir -p /opt/egress
{host_gateway_resolve}cat > /opt/egress/allowlist.txt <<'ALLOWLIST_EOF'
{allowlist_lines}
ALLOWLIST_EOF
{host_gateway_allow}cat > /opt/egress/gost.yaml <<GOST_EOF
services:
  - name: transparent-egress
    addr: ":{port}"
    bypass: allowlist
{resolver_ref}{gost_hosts_ref}    metadata:
      so_mark: {mark}
    handler:
      type: red
{chain_ref}      metadata:
        sniffing: true
        sniffing.timeout: 5s
        sniffing.fallback: true
        # gost's default (15s) bounds the wait for each relayed HTTP response; a model call can
        # take far longer to produce its first byte, and a timeout here resets the connection.
        readTimeout: 6h
    listener:
      type: red
bypasses:
  - name: allowlist
    whitelist: true
    file:
      path: /opt/egress/allowlist.txt
{resolvers_section}{gost_hosts_section}GOST_EOF
nft --file - <<NFT_EOF
table inet egress {{
  chain output {{
    type nat hook output priority dstnat; policy accept;
    meta mark {mark} return
    meta oifname "lo" return{nat_internal_bypass}{nat_dns_bypass}
    meta l4proto tcp redirect to :{port}
  }}
  chain egress {{
    type filter hook output priority filter; policy accept;
    meta oifname "lo" accept
{marked_rules}{filter_internal_bypass}{filter_dns_bypass}
    ip protocol icmp drop
    ip6 nexthdr icmpv6 drop
    meta l4proto != tcp reject
  }}
  chain input {{
    type filter hook input priority filter; policy accept;
    iifname != "lo" tcp dport {{ {local_only_ports} }} reject
  }}
}}
NFT_EOF
/bin/gost -C /opt/egress/gost.yaml &
gost_pid=$!
while ! netstat -tln | grep -q ':{port} '; do sleep 0.1; done
touch {ready_file}
wait "$gost_pid"
"""


# The sidecar for an `x-egress: full` service. It owns the service's network namespace like the
# gost sidecar does, but applies only the loopback-only rule for the run's proxy listener: peers
# on shared networks cannot reach it, everything else is routed as is.
_UPLINK_SIDECAR_SCRIPT_TEMPLATE = """\
set -eu
nft --file - <<NFT_EOF
table inet egress {{
  chain input {{
    type filter hook input priority filter; policy accept;
    iifname != "lo" tcp dport {{ {local_only_ports} }} reject
  }}
}}
NFT_EOF
touch {ready_file}
exec tail -f /dev/null
"""


_RESOLVER_REF = "    resolver: docker-dns\n"
_RESOLVERS_SECTION = """\
resolvers:
  - name: docker-dns
    nameservers:
      - addr: 127.0.0.11
        only: ipv4
"""
# With a relay, gost hands every connection it lets through to the relay, naming the
# destination as the workload did. The node's own socket carries the mark, as the service's
# do, or the connection to the relay would be redirected back into gost.
_CHAIN_REF = "      chain: relay\n"
_CHAINS_SECTION_TEMPLATE = """\
chains:
  - name: relay
    hops:
      - name: relay
        nodes:
          - name: relay
            addr: {address}:{port}
            connector:
              type: http
            dialer:
              type: tcp
            sockopts:
              mark: {mark}
"""


@dataclass(frozen=True)
class EgressRelay:
    """A relay outside the machine a sidecar runs on, which carries every connection the
    sidecar lets through and holds the machine as a whole to its own allowlist
    (`render_egress_relay_script`).

    Attributes:
        address: Its IPv4 address. A literal: with a relay nothing in the sidecar resolves a
            name.
        port: Its TCP port.
        resolves: Whether the relay also answers DNS queries, on port 53 of the same address,
            for the names it carries and no others. For a machine whose own resolver answers
            for nothing a workload asks: a workload has to resolve a name before it can
            connect to it, whatever then carries the connection. The sidecar's container is
            given the relay as its resolver, and its rules let DNS reach the relay.
    """

    address: str
    port: int = RELAY_PORT
    resolves: bool = False

    def __post_init__(self) -> None:
        ipaddress.IPv4Address(self.address)
        if not 0 < self.port < 65536:
            raise ValueError(f"invalid relay port {self.port!r}")


def render_uplink_sidecar_script(
    local_only_ports: Sequence[int], *, ready_file: str = EGRESS_READY_FILE
) -> str:
    """Render the entrypoint of the sidecar owning an unrestricted (`x-egress: full`) service's
    network namespace: no redirect and no gost, just `local_only_ports` (the run's proxy listener)
    refused from every interface but loopback."""
    ports = sorted(set(int(port) for port in local_only_ports))
    if not ports:
        raise ValueError("the uplink sidecar needs at least one loopback-only port")
    return _UPLINK_SIDECAR_SCRIPT_TEMPLATE.format(
        local_only_ports=", ".join(str(port) for port in ports), ready_file=ready_file
    )


def render_direct_host_gateway_rule(hostname: str, port: int) -> str:
    """The shell command, run inside the sidecar, that exempts TCP to `hostname`:`port` from the
    redirect to gost.

    `hostname` is resolved from the sidecar's own `/etc/hosts` (where the provider's `extra_hosts`
    put the host gateway), and the rule is inserted at the top of the nat chain the sidecar
    script installed, so it applies to connections opened from then on.
    """
    validate_allowlist_entry(hostname)  # also the shell-injection guard for the hostname
    if not 0 < port < 65536:
        raise ValueError(f"invalid port {port!r}")
    return (
        f"gw=$(awk -v h={hostname} '$1 ~ /^[0-9.]+$/ {{ for (i = 2; i <= NF; i++) "
        f"if ($i == h) {{ print $1; exit }} }}' /etc/hosts) "
        '&& test -n "$gw" '
        f'&& nft insert rule inet egress output ip daddr "$gw" tcp dport {port} return'
    )


def validate_allowlist_entry(entry: str) -> str:
    """Return `entry` if it is a well-formed allowlist rule, else raise ValueError.

    Valid forms are gost bypass rules: hostname, wildcard domain (`*.example.com`), IP address,
    or CIDR. A hostname has no empty label, so no leading or trailing dot, and `*` appears only
    as the leading `*.`. The validation doubles as the shell-injection guard for the sidecar
    script.
    """
    if not _ALLOWLIST_ENTRY_RE.fullmatch(entry) or not (
        _is_ip_or_cidr(entry) or _HOSTNAME_ENTRY_RE.fullmatch(entry)
    ):
        raise ValueError(
            f"invalid egress allowlist entry {entry!r}: expected a hostname, wildcard domain, "
            "IP, or CIDR"
        )
    return entry


def _is_ip_or_cidr(entry: str) -> bool:
    try:
        ipaddress.ip_network(entry, strict=False)
    except ValueError:
        return False
    return True


def _private_allowlisted(entries: Iterable[str]) -> list[str]:
    """The IP/CIDR entries of an allowlist that fall inside `PRIVATE_DESTINATIONS`."""
    private = [ipaddress.ip_network(cidr) for cidr in PRIVATE_DESTINATIONS]
    result: list[str] = []
    for entry in entries:
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            continue
        if isinstance(network, ipaddress.IPv4Network) and any(
            network.subnet_of(block)
            for block in private
            if isinstance(block, ipaddress.IPv4Network)
        ):
            result.append(str(network))
    return result


def _ipv4_allowlisted(entries: Iterable[str]) -> list[str]:
    """The IPv4 address and CIDR entries of an allowlist, as networks."""
    result: list[str] = []
    for entry in entries:
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            continue
        if isinstance(network, ipaddress.IPv4Network):
            result.append(str(network))
    return result


def render_egress_sidecar_script(
    allowed_hosts: Sequence[str],
    *,
    internal_cidrs: Sequence[str] = (),
    local_only_ports: Sequence[int] = (),
    host_gateway: str | None = None,
    relay: EgressRelay | None = None,
    ready_file: str = EGRESS_READY_FILE,
) -> str:
    """Render the sidecar entrypoint script enforcing `allowed_hosts`, fixed at start: a
    hostname or wildcard domain is reachable over HTTPS on port 443, an address or CIDR on any
    port.

    `internal_cidrs` are the IPv4 subnets of the internal networks the service is on: traffic to
    them bypasses gost (kernel-routed, any protocol) so peers are reached directly, and gost's own
    marked connections may not enter them. `local_only_ports` are TCP ports on this namespace that
    only loopback may reach (the run's proxy listener); gost's own port always is. `host_gateway`
    names the host as seen from the sidecar (`host.docker.internal`, mapped by the provider through
    `extra_hosts`): the name is allowlisted on any port (gost matches a plain-HTTP request by its
    `Host` header before dialing), the script reads its IPv4 address once at start from the
    sidecar's own hosts file, allowlists that address too, gives gost a static mapping for the name
    (the shared hosts file is never consulted), and exempts the address from the private-destination
    rule, so a proxy listening on the host stays reachable. With no internal networks, no extra
    ports and no gateway the script is the single-container form.

    `relay` is where gost sends every connection it lets through, for a machine with no route
    of its own (see the module docstring): gost then resolves no names, and its own
    connections may go to the relay and nowhere else, whatever the allowlist names. It can't
    be combined with `host_gateway`, which is a route of the machine's own.
    """
    if relay is not None and host_gateway is not None:
        raise ValueError("a sidecar with a relay has no host gateway to reach directly")
    entries = [validate_allowlist_entry(host) for host in allowed_hosts]
    # A hostname is listed with its one port; an address is reachable on any.
    rules = [entry if _is_ip_or_cidr(entry) else f"{entry}:{HOSTNAME_PORT}" for entry in entries]
    cidrs = list(internal_cidrs)
    for cidr in cidrs:
        if not _IPV4_CIDR_RE.fullmatch(cidr):
            raise ValueError(f"invalid internal CIDR {cidr!r}: expected an IPv4 CIDR")
    ports = [GOST_PORT, *sorted(set(int(port) for port in local_only_ports) - {GOST_PORT})]
    nat_bypass = "".join(f"\n    ip daddr {cidr} return" for cidr in cidrs)
    filter_bypass = "".join(f"\n    ip daddr {cidr} accept" for cidr in cidrs)
    marked_accepts = "".join(
        f"\n    meta mark {_GOST_MARK} ip daddr {cidr} accept"
        for cidr in _private_allowlisted(entries)
    )
    host_gateway_resolve = host_gateway_allow = gost_hosts_ref = gost_hosts_section = ""
    if host_gateway is not None:
        if not _HOSTNAME_RE.fullmatch(host_gateway):
            raise ValueError(f"invalid host gateway name {host_gateway!r}")
        if host_gateway not in rules:
            rules.append(host_gateway)
        # The IPv4 mapping from the sidecar's own hosts file (`extra_hosts` writes both an IPv4
        # and, on Docker Desktop, an IPv6 line; the ruleset below is IPv4).
        host_gateway_resolve = (
            f"hg_ip=$(awk '$2 == \"{host_gateway}\" && $1 ~ /^[0-9.]+$/ {{print $1; exit}}' "
            "/etc/hosts)\n"
            'test -n "$hg_ip"\n'
        )
        host_gateway_allow = 'echo "$hg_ip" >> /opt/egress/allowlist.txt\n'
        gost_hosts_ref = "    hosts: host-gateway\n"
        gost_hosts_section = (
            "hosts:\n"
            "  - name: host-gateway\n"
            "    mappings:\n"
            f"      - hostname: {host_gateway}\n"
            "        ip: $hg_ip\n"
        )
        marked_accepts += f"\n    meta mark {_GOST_MARK} ip daddr $hg_ip accept"
    if relay is None:
        # After the private space: a listed address on any port, and otherwise port 443 only.
        # gost holds a plain HTTP request to the port of its rule but not a TLS connection,
        # so this is what holds a hostname to its one port.
        listed = _ipv4_allowlisted(entries)
        listed_accept = (
            f"    meta mark {_GOST_MARK} ip daddr {{ {', '.join(listed)} }} accept\n"
            if listed
            else ""
        )
        marked_rules = (
            marked_accepts.removeprefix("\n")
            + ("\n" if marked_accepts else "")
            + f"    meta mark {_GOST_MARK} ip daddr "
            + f"{{ {', '.join([*PRIVATE_DESTINATIONS, *cidrs])} }} reject\n"
            + listed_accept
            + f"    meta mark {_GOST_MARK} tcp dport {HOSTNAME_PORT} accept\n"
            + f"    meta mark {_GOST_MARK} reject"
        )
        resolver_ref, resolvers_section, chain_ref, chains_section = (
            _RESOLVER_REF,
            _RESOLVERS_SECTION,
            "",
            "",
        )
    else:
        marked_rules = (
            f"    meta mark {_GOST_MARK} ip daddr {relay.address} tcp dport {relay.port} accept\n"
            f"    meta mark {_GOST_MARK} reject"
        )
        resolver_ref, resolvers_section, chain_ref = "", "", _CHAIN_REF
        chains_section = _CHAINS_SECTION_TEMPLATE.format(
            address=relay.address, port=relay.port, mark=_GOST_MARK
        )
    # The container's resolver forwards a query to the relay from this namespace, as an
    # ordinary packet: not redirected into gost, and let out although it isn't gost's.
    nat_dns = filter_dns = ""
    if relay is not None and relay.resolves:
        nat_dns = f"\n    ip daddr {relay.address} tcp dport 53 return"
        filter_dns = (
            f"\n    ip daddr {relay.address} meta l4proto {{ tcp, udp }} th dport 53 accept"
        )
    return _SIDECAR_SCRIPT_TEMPLATE.format(
        allowlist_lines="\n".join(rules),
        port=GOST_PORT,
        mark=_GOST_MARK,
        ready_file=ready_file,
        nat_internal_bypass=nat_bypass,
        filter_internal_bypass=filter_bypass,
        marked_rules=marked_rules,
        nat_dns_bypass=nat_dns,
        filter_dns_bypass=filter_dns,
        resolver_ref=resolver_ref,
        chain_ref=chain_ref,
        resolvers_section=chains_section + resolvers_section,
        local_only_ports=", ".join(str(port) for port in ports),
        host_gateway_resolve=host_gateway_resolve,
        host_gateway_allow=host_gateway_allow,
        gost_hosts_ref=gost_hosts_ref,
        gost_hosts_section=gost_hosts_section,
    )


# The relay's whole configuration, passed inline like the sidecar's. The ruleset goes in before
# gost starts. It is a filter on what the relay itself sends: answers to its clients, queries to
# the resolvers the machine is configured with, and connections to public addresses, with
# private and link-local space closed unless the allowlist names the address (a listed name
# that resolves into private space reaches nothing, as in the sidecar).
_RELAY_SCRIPT_TEMPLATE = """\
set -eu
mkdir -p /opt/egress
cat > /opt/egress/allowlist.txt <<'ALLOWLIST_EOF'
{allowlist_lines}
ALLOWLIST_EOF
cat > /opt/egress/names.txt <<'NAMES_EOF'
{name_lines}
NAMES_EOF
resolver_set=""
forwarders=""
for resolver in $(awk '$1 == "nameserver" && $2 ~ /^[0-9.]+$/ {{ print $2 }}' /etc/resolv.conf); do
  resolver_set="$resolver_set${{resolver_set:+, }}$resolver"
  forwarders="$forwarders
        - name: resolver-$resolver
          addr: $resolver:53"
done
dns_rule=""
if [ -n "$resolver_set" ]; then
  dns_rule="ip daddr {{ $resolver_set }} meta l4proto {{ tcp, udp }} th dport 53 accept"
fi
cat > /opt/egress/gost.yaml <<GOST_EOF
services:
  - name: egress-relay
    addr: ":{port}"
    bypass: allowlist
    handler:
      type: http
      metadata:
        sniffing: true
        sniffing.timeout: 5s
        # As in the sidecar: a model call can take far longer than gost's default to answer.
        readTimeout: 6h
    listener:
      type: tcp
{dns_services}bypasses:
  - name: allowlist
    whitelist: true
    file:
      path: /opt/egress/allowlist.txt
  - name: names
    whitelist: true
    file:
      path: /opt/egress/names.txt
GOST_EOF
nft --file - <<NFT_EOF
table inet relay {{
  chain output {{
    type filter hook output priority filter; policy accept;
    meta oifname "lo" accept
    ct state established,related accept
    $dns_rule{private_accepts}
    ip daddr {{ {private_destinations} }} reject
    meta l4proto != tcp reject
  }}
}}
NFT_EOF
/bin/gost -C /opt/egress/gost.yaml &
gost_pid=$!
while ! netstat -tln | grep -q ':{port} '; do sleep 0.1; done
touch {ready_file}
wait "$gost_pid"
"""

# A DNS proxy beside the relay, over UDP and TCP, that asks the machine's own resolvers and
# answers only for the names the relay carries.
_RELAY_DNS_SERVICE_TEMPLATE = """\
  - name: egress-dns-{mode}
    addr: ":53"
    bypass: names
    handler:
      type: dns
    listener:
      type: dns
      metadata:
        mode: {mode}
    forwarder:
      nodes:$forwarders
"""


def render_egress_relay_script(
    cidrs: Sequence[str],
    domains: Sequence[str],
    *,
    port: int = RELAY_PORT,
    resolve: bool = False,
    ready_file: str = EGRESS_READY_FILE,
) -> str:
    """Render the entrypoint of a relay (`EgressRelay`): an HTTP `CONNECT` proxy on `port`
    that carries a connection only to what the lists name, fixed at start. It runs in the
    sidecar's image, with `NET_ADMIN`, outside the machine whose sidecars use it.

    `cidrs` are IPv4 addresses and CIDRs, reachable on any port. `domains` are hostnames and
    wildcard domains (`*.example.com`, which does not take in `example.com`), reachable as TLS
    on port 443 only (`HOSTNAME_PORT`), as through a sidecar: the relay refuses a `CONNECT` to
    a listed name on another port, and reads the server name of the TLS connection inside the
    tunnel, which must be listed too. It can't see what is asked for inside TLS, so a server
    that hosts several sites at a listed name's address can still be asked for another of them.

    With `resolve`, it also answers DNS queries on port 53 (UDP and TCP) for the listed names,
    through the resolvers its own machine is configured with, and gives no answer for any
    other name (`EgressRelay.resolves`).
    """
    names = [validate_allowlist_entry(domain) for domain in domains]
    addresses: list[str] = []
    for cidr in cidrs:
        network = ipaddress.ip_network(cidr, strict=False)
        if not isinstance(network, ipaddress.IPv4Network):
            raise ValueError(f"invalid relay address {cidr!r}: expected an IPv4 address or CIDR")
        addresses.append(str(network))
    if any(_is_ip_or_cidr(name) for name in names):
        raise ValueError("an address belongs in the relay's cidrs, not its domains")
    if not 0 < port < 65536:
        raise ValueError(f"invalid relay port {port!r}")
    private_accepts = "".join(
        f"\n    ip daddr {cidr} accept" for cidr in _private_allowlisted(addresses)
    )
    dns_services = (
        "".join(_RELAY_DNS_SERVICE_TEMPLATE.format(mode=mode) for mode in ("udp", "tcp"))
        if resolve
        else ""
    )
    return _RELAY_SCRIPT_TEMPLATE.format(
        allowlist_lines="\n".join([*(f"{name}:{HOSTNAME_PORT}" for name in names), *addresses]),
        name_lines="\n".join(names),
        dns_services=dns_services,
        port=port,
        ready_file=ready_file,
        private_accepts=private_accepts,
        private_destinations=", ".join(PRIVATE_DESTINATIONS),
    )
