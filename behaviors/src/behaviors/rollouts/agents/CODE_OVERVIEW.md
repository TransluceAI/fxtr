# behaviors.rollouts.agents — code overview

`behaviors.rollouts.agents` is for running LLM coding agents in containers. What it holds is the
sandbox interface: the environment spec (a compose project, checked against an allowlist before
anything runs), the policy a provider admits a spec under, the record of a prepared environment,
the provider, environment and container protocols, Dockerfile layers a harness installs with,
tunnels over a container's exec stdio, and the failure kinds a run reports. `DockerProvider` runs
environments on a Docker daemon through the `docker` CLI. The host layer (`hosts/`) runs each
environment on a virtual machine of its own, obtained from a compute provider, with
`DockerProvider` driving that machine's daemon; Modal's VM sandboxes (`modal_vm/`) and EC2
instances reached over SSH (`ec2/`) are its providers here. Code written against the protocols is tested with the in-memory fakes in
`tests/rollouts/agents/fakes.py`, and a provider is checked with the contract suite beside them.

It uses `behaviors.types` (`json`, `failure`), `anyio` and `pyyaml`, all core dependencies of
behaviors, and `modal_vm/` uses Modal's client (the `modal` extra), imported only when first
needed (except by `janitor_app.py`, a module for `modal deploy`); `ec2/` uses boto3, keyring and
typer (the `ec2` extra, with the `behaviors-ec2` CLI). Nothing else in behaviors imports either. Constructing a spec runs `docker compose config`,
so it needs the `docker` CLI with the compose plugin, but no daemon. Running an environment needs
a daemon: Docker 28 or later, with the compose plugin 2.24 or later and BuildKit.

```
agents/
├── __init__.py
├── failures.py              AgentRunFailureKind (why a run aborted), FailureSource, retryability,
│                            provider_failure_kind, ClassifiedError
├── driver_watch.py          a host ends itself when its driver's heartbeats stop: watch_script
│                            (the host's loop), kept_alive (the driver's beats around a block)
├── hosts/                   the host layer: one VM per environment, from any compute provider
│   ├── __init__.py          the layer's public names
│   ├── interfaces.py        HostProvider and Host, HostRequest, HostNetwork and NetworkGap,
│   │                        HostLimits, HostImage, HostStop and StopReason, the host errors
│   ├── admission.py         check_request (a request against a provider's limits), check_fits
│   │                        (services against the host they share)
│   ├── egress.py            egress_host_network: the host network an environment's egress
│   │                        grants compile to
│   ├── images.py            the image step: ImageStep, SnapshotImages, SnapshotIndex,
│   │                        SnapshotRecord, InMemorySnapshotIndex, snapshot_key
│   ├── retention.py         Retention (pins of a store), Pin, PinState, pin_is_live,
│   │                        ArtifactUse, is_reclaimable, reclaimable, artifacts_of
│   └── provider.py          HostedDockerProvider: a ContainerProvider over any HostProvider
├── ec2/                     EC2 instances as hosts, and the AWS installation they run in (the
│                            `ec2` extra); see ec2/CODE_OVERVIEW.md
├── modal_vm/                Modal VM sandboxes as hosts (the `modal` extra)
│   ├── __init__.py          the public names
│   ├── vms.py               Modal's VMs in its own terms: ModalVms.boot, ModalVm, VmFinish,
│   │                        ModalVmError
│   ├── hosts.py             the adapter: ModalHosts (HostProvider), ModalHost, classify_stop,
│   │                        ModalSnapshotIndex (a Modal Dict)
│   ├── forwarder.py         the Docker socket over exec streams: the forwarder process and the
│   │                        relay it runs in the guest
│   ├── image.py             the VM image: Ubuntu, Docker Engine, skopeo, the daemon
│   │                        configuration
│   ├── store.py             the installation's image store: ModalStore (a Volume and a Dict;
│   │                        Retention), ArtifactRecord, PinFiles, snapshot_cache_key
│   ├── store_images.py      StoreImages: the image step through the store, its snapshot cache,
│   │                        and copy_in (an environment stored in a registry, into the store)
│   ├── janitor.py           reclaim_once (one janitor pass) and its ReclaimReport
│   ├── janitor_app.py       the janitor as a scheduled Modal Function, for `modal deploy`
│   └── provider.py          modal_docker_provider: the host layer's provider, assembled
└── containers/
    ├── __init__.py          the public names of everything below
    ├── spec.py              EnvironmentSpec and its two-pass validation, ComposeDocument,
    │                        ServiceDefinition, BuildDefinition, EgressAllow and EgressFull,
    │                        build_content_hash, single_service_environment
    ├── compose_cli.py       DockerConnection (one daemon, its endpoint and credential policy),
    │                        the controlled CLI environment, DockerProcess, run_docker_sync,
    │                        compose_args, probe_daemon, RegistryAuth, DockerCommandError,
    │                        DockerTimeoutError
    ├── remote.py            forwarded_socket_connection: a daemon through a forwarder process;
    │                        ssh_docker_connection over `ssh -L` (SshTarget, ssh_command)
    ├── socket_tunnel.py     SocketTunnel: the forwarder's generations, loss and reconnection
    ├── build_policy.py      the BuildKit source policy and frontend pin for image builds
    ├── egress.py            the egress sidecar: its pinned image, the nftables and gost scripts
    │                        it runs, allowlist entry validation, DEFAULT_CODING_ALLOWED_HOSTS;
    │                        EgressRelay and the script of a relay outside the machine
    ├── docker.py            DockerProvider, DockerEnvironment, DockerContainer; image tags
    │                        (image_tag, layer_tag, service_images), sidecar_images
    ├── overlay.py           render_overlay: the hardened compose file a start runs, with each
    │                        egress service's sidecar and uplink
    ├── policy.py            ProviderPolicy, AdmittedService, admit, entry_covered
    ├── prepared.py          PreparedEnvironment, StoredImage, STORED_SIDECAR,
    │                        is_immutable_reference, to_manifest/from_manifest
    ├── interfaces.py        ContainerProvider, Environment, Container, ExecResult, ServiceExit,
    │                        ProxyPlacement, LifetimeBoundedProvider, running_environment
    ├── exec_stream.py       ExecStream (a stream that reports its exec client's exit)
    ├── dockerfile.py        DockerfileFragment, combine_fragments, is_digest_pinned
    ├── errors.py            ContainerError and its subclasses, each with its failure kind;
    │                        only_exception (the one error inside an exception group)
    ├── pysource.py          strip_python_source, for scripts run inside a container
    └── stdio_tunnel/
        ├── __init__.py      the tunnels' public names
        ├── listener.py      container→host: run_in_container_listener, ConnectionHandler
        ├── _listener_script.py  the in-container side of the listener
        ├── mux.py           the listener's host-side state machine (Multiplexer, its limits)
        ├── framing.py       the frame codec (FrameReader, FrameWriter, MAX_FRAME_PAYLOAD)
        ├── dialer.py        host→container: open_container_port_tunnel
        └── _dialer_script.py    the in-container side of the dialer
```

