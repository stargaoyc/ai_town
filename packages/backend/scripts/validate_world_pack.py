"""World Pack 社区二创一键校验 CLI。

零外部依赖（无需 PostgreSQL/Redis/LLM），离线静态校验自定义或内置 World Pack 的完整性：
1. scenes.yaml 与 world-map.yaml：结构校验、邻接边端点存在性、全图连通性（防孤岛场景）；
2. actions.yaml：Pydantic 声明式谓词校验、ID 去重、scene 引用存在性；
3. prompts/：PromptTemplates 必填模板集完整性；
4. resources.yaml：商品配置结构与数值范围；
5. characters/*.yaml：CharacterCard Pydantic 校验、重名检测、initial_state.location 存在性；
6. story_events.yaml / seed_lore.yaml（可选）：微事件场景与初始羁绊角色/场景交叉引用校验。

用法：
    cd packages/backend
    uv run python scripts/validate_world_pack.py [--pack-dir ../../configs] [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import yaml
from redis.asyncio import Redis

# 离线 CLI 占位环境变量，避免导入 Settings 时报缺失必填项
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://validate:validate@localhost/validate")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("OPENAI_API_KEY", "sk-validate-placeholder")
os.environ.setdefault("JWT_SECRET", "validate-secret-0123456789abcdef-0123456789abcdef")

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from src.actions.world_pack import load_actions_from_yaml, resolve_world_pack_paths  # noqa: E402
from src.core.world.evolutions.resource_evolution import _load_goods_config  # noqa: E402
from src.llm.prompts import PromptTemplates  # noqa: E402
from src.modules.character.schema import CharacterCard  # noqa: E402
from src.modules.town.loader import SceneLoader  # noqa: E402


class _NoopRedis:
    """load_configs_sync 仅校验 YAML 不访问 Redis。"""


@dataclass
class ValidationReport:
    pack_dir: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return len(self.errors) == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "pack_dir": self.pack_dir,
            "stats": self.stats,
            "errors": self.errors,
            "warnings": self.warnings,
        }


def validate_world_pack(pack_dir: str | Path | None = None) -> ValidationReport:
    """离线校验指定 World Pack 目录，返回结构化诊断报告。"""
    paths = resolve_world_pack_paths(pack_dir)
    report = ValidationReport(pack_dir=str(paths.root))
    if not paths.root.is_dir():
        report.errors.append(f"World Pack 目录不存在: {paths.root}")
        return report

    # 1. scenes.yaml + world-map.yaml + 连通性
    scene_ids: set[str] = set()
    loader = SceneLoader(cast(Redis, _NoopRedis()))
    try:
        loader.load_configs_sync(paths.scenes_yaml, paths.world_map_yaml)
        scene_ids = set(loader._scenes.keys())
        report.stats["scenes"] = len(scene_ids)
        adj: dict[str, set[str]] = {sid: set() for sid in scene_ids}
        adjacency = loader._world_map.adjacency if loader._world_map is not None else {}
        for src, neighbors in adjacency.items():
            if src not in scene_ids:
                report.errors.append(f"world-map.yaml 边起点不存在: {src}")
            for dst in neighbors:
                if dst not in scene_ids:
                    report.errors.append(f"world-map.yaml 边终点不存在: {dst}")
                if src in adj and dst in adj:
                    adj[src].add(dst)
                    adj[dst].add(src)
        if scene_ids:
            start = "home" if "home" in scene_ids else next(iter(sorted(scene_ids)))
            visited: set[str] = {start}
            q: deque[str] = deque([start])
            while q:
                cur = q.popleft()
                for nxt in adj.get(cur, ()):
                    if nxt not in visited:
                        visited.add(nxt)
                        q.append(nxt)
            isolated = sorted(scene_ids - visited)
            if isolated:
                report.errors.append(f"world-map.yaml 存在不可达孤岛场景（从 {start} 无法到达）: {isolated}")
    except Exception as exc:
        report.errors.append(f"scenes.yaml / world-map.yaml 校验失败: {exc}")

    # 2. actions.yaml
    try:
        actions = load_actions_from_yaml(paths.actions_yaml)
        report.stats["actions"] = len(actions)
        for act in actions:
            if act.scene and scene_ids and act.scene not in scene_ids:
                report.errors.append(f"actions.yaml 动作 '{act.id}' 引用了不存在的场景: '{act.scene}'")
            if act.scene_tags and scene_ids:
                for tag in act.scene_tags:
                    if not loader.get_scene_ids_by_tag(tag):
                        report.errors.append(
                            f"actions.yaml 动作 '{act.id}' 的 scene_tags='{tag}' 未匹配 scenes.yaml 中任何场景"
                        )
            for tag in getattr(act, "scene_tags", ()) or ():
                if scene_ids and not loader.get_scene_ids_by_tag(tag):
                    report.errors.append(
                        f"actions.yaml 动作 '{act.id}' 的 scene_tags '{tag}' 未命中 scenes.yaml 中的任何场景"
                    )
    except Exception as exc:
        report.errors.append(f"actions.yaml 校验失败: {exc}")

    # 3. prompts/
    try:
        prompts = PromptTemplates(paths.prompts_dir)
        report.stats["prompts"] = len(prompts.templates)
    except Exception as exc:
        report.errors.append(f"prompts/ 校验失败: {exc}")

    # 4. resources.yaml
    try:
        goods = _load_goods_config(paths.resources_yaml)
        report.stats["resources"] = len(goods)
    except Exception as exc:
        report.errors.append(f"resources.yaml 校验失败: {exc}")

    # 5. characters/*.yaml
    char_names: set[str] = set()
    if paths.characters_dir.is_dir():
        yaml_files = sorted(paths.characters_dir.glob("*.yaml"))
        report.stats["characters"] = len(yaml_files)
        if not yaml_files:
            report.warnings.append(f"characters/ 目录下未发现任何角色卡 YAML: {paths.characters_dir}")
        for path in yaml_files:
            try:
                raw = yaml.safe_load(path.read_text(encoding="utf-8"))
                card = CharacterCard.model_validate(raw)
                if card.name in char_names:
                    report.errors.append(f"角色名重复 '{card.name}'（文件: {path.name}）")
                char_names.add(card.name)
                if scene_ids and card.initial_state.location not in scene_ids:
                    loc = card.initial_state.location
                    report.errors.append(f"角色 '{card.name}' ({path.name}) 的初始场景 '{loc}' 不在 scenes.yaml 中")
            except Exception as exc:
                report.errors.append(f"角色卡 {path.name} 校验失败: {exc}")
    else:
        report.warnings.append(f"characters/ 目录不存在: {paths.characters_dir}")

    # 6. 可选 story_events.yaml 交叉校验
    story_path = paths.root / "story_events.yaml"
    if story_path.is_file():
        try:
            raw_story = yaml.safe_load(story_path.read_text(encoding="utf-8")) or {}
            items = raw_story.get("story_events") or raw_story.get("events") or []
            report.stats["story_events"] = len(items)
            for ev in items:
                if isinstance(ev, dict):
                    ev_scene = str(ev.get("scene") or "").strip()
                    if ev_scene and scene_ids and ev_scene not in scene_ids:
                        report.errors.append(
                            f"story_events.yaml 事件 '{ev.get('id')}' 引用了不存在的场景: '{ev_scene}'"
                        )
        except Exception as exc:
            report.errors.append(f"story_events.yaml 校验失败: {exc}")

    # 7. 可选 seed_lore.yaml 交叉校验
    lore_path = paths.root / "seed_lore.yaml"
    if lore_path.is_file():
        try:
            raw_lore = yaml.safe_load(lore_path.read_text(encoding="utf-8")) or {}
            for rel in raw_lore.get("relations") or []:
                if not isinstance(rel, dict):
                    continue
                for side in ("from", "to"):
                    name = str(rel.get(side) or "")
                    if char_names and name and name not in char_names:
                        report.errors.append(f"seed_lore.yaml 关系引用了未知角色: '{name}'")
            for mem in raw_lore.get("memories") or []:
                if not isinstance(mem, dict):
                    continue
                owner = str(mem.get("character") or "")
                if char_names and owner and owner not in char_names:
                    report.errors.append(f"seed_lore.yaml 记忆引用了未知角色: '{owner}'")
                loc = str(mem.get("location") or "")
                if scene_ids and loc and loc not in scene_ids:
                    report.errors.append(f"seed_lore.yaml 记忆引用了不存在的场景: '{loc}'")
            for diary in raw_lore.get("diaries") or []:
                if not isinstance(diary, dict):
                    continue
                owner = str(diary.get("character") or "")
                if char_names and owner and owner not in char_names:
                    report.errors.append(f"seed_lore.yaml 日记引用了未知角色: '{owner}'")
            for snap in raw_lore.get("history_snapshots") or []:
                if not isinstance(snap, dict):
                    continue
                for entry in snap.get("entries") or []:
                    if not isinstance(entry, dict):
                        continue
                    owner = str(entry.get("character") or "")
                    if char_names and owner and owner not in char_names:
                        report.errors.append(f"seed_lore.yaml 历史快照引用了未知角色: '{owner}'")
                    loc = str(entry.get("location") or "")
                    if scene_ids and loc and loc not in scene_ids:
                        report.errors.append(f"seed_lore.yaml 历史快照引用了不存在的场景: '{loc}'")
            for diary in raw_lore.get("diaries") or []:
                if not isinstance(diary, dict):
                    continue
                owner = str(diary.get("character") or "")
                if char_names and owner and owner not in char_names:
                    report.errors.append(f"seed_lore.yaml 日记引用了未知角色: '{owner}'")
            for snap in raw_lore.get("history_snapshots") or []:
                if not isinstance(snap, dict):
                    continue
                for entry in snap.get("entries") or []:
                    if not isinstance(entry, dict):
                        continue
                    owner = str(entry.get("character") or "")
                    if char_names and owner and owner not in char_names:
                        report.errors.append(f"seed_lore.yaml 历史快照引用了未知角色: '{owner}'")
                    loc = str(entry.get("location") or "")
                    if scene_ids and loc and loc not in scene_ids:
                        report.errors.append(f"seed_lore.yaml 历史快照引用了不存在的场景: '{loc}'")
        except Exception as exc:
            report.errors.append(f"seed_lore.yaml 校验失败: {exc}")

    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate an AI Town World Pack directory offline.")
    parser.add_argument(
        "--pack-dir",
        default=None,
        help="World Pack directory path (default: active WORLD_PACK_DIR or configs/)",
    )
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON report")
    args = parser.parse_args(argv)

    report = validate_world_pack(args.pack_dir)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        status = "PASS" if report.ok else "FAIL"
        print(f"[validate_world_pack] {status} — {report.pack_dir}")
        if report.stats:
            stats_line = ", ".join(f"{k}={v}" for k, v in sorted(report.stats.items()))
            print(f"  Stats: {stats_line}")
        for warn in report.warnings:
            print(f"  WARN: {warn}")
        for err in report.errors:
            print(f"  ERROR: {err}")
    return 0 if report.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
