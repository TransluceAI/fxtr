"""The machine image Modal VM sandboxes boot from: Ubuntu with Docker Engine, compose and buildx.

Docker comes from Docker's own apt repository. A Modal VM has no init system: the sandbox's
entrypoint is `dockerd` itself (`dockerd_command`), started by a shell that first leaves the
driver watch running beside it (`driver_watch.py`): when the VM stops hearing from its driver,
the watch ends `dockerd`, and the sandbox with it.

The daemon runs with user-namespace remapping (`userns-remap`): root in a container is an
unprivileged user on the VM (Docker's `dockremap`, whose subordinate ID range the daemon sets up
at start), so a process that escapes its container is not root on the host. Under remapping the
daemon keeps its images in the classic overlay2 store under `/var/lib/docker/<uid>.<gid>/`,
where a loaded or built image's ID is its config digest. Nothing is pulled into the image here:
an image stored without remapping would not be visible to a remapped daemon. A remapped
container's `net.ipv4.ping_group_range` is left at the kernel's default (no group), so without
`NET_RAW` (which the overlay drops) nothing in it can ping.

The image is defined here and built by Modal the first time a sandbox asks for it, then cached
by its definition.
"""

import json
from typing import TYPE_CHECKING

from behaviors.rollouts.agents.driver_watch import watch_script

if TYPE_CHECKING:
    import modal

# Docker's own address pools must not overlap the guest's network (172.20.0.0/16, with Modal's
# resolver at 172.21.0.1).
DAEMON_CONFIG = {
    "userns-remap": "default",
    "no-new-privileges": True,
    "log-driver": "json-file",
    "log-opts": {"max-size": "50m", "max-file": "3"},
    "default-address-pools": [{"base": "10.200.0.0/14", "size": 24}],
}
DOCKER_SOCKET = "/var/run/docker.sock"
# How long the driver watch gives a daemon that was asked to stop before killing it.
_STOP_GRACE_S = 10
# What answers once the daemon is ready for commands.
READINESS_COMMAND = ("docker", "info")

_PACKAGES = (
    "docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin "
    "nftables iptables iproute2 python3 skopeo"
)


def dockerd_command(*, driver_timeout_s: float | None, first_heartbeat_s: float) -> tuple[str, ...]:
    """The sandbox's entrypoint: `dockerd`. The VM's lifetime is that process's: when it exits,
    the sandbox ends.

    With a `driver_timeout_s`, a shell starts the driver watch in the background and then
    becomes `dockerd` (`exec`), so `$$`, which the watch signals, is the daemon. The watch
    allows `first_heartbeat_s` for the first heartbeat."""
    if driver_timeout_s is None:
        return ("dockerd",)
    end = f"kill -TERM $$; sleep {_STOP_GRACE_S}; kill -KILL $$"
    watch = watch_script(timeout_s=driver_timeout_s, first_s=first_heartbeat_s, end=end)
    return ("sh", "-c", f"( {watch} ) >/dev/null 2>&1 & exec dockerd")


def host_image() -> "modal.Image":
    """The base image of every Docker host on Modal.

    Python is added to the base image because Modal's image builder needs one there; the
    forwarder's relay (`forwarder.py`) runs on the guest's own `python3`.
    """
    import modal

    daemon_json = json.dumps(DAEMON_CONFIG, indent=2)
    return (
        modal.Image.from_registry("ubuntu:24.04", add_python="3.12")
        .env({"DEBIAN_FRONTEND": "noninteractive"})
        .run_commands(
            "apt-get update && apt-get install -y ca-certificates curl",
            "install -m 0755 -d /etc/apt/keyrings"
            " && curl -fsSL https://download.docker.com/linux/ubuntu/gpg"
            " -o /etc/apt/keyrings/docker.asc && chmod a+r /etc/apt/keyrings/docker.asc",
            'echo "deb [arch=$(dpkg --print-architecture)'
            " signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu"
            ' noble stable" > /etc/apt/sources.list.d/docker.list',
            f"apt-get update && apt-get install -y {_PACKAGES}",
            f"mkdir -p /etc/docker && cat > /etc/docker/daemon.json <<'JSON'\n{daemon_json}\nJSON",
        )
    )
