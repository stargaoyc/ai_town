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

        await self._cache_state_to_redis(character.id, state)

        logger.info("character_imported", name=card.name, character_id=str(character.id))
        return character

    async def update_from_dict(self, existing: Character, data: dict[str, Any]) -> Character:
        """更新已有角色卡（保留历史数据，仅更新角色档案和初始状态）

        Args:
            existing: 已有的 Character 实体
            data: 新的角色卡字典（已解析的 YAML）

        Returns:
            更新后的 Character 实体
        """
        card = CharacterCard.model_validate(data)
        logger.info("character_card_validated_update", name=card.name)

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

        # 更新 Character 基础字段
        existing.age = card.age
        existing.occupation = card.occupation
        existing.is_active = card.is_active
        existing.traits = traits
        existing.backstory = card.backstory
        existing.avatar_url = card.avatar_url
        existing.voice_preset = card.voice_preset
        self.session.add(existing)
        await self.session.flush()
        logger.info("character_updated", character_id=str(existing.id), name=existing.name)

        # 更新 CharacterState（仅重置初始状态字段）
        from sqlalchemy import select

        result = await self.session.execute(select(CharacterState).where(CharacterState.character_id == existing.id))
        state = result.scalar_one_or_none()
        from src.core.character.emotion import mood_to_vector

        init_valence, init_arousal = mood_to_vector(card.initial_state.mood)
        if state:
            state.location = card.initial_state.location
            state.stamina = card.initial_state.stamina
            state.satiety = card.initial_state.satiety
            state.mood = card.initial_state.mood
            state.mood_valence = init_valence
            state.mood_arousal = init_arousal
            state.money = card.initial_state.money
            state.phone_battery = card.initial_state.phone_battery
            state.social_energy = card.initial_state.social_energy
            # 显式推进乐观锁版本，确保并发写校验与缓存对账感知本次重置
            state.version = (state.version or 1) + 1
            self.session.add(state)
            await self.session.flush()
        else:
            # 状态记录不存在，创建新的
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

        await self._cache_state_to_redis(existing.id, state)

        logger.info("character_update_completed", name=existing.name, character_id=str(existing.id))
        return existing

    async def _cache_state_to_redis(self, character_id: UUID, state: CharacterState) -> None:
        """将角色状态缓存到 Redis

        Redis 结构：
            char:{id}:state -> Hash, 字段对应 CharacterState
        """
        key = f"char:{character_id}:state"
        from src.core.state_codec import encode_state_value

        mapping = {
            "location": encode_state_value(state.location or "home"),
            "stamina": encode_state_value(state.stamina),
            "satiety": encode_state_value(state.satiety),
            "mood": encode_state_value(state.mood or "calm"),
            "mood_valence": encode_state_value(float(state.mood_valence) if state.mood_valence is not None else 0.0),
            "mood_arousal": encode_state_value(float(state.mood_arousal) if state.mood_arousal is not None else 0.35),
            "money": encode_state_value(state.money),
            "phone_battery": encode_state_value(state.phone_battery),
            "social_energy": encode_state_value(state.social_energy),
        }
        await self.redis.hset(key, mapping=mapping)  # type: ignore[arg-type]
        logger.debug("character_redis_cache_updated", key=key)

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
                character = await self.import_from_file(yaml_file)
                characters.append(character)
            except Exception as e:
                logger.error("character_card_import_failed", file=str(yaml_file), error=str(e))

        logger.info("character_batch_import_completed", imported=len(characters), total=len(yaml_files))
        return characters