## Concepts

**An environment is a compose project as a file tree** (`spec.py`). `EnvironmentSpec` holds
`compose.yaml` at the root and the Dockerfiles and build contexts it references, as inline bytes;
its `environment_id` is the hash of the tree. Which containers see each other is network
membership, and every user-defined network is `internal: true`. Whether a service has a route out
is its own `x-egress` key: absent for none, `{allow: [...]}` for TCP to the listed hostnames,
wildcard domains, IPs and CIDRs only (`EgressAllow`), or `full` for an unrestricted uplink
(`EgressFull`). An allowlist may also name `provider_tools`, the families of provider-side tools
(web search, hosted MCP) the service's harness may offer its model, which run at the provider and
so outside the allowlist. A service with neither a network nor `x-egress` must declare
`network_mode: none`. Construction validates in two passes, both
allowlists that reject anything not listed with its path: over the raw YAML (where `include`,
`extends`, `environment: [NAME]` and interpolation are still visible), then over
`docker compose config --no-interpolate` (compose's own schema check and a canonical shape).
Images are digest-pinned, referenced files must be in the tree, `$` is written `$$`, and a `.env`
is refused. The one extension key is `x-layer`, a Dockerfile without `FROM` that a provider builds
on top of the service's image. Validation is cached per tree. The module docstring has the
details; `single_service_environment` builds the one-container tree, and `build_content_hash`
identifies what a build produces.

**Every Docker CLI call runs in a controlled environment** (`compose_cli.py`). A
`DockerConnection` is one daemon (the process's own, a named context, or a `DOCKER_HOST` URL) and
what the process has learned about it. Its subprocesses get only the variables the CLI needs and a
`DOCKER_CONFIG` the module owns, without the user's `proxies`; only the process's own daemon gets
the user's registry credentials (a command can be given credentials for one registry explicitly,
`RegistryAuth`, which nothing else sees), and compose always runs with `--env-file /dev/null`. The module
docstring explains each choice. The one setting a single command may add is the build's source
policy file, named in `build_policy.py`, which also writes that policy for image builds.

A daemon on another machine can be reached through a local Unix socket that a forwarder process
serves (`remote.py`, `socket_tunnel.py`; the endpoint is `ForwardedSocket`): `ssh -L`
(`ssh_docker_connection`, which shares no SSH connection and, for a lease, none of the user's ssh
configuration) or Modal's exec forwarder. Each forwarder
process is one *generation*: when it exits, every command and stream started on it fails with
`DockerConnectionLost`, and the next caller opens a new generation within a reconnection budget.
`forwarded_socket_connection` runs the tunnel's tasks in a task group around the caller's block
and unwraps a single exception from the group that delivers, so an error raised in the block
comes out as itself.

**Policy and admission** (`policy.py`). A spec requests egress and resources; a `ProviderPolicy`
passed to a provider by trusted code grants them: an egress ceiling that is empty by default
(`egress_ceiling`, with `allow_full` for `x-egress: full` and `provider_tool_ceiling` for
provider-side tools), resource defaults for a service that declares none (lowered to a ceiling
below them), ceilings, and `no_new_privileges`. `admit` resolves every service's grants
(`AdmittedService`) before anything is built or pulled, and fails by name on a request outside
the policy; no request is narrowed silently.
`entry_covered` is the rule for one allowlist entry against a ceiling (a hostname by an equal
entry or a wildcard above it, an address by a CIDR containing it). It models only the entry
forms `egress.validate_allowlist_entry` accepts (a hostname, `*.domain`, an IP, a CIDR), which
is why that function refuses the other rules gost understands.

**Egress enforcement** (`egress.py`). A service granted egress runs in the network namespace of a
sidecar container that holds `NET_ADMIN`: an nftables ruleset there redirects every TCP connection
to a transparent proxy (gost) that relays only connections whose TLS SNI or HTTP Host matches the
allowlist, and rejects everything that isn't TCP. A listed hostname is reachable over HTTPS on
port 443 and nothing else, plain HTTP included, so that a grant means the same on every
provider; a listed address is reachable on any port. This module holds the pinned sidecar image and
renders the scripts the sidecar runs; a provider starts the sidecar. The module docstring says
why each rule is there and what is adapted from Harbor (`THIRD_PARTY_NOTICES.md`).
A sidecar bounds a container, not the machine under it. Given an `EgressRelay`, the sidecar's
gost sends every connection it lets through to that relay (an HTTP `CONNECT` naming the
destination), resolves no names, and may connect nowhere else. `render_egress_relay_script` is
the relay itself: the same image, holding a whole machine to one allowlist from outside it
(names as TLS on port 443, with the server name inside the tunnel checked; addresses on any
port; private space closed unless listed). A relay can also answer DNS for the names it carries
and no others (`EgressRelay.resolves`), for a machine whose own resolver answers for nothing a
workload asks; the sidecar's container then uses it as its resolver.

**A prepared environment is what a start runs** (`prepared.py`). `PreparedEnvironment` is the spec,
its grants, the daemon platform and an immutable image reference (a digest or an image ID) for
every service (and for the egress sidecar, when a service has egress), fixed by
`ContainerProvider.prepare` so that a retry or fork runs the same images.
It is read-only throughout. `to_manifest` and `from_manifest` write it as JSON and restore it for
the same spec without admitting or resolving again. Where a provider keeps the images in a store
of its own, `stored` names each service's copy (`StoredImage`): the store, the artifact holding
it, its manifest digest (to find it) and its config digest (to check it: on a classic-store
daemon, as under userns-remap, a loaded or pulled image's ID is its config digest). It names a
copy for every service or for none, and each service runs its copy, by the config digest or by a
reference with the manifest digest. The sidecar's copy is `stored_sidecar`, present exactly when
there are stored copies and a sidecar image; `stored_by_name()` lists every copy, the sidecar's
as `STORED_SIDECAR`.

**Providers, environments and containers** (`interfaces.py`). A `ContainerProvider` prepares a spec
and runs a prepared environment for the duration of a block (`environment()`), tearing it down on
the way out; `running_environment` does both. The `Environment` holds the author's services by
name, each a `Container` with `exec` (stdout, stderr and exit code apart; a timed-out command is
ended in the container as far as the provider can), `open_stream` (a long-lived stdin/stdout byte
stream, an `ExecStream` when the provider can report how its exec client ended), `upload`,
`download` and `stop`. It reports
each service's exit (`watch`, `service_exit`; `ServiceExit.egress_sidecar` marks the exit of a
service's sidecar, which takes the service's network with it) and leaves whether an exit matters
to the caller. A
provider must enforce everything a spec asks for or raise `UnsupportedCapabilityError`. A
`LifetimeBoundedProvider` bounds each environment's lifetime and raises `EnvironmentExpired` at
the bound. `ProxyPlacement` says how a server on the driver is reached from a service: an
in-container listener over exec stdio, or the host gateway (whose `open_port` lets a provider
exempt that one port from the egress relay).

**The Docker provider** (`docker.py`, `overlay.py`). `DockerProvider` implements
`ContainerProvider` over the `docker` CLI on one `DockerConnection` (the process's own daemon
unless it is given another). The toolchain (Docker 28+, compose 2.24+, BuildKit) is checked once
per connection, which also holds the other per-daemon state: the platform, the build locks, and
whether the build-policy canary has run.

- *Preparing.* `build` admits the spec, then makes every image present: it pulls each pinned
  `image:` (and the egress sidecar's, when a service is granted egress), builds each `build:`
  service under a content-addressed tag (`image_tag`: the build inputs, the platform, the build
  policy and the frontend), and builds each `x-layer` on top of its base (`layer_tag`). Builds run under the source policy of `build_policy.py`; before the
  first build on a connection, a canary checks that the builder refuses an unpinned base. A layer
  is applied as root with the base's user restored, and refused on a base with `ONBUILD`
  triggers. `prepare` then records each built or layered image by its image ID (keeping the tag
  as the service's recipe), so the `PreparedEnvironment` names only immutable references, the
  sidecar's among them (`sidecar_image`).
- *Running.* `start` runs a prepared environment exactly as recorded: its platform must be the
  daemon's, its grants the provider's policy's, and its images present; it never builds. It
  pre-creates the author's networks as `--internal` with isolated gateway mode, so nothing on
  them reaches the host or the outside, writes the spec's tree and the overlay into a temporary
  project directory, and runs `docker compose up -d`. The overlay (`render_overlay`) copies each
  author service and adds `cap_drop: [NET_RAW]`, `no-new-privileges` (unless the policy waives
  it), `init`, `pull_policy: never`, the admitted CPU and memory limits, and the recorded image;
  it declares the networks `external`, and a service on no network keeps `network_mode: none`.
  A service granted egress gets a sidecar (`egress-<service>`) on an uplink network only the
  sidecar joins, and runs in the sidecar's network namespace: the sidecar carries the service's
  networks and aliases, and runs the allowlist script of `egress.py` rendered with the internal
  networks' CIDRs (for `x-egress: full`, a script without gost, which only refuses the
  listener port to peers). The sidecar is created first and must be healthy before its service
  joins the namespace. With `DockerProvider.egress_relay`, for a daemon on a machine that has no
  route of its own, every allowlist sidecar sends what it lets through to that `EgressRelay`;
  an unrestricted grant and the `host_gateway` placement are refused then.
  Readiness is judged by polling `docker compose ps` under one deadline that also covers `up`: a
  service must be running, healthy if it declares a healthcheck, or (for a `may_exit` service)
  exited 0. A service that fails is a `ServiceStartError` naming it, with its logs; the deadline
  is one naming the services still pending. A profiled service is started later by
  `start_service`, after any dependency that has never run.
- *Tearing down.* `stop` runs `compose down`, removes whatever is still labeled with the project
  and the pre-created networks, and deletes the project directory; every step runs even when an
  earlier one fails, so a failed start is cleaned up by the same path and a stop can be retried.
  `environment()` stops shielded from cancellation; `remote_teardown=False` leaves the project on
  the daemon for a caller that disposes of the whole host.
- *Containers.* `DockerContainer` runs `exec` with `docker exec`; a command given a timeout
  carries a token in its environment, so that on timeout or cancellation every process holding it
  is killed in the container (best effort, as the module docstring explains). `open_stream` is a
  `docker exec -i` process, `upload` and `download` are `docker cp`, and `watch` is `docker wait`
  on the service and its sidecar, whichever exits first (a dead sidecar leaves its service with
  no way out, and is reported as `ServiceExit.egress_sidecar`).
- *Reaching the driver.* `proxy_placement` is the in-container listener by default, which needs no
  route. `DockerProvider(proxy_placement="host_gateway")`, for the process's own daemon only,
  gives a service with egress the host gateway instead, and its `open_port` exempts that one port
  from the allowlist relay.

**The host layer** (`hosts/`). Containers on one kernel are not an isolation boundary, and one
daemon doesn't scale a sweep, so an environment can run on a *host*: a VM with root, a normal
kernel and a Docker daemon started at boot, obtained for one environment and terminated with it.
A provider is added to the layer by writing a `HostProvider` and its `Host` (`interfaces.py`),
which answer four questions:

- *How to get a machine.* `HostProvider.host(request)` obtains a host for a block, its daemon
  answering, and terminates it on the way out, also when the block is cancelled. A
  `HostRequest` is in the layer's vocabulary (CPUs, memory, disk, a lifetime, a `HostNetwork` of
  `open`, `blocked` or an `allowlist` of addresses and names, an optional `HostImage` to boot),
  which each provider translates into its own terms.
- *How to connect to its daemon.* `Host.docker_connection()` yields the `DockerConnection` that
  `DockerProvider` uses, carried by whatever the provider has; it reconnects by itself and is
  lost for good once the host has stopped. `Host.run` runs a command on the host itself.
- *How images get there.* `Host.snapshot` captures the host's disk as a `HostImage` new hosts
  boot from, where the provider can (`HostLimits.snapshots`); the image step uses it (below).
- *Its lifetime and limits.* `HostLimits` declares the longest lifetime, the largest size, the
  network policies the provider enforces outside the guest and the `NetworkGap`s each leaves
  (a request gets a policy only by naming its gaps in `HostNetwork.tolerate`), and how long
  before the deadline the block is cancelled (`teardown_reserve_s`). The provider ends a host at
  its lifetime whether or not the driver is alive; the block is cancelled shortly before and
  `HostExpired` (an `EnvironmentExpired`) raised. `HostProvider.stop` says why a host stopped,
  translated to a `StopReason` with the provider's own words in `HostStop.detail`.
- *What happens when its driver is gone.* The block of `host` sends the host heartbeats, and the
  host ends itself `HostRequest.driver_timeout_s` (5 minutes by default) after the last one, so a
  driver that was killed leaves no host running to its lifetime (below).

*The driver watch* (`driver_watch.py`) is what a provider implements that with. The host runs
`watch_script` as root from boot: a shell loop that removes a heartbeat file whenever it finds
it, and runs the provider's command for ending the machine once no heartbeat has come for the
timeout (it counts its own sleeps, so a clock set at boot ends nothing, and waits longer for the
first beat, which can only come once the host is reachable). The driver's side is `kept_alive`,
which creates the file every few seconds for the duration of a block through whatever the
provider has. Each beat is a task of its own with the whole timeout to land, so a slow one holds
up no other; one that fails is skipped, and a warning is logged once the host has gone half its
timeout without one. A host that ends this way reports
`StopReason.GUEST_EXIT`. The module docstring says what the watch does not cover: root on the
host can stop it, so the lifetime stays the bound that holds whatever runs there.

*Admission* (`admission.py`) runs before any machine exists: `check_request` names every way a
request exceeds a provider's limits (a lifetime over its cap, more memory than it offers, a
network policy it lacks, names in an allowlist it can only enforce by address, or a gap not
tolerated), and `check_fits` refuses an environment whose
services' admitted limits, plus a reserve for the host, don't fit the host's CPUs and memory.

