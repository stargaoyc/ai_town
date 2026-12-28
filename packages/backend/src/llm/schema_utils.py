"""JSON Schema 递归转 Pydantic 动态模型工具（从 llm/client.py 抽离）。"""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Any, Literal

from pydantic import BaseModel, create_model


def resolve_schema_field_type(field_schema: dict[str, Any], sub_name: str) -> Any:
    """递归解析 JSON Schema 字段类型（支持 enum / object / array.items）。"""
    enum_values = field_schema.get("enum")
    if isinstance(enum_values, list) and enum_values:
        return Literal.__getitem__(tuple(enum_values))

    json_type = field_schema.get("type", "string")
    if json_type == "object":
        if field_schema.get("properties"):
            return schema_to_pydantic(field_schema, model_name=sub_name)
        return dict[str, Any]
    if json_type == "array":
        item_schema = field_schema.get("items")
        if isinstance(item_schema, dict):
            item_type = resolve_schema_field_type(item_schema, f"{sub_name}Item")
            return list[item_type]  # type: ignore[valid-type]
        return list[Any]
    return {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
    }.get(json_type, str)


def _build_pydantic_model(schema: dict[str, Any], model_name: str = "DynamicModel") -> type[BaseModel]:
    """递归将 JSON Schema（含嵌套 object / array.items / enum）构建为 Pydantic 模型。"""
    properties = schema.get("properties", {})
    required = set(schema.get("required", []))

    fields: dict[str, Any] = {}
    for field_name, field_schema in properties.items():
        sub_name = f"{model_name}_{field_name.title()}"
        field_type = resolve_schema_field_type(field_schema, sub_name)
        if field_name in required:
            fields[field_name] = (field_type, ...)
        else:
            fields[field_name] = (field_type | None, None)

    return create_model(model_name, **fields)


@lru_cache(maxsize=64)
def _cached_schema_to_pydantic(model_name: str, canonical_schema_json: str) -> type[BaseModel]:
    """按规范化 Schema JSON 缓存动态 Pydantic 模型，避免每次 Tick 重复编译 Rust SchemaValidator。"""
    parsed: dict[str, Any] = json.loads(canonical_schema_json)
    return _build_pydantic_model(parsed, model_name=model_name)


def schema_to_pydantic(schema: dict[str, Any], model_name: str = "DynamicModel") -> type[BaseModel]:
    """递归将 JSON Schema（含嵌套 object / array.items / enum）构建并缓存为 Pydantic 模型。"""
    try:
        canonical = json.dumps(schema, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return _build_pydantic_model(schema, model_name=model_name)
    return _cached_schema_to_pydantic(model_name, canonical)
