import asyncio

from bot.healthcheck import is_healthy, start_health_server


async def test_probe_requires_a_live_health_server():
    async with await start_health_server(port=0) as server:
        port = server.sockets[0].getsockname()[1]
        assert await asyncio.to_thread(is_healthy, port)

    assert not await asyncio.to_thread(is_healthy, port)
