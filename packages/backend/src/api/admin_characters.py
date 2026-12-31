"""管理端角色卡导入、批量导入与级联删除路由模块。

运行时依赖（`db` / `get_redis` / `CharacterRepository` / `CharacterImporter`）经 `src.api.admin` 统一解析。
"""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

import yaml
from fastapi import APIRouter, Body, Depends, HTTPException
from structlog import get_logger

from src.api.town_helpers import invalidate_town_view_cache
from src.auth.rbac import require_role
from src.db.session import savepoint
from src.schemas.api_out import FlexibleOut
from src.security.rate_limit_dep import rate_limit

router = APIRouter()
logger = get_logger(__name__)

Admin = Annotated[dict[str, Any], Depends(require_role("admin"))]
BodyDict = Annotated[dict[str, Any], Body(...)]


@router.post("/characters/import", dependencies=[Depends(rate_limit("char_import", 10, 60))])
async def import_character_card(
    payload: BodyDict,
    user: Admin,
) -> dict[str, Any]:
    """导入角色卡 YAML 文件（同名角色默认仅热更静态档案，传 reset_state=True 重置状态）。"""
    import src.api.admin as admin_mod

    redis = admin_mod.get_redis()
    if not redis:
        raise HTTPException(status_code=503, detail="Redis not connected")

    yaml_text = payload.get("yaml")
    if not isinstance(yaml_text, str) or not yaml_text.strip():
        raise HTTPException(
            status_code=422,
            detail="请在 JSON body 中提供非空字符串 yaml 字段",
        )

    try:
        data = yaml.safe_load(yaml_text)
    except yaml.YAMLError as e:
        raise HTTPException(status_code=400, detail=f"YAML 解析失败: {e}") from e

    async with admin_mod.db.session() as session:
        repo = admin_mod.CharacterRepository(session)
        importer = admin_mod.CharacterImporter(session, redis)

        reset_state = bool(payload.get("reset_state", False))
        raw_name = data.get("name") if isinstance(data, dict) else None
        name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
        existing = await repo.get_by_name(name) if name else None
        updated = False
        character: Any = None

        try:
            if existing:
                character = await importer.update_from_dict(existing, data, reset_state=reset_state)
                updated = True
            else:
                character = await importer.import_from_dict(data)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"角色卡校验失败: {e}") from e

    invalidate_town_view_cache()
    return {
        "message": "角色更新成功" if updated else "角色导入成功",
        "updated": updated,
        "character": {
            "id": str(character.id),
            "name": character.name,
            "age": character.age,
            "occupation": character.occupation,
        },
    }


@router.post(
    "/characters/import-batch",
    response_model=FlexibleOut,
    dependencies=[Depends(rate_limit("char_import_batch", 5, 60))],
)
async def import_characters_batch(
    payload: BodyDict,
    user: Admin,
) -> dict[str, Any]:
    """批量导入角色卡（多角色 YAML，用 --- 分隔；单条包裹 SAVEPOINT 互不影响）。"""
    import src.api.admin as admin_mod

    redis = admin_mod.get_redis()
    if not redis:
        raise HTTPException(status_code=503, detail="Redis not connected")

    yaml_text = payload.get("yaml")
    if not isinstance(yaml_text, str) or not yaml_text.strip():
        raise HTTPException(
            status_code=422,
            detail="请在 JSON body 中提供非空字符串 yaml 字段",
        )

    try:
        docs = list(yaml.safe_load_all(yaml_text))
    except yaml.YAMLError as e:
        raise HTTPException(status_code=400, detail=f"YAML 解析失败: {e}") from e

    docs = [d for d in docs if d]

    async with admin_mod.db.session() as session:
        repo = admin_mod.CharacterRepository(session)
        importer = admin_mod.CharacterImporter(session, redis)
        reset_state = bool(payload.get("reset_state", False))
        characters = []
        updated_count = 0
        failed_errors: list[dict[str, Any]] = []
        for i, data in enumerate(docs):
            try:
                async with savepoint(session):
                    raw_name = data.get("name") if isinstance(data, dict) else None
                    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
                    existing = await repo.get_by_name(name) if name else None
                    if existing:
                        character = await importer.update_from_dict(existing, data, reset_state=reset_state)
                        updated_count += 1
                    else:
                        character = await importer.import_from_dict(data)
                characters.append(character)
            except Exception as e:
                logger.warning("batch_import_item_failed", index=i, error=str(e))
                failed_errors.append({"index": i, "error": str(e)[:200]})

    if characters:
        invalidate_town_view_cache()
    created_count = len(characters) - updated_count
    fail_suffix = f"，失败 {len(failed_errors)} 个" if failed_errors else ""
    return {
        "message": f"批量完成: 新增 {created_count} 个，更新 {updated_count} 个{fail_suffix}",
        "characters": [{"id": str(c.id), "name": c.name} for c in characters],
        "total": len(characters),
        "updated": updated_count,
        "created": created_count,
        "failed": len(failed_errors),
        "errors": failed_errors,
    }


@router.delete("/characters/{character_id}", response_model=FlexibleOut)
async def delete_character(
    character_id: UUID,
    user: Admin,
) -> dict[str, Any]:
    """删除角色及其所有相关数据（仅 admin，依赖 PG ON DELETE CASCADE 自动级联并清理 Redis 缓存）。"""
    import src.api.admin as admin_mod

    redis = admin_mod.get_redis()

    async with admin_mod.db.session() as session:
        repo = admin_mod.CharacterRepository(session)
        deleted = await repo.delete_character(character_id, redis)

    if not deleted:
        raise HTTPException(status_code=404, detail=f"角色不存在: {character_id}")

    invalidate_town_view_cache()
    logger.info(
        "admin_character_deleted",
        character_id=str(character_id),
        operator=user.get("user_id"),
    )

    return {
        "success": True,
        "message": f"角色 {character_id} 已删除",
        "character_id": str(character_id),
    }
