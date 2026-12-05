"""Serve a Unix socket that forwards every connection to another Unix socket.

A stand-in for `ssh -L` in tests: `python socket_forwarder.py <listen> <target>`. Killing it drops
every forwarded connection, as a dying SSH tunnel does. Half-closes are passed through, which
`docker exec -i` relies on when its stdin ends.
"""

import asyncio
import sys


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except OSError:
        pass


async def _handle(
    client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter, target: str
) -> None:
    try:
        target_reader, target_writer = await asyncio.open_unix_connection(target)
    except OSError:
        client_writer.close()
        return
    await asyncio.gather(
        _pipe(client_reader, target_writer),
        _pipe(target_reader, client_writer),
        return_exceptions=True,
    )
    client_writer.close()
    target_writer.close()


async def _main(listen: str, target: str) -> None:
    server = await asyncio.start_unix_server(
        lambda reader, writer: _handle(reader, writer, target), path=listen
    )
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(_main(sys.argv[1], sys.argv[2]))
