"""声明式 World Pack 加载器（configs/actions.yaml 与世界模组目录解析）。

采用结构化 Pydantic 谓词（extra="forbid"）编译动作前置条件，严禁 eval/exec，
确保社区自定义世界模组在启动期 fail-fast 校验且与执行层安全解耦。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field
from structlog import get_logger

from src.actions.base import Action, ActionCategory
from src.actions.move import _move_executor
from src.config import settings
from src.paths import find_project_root

logger = get_logger(__name__)

_BUILTIN_EXECUTORS: dict[str, Callable[..., Any]] = {
    "move": _move_executor,
}


class ActionPreconditionSpec(BaseModel):
    """声明式动作前置条件白名单谓词（零 eval 安全编译）。"""

    model_config = ConfigDict(extra="forbid")

    min_stamina: int | None = Field(default=None, ge=0, le=100)
    max_stamina: int | None = Field(default=None, ge=0, le=100)
    min_satiety: int | None = Field(default=None, ge=0, le=100)
    max_satiety: int | None = Field(default=None, ge=0, le=100)
    min_social_energy: int | None = Field(default=None, ge=0, le=100)
    min_phone_battery: int | None = Field(default=None, ge=0, le=100)
    min_money: int | None = Field(default=None, ge=0)
    required_items: list[str] = Field(default_factory=list)


class ActionSpec(BaseModel):
    """YAML 中的单条 Action 声明。"""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1, max_length=100)
    name: str = Field(..., min_length=1, max_length=100)
    description: str | None = None
    category: ActionCategory
    scene: str | None = None
    scene_tags: list[str] = Field(default_factory=list)
    activity: str | None = None
    duration_minutes: int = Field(default=10, ge=1, le=1440)
    allow_dynamic_duration: bool = False
    energy_cost: int = 0
    satiety_cost: int = 0
    social_cost: int = 0
    money_cost: int = Field(default=0, ge=0)
    money_gain: int = Field(default=0, ge=0)
    phone_battery_cost: int = 0
    precondition: ActionPreconditionSpec | None = None
    params_schema: dict[str, Any] | None = None
    executor_handler: Literal["move"] | None = None


class ActionPackConfig(BaseModel):
    """World Pack 动作清单根模型。"""

    model_config = ConfigDict(extra="forbid")

    version: str = "1.0"
    world_name: str = "default"
    actions: list[ActionSpec] = Field(..., min_length=1)


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    try:
        text = (value.decode("utf-8") if isinstance(value, bytes | bytearray) else str(value)).strip().strip('"')
        return int(float(text)) if text else default
    except (TypeError, ValueError, UnicodeDecodeError):
        return default


def compile_precondition(spec: ActionPreconditionSpec | None) -> Callable[[dict[str, Any]], bool] | None:
    """将结构化谓词模型编译为确定性前置条件函数。"""
    if spec is None:
        return None

    def _check(state: dict[str, Any]) -> bool:
        stamina = _safe_int(state.get("stamina"), 0)
        satiety = _safe_int(state.get("satiety"), 0)
        social_energy = _safe_int(state.get("social_energy"), 0)
        phone_battery = _safe_int(state.get("phone_battery"), 0)
        money = _safe_int(state.get("money"), 0)

        if spec.min_stamina is not None and stamina < spec.min_stamina:
            return False
        if spec.max_stamina is not None and stamina > spec.max_stamina:
            return False
        if spec.min_satiety is not None and satiety < spec.min_satiety:
            return False
        if spec.max_satiety is not None and satiety > spec.max_satiety:
            return False
        if spec.min_social_energy is not None and social_energy < spec.min_social_energy:
            return False
        if spec.min_phone_battery is not None and phone_battery < spec.min_phone_battery:
            return False
        if spec.min_money is not None and money < spec.min_money:
            return False
        if spec.required_items:
            inv = state.get("inventory")
            if not isinstance(inv, dict):
                return False
            for item_id in spec.required_items:
                if _safe_int(inv.get(item_id), 0) <= 0:
                    return False
        return True

    return _check


def load_actions_from_yaml(path: str | Path) -> list[Action]:
    """从 YAML 文件加载并校验声明式动作列表。"""
    yaml_path = Path(path)
    if not yaml_path.exists():
        raise FileNotFoundError(f"Actions YAML not found: {yaml_path}")

    raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    pack = ActionPackConfig.model_validate(raw)

    actions: list[Action] = []
    seen_ids: set[str] = set()
    for spec in pack.actions:
        if spec.id in seen_ids:
            raise ValueError(f"Duplicate action id in {yaml_path}: {spec.id}")
        seen_ids.add(spec.id)
        executor = _BUILTIN_EXECUTORS.get(spec.executor_handler) if spec.executor_handler else None
        actions.append(
            Action(
                id=spec.id,
                name=spec.name,
                description=spec.description,
                category=spec.category,
                scene=spec.scene,
                scene_tags=list(spec.scene_tags),
                activity=spec.activity,
                duration_minutes=spec.duration_minutes,
                allow_dynamic_duration=spec.allow_dynamic_duration,
                energy_cost=spec.energy_cost,
                satiety_cost=spec.satiety_cost,
                social_cost=spec.social_cost,
                money_cost=spec.money_cost,
                money_gain=spec.money_gain,
                phone_battery_cost=spec.phone_battery_cost,
                precondition=compile_precondition(spec.precondition),
                executor=executor,
                params_schema=spec.params_schema,
            )
        )

    logger.info(
        "world_pack_actions_loaded",
        world_name=pack.world_name,
        version=pack.version,
        count=len(actions),
        path=str(yaml_path),
    )
    return actions


@dataclass(frozen=True)
class WorldPackPaths:
    """World Pack 资产目录解析结果。"""

    root: Path
    scenes_yaml: Path
    world_map_yaml: Path
    actions_yaml: Path
    events_yaml: Path
    resources_yaml: Path
    prompts_dir: Path
    characters_dir: Path


def resolve_world_pack_paths(pack_dir: str | Path | None = None) -> WorldPackPaths:
    """解析当前激活的 World Pack 路径；未配置 WORLD_PACK_DIR 时回退默认 configs/。"""
    raw = pack_dir if pack_dir is not None else settings.world_pack_dir
    if raw and str(raw).strip():
        candidate = Path(str(raw).strip())
        if not candidate.is_absolute():
            candidate = find_project_root() / candidate
        root = candidate.resolve()
    else:
        root = (find_project_root() / "configs").resolve()

    return WorldPackPaths(
        root=root,
        scenes_yaml=root / "scenes.yaml",
        world_map_yaml=root / "world-map.yaml",
        actions_yaml=root / "actions.yaml",
        events_yaml=root / "events.yaml",
        resources_yaml=root / "resources.yaml",
        prompts_dir=root / "prompts",
        characters_dir=root / "characters",
    )
