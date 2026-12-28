# src/db/session.py
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from structlog import get_logger

from src.config import settings

logger = get_logger(__name__)

_POST_COMMIT_KEY = "_post_commit_callbacks"
PostCommitCallback = Callable[[], Awaitable[None]]


def register_post_commit(session: Any, callback: PostCommitCallback) -> bool:
    """向当前数据库会话注册提交后回调（仅在 commit 成功后执行，回滚时自动丢弃）。

    返回 True 表示已成功挂入事务提交钩子；若传入的是无 `info` 字典的轻量测试替身则返回 False，
    调用方可按需降级为立即执行以保持单测兼容。
    """
    info = getattr(session, "info", None)
    if not isinstance(info, dict):
        return False
    info.setdefault(_POST_COMMIT_KEY, []).append(callback)
    return True


@asynccontextmanager
async def savepoint(session: Any) -> AsyncIterator[None]:
    """带提交后回调回滚保护的 SAVEPOINT 上下文：嵌套块回滚时同步丢弃块内登记的 post_commit 回调。"""
    info = getattr(session, "info", None)
    cb_list = info.get(_POST_COMMIT_KEY) if isinstance(info, dict) else None
    cb_snapshot_len = len(cb_list) if isinstance(cb_list, list) else 0
    try:
        if hasattr(session, "begin_nested"):
            async with session.begin_nested():
                yield
        else:
            yield
    except Exception:
        if isinstance(info, dict):
            current_cbs = info.get(_POST_COMMIT_KEY)
            if isinstance(current_cbs, list) and len(current_cbs) > cb_snapshot_len:
                del current_cbs[cb_snapshot_len:]
        raise


class DB:
    def __init__(self) -> None:
        self.engine = create_async_engine(
            settings.database_url,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_pre_ping=True,
            echo=settings.db_echo,
        )
        self.session_factory = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        self._register_query_metrics()

    def _register_query_metrics(self) -> None:
        """通过 sync_engine cursor 事件记录每条 SQL 执行耗时至 DB_QUERY_DURATION。"""
        from src.observability.metrics import DB_QUERY_DURATION

        @event.listens_for(self.engine.sync_engine, "before_cursor_execute")
        def before_cursor(conn: Any, *args: Any) -> None:  # noqa: ANN401
            conn.info.setdefault("_query_start_time", []).append(time.perf_counter())

        @event.listens_for(self.engine.sync_engine, "after_cursor_execute")
        def after_cursor(conn: Any, *args: Any) -> None:  # noqa: ANN401
            start_times = conn.info.get("_query_start_time")
            if not start_times:
                return
            duration = time.perf_counter() - start_times.pop()
            DB_QUERY_DURATION.observe(duration)

        @event.listens_for(self.engine.sync_engine, "handle_error")
        def on_error(context: Any) -> None:  # noqa: ANN401
            # 查询抛错时不触发 after_cursor_execute，必须弹出对应时间戳防止连接池栈泄漏与后续耗时失真
            conn = getattr(context, "connection", None)
            if conn is None:
                return
            start_times = conn.info.get("_query_start_time")
            if start_times:
                start_times.pop()

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        callbacks: list[PostCommitCallback] = []
        async with self.session_factory() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                s.info.pop(_POST_COMMIT_KEY, None)
                await s.rollback()
                raise
            callbacks = s.info.pop(_POST_COMMIT_KEY, None) or []
        # 在数据库会话与连接彻底归还连接池后再执行提交后回调（如 Redis 缓存刷新）
        for cb in callbacks:
            try:
                await cb()
            except Exception as exc:
                logger.warning("post_commit_callback_failed", error=str(exc))


db = DB()
