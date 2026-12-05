"""把站点时间统一成北京时间、不带时区的 datetime。"""
from datetime import datetime, timedelta, timezone
from typing import Optional

BEIJING_TZ = timezone(timedelta(hours=8))


def parse_to_beijing_naive(value) -> Optional[datetime]:
    """解析时间戳、ISO 字符串或 datetime。

    带时区的值先换算到北京时间再去掉 tzinfo，便于和 beijing_now() 比较。
    解析失败返回 None，不向外抛异常。
    """
    if value is None or value == "":
        return None

    try:
        if isinstance(value, datetime):
            if value.tzinfo is None:
                return value
            return value.astimezone(BEIJING_TZ).replace(tzinfo=None)

        if isinstance(value, (int, float)):
            return _from_timestamp(float(value))

        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            try:
                return _from_timestamp(float(text))
            except ValueError:
                pass
            normalized = text.replace("Z", "+00:00")
            parsed = datetime.fromisoformat(normalized)
            if parsed.tzinfo is None:
                return parsed
            return parsed.astimezone(BEIJING_TZ).replace(tzinfo=None)
    except (TypeError, ValueError, OSError, OverflowError):
        return None

    return None


def _from_timestamp(ts: float) -> datetime:
    if ts > 1e10:
        ts = ts / 1000.0
    return datetime.fromtimestamp(ts, BEIJING_TZ).replace(tzinfo=None)
