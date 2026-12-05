"""促销时间统一成北京时间且不带时区。"""
from datetime import datetime, timezone

from utils.beijing_time import parse_to_beijing_naive


def test_iso_z_converts_to_beijing_naive():
    parsed = parse_to_beijing_naive("2024-01-01T00:00:00Z")
    assert parsed == datetime(2024, 1, 1, 8, 0, 0)
    assert parsed.tzinfo is None


def test_millisecond_timestamp_uses_beijing():
    parsed = parse_to_beijing_naive(1704067200000)
    assert parsed == datetime(2024, 1, 1, 8, 0, 0)
    assert parsed.tzinfo is None


def test_aware_datetime_is_converted():
    parsed = parse_to_beijing_naive(datetime(2024, 1, 1, 0, 0, tzinfo=timezone.utc))
    assert parsed == datetime(2024, 1, 1, 8, 0, 0)
    assert parsed.tzinfo is None


def test_invalid_value_returns_none():
    assert parse_to_beijing_naive("not-a-time") is None
    assert parse_to_beijing_naive(None) is None
