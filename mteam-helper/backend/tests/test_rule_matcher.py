"""规则匹配抽样：免费、体积、关键词、排除词、分类。"""
from types import SimpleNamespace

from services.rule_matcher import match_torrent


def _rule(**kwargs):
    defaults = dict(
        free_only=False,
        double_upload=False,
        min_size=None,
        max_size=None,
        min_seeders=None,
        max_seeders=None,
        min_leechers=None,
        max_leechers=None,
        max_publish_hours=None,
        categories=None,
        keywords=None,
        exclude_keywords=None,
    )
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def _torrent(**kwargs):
    defaults = dict(
        name="Ubuntu.24.04.ISO",
        small_descr="official iso",
        is_free=True,
        is_2x=False,
        size_gb=4.0,
        seeders=10,
        leechers=2,
        category="401",
        created_date=None,
    )
    defaults.update(kwargs)
    return defaults


def test_match_free_only_rejects_non_free():
    assert match_torrent(_torrent(is_free=False), _rule(free_only=True)) is False
    assert match_torrent(_torrent(is_free=True), _rule(free_only=True)) is True


def test_match_size_bounds():
    rule = _rule(min_size=2, max_size=8)
    assert match_torrent(_torrent(size_gb=4), rule) is True
    assert match_torrent(_torrent(size_gb=1), rule) is False
    assert match_torrent(_torrent(size_gb=10), rule) is False


def test_match_keywords_in_name_or_descr():
    rule = _rule(keywords="ubuntu,debian")
    assert match_torrent(_torrent(name="Ubuntu Live"), rule) is True
    assert match_torrent(_torrent(name="Other", small_descr="debian netinst"), rule) is True
    assert match_torrent(_torrent(name="Windows", small_descr="retail"), rule) is False


def test_match_exclude_keywords():
    rule = _rule(exclude_keywords="cam,ts")
    assert match_torrent(_torrent(name="Movie CAM"), rule) is False
    assert match_torrent(_torrent(name="Movie BluRay"), rule) is True


def test_match_categories():
    rule = _rule(categories=["401", "402"])
    assert match_torrent(_torrent(category="401"), rule) is True
    assert match_torrent(_torrent(category="999"), rule) is False
