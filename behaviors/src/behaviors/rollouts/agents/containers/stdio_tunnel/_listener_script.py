#!/usr/bin/env python3
"""In-container listener that tunnels every accepted connection to the host over stdio.

STDLIB ONLY — no third-party imports. This file's *source* is injected into an arbitrary container
and run with the container's own `python3`; it is never imported as part of the package at runtime
(the host reads its text via `listener.read_listener_script_source`). It accepts connections on
`<host>:<port>` and multiplexes every accepted connection over its stdin/stdout as length-prefixed
frames. The host side (`behaviors.rollouts.agents.containers.stdio_tunnel.listener`) demultiplexes
those frames back into per-connection byte streams and hands each to a host-side connection handler
(the capture proxy's `serve_connection`, for the proxy placement).

Framing (kept in lockstep with `behaviors.rollouts.agents.containers.stdio_tunnel.framing`, guarded
by a test): `conn_id: u32be | kind: u8 | length: u32be | payload[length]`. Kinds: OPEN=1
(host←container), DATA=2 (both directions), CLOSE=3 (both directions), READY=4 (host←container,
once).

Binds `0.0.0.0` by default, not `127.0.0.1`. Inside an isolated sandbox netns that still means
"localhost-only" for anything outside (the port is never published to the host), and the harness
reaches it via `localhost:{port}` as normal. The reason it isn't `127.0.0.1`: on Docker Desktop
for Mac a process started via `docker exec` cannot serve the container's loopback to *another* exec
process — the server sees a spurious immediate EOF and its replies never arrive — but binding
`0.0.0.0` sidesteps that entirely. The only credential reachable through the port is the run's
fake key, which the harness in the container already holds.

This source is **stripped of comments, docstrings, and type annotations before it is copied into
the container** (see `containers.pysource.strip_python_source`) — both to shrink its
eval-awareness footprint (none of this explanatory text reaches the container) and so the shipped
code runs on any Python 3, not just versions with modern annotation syntax. Keep the source itself
comment-rich and typed for maintainers; the stripping happens on the way in.
"""

import socket
import struct
import sys
import threading

OPEN = 1
DATA = 2
CLOSE = 3
READY = 4

_HEADER = struct.Struct(">IBI")


class Tunnel:
    """Accepts local connections and tunnels their bytes over stdio, one frame per write."""

    def __init__(self) -> None:
        self._stdout = sys.stdout.buffer
        self._stdin = sys.stdin.buffer
        self._write_lock = threading.Lock()
        self._conns: dict[int, socket.socket] = {}
        self._conns_lock = threading.Lock()

    def send_frame(self, conn_id: int, kind: int, payload: bytes = b"") -> None:
        header = _HEADER.pack(conn_id, kind, len(payload))
        with self._write_lock:
            self._stdout.write(header)
            if payload:
                self._stdout.write(payload)
            self._stdout.flush()

    def _read_exact(self, count: int) -> bytes | None:
        chunks: list[bytes] = []
        remaining = count
        while remaining > 0:
            chunk = self._stdin.read(remaining)
            if not chunk:
                return None
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _drop(self, conn_id: int) -> None:
        with self._conns_lock:
            sock = self._conns.pop(conn_id, None)
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def stdin_loop(self) -> None:
        """Demultiplex host→container frames onto the matching sockets until stdin closes."""
        while True:
            header = self._read_exact(_HEADER.size)
            if header is None:
                break
            conn_id, kind, length = _HEADER.unpack(header)
            payload = self._read_exact(length) if length else b""
            if payload is None:
                break
            with self._conns_lock:
                sock = self._conns.get(conn_id)
            if sock is None:
                continue
            if kind == DATA:
                try:
                    sock.sendall(payload)
                except OSError:
                    self._drop(conn_id)
            elif kind == CLOSE:
                # Half-close our write side rather than hard-closing: a hard close can RST away
                # response bytes the client hasn't read yet (notably on Docker Desktop for Mac's
                # cross-exec loopback). shutdown() flushes the buffered response and sends a FIN;
                # conn_reader closes the socket fully once the client goes away.
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:
                    self._drop(conn_id)
        # Host closed the channel: exit the process so the container leaves no listener behind.
        import os

        os._exit(0)

    def conn_reader(self, conn_id: int, sock: socket.socket) -> None:
        """Multiplex one socket's bytes into container→host DATA frames, then a CLOSE."""
        try:
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                self.send_frame(conn_id, DATA, data)
        except OSError:
            pass
        finally:
            self.send_frame(conn_id, CLOSE)
            self._drop(conn_id)

    def serve(self, port: int, host: str = "0.0.0.0") -> None:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((host, port))
        server.listen(128)
        threading.Thread(target=self.stdin_loop, daemon=True).start()
        self.send_frame(0, READY)
        next_id = 1
        while True:
            sock, _ = server.accept()
            conn_id = next_id
            next_id += 1
            with self._conns_lock:
                self._conns[conn_id] = sock
            self.send_frame(conn_id, OPEN)
            threading.Thread(target=self.conn_reader, args=(conn_id, sock), daemon=True).start()


def main(argv: list[str]) -> int:
    if not 2 <= len(argv) <= 3:
        sys.stderr.write("usage: <port> [host]\n")
        return 2
    host = argv[2] if len(argv) == 3 else "0.0.0.0"
    Tunnel().serve(int(argv[1]), host)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
