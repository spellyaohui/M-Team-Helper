"""仪表盘多维统计。

时间、结果、账号、促销、来源分开计数，页面可以同时看这几个维度。
"""
from __future__ import annotations

from datetime import timedelta

OUTCOMES = ("下载中", "做种", "失败", "已删除", "其他")

_DOWNLOADING = {"downloading", "pending", "pushing", "queued", "paused", "downloaded"}
_SEEDING = {"seeding", "completed"}
_FAILED = {"failed", "push_failed"}
_DELETED = {
    "expired_deleted",
    "unregistered_deleted",
    "dynamic_deleted",
    "seed_goal_deleted",
    "deleted",
}

_VISIBLE_OUTCOMES = ("下载中", "做种", "失败", "已删除")


def outcome_of(status: str) -> str:
    key = (status or "").strip().lower()
    if key in _SEEDING:
        return "做种"
    if key in _FAILED:
        return "失败"
    if key in _DELETED:
        return "已删除"
    if key in _DOWNLOADING:
        return "下载中"
    return "其他"


def discount_label(raw) -> str:
    if raw is None or str(raw).strip() == "":
        return "无促销"
    key = str(raw).strip().upper().replace(" ", "")
    if "2X" in key and "FREE" in key:
        return "2x 免费"
    if key in {"FREE", "PERCENT_100"}:
        return "免费"
    if "2X" in key and "50" in key:
        return "2x 50%"
    if "50" in key:
        return "50%"
    if "2X" in key:
        return "2x"
    return str(raw).strip()


def source_of(row) -> str:
    if bool(_get(row, "is_favorited")):
        return "收藏监控"
    if _get(row, "rule_id"):
        return "自动规则"
    return "手动"


def _get(row, name, default=None):
    if isinstance(row, dict):
        return row.get(name, default)
    return getattr(row, name, default)


def _gb(size) -> float:
    try:
        value = float(size or 0)
    except (TypeError, ValueError):
        return 0.0
    if value <= 0:
        return 0.0
    return round(value / (1024 ** 3), 2)


def _day_key(value):
    if value is None:
        return None
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d")
    text = str(value)
    return text[:10] if len(text) >= 10 else None


def _add(bucket, key, size):
    current = bucket.setdefault(key, {"count": 0, "size": 0.0})
    current["count"] += 1
    current["size"] += float(size or 0)


def _points(bucket, outcomes=None):
    points = []
    for label, series in sorted(bucket):
        if outcomes is not None and series not in outcomes and bucket[(label, series)]["count"] == 0:
            continue
        item = bucket[(label, series)]
        points.append({
            "label": label,
            "series": series,
            "count": item["count"],
            "size_gb": _gb(item["size"]),
        })
    return points


def build_chart_stats(rows, accounts, now, days: int = 14) -> dict:
    """把下载历史收成图表用的长表。近 days 天补齐空日期。"""
    window = [
        (now - timedelta(days=offset)).strftime("%Y-%m-%d")
        for offset in range(days - 1, -1, -1)
    ]
    window_set = set(window)
    names = {int(_get(account, "id")): _get(account, "username") or "未命名" for account in accounts}

    daily = {}
    by_account = {}
    by_discount = {}
    by_source = {}
    for day in window:
        for series in _VISIBLE_OUTCOMES:
            daily[(day, series)] = {"count": 0, "size": 0.0}

    for row in rows:
        status = outcome_of(_get(row, "status"))
        size = _get(row, "torrent_size") or 0
        account_id = _get(row, "account_id")
        account_name = names.get(int(account_id), "未知账号") if account_id is not None else "未知账号"
        day = _day_key(_get(row, "created_at"))
        if day in window_set:
            _add(daily, (day, status), size)
        _add(by_account, (account_name, status), size)
        _add(by_discount, (discount_label(_get(row, "discount_type")), "体积"), size)
        _add(by_source, (source_of(row), "记录"), size)

    account_totals = {}
    for (label, _series), item in by_account.items():
        account_totals[label] = account_totals.get(label, 0) + item["count"]
    ranked = sorted(account_totals, key=lambda name: (-account_totals[name], name))
    keep = set(ranked[:8])
    if len(ranked) > 8:
        folded = {}
        for (label, series), item in by_account.items():
            target = label if label in keep else "其他"
            current = folded.setdefault((target, series), {"count": 0, "size": 0.0})
            current["count"] += item["count"]
            current["size"] += item["size"]
        by_account = folded

    account_labels = {label for (label, _series) in by_account}
    for label in account_labels:
        for series in _VISIBLE_OUTCOMES:
            by_account.setdefault((label, series), {"count": 0, "size": 0.0})

    traffic = []
    for account in accounts:
        name = _get(account, "username") or "未命名"
        traffic.append({"label": name, "series": "上传", "count": 0, "size_gb": _gb(_get(account, "upload"))})
        traffic.append({"label": name, "series": "下载", "count": 0, "size_gb": _gb(_get(account, "download"))})

    return {
        "daily": _points(daily),
        "by_account": _points(by_account),
        "by_discount": _points(by_discount),
        "by_source": _points(by_source),
        "account_traffic": traffic,
    }
