"""自动推送和自动删种的共用判断。

容量阈值看种子占用，磁盘剩余空间只拦推送，保留标签挡住所有自动删除。
"""
from __future__ import annotations

import json
from typing import Optional

from utils.logger import scheduler_logger as logger

AUTO_DELETE_DEFAULTS = {
    "enabled": True,
    "delete_scope": "all",
    "check_tags": True,
    "downloader_id": None,
    "enable_dynamic_delete": False,
    "max_capacity_gb": 1000.0,
    "min_capacity_gb": 800.0,
    "delete_strategy": "oldest_first",
    "auto_delete_unregistered": False,
    "keep_tags": ["保留"],
    "min_free_space_gb": 0,
    "enable_seed_goal_delete": False,
    "seed_goal_match": "any",
    "seed_goal_hours": 0,
    "seed_goal_ratio": 0,
    "seed_goal_inactive_hours": 0,
}


def load_auto_delete_config(db) -> dict:
    from models import SystemSettings

    config = dict(AUTO_DELETE_DEFAULTS)
    setting = db.query(SystemSettings).filter(SystemSettings.key == "auto_delete_expired").first()
    if not setting or not setting.value:
        return config
    try:
        loaded = json.loads(setting.value)
    except json.JSONDecodeError:
        logger.info("解析自动删种设置失败，使用默认配置")
        return config
    if isinstance(loaded, dict):
        config.update(loaded)
    return config


def keep_tag_names(config: dict) -> set[str]:
    raw = config.get("keep_tags")
    if raw is None:
        raw = AUTO_DELETE_DEFAULTS["keep_tags"]
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(",")]
    return {str(item).strip().lower() for item in raw or [] if str(item).strip()}


def torrent_has_keep_tag(torrent, keep_tags: set[str]) -> bool:
    if not keep_tags or not torrent:
        return False
    tags = torrent.get("tags") or []
    return any(str(tag).strip().lower() in keep_tags for tag in tags)


def seed_goal_reason(torrent, config: dict, now_ts: float) -> Optional[str]:
    """做种达标才返回原因。未填写的条件不参与。没有任何条件时不删。"""
    if not config.get("enable_seed_goal_delete"):
        return None
    from services.downloader import torrent_is_completed

    if not torrent_is_completed(torrent):
        return None

    checks = []
    hours = float(config.get("seed_goal_hours") or 0)
    ratio_goal = float(config.get("seed_goal_ratio") or 0)
    inactive_hours = float(config.get("seed_goal_inactive_hours") or 0)

    if hours > 0:
        seeded = float(torrent.get("seeding_time") or 0) / 3600
        if seeded <= 0:
            completion = float(torrent.get("completion_on") or 0)
            if completion > 0:
                seeded = max(0.0, now_ts - completion) / 3600
        checks.append((seeded >= hours, f"做种 {seeded:.1f} 小时，达到 {hours:g} 小时"))

    if ratio_goal > 0:
        current = float(torrent.get("ratio") or 0)
        checks.append((current >= ratio_goal, f"分享率 {current:.2f}，达到 {ratio_goal:g}"))

    if inactive_hours > 0:
        transferring = int(torrent.get("upspeed") or 0) > 0 or int(torrent.get("dlspeed") or 0) > 0
        last = float(torrent.get("last_activity") or 0)
        if transferring or last <= 0:
            checks.append((False, "仍在传输或没有活动时间"))
        else:
            idle = max(0.0, now_ts - last) / 3600
            checks.append((idle >= inactive_hours, f"未活动 {idle:.1f} 小时，达到 {inactive_hours:g} 小时"))

    if not checks:
        return None

    matched = [text for ok, text in checks if ok]
    if (config.get("seed_goal_match") or "any") == "all":
        if len(matched) != len(checks):
            return None
        return "，并且".join(matched)
    if not matched:
        return None
    return matched[0]
