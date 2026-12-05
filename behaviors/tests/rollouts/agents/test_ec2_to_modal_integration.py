"""An environment built on EC2 runs on Modal from a copy in Modal's store (opt in:
`pytest -m ec2_integration`; it needs Modal as well).

Needs what `test_ec2_hosts_integration.py` and `test_modal_store_integration.py` need: an EC2
installation with AWS credentials that may assume its driver role, and a Modal token. The
environment is prepared into ECR (built on an EC2 build host the first time), copied into a
Modal Volume and Dict of the test's own (deleted at the end), and run on a Modal VM with no
network.
"""

import uuid
from collections.abc import AsyncIterator

import anyio
import anyio.to_thread
import pytest

from behaviors.rollouts.agents.ec2.provider import ec2_capacity, ec2_docker_provider
from behaviors.rollouts.agents.hosts import HostedDockerProvider
from behaviors.rollouts.agents.modal_vm.hosts import ModalHosts
from behaviors.rollouts.agents.modal_vm.store import ModalStore
from behaviors.rollouts.agents.modal_vm.store_images import StoreImages
from behaviors.rollouts.agents.modal_vm.vms import ModalVms

from .test_ec2_hosts_integration import SPEC, _installation
from .test_modal_store_integration import REACH, _delete_store

# Selected with the EC2 tests only: it needs AWS as well as Modal, and `-m modal_integration`
# promises to need nothing but a Modal token.
pytestmark = [pytest.mark.anyio, pytest.mark.ec2_integration]


@pytest.fixture
async def store() -> AsyncIterator[ModalStore]:
    name = f"behaviors-store-test-{uuid.uuid4().hex[:8]}"
    store = ModalStore(volume_name=name, dict_name=name)
    try:
        yield store
    finally:
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(_delete_store, store)


async def test_an_environment_built_on_ec2_runs_on_modal_from_a_copy_in_its_store(
    store: ModalStore,
) -> None:
    installation = _installation()
    capacity = await ec2_capacity(installation, max_vcpus=8)
    ec2 = await ec2_docker_provider(
        installation, capacity=capacity, owner=f"integration-{uuid.uuid4().hex[:8]}"
    )
    prepared = await ec2.prepare(SPEC)
    repositories = sorted({s.store.partition("/")[2] for s in prepared.stored.values()})
    by_repository = await ec2.images.registry.pull_auth(repositories)
    credentials = {
        s.store: by_repository[s.store.partition("/")[2]] for s in prepared.stored.values()
    }

    vms = ModalVms()
    step = StoreImages(vms, store, build_cpus=2, build_memory_mb=4096)
    copied = await step.copy_in(prepared, credentials)
    for name, stored in copied.stored.items():
        assert stored.store == store.location
        assert stored.config_digest == prepared.stored[name].config_digest, "the same image"
        assert copied.images[name] == stored.config_digest
    assert copied.spec == prepared.spec and copied.admitted == prepared.admitted

    modal = HostedDockerProvider(ModalHosts(vms), step, cpus=2, memory_mb=4096, lifetime_s=1800.0)
    async with modal.environment(copied) as environment:
        agent = environment.services["agent"]
        marker = await agent.exec(["cat", "/marker"])
        assert marker.stdout == "built-on-the-build-host\n", "the image built on EC2"
        reach = await agent.exec(REACH)
        assert reach.stdout.split() == ["peer", "cut-off"]
