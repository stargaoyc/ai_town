"""角色仿真模块：Virtual Actor、System 1 快路径与 CharacterTickEngine。"""

from src.core.character.actor import (
    ActorEvent,
    ActorEventKind,
    ActorSupervisor,
    CharacterActor,
    owns_character_shard,
)
from src.core.character.system1 import DecisionPath, FastPathOutcome, evaluate_fast_path
from src.core.character.tick import CharacterTickEngine

__all__ = [
    "ActorEvent",
    "ActorEventKind",
    "ActorSupervisor",
    "CharacterActor",
    "CharacterTickEngine",
    "DecisionPath",
    "FastPathOutcome",
    "evaluate_fast_path",
    "owns_character_shard",
]
