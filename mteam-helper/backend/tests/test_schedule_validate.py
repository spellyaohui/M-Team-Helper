"""设置页写入的时段必须是合法 HH:MM。"""
import pytest

from services.schedule_control import parse_hhmm_to_minutes, validate_time_ranges


def test_parse_hhmm_accepts_valid_and_24():
    assert parse_hhmm_to_minutes("00:00") == 0
    assert parse_hhmm_to_minutes("09:30") == 9 * 60 + 30
    assert parse_hhmm_to_minutes("24:00") == 24 * 60
    assert parse_hhmm_to_minutes("xx:yy") is None
    assert parse_hhmm_to_minutes("25:00") is None


def test_validate_time_ranges_rejects_invalid():
    validate_time_ranges([{"start": "09:00", "end": "18:00"}])
    with pytest.raises(ValueError):
        validate_time_ranges([{"start": "bad", "end": "18:00"}])
