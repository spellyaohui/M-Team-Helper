"""定时运行窗口判断（从 scheduler 抽出，便于单测）。"""
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

BEIJING_TZ = timezone(timedelta(hours=8))

_HHMM = re.compile(r"^(\d{1,2}):([0-5]\d)$")


def parse_hhmm_to_minutes(value: Optional[str]) -> Optional[int]:
    """解析 HH:MM / H:MM；24:00 视为一天结束。非法返回 None。"""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if text == "24:00":
        return 24 * 60
    match = _HHMM.fullmatch(text)
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2))
    if hour > 23:
        return None
    return hour * 60 + minute


def validate_time_ranges(time_ranges: Optional[List[Any]]) -> None:
    """设置写入校验：每段 start/end 必须是合法 HH:MM。"""
    if not time_ranges:
        return
    if not isinstance(time_ranges, list):
        raise ValueError("time_ranges 必须是列表")
    for item in time_ranges:
        if not isinstance(item, dict):
            raise ValueError("时间段格式无效")
        if parse_hhmm_to_minutes(item.get("start")) is None:
            raise ValueError("开始时间必须是 HH:MM")
        if parse_hhmm_to_minutes(item.get("end")) is None:
            raise ValueError("结束时间必须是 HH:MM")


def beijing_now() -> datetime:
    return datetime.now(BEIJING_TZ).replace(tzinfo=None)


def get_schedule_control() -> Dict[str, Any]:
    """读取库中的定时运行控制设置。"""
    from database import SessionLocal
    from models import SystemSettings
    import json

    db = SessionLocal()
    try:
        setting = db.query(SystemSettings).filter(
            SystemSettings.key == "schedule_control"
        ).first()

        default_settings = {
            "enabled": False,
            "time_ranges": []
        }

        if setting:
            try:
                return json.loads(setting.value)
            except json.JSONDecodeError:
                return default_settings

        return default_settings
    finally:
        db.close()


def is_task_allowed(
    task_name: str,
    control: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> bool:
    """检查当前时间是否允许执行指定任务。

    task_name: auto_download, expired_check, account_refresh

    语义：
    - 未启用定时控制 → 允许
    - 已启用但未配置 time_ranges → 全开（允许）
    - 已启用且已配置时段，当前时间不在任何时段内 → 禁止
    - 命中多个时段时，取时长最短（最具体）的那个，再读对应任务开关
    """
    if control is None:
        control = get_schedule_control()

    if not control.get("enabled", False):
        return True

    time_ranges = control.get("time_ranges") or []
    if not time_ranges:
        return True

    current = now or beijing_now()
    current_minutes = current.hour * 60 + current.minute

    matched_ranges = []

    for time_range in time_ranges:
        start = time_range.get("start", "00:00")
        end = time_range.get("end", "24:00")

        start_minutes = parse_hhmm_to_minutes(start)
        end_minutes = parse_hhmm_to_minutes(end)
        if start_minutes is None or end_minutes is None:
            continue

        if start_minutes <= end_minutes:
            in_range = start_minutes <= current_minutes < end_minutes
            duration = end_minutes - start_minutes
        else:
            in_range = current_minutes >= start_minutes or current_minutes < end_minutes
            duration = (24 * 60 - start_minutes) + end_minutes

        if in_range:
            matched_ranges.append({
                "range": time_range,
                "duration": duration,
                "start": start,
                "end": end,
            })

    if not matched_ranges:
        return False

    matched_ranges.sort(key=lambda x: x["duration"])
    best_match = matched_ranges[0]
    return bool(best_match["range"].get(task_name, True))
