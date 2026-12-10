import asyncio
from contextlib import asynccontextmanager
from typing import AsyncIterator
import weakref

import aiohttp

_LOOP_SESSIONS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, aiohttp.ClientSession]" = (
    weakref.WeakKeyDictionary()
)


def get_http_session() -> aiohttp.ClientSession:
    """Возвращает переиспользуемую aiohttp.ClientSession для текущего event loop."""
    loop = asyncio.get_running_loop()
    session = _LOOP_SESSIONS.get(loop)
    if session is None or session.closed:
        connector = aiohttp.TCPConnector(limit=50, ttl_dns_cache=300)
        session = aiohttp.ClientSession(connector=connector)
        _LOOP_SESSIONS[loop] = session
    return session


@asynccontextmanager
async def http_session() -> AsyncIterator[aiohttp.ClientSession]:
    """Отдаёт общую HTTP-сессию пула без закрытия соединений после каждого запроса."""
    yield get_http_session()


async def close_http_session() -> None:
    """Закрывает HTTP-сессию текущего event loop при завершении работы."""
    loop = asyncio.get_running_loop()
    session = _LOOP_SESSIONS.pop(loop, None)
    if session is not None and not session.closed:
        await session.close()
