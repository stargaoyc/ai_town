"""Action 系统模块

导出 ActionRegistry 及所有内置 Action，并提供 register_all() 一次性注册全部内置 Action。

使用示例：
    from src.actions import ActionRegistry, register_all

    registry = ActionRegistry()
    register_all(registry)
    candidates = registry.get_candidates(state)
"""

from pathlib import Path

from src.actions.base import (
    Action,
    ActionCategory,
    ActionResult,
    DecisionResult,
)
from src.actions.life import build_life_actions
from src.actions.move import build_move_action
from src.actions.registry import ActionRegistry
from src.actions.social import build_social_actions
from src.actions.work import build_work_actions
from src.actions.world_pack import (
    ActionPackConfig,
    ActionPreconditionSpec,
    ActionSpec,
    WorldPackPaths,
    compile_precondition,
    load_actions_from_yaml,
    resolve_world_pack_paths,
)

__all__ = [
    "Action",
    "ActionCategory",
    "ActionPackConfig",
    "ActionPreconditionSpec",
    "ActionResult",
    "ActionSpec",
    "DecisionResult",
    "ActionRegistry",
    "WorldPackPaths",
    "compile_precondition",
    "load_actions_from_yaml",
    "register_all",
    "resolve_world_pack_paths",
]


def register_all(registry: ActionRegistry, *, actions_yaml: Path | None = None) -> None:
    """向注册表注册全部 Action：优先加载声明式 World Pack `actions.yaml`，缺失时回退内置构造器。"""
    yaml_path = actions_yaml
    if yaml_path is None:
        try:
            candidate = resolve_world_pack_paths().actions_yaml
            if candidate.is_file():
                yaml_path = candidate
        except FileNotFoundError:
            yaml_path = None

    if yaml_path is not None and yaml_path.is_file():
        for action in load_actions_from_yaml(yaml_path):
            registry.register(action)
        return

    registry.register(build_move_action())
    for action in build_life_actions():
        registry.register(action)
    for action in build_work_actions():
        registry.register(action)
    for action in build_social_actions():
        registry.register(action)
