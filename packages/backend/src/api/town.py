"""小镇场景 API 路由（静态元数据 + 实时拥挤度与在场角色）。"""

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException

from src.runtime import get_scene_loader
from src.schemas.api_out import SceneOut, ScenesListOut

router = APIRouter(prefix="/api/v1/town", tags=["town"])


@router.get("/scenes", response_model=ScenesListOut)
async def list_scenes() -> dict[str, Any]:
    """获取所有场景及其当前拥挤度与在场角色列表。"""
    scene_loader = get_scene_loader()
    if not scene_loader:
        raise HTTPException(status_code=503, detail="Scene loader not initialized")

    scenes = list(scene_loader.get_all_scenes().values())
    crowded_list, present_list = await asyncio.gather(
        asyncio.gather(*(scene_loader.get_crowdedness(s.id) for s in scenes)),
        asyncio.gather(*(scene_loader.get_present_characters(s.id) for s in scenes)),
    )

    return {
        "data": [
            {
                "id": s.id,
                "name": s.name,
                "description": s.description,
                "type": s.type.value,
                "open_hours": s.open_hours,
                "capacity": s.capacity,
                "activities": s.activities,
                "workday_only": s.workday_only,
                "crowdedness": crowdedness,
                "characters_present": present,
            }
            for s, crowdedness, present in zip(scenes, crowded_list, present_list, strict=True)
        ],
        "total": len(scenes),
    }


@router.get("/scenes/{scene_id}", response_model=SceneOut)
async def get_scene_detail(scene_id: str) -> dict[str, Any]:
    """获取单个场景详情（含实时拥挤度与在场角色）。"""
    scene_loader = get_scene_loader()
    if not scene_loader:
        raise HTTPException(status_code=503, detail="Scene loader not initialized")

    scene = scene_loader.get_scene(scene_id)
    if not scene:
        raise HTTPException(status_code=404, detail="Scene not found")

    crowdedness, present_chars = await asyncio.gather(
        scene_loader.get_crowdedness(scene_id),
        scene_loader.get_present_characters(scene_id),
    )

    return {
        "id": scene.id,
        "name": scene.name,
        "description": scene.description,
        "type": scene.type.value,
        "capacity": scene.capacity,
        "crowdedness": crowdedness,
        "characters_present": present_chars,
    }
