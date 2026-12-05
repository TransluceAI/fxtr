#!/usr/bin/env python3
"""In-container dialer that bridges one host-initiated connection to a container-local TCP port.

STDLIB ONLY — no third-party imports. This file's *source* is injected into an arbitrary
container (inline, via `python3 -c`) and run with the container's own `python3`; it is never
imported as part of the package at runtime (the host reads its text via
`dialer.read_dialer_script_source`). It is the direction-inverse of the sibling
`_listener_script.py`: that one *accepts* connections inside the container and tunnels them out
to the host; this one *dials* a server already listening inside the container (e.g. an agent
harness's HTTP server) on behalf of a host-side client.

No framing and no multiplexing: the host side starts one dialer process per TCP connection, so
stdin/stdout map 1:1 onto the socket. Bytes from stdin are sent to the socket; bytes the socket
returns are written to stdout; stdin EOF becomes a TCP half-close (`SHUT_WR`, so the server can
still finish its response); socket EOF ends the process. Raw `os.read`/`os.write` on fds 0/1 avoid
Python buffered-IO chunking surprises on pipes.

This source is **stripped of comments, docstrings, and type annotations before it is injected**
(see `containers.pysource.strip_python_source`) — both to shrink its eval-awareness
footprint (none of this explanatory text reaches the container) and so the shipped code runs on any
Python 3, not just versions with modern annotation syntax. Keep the source itself comment-rich
and typed for maintainers; the stripping happens on the way in.
"""

import os
import socket
import sys
import threading


def stdin_to_socket(sock: socket.socket) -> None:
    """Relay host→container bytes until stdin closes, then half-close the socket."""
    while True:
        data = os.read(0, 65536)
        if not data:
            break
        try:
            sock.sendall(data)
        except OSError:
            return
    try:
        sock.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def main(argv: list[str]) -> int:
    if not 2 <= len(argv) <= 3:
        sys.stderr.write("usage: <port> [host]\n")
        return 2
    host = argv[2] if len(argv) == 3 else "127.0.0.1"
    try:
        sock = socket.create_connection((host, int(argv[1])))
    except OSError as exc:
        # A refused/unreachable dial exits nonzero with a diagnostic on stderr; the host side
        # surfaces it as an immediately-closed connection and keeps the end of stderr.
        # %-formatting, not an f-string: this script also runs on Pythons older than 3.6.
        sys.stderr.write("dial failed: %s\n" % exc)  # noqa: UP031
        return 1
    threading.Thread(target=stdin_to_socket, args=(sock,), daemon=True).start()
    while True:
        try:
            data = sock.recv(65536)
        except OSError:
            break
        if not data:
            break
        os.write(1, data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
