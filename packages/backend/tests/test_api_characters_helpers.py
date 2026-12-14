"""world:state 虚拟小时解析回归测试。"""

from src.api.characters import _world_hour_from_state


def test_parses_hh_mm_format() -> None:
    assert _world_hour_from_state({"world_time": "14:30"}) == 14


def test_parses_iso_datetime_format() -> None:
    assert _world_hour_from_state({"world_time": "2026-07-01T14:30:00"}) == 14
    assert _world_hour_from_state({"world_time": '"2026-07-01T21:15:00+08:00"'}) == 21


def test_falls_back_when_field_missing_or_invalid() -> None:
    assert _world_hour_from_state({}) == 8
    assert _world_hour_from_state({"world_time": "not-a-time"}) == 8
    assert _world_hour_from_state({"time": "22:00"}) == 8
