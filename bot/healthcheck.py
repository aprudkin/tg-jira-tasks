"""Probe the bot's event loop without calling Jira or Telegram."""
import asyncio
import socket

HOST = "127.0.0.1"
PORT = 8765
_READY = b"1"


def _reply(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    writer.write(_READY)
    writer.close()


async def start_health_server(port: int = PORT) -> asyncio.Server:
    return await asyncio.start_server(_reply, HOST, port)


def is_healthy(port: int = PORT) -> bool:
    try:
        with socket.create_connection((HOST, port), timeout=2) as connection:
            return connection.recv(1) == _READY
    except OSError:
        return False


if __name__ == "__main__":
    raise SystemExit(0 if is_healthy() else 1)
