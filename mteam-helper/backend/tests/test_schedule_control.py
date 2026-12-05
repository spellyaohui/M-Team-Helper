"""定时窗口：启用且已配置时段时，时段外默认禁止。"""
from datetime import datetime

from services.schedule_control import is_task_allowed


def _control(enabled=True, ranges=None):
    return {"enabled": enabled, "time_ranges": ranges or []}


def _range(start, end, auto_download=True, expired_check=True, account_refresh=True):
    return {
        "start": start,
        "end": end,
        "auto_download": auto_download,
        "expired_check": expired_check,
        "account_refresh": account_refresh,
    }


def test_disabled_control_allows_all():
    now = datetime(2026, 1, 1, 23, 0)
    assert is_task_allowed("auto_download", _control(False, [_range("09:00", "18:00")]), now) is True


def test_enabled_without_ranges_allows_all():
    now = datetime(2026, 1, 1, 23, 0)
    assert is_task_allowed("auto_download", _control(True, []), now) is True


def test_outside_configured_ranges_denies():
    """启用且已配置 time_ranges 时，当前时间不在任何时段内 → 禁止。"""
    now = datetime(2026, 1, 1, 20, 30)
    control = _control(True, [_range("09:00", "18:00")])
    assert is_task_allowed("auto_download", control, now) is False
    assert is_task_allowed("expired_check", control, now) is False
    assert is_task_allowed("account_refresh", control, now) is False


def test_inside_range_uses_task_flag():
    now = datetime(2026, 1, 1, 10, 0)
    control = _control(True, [_range("09:00", "18:00", auto_download=False, expired_check=True)])
    assert is_task_allowed("auto_download", control, now) is False
    assert is_task_allowed("expired_check", control, now) is True


def test_overnight_range_matches():
    now = datetime(2026, 1, 1, 23, 30)
    control = _control(True, [_range("22:00", "06:00")])
    assert is_task_allowed("auto_download", control, now) is True
    morning = datetime(2026, 1, 1, 5, 0)
    assert is_task_allowed("auto_download", control, morning) is True
    midday = datetime(2026, 1, 1, 12, 0)
    assert is_task_allowed("auto_download", control, midday) is False


def test_narrower_range_wins_when_overlapping():
    now = datetime(2026, 1, 1, 10, 0)
    control = _control(True, [
        _range("00:00", "24:00", auto_download=True),
        _range("09:00", "11:00", auto_download=False),
    ])
    assert is_task_allowed("auto_download", control, now) is False


def test_invalid_hhmm_skipped_does_not_crash():
    """非法 HH:MM 当作该段无效，不能让整次调度崩掉。"""
    now = datetime(2026, 1, 1, 10, 0)
    control = _control(True, [
        {"start": "xx:yy", "end": "18:00", "auto_download": True},
    ])
    assert is_task_allowed("auto_download", control, now) is False

    control = _control(True, [
        {"start": "bad", "end": "nope", "auto_download": False},
        _range("09:00", "18:00", auto_download=True),
    ])
    assert is_task_allowed("auto_download", control, now) is True
