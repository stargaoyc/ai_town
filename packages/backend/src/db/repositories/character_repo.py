"""角色 Repository - 封装角色档案与实时状态的查询/更新

Character 为静态档案，CharacterState 为 PostgreSQL 单一事实真相源（Redis 仅作低延迟热缓存）。
"""

from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from src.db.models import Character, CharacterState
from src.db.repositories.base import BaseRepository

if TYPE_CHECKING:
    from redis.asyncio import Redis

logger = get_logger()


class CharacterRepository(BaseRepository[Character]):
    """角色档案与状态 Repository"""

    def __init__(self, session: AsyncSession):
        super().__init__(session, Character)

    async def get_active_characters(self) -> list[Character]:
        """获取所有参与世界（is_active=True）的角色"""
        stmt = select(Character).where(Character.is_active.is_(True))
        result = await self.session.execute(stmt)
        return list(result.scalars())

    async def list_with_states(
        self,
        *,
        limit: int = 100,
        active_only: bool = False,
    ) -> list[tuple[Character, CharacterState | None]]:
        """单次 LEFT JOIN 加载角色档案与实时位置/心境，避免列表页逐角色 N+1 查询。"""
        stmt = select(Character, CharacterState).outerjoin(CharacterState, CharacterState.character_id == Character.id)
        if active_only:
            stmt = stmt.where(Character.is_active.is_(True))
        stmt = stmt.limit(limit)
        result = await self.session.execute(stmt)
        return [(row[0], row[1]) for row in result.all()]

    async def get_all_states(self, *, active_only: bool = False) -> list[CharacterState]:
        """获取角色实时状态（active_only=True 时仅返回活跃角色，与地图及场景占用口径保持一致）。"""
        stmt = select(CharacterState)
        if active_only:
            stmt = stmt.join(Character, Character.id == CharacterState.character_id).where(
                Character.is_active.is_(True)
            )
        result = await self.session.execute(stmt)
        return list(result.scalars())

    async def get_characters_by_location(
        self,
        location: str,
        exclude_id: UUID | None = None,
    ) -> list[tuple[Character, CharacterState]]:
        """查询同一场景中的所有活跃角色（用于多智能体交互感知）

        Args:
            location: 场景 ID
            exclude_id: 需排除的角色 ID（通常是感知方自己）

        Returns:
            [(Character, CharacterState), ...] 同场景其他角色列表
        """
        stmt = (
            select(Character, CharacterState)
            .join(CharacterState, CharacterState.character_id == Character.id)
            .where(
                Character.is_active.is_(True),
                CharacterState.location == location,
            )
        )
        if exclude_id is not None:
            stmt = stmt.where(Character.id != exclude_id)
        result = await self.session.execute(stmt)
        return [(row[0], row[1]) for row in result.all()]

    async def get_character_with_state(self, character_id: UUID) -> tuple[Character, CharacterState] | None:
        """一次性获取角色档案与其实时状态（JOIN 查询）

        返回 (Character, CharacterState) 元组；角色或状态不存在时返回 None。
        """
        stmt = (
            select(Character, CharacterState)
            .join(CharacterState, CharacterState.character_id == Character.id)
            .where(Character.id == character_id)
        )
        result = await self.session.execute(stmt)
        row = result.first()
        if row is None:
            return None
        return row[0], row[1]

    async def get_state_version(self, character_id: UUID) -> int | None:
        """读取角色状态当前乐观锁版本；无状态行时返回 None"""
        stmt = select(CharacterState.version).where(CharacterState.character_id == character_id)
        version = await self.session.scalar(stmt)
        return None if version is None else int(version)

    async def update_state(
        self,
        character_id: UUID,
        *,
        expected_version: int | None = None,
        **fields: Any,
    ) -> bool:
        """更新角色实时状态并自增乐观锁版本号；传入 expected_version 时执行条件更新。"""
        if not fields:
            return True
        fields.pop("version", None)
        stmt = update(CharacterState).where(CharacterState.character_id == character_id)
        if expected_version is not None:
            stmt = stmt.where(CharacterState.version == expected_version)
        result = cast(
            "CursorResult[Any]", await self.session.execute(stmt.values(version=CharacterState.version + 1, **fields))
        )
        await self.session.flush()
        if result.rowcount == 0:
            if expected_version is not None:
                logger.warning(
                    "character_state_cas_conflict",
                    character_id=str(character_id),
                    expected_version=expected_version,
                    fields=list(fields.keys()),
                )
            else:
                logger.info("character_state_row_missing", character_id=str(character_id))
            return False
        logger.info(
            "character_state_updated",
            character_id=str(character_id),
            fields=list(fields.keys()),
        )
        return True

    async def update_state_cas(self, character_id: UUID, *, max_attempts: int = 2, **fields: Any) -> bool:
        """带乐观锁重试的状态更新（供 API 低频写路径使用），全部冲突返回 False。"""
        for _ in range(max_attempts):
            version = await self.get_state_version(character_id)
            if version is None:
                # 无状态行无可比版本，退化为无条件写入（与历史行为一致）
                return await self.update_state(character_id, **fields)
            if await self.update_state(character_id, expected_version=version, **fields):
                return True
        return False

    async def get_by_name(self, name: str) -> Character | None:
        """按角色名查询角色（用于导入时同名冲突检测）"""
        stmt = select(Character).where(Character.name == name)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def delete_character(
        self,
        character_id: UUID,
        redis: "Redis | None" = None,
    ) -> bool:
        """删除角色及其所有相关数据

        PG 删除依赖 ON DELETE CASCADE 自动清理：
        character_states / character_state_history / action_records / memory_episodes /
        reflections / reflection_sources / plans / person_memories /
        conversations→messages / relations / character_diaries

        若传入 redis，同时清理 Redis 中的 char:{id}:state 键。
        返回 True 表示已删除，False 表示角色不存在。
        """
        char = await self.session.get(Character, character_id)
        if char is None:
            return False

        name = char.name
        old_location = await self.session.scalar(
            select(CharacterState.location).where(CharacterState.character_id == character_id)
        )
        await self.session.execute(delete(Character).where(Character.id == character_id))
        await self.session.flush()

        async def _cleanup_caches() -> None:
            from src.memory.person_memory_service import cancel_character_person_memory_debounces
            from src.memory.retrieval_service import invalidate_retrieval_cache

            invalidate_retrieval_cache(character_id)
            cancel_character_person_memory_debounces(character_id)
            if redis is None:
                return
            cid_str = str(character_id)
            await redis.delete(
                f"char:{cid_str}:state",
                f"char:{cid_str}:reflect:major",
                f"char:{cid_str}:encounter:cooldown",
                f"social:conv:char:{cid_str}",
                f"social:conv:active:{cid_str}",
            )
            if hasattr(redis, "zrem"):
                from src.core.wakeup import WAKEUP_SCHEDULE_KEY

                await redis.zrem(WAKEUP_SCHEDULE_KEY, cid_str)
            if old_location:
                removed = await redis.srem(f"scene:{old_location}:characters", cid_str)
                if removed:
                    state_key = f"scene:{old_location}:state"
                    cnt = await redis.hincrby(state_key, "current_count", -1)
                    if cnt < 0:
                        await redis.hset(state_key, "current_count", "0")
                    vis = await redis.hincrby("world:scene:visitors", old_location, -1)
                    if vis <= 0:
                        await redis.hdel("world:scene:visitors", old_location)

        from src.db.session import register_post_commit

        if not register_post_commit(self.session, _cleanup_caches):
            await _cleanup_caches()

        logger.info(
            "character_deleted",
            character_id=str(character_id),
            name=name,
        )
        return True
