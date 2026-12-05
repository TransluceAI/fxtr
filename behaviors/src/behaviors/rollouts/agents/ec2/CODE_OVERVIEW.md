# behaviors.rollouts.agents.ec2 — code overview

EC2 instances as hosts for the host layer (`../hosts/`), and the AWS installation they run in.
An *installation* is two CloudFormation stacks in one account and Region, deployed by the
`behaviors-ec2` CLI: VPCs for runtime and build hosts, the registry endpoints, the IAM roles a
driver and its registry tokens use, a records bucket, and a janitor Lambda. A driver leases one
instance per environment over SSH, builds images on build hosts into ECR, and runs each
environment on a runtime host that reaches nothing but the registry. Each module's docstring has
its rules and the reasons for them; this file says what is where.

It uses `boto3`, `keyring` and `typer` (the `ec2` extra). `janitor.py` is deployed to Lambda on
its own, so it imports only the standard library and boto3; `names.py` spells every tag and
parameter the template, the CLI and the janitor share.

```
ec2/
├── names.py              shared names: tags, outputs, record prefixes, template versions
├── aws.py                boto3 from async code: call (in a thread), call_settled, clients,
│                         as_driver (assume the driver role)
├── template.py           the storage and main stacks' templates, as dictionaries
├── packaging.py          the janitor's Lambda package, zipped reproducibly by content
├── deploy.py             setup, check, maintenance and destroy of an installation; outputs,
│                         lease_blockers (what stops a lease from starting)
├── driver_credentials.py per-machine driver keys in the OS keychain, for `credential-process`
├── cli.py                `behaviors-ec2`: setup, bake-ami, pins, reclamation report, credentials
├── bootstrap.py          a lease's keys and cloud-init user-data; HostProfile (BUILD, RUNTIME,
│                         BAKE, RELAY) and each profile's checks
├── capacity.py           CapacityRegistry: every instance a driver process may have, charged
│                         before launch; InstanceShape, Allocation
├── lease.py              lease_host: one instance from launch to termination, its SSH target,
│                         run and docker_connection; LeaseError, LeaseExpired, check_installation
├── relay.py              start_relay: the egress relay of one runtime host, on its own lease
├── ami.py                the host image: bake_host_image (with userns-remap), validation,
│                         latest_host_image, HOST_IMAGE_FEATURES
├── records.py            image records from the library's side (the janitor defines them)
├── artifacts.py          registry artifacts: build units, imports, artifact records, hints,
│                         building markers; Registry (ECR as the driver, scoped tokens,
│                         config_digest)
├── coordinator.py        ImageCoordinator: a spec's images into ECR, built on build leases
├── pins.py               Pins: the installation's Retention, on the records bucket
├── janitor.py            the scheduled Lambda: expired instances, security groups, image
│                         cleanup, pins, artifact reclamation, the reclamation report
├── hosts.py              the adapter: Ec2Hosts (HostProvider), Ec2Host, classify_stop
└── provider.py           Ec2DockerProvider (HostedDockerProvider with EcrImages),
                          ec2_docker_provider, ec2_capacity, pull_all, check_image_ids
```

## Concepts

