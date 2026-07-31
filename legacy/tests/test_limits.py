import asyncio

from llm_gateway.limits.concurrency import ConcurrencyGate
from llm_gateway.limits.rate_limit import RpmLimiter


def test_rpm_local_window():
    async def run():
        lim = RpmLimiter({"p": 2}, None)
        assert await lim.allow("p") is True
        assert await lim.allow("p") is True
        assert await lim.allow("p") is False
        assert await lim.allow("q") is True

    asyncio.run(run())


def test_concurrency_acquire_release():
    async def run():
        g = ConcurrencyGate({"p": 1})
        a = await g.acquire("p")
        assert a is True
        await g.release("p", a)
        async with g.slot("p"):
            pass

    asyncio.run(run())