*The image step* (`images.py`). A fresh host's Docker is empty and a runtime host may have no
network, so an `ImageStep` says how images get there, in three calls the provider makes in order:
`prepare(spec)` makes the images durable and returns the `PreparedEnvironment`, `boot_image`
names the `HostImage` a runtime host boots from (or None), and `load` puts images on the booted
host's daemon. `SnapshotImages` is the one step here: it prepares the spec with a `DockerProvider`
on a build host with an open network, snapshots that host, and does nothing in `load`, since a
runtime host booted from the snapshot already has every image in its store. Its record, the
snapshot and the prepared environment's manifest, is kept in a `SnapshotIndex` under
`snapshot_key` (the provider, the spec's `environment_id`, each service's grants, egress
included, and `no_new_privileges`), so a spec prepared once is not built again; a record whose snapshot is
within an hour of expiring is prepared again, and `boot_image` refuses a prepared environment
whose manifest isn't the recorded one. `InMemorySnapshotIndex` lasts as long as the process;
`modal_vm.hosts.ModalSnapshotIndex` is shared by every driver of a Modal environment.

*Retention* (`retention.py`). An *artifact* is what a store keeps for one build: every image of
one prepared environment. Artifacts are kept by *pins*: a pin names its artifacts, a purpose, an
owner and an optional `expires_at`, and goes `pending` → `active` → `released`, or `pending` →
`abandoned` when it can't be completed. `pin_is_live` is the rule every store shares: a pending
pin within its deadline, or an active one not past its expiry, each plus a clock-skew margin. An
artifact may be reclaimed when it is published, no live pin references it, and its last use is
older than the installation's idle period (7 days by default; `is_reclaimable`). `Retention` is
the protocol a store's pins implement (`pin`, `release`, `get`); how a store records them and
settles a janitor's delete against a driver's pin is its own (Modal's is below; EC2's, conditional
writes on each artifact's record, is in `ec2/CODE_OVERVIEW.md`).

*The provider* (`provider.py`). `HostedDockerProvider` is a `ContainerProvider` (and a
`LifetimeBoundedProvider`) over a `HostProvider` and an `ImageStep`. `prepare` admits the spec,
checks it fits the runtime host and the request fits the provider, then hands it to the image
step. `environment(prepared)` is one nesting in the caller's task: the host, a connection to its
daemon, the image step's `load`, and the services started by an inner `DockerProvider` from the
prepared record with `remote_teardown=False`, since terminating the host removes everything.
A host reaches nothing unless its environment needs it to, and then no more than that. There are
two boundaries around a service with egress: its sidecar holds it to its own allowlist, and the
host's `HostNetwork`, enforced by the provider outside the guest, holds the machine as a whole,
so a process that escaped its container reaches no more than the containers could. By default
(`egress_network="allowlists"`) the host of an environment with egress is requested with the
network `egress.py`'s `egress_host_network` compiles from the grants: the union of the services'
allowlists (IPv4 addresses and CIDRs, hostnames and wildcard domains), an open network for an
unrestricted grant, and the provider's `network` when nothing needs a route. A provider that
can't enforce that network refuses the spec at `prepare` (`host_network`); nothing is widened to
fit. How a provider enforces the network is its own: one that filters the host's own route
needs nothing more, and one that gives the host no route but to a relay it runs outside the
guest names that relay as `Host.egress_relay`, which the inner `DockerProvider` hands to the
services' sidecars. Where a provider's enforcement is wider than the grants, it declares a
`NetworkGap`
(`HostLimits.networks`, and `domain_gaps` for an allowlist with names), and the spec is refused
unless `egress_tolerate` names each one. `egress.py`'s docstring lists how the outer boundary
differs from the sidecars' and what it does not establish. An operator can pass a `HostNetwork`
instead (an open one leaves the sidecars as the only boundary), or None to refuse every such
spec. Every other host gets `network`.
When the connection is lost under a running environment, it asks the host provider why the host
stopped and raises `HostStopped` with the reason if it did (`ENVIRONMENT_EXPIRED` for its
lifetime), so a host that ended is not counted as the agent's failure.

**Modal** (`modal_vm/`). Each host is one Modal VM sandbox (`runtime="vm"`) whose entrypoint is
`dockerd`. `vms.py` is Modal's side in Modal's own terms: `ModalVms` (one app and environment)
`boot`s a VM from an image with a `(request, limit)` pair of CPU and memory, `block_network` or
the outbound CIDR and domain allowlists, a `timeout` and tags, waits for the daemon's readiness
probe, and
terminates it on the way out, sending heartbeats in between (the entrypoint is a shell that
leaves the driver watch running and then becomes `dockerd`, which the watch signals); a
`ModalVm` has `exec`, `docker_connection`, `snapshot` (the
filesystem as an image ID, with a ttl) and `finished` (a `VmFinish`: exit code and Modal's
status). `hosts.py` is the adapter onto the host layer and only translates: `ModalHosts` turns a
request into those arguments (CPU and memory as equal pairs, so the host has exactly what was
asked; `blocked` as no network interface at all, the one policy with no gap; an `allowlist`
as Modal's CIDR allowlist for its addresses and its domain allowlist for its names, with
Modal's resolver as a gap and, for names, domain fronting and wildcards that take in the
domain itself; `open` as an allowlist of every address), bounds the block by
the lifetime (at most Modal's 24 hours), and maps a finished sandbox's status to a `StopReason`.
`provider.py`'s `modal_docker_provider` assembles a `HostedDockerProvider` that builds on an
open build VM and runs each environment on a blocked VM booted from a snapshot: by default
through the installation's store (`StoreImages`, below), or with `images="snapshot"` from a
snapshot of the build VM itself (`SnapshotImages`). The VM of an environment with egress
reaches only what its services' allowlists name, which Modal enforces outside the VM. A name
there allows TLS to port 443 and nothing else (Modal matches the connection's server name),
which is also all a sidecar carries to a listed hostname. `modal_docker_provider` accepts the three gaps of Modal's
allowlist on the caller's behalf; `hosts.py`'s docstring has the measured behaviour.

There is no SSH into a Modal VM, and a blocked one can have no tunnel port, so the driver reaches
`dockerd` over exec streams, which work in every network mode (`forwarder.py`): a forwarder
process run by `forwarded_socket_connection` listens on the local socket and gives each
connection its own exec of a small relay on the guest's `python3`, which connects to the daemon's
socket; one exec per connection keeps the two ends' half-closes apart. The forwarder exits when
the sandbox has stopped, which the tunnel reports as a lost generation.

The VM image (`image.py`) is Ubuntu with Docker Engine, compose and buildx from Docker's apt
repository, built by Modal from its definition when first asked for. Its daemon runs with
`"userns-remap": "default"`: root in a container is an unprivileged subordinate ID on the VM.
Under remapping the daemon uses the classic overlay2 image store, under
`/var/lib/docker/<uid>.<gid>/`, where a loaded or built image's ID is its config digest; the
prepared record pins the IDs the daemon reports, so the snapshot path is unaffected. Images
stored before remapping would be hidden from the daemon, so nothing is pulled into the image, and
containers can't ping (`image.py`'s docstring says why).

**The Modal store** (`modal_vm/store.py`, `store_images.py`, `janitor.py`). Each installation
keeps its built images in one Volume, so they outlive any provider's snapshot and can be copied
elsewhere with their digests. Each artifact is a directory `artifacts/<artifact-id>/` holding an
OCI image layout with every service image of one build (layers shared only within it, so deleting
an artifact is removing its directory), Docker's `manifest.json` beside it (so a classic-store
daemon loads the directory as it is), a write-once `record.json` (`ArtifactRecord`: the digests
and the prepared manifest; its presence is publication) and an overwritten `last_used`. Pins are
write-once files: `pins/<pin-id>.json`, then a `.active`, `.released` or `.abandoned` marker.
Every name is random, since a Volume's create-if-absent is not exclusive. A Dict holds what may
be lost or needs one winner: the janitor's `reclaim/<artifact-id>` claim (`skip_if_exists` is
exclusive), and two caches, `build/<key>` (the artifact holding a build) and `snapshot/<key>`
(a snapshot of loaded images). Records stay off the Dict because its entries expire after 7 days
unused. `store.py`'s docstring has the layout and why a driver pinning an artifact and the
janitor deleting it can't both proceed.

