"""The host network compiled from an environment's egress grants (`hosts/egress.py`)."""

from behaviors.rollouts.agents.containers import EgressAllow, EgressFull
from behaviors.rollouts.agents.containers.policy import AdmittedService
from behaviors.rollouts.agents.hosts import HostNetwork, NetworkGap, egress_host_network

DNS = frozenset({NetworkGap.PROVIDER_DNS})


def _granted(*egress: EgressAllow | EgressFull | None) -> dict[str, AdmittedService]:
    return {
        f"s{index}": AdmittedService(cpus=1.0, memory_mb=512, egress=each)
        for index, each in enumerate(egress)
    }


def test_no_route_is_needed_without_egress_or_with_only_empty_allowlists() -> None:
    assert egress_host_network({}) is None
    assert egress_host_network(_granted(None, None)) is None
    assert egress_host_network(_granted(EgressAllow(allow=()), None)) is None


def test_the_host_gets_the_union_of_its_services_allowlists() -> None:
    network = egress_host_network(
        _granted(
            EgressAllow(allow=("pypi.org", "*.GitHubUserContent.com", "10.1.2.3")),
            EgressAllow(allow=("PyPI.org", "10.9.0.0/16", "10.9.1.5/16")),
            None,
        ),
        tolerate=DNS,
    )
    assert network == HostNetwork.only(
        "10.1.2.3/32",
        "10.9.0.0/16",
        domains=("*.githubusercontent.com", "pypi.org"),
        tolerate=DNS,
    )


def test_addresses_and_names_alone_each_make_an_allowlist() -> None:
    assert egress_host_network(_granted(EgressAllow(allow=("10.1.2.3",)))) == HostNetwork.only(
        "10.1.2.3/32"
    )
    assert egress_host_network(_granted(EgressAllow(allow=("pypi.org",)))) == HostNetwork.only(
        domains=("pypi.org",)
    )


def test_ipv6_entries_are_left_out_since_the_sidecars_carry_ipv4_only() -> None:
    both = EgressAllow(allow=("2606:4700::1111", "2001:db8::/32", "1.1.1.1"))
    assert egress_host_network(_granted(both)) == HostNetwork.only("1.1.1.1/32")
    assert egress_host_network(_granted(EgressAllow(allow=("2606:4700::1111",)))) is None


def test_an_unrestricted_grant_makes_the_host_open_whatever_else_is_granted() -> None:
    granted = _granted(EgressAllow(allow=("pypi.org",)), EgressFull())
    assert egress_host_network(granted, tolerate=DNS) == HostNetwork.open()