**The installation** (`template.py`, `deploy.py`, `cli.py`). `behaviors-ec2 setup` deploys a
storage stack (the records bucket and the janitor's code packages; never deleted by teardown)
and a main stack (the runtime and build VPCs, a DNS firewall that lets the runtime VPC resolve
only the registry's names and its hosts' own, the registry's VPC endpoints, the driver, build-push
and pull roles, and the janitor with its schedule, alarms and dead-letter queue). Template
versions (`names.TEMPLATE_VERSION`) are major for changes a running driver can't cope with,
deployed as maintenance with every driver stopped, and minor for additive ones; drivers check
the deployed version, maintenance and the janitor's heartbeat before every lease
(`deploy.lease_blockers`). Drivers act as the driver role (`aws.as_driver`), from SSO or from a
machine key (`driver_credentials.py`).

**A lease is one instance** (`lease.py`, `bootstrap.py`, `capacity.py`). `lease_host` charges an
`Allocation` to the driver's `CapacityRegistry` before launching, launches with a per-lease
security group and user-data carrying keys made for this lease alone (the host key is known
before the first connection, so SSH is verified strictly), waits for SSH and cloud-init, turns
the metadata service off, checks its profile (a `RUNTIME` host must have no route out but the
registry), and terminates the instance and the group on the way out. Its deadline is enforced
three times: the lease cancels its block in time to tear down (`LeaseExpired`), the host powers
itself off, and the janitor terminates what is left. A host whose driver is gone doesn't wait
that long: user-data also starts the driver watch (`../driver_watch.py`, as the unit
`behaviors-driver-watch`, which the profile's check requires to be running), the lease's block
sends it heartbeats over SSH, and the host powers itself off once they have stopped for
`HostConfig.driver_timeout_s`. A bake's host runs no watch. The Docker connection is
`containers.remote.ssh_docker_connection` to the host's socket, with the lease's key and
known_hosts and none of the user's ssh configuration.

**The host image** (`ami.py`). A bake leases a host from Canonical's Ubuntu, installs Docker
with `"userns-remap": "default"` (so the daemon uses the classic image store, whose image IDs are
config digests), creates an image, and publishes it only after a fresh lease from it passes
validation. Its image record (in the records bucket, changed only by conditional writes) decides
publication against reclamation, and lists the image's features: leases take the newest
published image with every one of `HOST_IMAGE_FEATURES`.

**Images live in ECR as artifacts** (`artifacts.py`, `coordinator.py`). A spec's built and
layered services form a *build unit* (the cache key: the recipes, the platform, the build
policy), and each pinned `image:` is an *import* keyed by its digest. Each is stored as an
*artifact*: a record (`artifacts/<id>.json`: `writing` → `published` or `failed`) and a
repository of its own, locked against writes once published. `ImageCoordinator.prepare` finds a
published artifact through a hint or builds one on a build lease, holding a building marker so
one driver builds a unit while others wait; as trusted code it reads each pushed image's
manifest digest back from ECR and its config digest from ECR's copy of the manifest
(`Registry.config_digest`). The prepared environment runs each service by
`<repository>@<manifest digest>` and names its `StoredImage`. Where a service is granted
egress, the sidecar's pinned image is one more import, recorded as `sidecar_image` and
`stored_sidecar`.

**Retention** (`pins.py`, `janitor.py`). `Pins` is the installation's `hosts.retention.Retention`:
a pin record (`pins/<id>/record.json`, with the spec and the prepared manifest beside it for an
environment) is created pending, acquires each artifact by adding itself to the artifact record's
`references` (a conditional write that requires `published`), and is completed before its
deadline. The janitor deletes an artifact reclamation allows (published or failed, idle past the
cache TTL, no live pin) by a conditional write on its record to `reclaiming`, which a pin's
acquisition or a driver's use races on the same record, then deletes its repository and marks the
record `reclaimed` (`janitor.reclaim_artifacts`; enabled per installation). Each pass also
writes a reclamation report of what is still eligible.

**EC2 as a host provider** (`hosts.py`, `provider.py`). `Ec2Hosts` turns a `HostRequest` into a
lease: one configured instance type, `blocked` as a `RUNTIME` host (with the registry as its
declared gap) and `open` as a `BUILD` host; a lease can't be snapshotted. `classify_stop` reads
EC2's state reason, and tells a lifetime from a release by when the instance stopped.
`Ec2DockerProvider` is a `HostedDockerProvider` whose image step, `EcrImages`, boots the
installation's host image and pulls every image by digest (the sidecar's included) with a token
that can read only the environment's repositories, then checks each pulled image's ID against
its config digest. It is
also the installation's `Retention` (`pin`, `release`, `get`, and `pinned` to run a pinned
environment again).

**A host with an allowlist, and its relay** (`relay.py`, `hosts.py`, `lease.py`). The host
layer asks for the host of an environment with egress to be held to what its services'
allowlists name (`../hosts/egress.py`). A security group takes addresses, not names, so
`Ec2Hosts` serves an `allowlist` request with two leases, the outer one first: a `RELAY` host
(a small instance in the build VPC, with open egress, on which nothing untrusted runs) and then
the `RUNTIME` host, whose `HostConfig.egress_to` and `dns_to` add to its group's egress: TCP to
the relay's address and port, and DNS to the same address. `start_relay` runs
`containers.egress`'s relay on the relay host with the request's allowlist (the sidecar's pinned
image, pulled by digest from Docker Hub), and once the runtime host exists the relay's group
lets that host's address, and no other, reach its port and its DNS
(`Ec2HostLease.allow_ingress`). The relay answers DNS too because a workload resolves a name
before it connects and the runtime VPC's resolver answers for none of them: it gives an answer
for a name it carries and none for any other, on port 53 of the instance's private address. The
host names the relay as `Ec2Host.egress_relay`, which the host layer hands to the services'
sidecars as their relay and their resolver. So a service reaches what its own list and the
environment's both name, and a process that escaped its container is on a host with no route
but the registry and the relay, which carries a name as TLS on port 443 and an address on any
port, the same as a sidecar. What the relay can't tell apart, a request inside TLS for another
site at a listed name's address, is declared as `NetworkGap.DOMAIN_FRONTING`.

