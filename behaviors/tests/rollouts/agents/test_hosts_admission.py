"""What the host layer refuses before any host exists: requests beyond a provider's limits, and
network policies it can't enforce as asked."""

import dataclasses

import pytest

from behaviors.rollouts.agents.containers import (
    EnvironmentSpecError,
    ProviderPolicy,
    UnsupportedCapabilityError,
)
from behaviors.rollouts.agents.containers.policy import admit
from behaviors.rollouts.agents.hosts import (
    HostImage,
    HostNetwork,
    HostRequest,
    NetworkGap,
    check_fits,
    check_request,
)

from .env_specs import compose_spec
from .fake_hosts import FAKE_LIMITS


def _request(**changes: object) -> HostRequest:
    base = HostRequest(cpus=2, memory_mb=8192, disk_gb=100, lifetime_s=3600.0)
    return dataclasses.replace(base, **changes)  # type: ignore[arg-type]


def test_a_request_within_the_limits_is_admitted() -> None:
    check_request(FAKE_LIMITS, _request())


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"lifetime_s": 25 * 3600.0}, "over its 86400s cap"),
        ({"lifetime_s": 30.0}, "lifetime over the 60s its teardown takes"),
        ({"cpus": 16}, "16 CPUs is over its 8"),
        ({"memory_mb": 65536}, "65536 MiB of memory is over its 32768"),
        ({"disk_gb": 1000}, "1000 GB of disk is over its 500"),
        ({"image": HostImage("ec2", "ami-1")}, "ami-1 was made by ec2"),
    ],
)
def test_a_request_beyond_a_limit_is_refused_by_name(
    changes: dict[str, object], problem: str
) -> None:
    with pytest.raises(UnsupportedCapabilityError, match=problem):
        check_request(FAKE_LIMITS, _request(**changes))


def test_every_problem_is_named_at_once() -> None:
    with pytest.raises(UnsupportedCapabilityError) as raised:
        check_request(FAKE_LIMITS, _request(cpus=16, memory_mb=65536))
    assert "16 CPUs" in str(raised.value) and "65536 MiB" in str(raised.value)


def test_a_provider_without_a_lifetime_cap_admits_any_lifetime() -> None:
    limits = dataclasses.replace(FAKE_LIMITS, max_lifetime_s=None)
    check_request(limits, _request(lifetime_s=30 * 24 * 3600.0))


def test_a_network_policy_the_provider_lacks_is_refused() -> None:
    limits = dataclasses.replace(FAKE_LIMITS, networks={"open": frozenset()})
    with pytest.raises(UnsupportedCapabilityError, match="no blocked network policy"):
        check_request(limits, _request())


def test_a_policy_with_a_gap_is_refused_until_the_gap_is_tolerated() -> None:
    """A provider that can't close its resolver under an allowlist doesn't hand out an allowlist
    to a caller who hasn't said that is acceptable."""
    with pytest.raises(UnsupportedCapabilityError, match="leaves provider_dns reachable"):
        check_request(FAKE_LIMITS, _request(network=HostNetwork.only("10.0.0.1/32")))
    tolerant = HostNetwork.only("10.0.0.1/32", tolerate=frozenset({NetworkGap.PROVIDER_DNS}))
    check_request(FAKE_LIMITS, _request(network=tolerant))


def test_a_network_takes_addresses_and_names_only_as_an_allowlist() -> None:
    with pytest.raises(ValueError, match="takes no addresses or names"):
        HostNetwork("blocked", ("10.0.0.1/32",))
    with pytest.raises(ValueError, match="takes no addresses or names"):
        HostNetwork("open", domains=("pypi.org",))
    with pytest.raises(ValueError, match="needs an address or a name"):
        HostNetwork("allowlist")
    with pytest.raises(ValueError):
        HostNetwork.only("not-an-address")
    names = HostNetwork.only(domains=("pypi.org", "*.pythonhosted.org"))
    assert (names.cidrs, names.domains) == ((), ("pypi.org", "*.pythonhosted.org"))
    for not_a_name in ("10.0.0.1", "10.0.0.0/8", ".pypi.org", "pypi.org:443", "*", "py pi.org"):
        with pytest.raises(ValueError):
            HostNetwork.only(domains=(not_a_name,))


def test_names_are_refused_by_a_provider_whose_allowlist_takes_addresses_only() -> None:
    tolerate = frozenset({NetworkGap.PROVIDER_DNS})
    named = HostNetwork.only("10.0.0.1/32", domains=("pypi.org",), tolerate=tolerate)
    with pytest.raises(UnsupportedCapabilityError, match="addresses only, not names"):
        check_request(FAKE_LIMITS, _request(network=named))
    exact = dataclasses.replace(FAKE_LIMITS, domain_gaps=frozenset[NetworkGap]())
    check_request(exact, _request(network=named))


def test_the_gaps_of_matching_names_count_only_against_an_allowlist_that_has_them() -> None:
    """A provider that matches names loosely says so, and a request with names is refused until
    it accepts each gap; the wildcard's gap is asked only of a request with a wildcard, and
    neither of one with addresses alone."""
    dns = frozenset({NetworkGap.PROVIDER_DNS})
    fronting = dns | {NetworkGap.DOMAIN_FRONTING}
    loose = dataclasses.replace(
        FAKE_LIMITS, domain_gaps=frozenset({NetworkGap.DOMAIN_FRONTING, NetworkGap.WILDCARD_APEX})
    )
    check_request(loose, _request(network=HostNetwork.only("10.0.0.1/32", tolerate=dns)))
    with pytest.raises(UnsupportedCapabilityError, match="leaves domain_fronting reachable"):
        check_request(
            loose, _request(network=HostNetwork.only(domains=("pypi.org",), tolerate=dns))
        )
    check_request(
        loose, _request(network=HostNetwork.only(domains=("pypi.org",), tolerate=fronting))
    )
    wildcard = ("pypi.org", "*.pythonhosted.org")
    with pytest.raises(UnsupportedCapabilityError, match="leaves wildcard_apex reachable"):
        check_request(
            loose, _request(network=HostNetwork.only(domains=wildcard, tolerate=fronting))
        )
    accepted = fronting | {NetworkGap.WILDCARD_APEX}
    check_request(loose, _request(network=HostNetwork.only(domains=wildcard, tolerate=accepted)))


def test_services_are_sized_against_the_host_with_its_reserve() -> None:
    spec = compose_spec(
        "services:\n  agent:\n    image: alpine@sha256:" + "ab" * 32 + "\n    network_mode: none\n"
    )
    admitted = admit(spec, ProviderPolicy())
    check_fits(admitted, cpus=2, memory_mb=8192, memory_reserve_mb=1024, host="a small host")
    with pytest.raises(EnvironmentSpecError, match="doesn't fit a small host") as raised:
        check_fits(admitted, cpus=1, memory_mb=4096, memory_reserve_mb=1024, host="a small host")
    assert "CPU limits total 2, over its 1 vCPUs" in str(raised.value)
    assert "memory limits total 4096 MiB" in str(raised.value)
