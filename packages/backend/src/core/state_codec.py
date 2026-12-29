"""Redis 角色热缓存状态编解码器（统一序列化规则）。

`char:{id}:state` 哈希的值编码规则（统一）：
- 标量字段（location/mood/stamina/satiety/money/phone_battery/social_energy）直接 str()
- 复合字段（inventory/current_action 等 dict/list）统一 JSON 编码

全库所有读写 `char:{id}:state` 的代码必须经由本模块，禁止自行 str()/json.dumps()。
历史问题：`str(dict)` 产生 Python repr（单引号），下游 `isinstance(x, dict)` 判断
失效，导致 inventory/current_action 双重序列化与静默清空。
"""

import json
from typing import Any

from structlog import get_logger

logger = get_logger(__name__)

# 数值字段：Redis 读回时转回 int
_NUMERIC_KEYS = frozenset({"stamina", "satiety", "money", "phone_battery", "social_energy"})

# 浮点字段：连续二维情绪向量（Valence-Arousal）
_FLOAT_KEYS = frozenset({"mood_valence", "mood_arousal"})

# 复合字段：JSON 编码/解码
_COMPOSITE_KEYS = frozenset({"inventory", "current_action"})


def encode_state_value(value: Any) -> str:
    """将单个状态值编码为 Redis 哈希存储字符串。

    复合类型（dict/list）JSON 编码，标量直接 str()。
    """
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if value is None:
        return ""
    return str(value)


def decode_state_value(key: str, value: bytes | str) -> Any:
    """从 Redis 哈希读回状态值并还原类型。

    数值字段转 int；复合字段 JSON 解析（失败视为历史坏数据，返回空值并告警）；
    其余字段返回字符串。
    """
    if isinstance(value, (bytes, bytearray)):
        text = value.decode("utf-8")
    else:
        text = str(value)
    if key in _NUMERIC_KEYS:
        cleaned = text.strip().strip('"')
        try:
            return int(float(cleaned)) if cleaned else 0
        except ValueError:
            logger.warning("state_decode_numeric_failed", key=key, raw=text[:200])
            return 0
    if key in _FLOAT_KEYS:
        cleaned = text.strip().strip('"')
        try:
            return float(cleaned) if cleaned else (0.0 if key == "mood_valence" else 0.35)
        except ValueError:
            logger.warning("state_decode_float_failed", key=key, raw=text[:200])
            return 0.0 if key == "mood_valence" else 0.35
    if key in _COMPOSITE_KEYS:
        try:
            parsed = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            logger.warning("state_decode_failed", key=key, raw=text[:200])
            return {} if key == "inventory" else None
        if isinstance(parsed, dict):
            return parsed
        if parsed is None and key == "current_action":
            return None
        logger.warning("state_decode_non_dict", key=key, raw=text[:200])
        return {} if key == "inventory" else None
    stripped = text.strip()
    if len(stripped) >= 2 and stripped.startswith('"') and stripped.endswith('"'):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, str):
                return parsed
        except (json.JSONDecodeError, ValueError):
            pass
        return stripped.strip('"')
    return text


def encode_state_mapping(mapping: dict[str, Any]) -> dict[str, str]:
    """编码整个状态映射，过滤 None 值（None 字段不落 Redis）。"""
    return {k: encode_state_value(v) for k, v in mapping.items() if v is not None}
