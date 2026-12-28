"""清理 Redis 中的世界引擎 Leader 锁（对齐 settings.redis_url 与 WorldEngine.LOCK_KEY）。"""

from __future__ import annotations

import asyncio

import redis.asyncio as aioredis

from src.config import settings
from src.core.world.engine import WorldEngine


async def main() -> None:
    r = aioredis.from_url(settings.redis_url, decode_responses=True)
    try:
        v = await r.get(WorldEngine.LOCK_KEY)
        print(f"Lock ({WorldEngine.LOCK_KEY}) value: {v}")
        deleted = await r.delete(WorldEngine.LOCK_KEY)
        print(f"Lock cleared (deleted={deleted})")
    finally:
        await r.aclose()


if __name__ == "__main__":
    asyncio.run(main())
