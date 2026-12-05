"""Generic TCP-over-exec-stdio tunnels between the host and a container, in both directions.

Everything here rides on `Container.open_stream()` alone, so it works on every provider and under
every network layout (including `network_mode: none`):

* **listener** (container→host): a multiplexed in-container listener accepts connections on a
  container-local port and tunnels them out to a host-side connection handler — how the capture
  proxy is reached from containers that cannot (or may not) dial the host.
* **dialer** (host→container): per-connection in-container dialers bridge host-accepted TCP
  connections to a server listening inside the container — how an HTTP-server interaction
  channel (OpenCode) is driven.

The injected scripts are stdlib-only and travel to the container in the command line (`python3 -c
<source>`), stripped of comments/docstrings/annotations (`pysource.py`); `framing.py` is the frame
codec the listener direction multiplexes with. Server-specific wiring stays with the server, which
passes the listener direction a connection handler.
"""

from behaviors.rollouts.agents.containers.pysource import strip_python_source
from behaviors.rollouts.agents.containers.stdio_tunnel.dialer import (
    open_container_port_tunnel,
    read_dialer_script_source,
)
from behaviors.rollouts.agents.containers.stdio_tunnel.listener import (
    ConnectionHandler,
    read_listener_script_source,
    run_in_container_listener,
)

__all__ = [
    "ConnectionHandler",
    "open_container_port_tunnel",
    "read_dialer_script_source",
    "read_listener_script_source",
    "run_in_container_listener",
    "strip_python_source",
]
