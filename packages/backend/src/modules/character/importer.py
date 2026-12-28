"""角色卡导入器

从 YAML 文件加载角色卡，校验后写入 PG + Redis。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import UUID

import structlog
import yaml
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.db.models.character import Character, CharacterState
from src.db.models.plan import Plan
from src.modules.character.schema import CharacterCard

logger = structlog.get_logger(__name__)


class CharacterImporter:
    """角色卡导入器

    用法：
        importer = CharacterImporter(db_session, redis)
        character = await importer.import_from_file("configs/characters/yuina.yaml")

    流程：
        1. 读取 YAML 文件
        2. Pydantic 校验
        3. 写入 characters 表（角色档案）
        4. 写入 character_states 表（初始状态镜像）
        5. 写入 plans 表（初始计划）
        6. 写入 Redis（实时状态缓存）
    """

    def __init__(self, session: AsyncSession, redis: Redis):
        self.session = session
        self.redis = redis

    async def import_from_file(self, yaml_path: str | Path) -> Character:
        """从 YAML 文件导入角色卡

        Args:
            yaml_path: YAML 文件路径

        Returns:
            创建的 Character 对象（含 id）

        Raises:
            FileNotFoundError: 文件不存在
            ValidationError: 校验失败
        """
        path = Path(yaml_path)
        if not path.exists():
            raise FileNotFoundError(f"角色卡文件不存在: {path}")

        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        return await self.import_from_dict(raw)

    async def import_from_dict(self, data: dict[str, Any]) -> Character:
        """从字典导入角色卡（已解析的 YAML）"""
        # 1. Pydantic 校验
        card = CharacterCard.model_validate(data)
        logger.info("character_card_validated", name=card.name)

        # 2. 写入 characters 表（角色卡的 personality 统一归入 traits.personality）
        traits = dict(card.traits)
        if card.personality:
            traits["personality"] = card.personality

        character = Character(
            name=card.name,
            age=card.age,
            occupation=card.occupation,
            is_active=card.is_active,
            traits=traits,
            backstory=card.backstory,
            avatar_url=card.avatar_url,
            voice_preset=card.voice_preset,
        )
        self.session.add(character)
        await self.session.flush()  # 获取 id
        logger.info("character_created", character_id=str(character.id), name=character.name)

        # 3. 写入 character_states 表（PG 镜像，按初始 mood 同步二维情绪向量）
        from src.core.character.emotion import mood_to_vector

        init_valence, init_arousal = mood_to_vector(card.initial_state.mood)
        state = CharacterState(
            character_id=character.id,
            location=card.initial_state.location,
            stamina=card.initial_state.stamina,
            satiety=card.initial_state.satiety,
            mood=card.initial_state.mood,
            mood_valence=init_valence,
            mood_arousal=init_arousal,
            money=card.initial_state.money,
            phone_battery=card.initial_state.phone_battery,
            social_energy=card.initial_state.social_energy,
        )
        self.session.add(state)

        # 4. 写入初始计划
        for plan_data in card.initial_plans:
            plan = Plan(
                character_id=character.id,
                type=plan_data.type,
                title=plan_data.title,
                priority=plan_data.priority,
                status="active",
            )
            self.session.add(plan)

        await self.session.flush()

        await self._schedule_redis_sync(
            character.id,
            state,
            old_location=None,
            was_active=False,
            is_active=bool(card.is_active),
        )

        logger.info("character_imported", name=card.name, character_id=str(character.id))
        return character

    async def update_from_dict(
        self,
        existing: Character,
        data: dict[str, Any],
        *,
        reset_state: bool = False,
    ) -> Character:
        """更新已有角色卡（默认仅热更静态档案并保留运行期状态；显式 `reset_state=True` 时重置初始状态）。

        Args:
            existing: 已有的 Character 实体
            data: 新的角色卡字典（已解析的 YAML）
            reset_state: 是否将运行中的 CharacterState 重置回角色卡初始值（默认 False，防热更档案误清存档）

        Returns:
            更新后的 Character 实体
        """
        card = CharacterCard.model_validate(data)
        logger.info("character_card_validated_update", name=card.name, reset_state=reset_state)

        # 合并 personality 到 traits，并保留慢变量长期成长印记（evolved_traits）不被重导入角色卡清空
        traits = dict(card.traits)
        if card.personality:
            traits["personality"] = card.personality
        if (
            "evolved_traits" not in traits
            and isinstance(existing.traits, dict)
            and existing.traits.get("evolved_traits")
        ):
            traits["evolved_traits"] = list(existing.traits["evolved_traits"])

        # 更新 Character 基础字段（记录更新前的活跃状态，供提交后同步场景入场/离场）
        was_active = bool(existing.is_active)
        now_active = bool(card.is_active)
        existing.age = card.age
        existing.occupation = card.occupation
        existing.is_active = now_active
        existing.traits = traits
        existing.backstory = card.backstory
        existing.avatar_url = card.avatar_url
        existing.voice_preset = card.voice_preset
        self.session.add(existing)
        await self.session.flush()
        logger.info("character_updated", character_id=str(existing.id), name=existing.name)

        # 检查 CharacterState：缺失时补建；已存在时仅当显式要求 reset_state=True 才重置运行态
        from sqlalchemy import select

        result = await self.session.execute(select(CharacterState).where(CharacterState.character_id == existing.id))
        state = result.scalar_one_or_none()
        old_location = state.location if state is not None else None
        from src.core.character.emotion import mood_to_vector

        init_valence, init_arousal = mood_to_vector(card.initial_state.mood)
        state_mutated = False
        if state is None:
            # 状态记录不存在，补建初始状态
            state = CharacterState(
                character_id=existing.id,
                location=card.initial_state.location,
                stamina=card.initial_state.stamina,
                satiety=card.initial_state.satiety,
                mood=card.initial_state.mood,
                mood_valence=init_valence,
                mood_arousal=init_arousal,
                money=card.initial_state.money,
                phone_battery=card.initial_state.phone_battery,
                social_energy=card.initial_state.social_energy,
            )
            self.session.add(state)
            await self.session.flush()
            state_mutated = True
        elif reset_state:
            state.location = card.initial_state.location
            state.stamina = card.initial_state.stamina
            state.satiety = card.initial_state.satiety
            state.mood = card.initial_state.mood
            state.mood_valence = init_valence
            state.mood_arousal = init_arousal
            state.money = card.initial_state.money
            state.phone_battery = card.initial_state.phone_battery
            state.social_energy = card.initial_state.social_energy
            state.current_action = None
            state.inventory = {}
            # 显式推进乐观锁版本，确保并发写校验与缓存对账感知本次重置
            state.version = (state.version or 1) + 1
            self.session.add(state)
            await self.session.flush()
            state_mutated = True

        if state_mutated or was_active != now_active:
            await self._schedule_redis_sync(
                existing.id,
                state,
                old_location=old_location,
                was_active=was_active,
                is_active=now_active,
                sync_state_hash=state_mutated,
            )

        logger.info(
            "character_update_completed",
            name=existing.name,
            character_id=str(existing.id),
            state_reset=state_mutated,
            active_changed=was_active != now_active,
        )
        return existing

    async def _schedule_redis_sync(
        self,
        character_id: UUID,
        state: CharacterState,
        *,
        old_location: str | None = None,
        was_active: bool = True,
        is_active: bool = True,
        sync_state_hash: bool = True,
    ) -> None:
        """按 PG 提交后回调同步 Redis 热态与场景成员（含停用离场与重新激活入场），防事务回滚留下幽灵热态。"""
        from src.core.state_codec import encode_state_value

        new_location = state.location or "home"
        mapping = {
            "location": encode_state_value(new_location),
            "stamina": encode_state_value(state.stamina),
            "satiety": encode_state_value(state.satiety),
            "mood": encode_state_value(state.mood or "calm"),
            "mood_valence": encode_state_value(float(state.mood_valence) if state.mood_valence is not None else 0.0),
            "mood_arousal": encode_state_value(float(state.mood_arousal) if state.mood_arousal is not None else 0.35),
            "money": encode_state_value(state.money),
            "phone_battery": encode_state_value(state.phone_battery),
            "social_energy": encode_state_value(state.social_energy),
            "inventory": encode_state_value(getattr(state, "inventory", None) or {}),
        }
        clear_current_action = getattr(state, "current_action", None) is None

        async def _apply() -> None:
            key = f"char:{character_id}:state"
            if sync_state_hash:
                await self.redis.hset(key, mapping=mapping)  # type: ignore[arg-type]
                if clear_current_action and hasattr(self.redis, "hdel"):
                    await self.redis.hdel(key, "current_action")
                if clear_current_action and hasattr(self.redis, "zrem"):
                    from src.core.wakeup import WAKEUP_SCHEDULE_KEY

                    await self.redis.zrem(WAKEUP_SCHEDULE_KEY, str(character_id))
            # 同步更新场景成员三件套：停用立即离场、激活立即入场、活跃改址走移动记账
            if hasattr(self.redis, "sadd") and hasattr(self.redis, "hincrby"):
                try:
                    from src.modules.town.loader import SceneLoader

                    loader = SceneLoader(self.redis)
                    cid_str = str(character_id)
                    if not is_active:
                        leave_loc = old_location or new_location
                        if leave_loc and hasattr(self.redis, "srem"):
                            left = await loader.character_leave(cid_str, leave_loc)
                            if left:
                                rem = await self.redis.hincrby(SceneLoader.VISITORS_KEY, leave_loc, -1)
                                if rem <= 0 and hasattr(self.redis, "hdel"):
                                    await self.redis.hdel(SceneLoader.VISITORS_KEY, leave_loc)
                        if hasattr(self.redis, "zrem"):
                            from src.core.wakeup import WAKEUP_SCHEDULE_KEY

                            await self.redis.zrem(WAKEUP_SCHEDULE_KEY, cid_str)
                    elif was_active and old_location and old_location != new_location:
                        await loader.record_movement(cid_str, old_location, new_location)
                    else:
                        entered = await loader.character_enter(cid_str, new_location)
                        if entered:
                            await self.redis.hincrby(SceneLoader.VISITORS_KEY, new_location, 1)
                except Exception as exc:
                    logger.debug("character_import_scene_sync_skipped", character_id=str(character_id), error=str(exc))
            logger.debug("character_redis_cache_updated", key=key)

        if hasattr(self.session, "info") and isinstance(self.session.info, dict):
            from src.db.session import register_post_commit

            register_post_commit(self.session, _apply)
        else:
            await _apply()

    async def _cache_state_to_redis(self, character_id: UUID, state: CharacterState) -> None:
        """向后兼容直接写缓存入口。"""
        await self._schedule_redis_sync(character_id, state, old_location=None)

    async def import_directory(self, dir_path: str | Path | None = None) -> list[Character]:
        """批量导入目录下所有 YAML 角色卡（缺省使用当前 World Pack 的 characters/ 目录）。"""
        if dir_path is not None:
            path = Path(dir_path)
        else:
            from src.actions.world_pack import resolve_world_pack_paths

            path = resolve_world_pack_paths().characters_dir
        if not path.is_dir():
            raise NotADirectoryError(f"不是目录: {path}")

        characters: list[Character] = []
        yaml_files = sorted(path.glob("*.yaml")) + sorted(path.glob("*.yml"))

        for yaml_file in yaml_files:
            try:
                if hasattr(self.session, "begin_nested"):
                    async with self.session.begin_nested():
                        character = await self.import_from_file(yaml_file)
                else:
                    character = await self.import_from_file(yaml_file)
                characters.append(character)
            except Exception as e:
                logger.error("character_card_import_failed", file=str(yaml_file), error=str(e))

        logger.info("character_batch_import_completed", imported=len(characters), total=len(yaml_files))
        return characters
