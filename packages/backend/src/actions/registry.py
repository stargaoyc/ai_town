"""Action 注册表

集中管理所有 Action 的注册、注销、查询与候选过滤。

候选过滤逻辑（get_candidates）：
1. precondition 返回 True（代码级前置条件）
2. 场景匹配：若 Action 指定了 scene 或 scene_tags，必须等于角色当前 location
3. 资源检查：当前状态足以承担 Action 的消耗（体力/饱腹度/社交能量/手机电量/金钱）

scene_tags 解析：
- 注册时由 SceneLoader.get_scene_ids_by_tag 将标签转为具体场景 ID 集。
- 标签未命中任何场景时注册失败（fail-fast），避免 scenes.yaml 增删场景静默破坏 Action。
"""

from typing import Any

from structlog import get_logger

from src.actions.base import Action
from src.modules.town.loader import SceneLoader

logger = get_logger()


class ActionRegistry:
    """Action 注册表"""

    def __init__(self, scene_loader: SceneLoader | None = None) -> None:
        self._actions: dict[str, Action] = {}
        self._scene_loader = scene_loader
        # action_id → 该 Action 的 scene_tags 解析后的具体场景 ID 集合
        self._resolved_scene_ids: dict[str, frozenset[str]] = {}

    def set_scene_loader(self, scene_loader: SceneLoader) -> None:
        """在注册后注入 SceneLoader（用于场景标签解析）"""
        self._scene_loader = scene_loader

    def register(self, action: Action) -> None:
        """注册一个 Action；重复 ID 将覆盖并记录警告

        若 Action 声明了 scene_tags，在注册时解析为具体场景 ID 集。
        标签未命中任何场景或未注入 SceneLoader 时抛出 ValueError（fail-fast）。
        """
        if action.id in self._actions:
            logger.warning("action_overridden", action_id=action.id)
        if action.scene_tags:
            resolved = self._resolve_scene_tags(action)
            self._resolved_scene_ids[action.id] = resolved
        else:
            self._resolved_scene_ids.pop(action.id, None)
        self._actions[action.id] = action
        logger.info("action_registered", action_id=action.id, category=action.category.value)

    def _resolve_scene_tags(self, action: Action) -> frozenset[str]:
        """将 Action 的 scene_tags 解析为具体场景 ID 集合"""
        if self._scene_loader is None:
            raise ValueError(
                f"Action '{action.id}' 声明了 scene_tags={action.scene_tags}，"
                "但 ActionRegistry 未注入 SceneLoader（无法解析标签）"
            )
        resolved: set[str] = set()
        for tag in action.scene_tags:
            ids = self._scene_loader.get_scene_ids_by_tag(tag)
            if not ids:
                raise ValueError(
                    f"Action '{action.id}' 的 scene_tags 包含标签 '{tag}'，"
                    "该标签在 configs/scenes.yaml 中未匹配任何场景"
                )
            resolved.update(ids)
        return frozenset(resolved)

    def unregister(self, action_id: str) -> None:
        """注销一个 Action"""
        if action_id in self._actions:
            del self._actions[action_id]
            self._resolved_scene_ids.pop(action_id, None)
            logger.info("action_unregistered", action_id=action_id)

    def get(self, action_id: str) -> Action | None:
        """根据 ID 获取 Action"""
        return self._actions.get(action_id)

    def list_all(self) -> list[Action]:
        """列出所有已注册的 Action"""
        return list(self._actions.values())

    @staticmethod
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

    def get_candidates(self, state: dict[str, Any], scene: str | None = None) -> list[Action]:
        """获取当前可执行的候选 Action 列表。"""
        numeric_fields = {
            "stamina",
            "satiety",
            "social_energy",
            "phone_battery",
            "money",
            "energy",
        }
        state = {k: self._safe_int(v) if k in numeric_fields else v for k, v in state.items()}

        current_scene = scene if scene is not None else state.get("location")
        candidates: list[Action] = []

        for action in self._actions.values():
            if action.precondition is not None and not action.precondition(state):
                continue
            if action.scene is not None and action.scene != current_scene:
                continue
            resolved = self._resolved_scene_ids.get(action.id)
            if resolved is not None and current_scene not in resolved:
                continue
            if not self._has_enough_resources(action, state):
                continue
            candidates.append(action)

        return candidates

    @classmethod
    def _has_enough_resources(cls, action: Action, state: dict[str, Any]) -> bool:
        """检查当前状态是否足以承担 Action 的各项消耗。"""
        if action.energy_cost < 0 and cls._safe_int(state.get("stamina")) < -action.energy_cost:
            return False
        if action.satiety_cost < 0 and cls._safe_int(state.get("satiety")) < -action.satiety_cost:
            return False
        if action.social_cost < 0 and cls._safe_int(state.get("social_energy")) < -action.social_cost:
            return False
        if action.phone_battery_cost < 0 and cls._safe_int(state.get("phone_battery")) < -action.phone_battery_cost:
            return False
        if action.money_cost > 0 and cls._safe_int(state.get("money")) < action.money_cost:
            return False
        return True