Two things follow from an environment being two instances. Both are charged to the driver's
capacity, and they are reserved together (`CapacityRegistry.hold_together`) before either is
launched: reserved one after the other, environments waiting for capacity would each hold a
relay with no room left for any of their hosts. While they are held together, a launch EC2
refuses (a zone without capacity) keeps its charge for the launch that replaces it, so a lease
never queues for the budget while its partner is charged. And the host's deadline has to be
the one that ends an environment, though the relay's clock starts first: the relay's lease is
longer than the host's by the relay's own start, the host's wait for EC2 capacity
(`HostConfig.capacity_wait_s`) and a margin, and `Ec2Hosts` compares the two deadlines once
both leases exist and hands out no host that would outlive its relay. Without a relay instance type (`Ec2Hosts.relay_instance`),
no `allowlist` is offered and such an environment is refused at `prepare`;
`egress_network=HostNetwork.open()` leases one host in the build network instead, where the
sidecars narrow each service and nothing narrows the host.

## Tests

In `behaviors/tests/rollouts/agents/`, all without AWS unless marked `ec2_integration`:
`test_ec2_template.py` (the templates, linted with cfn-lint), `test_ec2_deploy.py` (setup,
maintenance and destroy against stand-ins, `fake_iam.py` and `fake_s3.py`),
`test_ec2_driver_credentials.py`, `test_ec2_capacity.py`, `test_ec2_lease.py` (a lease's
ownership and teardown, and its driver watch and heartbeats, against a scripted EC2), `test_ec2_ami.py` (bakes, publication and
cleanup, on `fake_images.py`), `test_ec2_coordinator.py` (building and importing once, reuse,
markers, scoped tokens, config digests, the sidecar's import), `test_ec2_pins.py` (pins, the janitor's pin upkeep,
artifact reclamation and its races, the report), `test_ec2_janitor.py` (instances, security
groups and image cleanup), `test_ec2_hosts.py` and `test_ec2_provider.py` (the adapter and the
provider's nesting, pulls and ID check, and the host an environment with egress gets: the two
leases of a host with an allowlist, their order, their reservation together, their deadlines,
the relay's start and its failures).

`test_ec2_hosts_integration.py` runs on a real installation: an environment prepared into ECR
and run on a runtime host, a service granted egress reaching its allowlisted host and nothing
else through its sidecar and a relay, a host with an allowlist reaching nothing directly and
only the listed names and address through its relay, a host ending itself once its driver's
heartbeats stop, a host terminated under an
environment reported with its reason, an open host's reach and shutdown, and a blocked host's
reach and expiry.
`test_ec2_to_modal_integration.py` copies an environment prepared on EC2 into a Modal store and
runs it there (`modal_vm/store_images.py`'s `copy_in`). `behaviors/README.md` has the commands.

## Where to change things

- What the installation deploys, or a role's permissions: `template.py` (bump
  `names.TEMPLATE_VERSION`), and `deploy.py` for how it is deployed.
- What a host runs (packages, the daemon's configuration): `ami.py`'s bake scripts, and
  `HOST_IMAGE_FEATURES` when leases must refuse older images; what a lease checks on a host:
  `bootstrap.py`.
- How a request maps to a lease, or how a stop is read: `hosts.py`. What a relay runs and how
  it is started: `relay.py` (its rules are `containers/egress.py`'s).
- How images are built, stored and resolved: `coordinator.py` and `artifacts.py`; how they reach
  a runtime host: `EcrImages` in `provider.py`.
- Pins and what the janitor keeps or deletes: `pins.py` and `janitor.py` (whose rules must stay
  those of `hosts/retention.py`).