`StoreImages` is the image step through the store. `prepare` builds on an open VM with the
Volume mounted read-write, copies each image from the daemon into the artifact's layout with
`skopeo copy --format v2s2` (a Docker v2s2 manifest with gzip layers and the config byte for
byte; a conversion to an OCI manifest rewrites the config, dropping `HEALTHCHECK` and `SHELL`),
checks every layer is gzip, syncs,
waits until every file reads back through the API, checks each config digest is the ID the
daemon built, publishes the record, pins the artifact for a day and records a use. The egress
sidecar's image, when a service is granted egress, is stored in the same artifact. The same
build (`snapshot_key`, as `SnapshotImages` keys it) reuses its artifact: pin first, then the
record and the claim checked; an artifact that can't be pinned is rebuilt. `boot_image` keys a
snapshot cache by the stored digests (`snapshot_cache_key`); on a miss it boots a VM with no
network and the Volume read-only, streams each layout into `docker load`, fails unless every
image's ID is its config digest, and snapshots the VM for at most the idle period. `load` does
nothing. `copy_in` brings in an environment prepared into a registry (EC2's ECR): on an open VM
it copies each image by its manifest digest into a new artifact's layout with the same `skopeo
copy --format v2s2`, checks each config digest is the one recorded at the source, and publishes
and pins it, returning the environment prepared for this store.

The janitor (`janitor.py`) is one pass, `reclaim_once`, reading the Volume through its API: it
abandons pending pins past their deadline, deletes pins ended longer ago than a grace period and
builds that never published, then claims every reclaimable artifact in the Dict, waits a grace
period, reads the pins and last uses again, and deletes those still unkept (directory, cached
snapshot with `modal.experimental.image_delete`, build entry, then the claim), returning a
`ReclaimReport`. `janitor_app.py` defines it as a scheduled Modal Function (one container at a
time), deployed once per installation; `behaviors/README.md` has the command.

**EC2** (`ec2/`). Each host is one lease of an EC2 instance in an installation the
`behaviors-ec2` CLI deploys into an AWS account; images are built on build hosts into ECR and
pulled onto runtime hosts that reach nothing but the registry, each checked against its config
digest. The host of an environment with an egress allowlist is a runtime host too, held to the
allowlist by a relay on a second instance leased beside it (`ec2/relay.py`), which the host
names as its `egress_relay`; every host runs the driver watch. Its own overview,
`ec2/CODE_OVERVIEW.md`, covers the installation, leases, the relay, the host image, artifacts,
pins and the janitor.

**Harness layers** (`dockerfile.py`). A `DockerfileFragment` is instructions without `FROM`, plus
the files they copy, that a provider builds on top of a service's image as root with the image's
user restored; `combine_fragments` joins several. Dockerfile content is not parsed: what a build
may fetch is the source policy's to enforce.

**Stdio tunnels** (`stdio_tunnel/`). Both directions ride on `Container.open_stream` alone, so they
work on any provider and with no network route between driver and container. The listener
(container→host) runs a script in the container that accepts on a container-local port and
multiplexes every connection over one exec stream to a host-side handler; `mux.py` is its host-side
state machine (frames in, effects out), `framing.py` the frame codec, and `listener.py` the
transport. Everything the container side can make the host hold is bounded; `listener.py`'s
docstring lists the bounds. The dialer (host→container) accepts TCP on a host loopback port and
bridges each connection to a dialer process exec'd in the container. Both scripts are stdlib-only
and run as `python3 -I -c <source>`, stripped by `pysource.py`, so nothing is written into the
container. Both tunnels are context managers that run their tasks in a task group around the
caller's block; a single error from the block or the tunnel leaves as itself, not inside an
exception group (`errors.only_exception`), so `except ContainerError` around the block works.

**Failures** (`failures.py`, `errors.py`). `AgentRunFailureKind` names why a run aborted, with the
component it is attributed to and whether rerunning could succeed. Exceptions raised with a known
cause are `ClassifiedError`s carrying their kind; the container errors in `errors.py` each have a
default kind (`EnvironmentSpecError` and `UnsupportedCapabilityError` are `SPEC_REFUSED`, for
instance).

## Tests

In `behaviors/tests/rollouts/agents/`. Spec construction runs the compose CLI, so tests that build
specs need `docker compose` on `PATH`. The unit tests need no daemon and no Modal account; the
Docker integration tests are marked `docker_integration`, the live Modal tests
`modal_integration` and the live EC2 tests `ec2_integration`, all deselected by default (`behaviors/README.md` has the commands that run
them).

- `test_environment_spec.py`: validation (what each pass rejects, at its path), identity and
  build hashes, admission, and the spec helpers; `env_specs.py` builds the small specs they use.
- `test_prepared.py`: what a prepared environment must hold, its immutability, that starting one
  never builds and must match the daemon and the policy, and the manifest round trip.
  `test_build_policy.py`: the source policy's rules and the layer Dockerfile.
- `test_docker_unit.py` (image tags, the build canary's timing, exec timeout cleanup, start
  deadlines, teardown and the local workspace, against a scripted `DockerConnection.run`),
  `test_compose_overlay.py` (the generated compose file with its sidecars and uplinks, and the
  controlled CLI environment) and `test_docker_connection.py` (per-endpoint environments and
  credentials, explicit registry credentials, the ssh argv, the host-gateway check, a failed
  start's cleanup, and tunnel generations, loss and reconnection with stand-in forwarder
  processes).
- `test_egress_unit.py`: the sidecar's rendered rules and scripts (with and without a relay),
  the relay's script, and allowlist entry validation. `test_compose_cli.py`: what a
  module-owned client configuration keeps from the
  user's, and that a process stream removes its stderr file.
- `test_driver_watch.py`: the host's loop run under `sh` with its sleeps shortened (ending after
  the first wait, running while beats come, ignoring a beat left on the disk), and the driver's
  beats beside a block (a failed beat skipped, a slow one holding up no other, the warning when
  they stop landing, the block's own error and cancellation intact).
- The host layer: `test_hosts_admission.py` (requests against limits, services against a host),
  `test_hosts_egress.py` (the host network compiled from egress grants),
  `test_hosts_retention.py` (pin liveness and the reclamation rule),
  `test_hosted_provider.py` (the nesting and its teardown order, what is refused before a host
  exists, the network an environment with egress gets, a lost connection reported as the host's
  stop, and the snapshot step's build-once, reuse and expiry, on `FakeHosts` from
  `fake_hosts.py`), `test_modal_hosts.py` (a request in
  Modal's terms, lifetime and teardown, status translation, the assembled provider and the Dict
  index, on the stand-in Modal client of `fake_modal.py`), `test_modal_store.py` (pins and their
  checks, building into the store once, reuse and rebuild, the sidecar stored with the services,
  copying in from a registry, the ID check and the snapshot cache),
  `test_modal_janitor.py` (what a pass reclaims or keeps, a pin written while it waits, pin and
  leftover upkeep) and `test_modal_forwarder.py` (the relay against a local socket, and the
  forwarder's per-connection pump). `fake_modal.py`'s Volume and Dict model the measured
  semantics: non-exclusive Volume creates, an exclusive `skip_if_exists`.
- `test_stdio_tunnel_framing.py`, `test_stdio_tunnel_mux.py` (sequences through the host-side
  state machine, no transport), `test_stdio_tunnel_scripts.py` (stripping the injected scripts)
  `test_stdio_tunnel_listener.py` (a listener that never becomes ready, and errors leaving the
  context as themselves) and `test_stdio_tunnel_dialer.py`. The last two run the scripts over
  real sockets on `LocalProcessContainer` from `proxy_fakes.py`, which runs commands as host
  subprocesses.
- `test_failures.py`: every kind has a source, and every model-call failure category maps to one.
- EC2: the `test_ec2_*.py` files, listed in `ec2/CODE_OVERVIEW.md`.

`fakes.py` has the in-memory doubles for code written against the protocols: `FakeContainer`
(scripted `exec`, an in-memory filesystem, a preset stream), `FakeEnvironment` (scripted service
exits) and `FakeProvider` (records what it prepared and started; `lifetime_s` makes it a
lifetime-bounded provider). `provider_contract.py` has the provider contract suite: `check_*`
functions, each asserting one part of the `Container` and `ContainerProvider` contract against a
real environment, which a provider's integration tests call.

The Docker integration tests run against the daemon `daemon_target.py` selects: the process's
own, or with `BEHAVIORS_TEST_DOCKER` a Docker-in-Docker container reached over SSH (`dind`, built
from `fixtures/dind_sshd`) or a remote daemon (`ssh://user@host`), pulling public images from
Docker Hub. `test_remote_docker_integration.py` needs one of the SSH daemons: a lost tunnel
generation fails its commands and streams, the next reconnects, and an environment whose tunnel
dropped is still torn down; `socket_forwarder.py` stands in for `ssh -L` there. `conftest.py`
has `pin_image`, `docker_provider()` and the pinned Node base `node_image`. `test_docker_integration.py` runs the contract suite on Docker,
plus image builds and tag reuse and a prepared environment running its recorded image;
`test_docker_environment_integration.py` covers multi-service environments (peers by name on an
internal network, no route out, separate pairs, readiness and deadline attribution, `watch`,
profiled services, `$$`, a cold pull, nothing left after `stop`, and what a sidecar adds: an
allowlisted name that resolves to a private address, the listener port refused to peers, a killed
sidecar reported as its service, and a profiled service created after its sidecar);
`test_egress_integration.py` covers the allowlist from inside a container (a listed host
reachable, provider hosts blocked by name and by address, UDP and ICMP blocked, a marked socket
and edited hosts files not getting around it, a host server under the host-gateway placement,
cleanup, and a relay: a service held to what its own list and the relay's both name, and a process
talking to the relay directly held to the relay's list); and `test_build_policy_integration.py` covers what the builder refuses and how layers
are applied. The egress tests reach `pypi.org`.

`test_modal_hosts_integration.py` runs the host layer on real Modal VM sandboxes in the
`behaviors-docker-hosts` app of the configured workspace: a spec with an internal network built
once on an open VM and run twice from its snapshot on blocked VMs (the second through another
provider sharing the index, without a rebuild), an open host's reach and its daemon's userns
remapping, an allowlisted host reaching only the listed names and address from the host itself
(and the bare domain of a wildcard, a declared gap),
a blocked host's lack of network and its expiry before the deadline, a host ending
itself once its driver's heartbeats stop, the shared Dict index, and a host terminated under an
environment reported as `HostStopped`.
`test_modal_store_integration.py` runs the store on a Volume and a Dict of its own, deleted at the
end: a spec built and stored once, run on a blocked VM, prepared again by a provider with fresh
state without a rebuild, and run again from the Volume once its cached snapshot is deleted; a
service granted egress reaching its allowlisted host (`pypi.org`) and nothing else, and a
process on its host's own network, outside every container, held to the same list; and the
janitor with a tiny idle period. The first run in a workspace also builds the VM image, which
takes several minutes. The live EC2 tests and the EC2-to-Modal copy are described in
`ec2/CODE_OVERVIEW.md`.

## Where to change things

- A compose key or value to allow or refuse: the allowlists at the top of `spec.py`, and the
  matching pass (`_lint_raw_service` for the raw document, `_lint_normalized` for compose's).
- A new grant or ceiling: `ProviderPolicy` and `admit`; anything that changes how a workload runs
  also belongs in `PreparedEnvironment` and its manifest.
- What an egress allowlist may name, or how the sidecar enforces it: `egress.py` (and the
  `x-egress` parsing in `spec.py`).
- A new capability of containers or environments: the protocols in `interfaces.py`, the fakes,
  a `check_*` in `provider_contract.py`, and its Docker implementation in `docker.py`.
- What every container runs with (capabilities, limits, security options): `render_overlay` in
  `overlay.py`. How images are built, tagged or resolved: `DockerProvider.build` and `prepare`,
  and `build_policy.py` for what a build may fetch.
- Readiness and startup failures: `DockerEnvironment._launch` and `_await_ready`; teardown:
  `DockerEnvironment.stop`.
- A new failure kind: `AgentRunFailureKind` and its source in `failures.py`.
- A new compute provider: a `HostProvider` and `Host` (`hosts/interfaces.py`) that translate a
  `HostRequest` (its `driver_timeout_s` with `driver_watch.py`) and declare `HostLimits`, preferably over a module in the provider's own terms as
  `modal_vm/vms.py` is; an `ImageStep` (`SnapshotImages` if its hosts can be snapshotted); and a
  function assembling a `HostedDockerProvider`, like `modal_docker_provider`. `FakeHosts` is the
  smallest `HostProvider`.
- Something every host provider must offer or declare: the protocols and `HostLimits` in
  `hosts/interfaces.py`, `check_request` in `admission.py`, `FakeHosts`, and each provider.
- What the host of an environment with egress may reach: `egress_host_network` in
  `hosts/egress.py` for the rule, `HostedDockerProvider.host_network` for when it applies, and
  each provider's adapter for how an allowlist is enforced.
- What the Modal VMs run (packages, daemon configuration): `modal_vm/image.py`; how a request
  maps to Modal's arguments: `modal_vm/hosts.py`; Modal calls themselves: `modal_vm/vms.py`.
- Anything EC2: `ec2/CODE_OVERVIEW.md`'s own list.
- What a store keeps and when it may delete it: `hosts/retention.py` for the rules every store
  shares; the Modal store's layout, records and pins: `modal_vm/store.py`; how images get in and
  out of it: `modal_vm/store_images.py`; what a janitor pass does: `modal_vm/janitor.py`.
