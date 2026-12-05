"""规则匹配逻辑（供调度器与 API 共用）"""
import json

from models import FilterRule, beijing_now
from utils.beijing_time import parse_to_beijing_naive


def match_torrent(torrent: dict, rule: FilterRule, debug: bool = False) -> bool:
    if rule.free_only and not torrent.get("is_free"):
        if debug:
            print(f"  不匹配: 非免费 (is_free={torrent.get('is_free')})")
        return False

    if rule.double_upload and not torrent.get("is_2x"):
        if debug:
            print(f"  不匹配: 非2x上传 (is_2x={torrent.get('is_2x')})")
        return False

    size_gb = torrent.get("size_gb", 0)
    if rule.min_size and size_gb < rule.min_size:
        if debug:
            print(f"  不匹配: 大小太小 ({size_gb} < {rule.min_size})")
        return False
    if rule.max_size and size_gb > rule.max_size:
        if debug:
            print(f"  不匹配: 大小太大 ({size_gb} > {rule.max_size})")
        return False

    seeders = torrent.get("seeders", 0)
    if rule.min_seeders and seeders < rule.min_seeders:
        if debug:
            print(f"  不匹配: 做种数太少 ({seeders} < {rule.min_seeders})")
        return False
    if rule.max_seeders and seeders > rule.max_seeders:
        if debug:
            print(f"  不匹配: 做种数太多 ({seeders} > {rule.max_seeders})")
        return False

    leechers = torrent.get("leechers", 0)
    if rule.min_leechers and leechers < rule.min_leechers:
        if debug:
            print(f"  不匹配: 下载用户数太少 ({leechers} < {rule.min_leechers})")
        return False
    if rule.max_leechers and leechers > rule.max_leechers:
        if debug:
            print(f"  不匹配: 下载用户数太多 ({leechers} > {rule.max_leechers})")
        return False

    if rule.max_publish_hours:
        created_date = torrent.get("created_date")
        if created_date:
            publish_time = parse_to_beijing_naive(created_date)
            if publish_time:
                now = beijing_now()
                hours_ago = (now - publish_time).total_seconds() / 3600
                if hours_ago > rule.max_publish_hours:
                    if debug:
                        print(f"  不匹配: 发布时间超过限制 ({hours_ago:.1f}h > {rule.max_publish_hours}h)")
                    return False

    normalized_rule_categories = []
    if rule.categories and rule.categories != "null" and rule.categories != ["null"]:
        raw_categories = rule.categories
        if isinstance(raw_categories, str):
            try:
                parsed_categories = json.loads(raw_categories)
                if isinstance(parsed_categories, list):
                    raw_categories = parsed_categories
                else:
                    raw_categories = [raw_categories]
            except Exception:
                raw_categories = [raw_categories]

        if isinstance(raw_categories, list):
            normalized_rule_categories = [
                str(category_id)
                for category_id in raw_categories
                if category_id is not None and str(category_id) != "null"
            ]

    if normalized_rule_categories:
        torrent_category = torrent.get("category")
        if str(torrent_category) not in normalized_rule_categories:
            if debug:
                print(f"  不匹配: 分类不符 ({torrent_category} not in {normalized_rule_categories})")
            return False

    name = torrent.get("name", "").lower()
    descr = torrent.get("small_descr", "").lower() if torrent.get("small_descr") else ""

    if rule.keywords:
        keywords = [k.strip().lower() for k in rule.keywords.split(",")]
        if not any(kw in name or kw in descr for kw in keywords):
            if debug:
                print(f"  不匹配: 关键词不符 (keywords={keywords})")
            return False

    if rule.exclude_keywords:
        exclude = [k.strip().lower() for k in rule.exclude_keywords.split(",")]
        if any(kw in name or kw in descr for kw in exclude):
            if debug:
                print(f"  不匹配: 包含排除关键词 (exclude={exclude})")
            return False

    return True
