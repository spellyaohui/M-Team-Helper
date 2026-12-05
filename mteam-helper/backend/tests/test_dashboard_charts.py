"""仪表盘多维统计。"""
from datetime import datetime, timedelta
from types import SimpleNamespace

from services.automation_policy import seed_goal_reason
from services.dashboard_charts import build_chart_stats, discount_label, outcome_of, source_of


def test_outcome_and_source_labels():
    assert outcome_of("seeding") == "做种"
    assert outcome_of("push_failed") == "失败"
    assert outcome_of("seed_goal_deleted") == "已删除"
    assert outcome_of("mystery") == "其他"
    assert discount_label("FREE") == "免费"
    assert discount_label("_2X_FREE") == "2x 免费"
    assert discount_label(None) == "无促销"
    assert source_of({"is_favorited": True, "rule_id": 3}) == "收藏监控"
    assert source_of({"is_favorited": False, "rule_id": 3}) == "自动规则"
    assert source_of({"is_favorited": False, "rule_id": None}) == "手动"


def test_chart_stats_splits_time_account_discount_and_source():
    now = datetime(2026, 12, 5, 12, 0, 0)
    rows = [
        {
            "created_at": now,
            "status": "seeding",
            "torrent_size": 2 * 1024 ** 3,
            "account_id": 1,
            "discount_type": "FREE",
            "rule_id": 9,
            "is_favorited": False,
        },
        {
            "created_at": now - timedelta(days=1),
            "status": "push_failed",
            "torrent_size": 1024 ** 3,
            "account_id": 2,
            "discount_type": None,
            "rule_id": 4,
            "is_favorited": True,
        },
        {
            "created_at": now - timedelta(days=40),
            "status": "completed",
            "torrent_size": 1024 ** 3,
            "account_id": 1,
            "discount_type": "FREE",
            "rule_id": None,
            "is_favorited": False,
        },
    ]
    accounts = [
        SimpleNamespace(id=1, username="alpha", upload=3 * 1024 ** 3, download=1024 ** 3),
        SimpleNamespace(id=2, username="beta", upload=0, download=0),
    ]
    stats = build_chart_stats(rows, accounts, now, days=14)
    today = "2026-12-05"
    seeding_today = next(item for item in stats["daily"] if item["label"] == today and item["series"] == "做种")
    failed_yesterday = next(item for item in stats["daily"] if item["label"] == "2026-12-04" and item["series"] == "失败")
    empty_day = next(item for item in stats["daily"] if item["label"] == "2026-11-22" and item["series"] == "下载中")
    assert seeding_today["count"] == 1
    assert seeding_today["size_gb"] == 2
    assert failed_yesterday["count"] == 1
    assert empty_day["count"] == 0
    assert not any(item["label"] == "2026-10-26" for item in stats["daily"])

    alpha_seed = next(item for item in stats["by_account"] if item["label"] == "alpha" and item["series"] == "做种")
    assert alpha_seed["count"] == 2
    assert any(item["label"] == "免费" and item["count"] == 2 for item in stats["by_discount"])
    assert any(item["label"] == "收藏监控" and item["count"] == 1 for item in stats["by_source"])
    assert any(item["label"] == "手动" and item["count"] == 1 for item in stats["by_source"])
    assert any(item["label"] == "alpha" and item["series"] == "上传" and item["size_gb"] == 3 for item in stats["account_traffic"])


def test_seed_goal_reason_respects_any_all_and_activity():
    now = 1_700_000_000
    base = {"is_completed": True, "progress": 100, "ratio": 3, "seeding_time": 3600, "upspeed": 0, "dlspeed": 0, "last_activity": now - 7200}
    enabled = {"enable_seed_goal_delete": True, "seed_goal_hours": 10, "seed_goal_ratio": 2, "seed_goal_inactive_hours": 0}
    assert seed_goal_reason(base, {**enabled, "seed_goal_match": "any"}, now)
    assert seed_goal_reason(base, {**enabled, "seed_goal_match": "all"}, now) is None
    assert seed_goal_reason(base, {"enable_seed_goal_delete": True, "seed_goal_hours": 0, "seed_goal_ratio": 0, "seed_goal_inactive_hours": 0}, now) is None
    inactive = {**base, "ratio": 0, "seeding_time": 0, "seed_goal_match": "any"}
    config = {"enable_seed_goal_delete": True, "seed_goal_match": "any", "seed_goal_hours": 0, "seed_goal_ratio": 0, "seed_goal_inactive_hours": 1}
    assert seed_goal_reason(inactive, config, now)
    assert seed_goal_reason({**inactive, "upspeed": 20}, config, now) is None
    assert seed_goal_reason({**inactive, "last_activity": 0}, config, now) is None
    paused = {**base, "seeding_time": 0, "completion_on": now - 48 * 3600, "ratio": 0}
    hours_only = {
        "enable_seed_goal_delete": True,
        "seed_goal_match": "any",
        "seed_goal_hours": 24,
        "seed_goal_ratio": 0,
        "seed_goal_inactive_hours": 0,
    }
    assert seed_goal_reason(paused, hours_only, now) is None
    assert seed_goal_reason({**paused, "seeding_time": None}, hours_only, now) is None
