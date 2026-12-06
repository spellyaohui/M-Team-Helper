"""审核回归：误删保护、停用下载器、旧口令登录、占位密钥。"""
import asyncio
import hashlib
from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database import Base, SessionLocal, init_db
from models import Account, DownloadHistory, Downloader, FilterRule


def _factory():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)


def _downloader(db, active=True, kind="transmission"):
    row = Downloader(
        name=f"dl-{uuid4().hex[:6]}",
        type=kind,
        host="127.0.0.1",
        port=8080,
        is_active=active,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _history(db, downloader, info_hash="abc"):
    row = DownloadHistory(
        torrent_id=f"t-{uuid4().hex[:8]}",
        torrent_name="demo",
        torrent_size=1,
        status="downloading",
        info_hash=info_hash,
        downloader_id=downloader.id,
        discount_end_time=datetime(2020, 1, 1),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def test_tr_batch_includes_completed_flag(monkeypatch):
    from services.downloader import _sync_get_tr_all_torrents, torrent_is_completed

    class Torrent:
        hashString = "ABC"
        name = "movie"
        total_size = 10
        date_added = None
        ratio = 1
        status = "seeding"
        progress = 100
        downloaded_ever = 10
        uploaded_ever = 1

    class Client:
        def get_torrents(self):
            return [Torrent()]

    monkeypatch.setattr("services.downloader._get_tr_client", lambda _downloader: Client())
    rows = _sync_get_tr_all_torrents(SimpleNamespace())
    assert rows[0]["is_completed"] is True
    assert torrent_is_completed({"progress": 100}) is True
    assert torrent_is_completed({"is_completed": False, "progress": 100}) is True
    assert torrent_is_completed({"progress": 99, "is_completed": False}) is False


def test_precise_delete_keeps_completed_torrent_without_flag(monkeypatch):
    from services.scheduler import execute_precise_delete

    factory = _factory()
    db = factory()
    downloader = _downloader(db)
    history = _history(db, downloader)
    deleted = []

    async def info(*_args, **_kwargs):
        return {"hash": "abc", "progress": 100, "tags": []}

    async def remove(*_args, **_kwargs):
        deleted.append(True)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_torrent_info_with_tags", info)
    monkeypatch.setattr("services.scheduler.delete_torrent", remove)
    asyncio.run(execute_precise_delete(history.id, "demo", "abc"))
    assert deleted == []
    status = factory().query(DownloadHistory).filter(DownloadHistory.id == history.id).one().status
    assert status == "completed"
    db.close()


def test_precise_delete_query_failure_does_not_mark_deleted(monkeypatch):
    from services.scheduler import execute_precise_delete

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    history = _history(db, downloader)

    def boom(*_args, **_kwargs):
        raise TimeoutError("qb timeout")

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.downloader.lookup_torrent", boom)
    asyncio.run(execute_precise_delete(history.id, "demo", "abc"))
    status = factory().query(DownloadHistory).filter(DownloadHistory.id == history.id).one().status
    assert status == "downloading"
    db.close()


def test_precise_delete_rechecks_before_removing_files(monkeypatch):
    from services.scheduler import execute_precise_delete

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    history = _history(db, downloader)
    deleted = []
    calls = {"n": 0}

    async def info(_downloader, info_hash, fresh=False):
        assert fresh is True
        calls["n"] += 1
        if calls["n"] == 1:
            return {"hash": info_hash, "progress": 99, "is_completed": False, "tags": []}
        return {"hash": info_hash, "progress": 100, "tags": []}

    async def remove(*_args, **_kwargs):
        deleted.append(True)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_torrent_info_with_tags", info)
    monkeypatch.setattr("services.scheduler.delete_torrent", remove)
    asyncio.run(execute_precise_delete(history.id, "demo", "abc"))
    assert deleted == []
    status = factory().query(DownloadHistory).filter(DownloadHistory.id == history.id).one().status
    assert status == "completed"
    db.close()


def test_precise_delete_skips_inactive_downloader(monkeypatch):
    from services.scheduler import execute_precise_delete

    factory = _factory()
    db = factory()
    downloader = _downloader(db, active=False)
    history = _history(db, downloader)
    called = []

    async def info(*_args, **_kwargs):
        called.append(True)
        return {"hash": "abc", "progress": 10, "is_completed": False, "tags": []}

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_torrent_info_with_tags", info)
    asyncio.run(execute_precise_delete(history.id, "demo", "abc"))
    assert called == []
    status = factory().query(DownloadHistory).filter(DownloadHistory.id == history.id).one().status
    assert status == "downloading"
    db.close()


def test_expired_check_does_not_delete_completed_transmission_torrent(monkeypatch):
    from services.scheduler import check_expired_torrents

    factory = _factory()
    db = factory()
    downloader = _downloader(db)
    history = _history(db, downloader, info_hash="AbC")
    deleted = []

    async def listing(_downloader, fresh=False):
        assert fresh is True
        return [{"hash": "AbC", "progress": 100, "tags": []}]

    async def remove(*_args, **_kwargs):
        deleted.append(True)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.is_task_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    monkeypatch.setattr("services.scheduler.delete_torrent", remove)
    asyncio.run(check_expired_torrents())
    assert deleted == []
    status = factory().query(DownloadHistory).filter(DownloadHistory.id == history.id).one().status
    assert status == "completed"
    db.close()


def test_expired_check_skips_inactive_downloader(monkeypatch):
    from services.scheduler import check_expired_torrents

    factory = _factory()
    db = factory()
    downloader = _downloader(db, active=False)
    history = _history(db, downloader)
    called = []

    async def listing(*_args, **_kwargs):
        called.append(True)
        return []

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.is_task_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    asyncio.run(check_expired_torrents())
    assert called == []
    status = factory().query(DownloadHistory).filter(DownloadHistory.id == history.id).one().status
    assert status == "downloading"
    db.close()


def test_favorite_rule_skips_inactive_downloader(monkeypatch):
    from services.scheduler import process_favorite_rule

    factory = _factory()
    db = factory()
    downloader = _downloader(db, active=False)
    account = Account(username=f"acc-{uuid4().hex[:6]}", api_key="token")
    db.add(account)
    db.commit()
    rule = FilterRule(
        account_id=account.id,
        name="收藏",
        downloader_id=downloader.id,
        rule_type="favorite",
        mode="normal",
    )
    called = []

    class API:
        def __init__(self, _key):
            called.append("init")

    monkeypatch.setattr("services.scheduler.MTeamAPI", API)
    asyncio.run(process_favorite_rule(rule, account, db))
    assert called == []
    db.close()


def test_auto_download_skips_inactive_downloader(monkeypatch):
    from services.scheduler import auto_download_torrents

    factory = _factory()
    db = factory()
    downloader = _downloader(db, active=False)
    account = Account(username=f"acc-{uuid4().hex[:6]}", api_key="token")
    db.add(account)
    db.commit()
    db.add(FilterRule(
        account_id=account.id,
        name="普通",
        downloader_id=downloader.id,
        is_enabled=True,
        mode="normal",
    ))
    db.commit()
    called = []

    class API:
        def __init__(self, _key):
            called.append("init")

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.is_task_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr("services.scheduler.MTeamAPI", API)
    asyncio.run(auto_download_torrents())
    assert called == []
    db.close()


def test_legacy_short_password_can_login_and_upgrade():
    from routers.auth import LoginRequest, User, login
    from utils.login_limiter import login_limiter

    init_db()
    username = f"legacy-{uuid4().hex[:8]}"
    password = "abc123"
    db = SessionLocal()
    db.add(User(
        username=username,
        password_hash=hashlib.sha256(password.encode()).hexdigest(),
        is_admin=True,
    ))
    db.commit()
    login_limiter.reset("127.0.0.1", username)
    request = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
    result = asyncio.run(login(LoginRequest(username=username, password=password), request, db))
    assert result.success is True
    stored = db.query(User).filter(User.username == username).one()
    assert stored.password_hash.startswith("$argon2")
    db.close()


def test_expired_recheck_honors_removed_tag(monkeypatch):
    from services.scheduler import check_expired_torrents

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    rule = FilterRule(name="保种", mode="normal", tags=["keep"])
    db.add(rule)
    db.commit()
    history = _history(db, downloader)
    history.rule_id = rule.id
    db.commit()
    deleted = []

    async def listing(_downloader, fresh=False):
        return [{"hash": "abc", "progress": 10, "is_completed": False, "tags": ["keep"]}]

    async def info(_downloader, _info_hash, fresh=False):
        return {"hash": "abc", "progress": 10, "is_completed": False, "tags": []}

    async def remove(*_args, **_kwargs):
        deleted.append(True)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.is_task_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    monkeypatch.setattr("services.scheduler.get_torrent_info_with_tags", info)
    monkeypatch.setattr("services.scheduler.delete_torrent", remove)
    asyncio.run(check_expired_torrents())
    assert deleted == []
    status = factory().query(DownloadHistory).filter(DownloadHistory.id == history.id).one().status
    assert status == "downloading"
    db.close()


def test_precise_delete_honors_tag_protection(monkeypatch):
    from services.scheduler import execute_precise_delete

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    rule = FilterRule(name="保种", mode="normal", tags=["keep"])
    db.add(rule)
    db.commit()
    history = _history(db, downloader)
    history.rule_id = rule.id
    db.commit()
    deleted = []

    async def info(_downloader, info_hash, fresh=False):
        return {"hash": info_hash, "progress": 10, "is_completed": False, "tags": []}

    async def remove(*_args, **_kwargs):
        deleted.append(True)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_torrent_info_with_tags", info)
    monkeypatch.setattr("services.scheduler.delete_torrent", remove)
    asyncio.run(execute_precise_delete(history.id, "demo", "abc"))
    assert deleted == []
    status = factory().query(DownloadHistory).filter(DownloadHistory.id == history.id).one().status
    assert status == "downloading"
    db.close()


def test_expired_delete_stops_when_downloader_disabled_mid_task(monkeypatch):
    from services.scheduler import check_expired_torrents

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    history = _history(db, downloader)
    deleted = []

    async def listing(_downloader, fresh=False):
        return [{"hash": "abc", "progress": 10, "is_completed": False, "tags": []}]

    async def info(_downloader, info_hash, fresh=False):
        other = factory()
        row = other.query(Downloader).filter(Downloader.id == downloader.id).one()
        row.is_active = False
        other.commit()
        other.close()
        return {"hash": info_hash, "progress": 10, "is_completed": False, "tags": []}

    async def remove(*_args, **_kwargs):
        deleted.append(True)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.is_task_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    monkeypatch.setattr("services.scheduler.get_torrent_info_with_tags", info)
    monkeypatch.setattr("services.scheduler.delete_torrent", remove)
    asyncio.run(check_expired_torrents())
    assert deleted == []
    status = factory().query(DownloadHistory).filter(DownloadHistory.id == history.id).one().status
    assert status == "downloading"
    db.close()


def test_auto_download_disabled_mid_task_does_not_write_history(monkeypatch):
    from services.scheduler import auto_download_torrents

    factory = _factory()
    db = factory()
    downloader = _downloader(db, active=True)
    account = Account(username=f"acc-{uuid4().hex[:6]}", api_key="token")
    db.add(account)
    db.commit()
    db.add(FilterRule(
        account_id=account.id,
        name="普通",
        downloader_id=downloader.id,
        is_enabled=True,
        mode="normal",
    ))
    db.commit()
    pushed = []

    class API:
        def __init__(self, _key):
            pass

        async def search_torrents(self, **_kwargs):
            other = factory()
            row = other.query(Downloader).filter(Downloader.id == downloader.id).one()
            row.is_active = False
            other.commit()
            other.close()
            return {
                "success": True,
                "data": {"data": [{"id": "99", "name": "movie", "size": 1}], "total": 1},
            }

        async def query_tracker_history(self, _ids):
            return {"success": True, "data": {"historyMap": {}}}

        async def download_torrent(self, _torrent_id):
            return b"d"

    async def add(*_args, **_kwargs):
        pushed.append(True)
        return "abc"

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.is_task_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr("services.scheduler.MTeamAPI", API)
    monkeypatch.setattr("services.scheduler.parse_torrent", lambda item: item)
    monkeypatch.setattr("services.scheduler.match_torrent", lambda *_args, **_kwargs: True)
    monkeypatch.setattr("services.scheduler._write_torrent_file", lambda *_args, **_kwargs: "unused.torrent")
    monkeypatch.setattr("services.scheduler.discard_torrent_file", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("services.scheduler.add_torrent", add)
    asyncio.run(auto_download_torrents())
    assert pushed == []
    assert factory().query(DownloadHistory).count() == 0
    db.close()


def test_connection_identity_includes_downloader_type():
    from types import SimpleNamespace
    from services.qb_pool import connection_identity

    common = dict(use_ssl=False, host="127.0.0.1", port=8080, username="u", password="p")
    qb = SimpleNamespace(type="qbittorrent", **common)
    tr = SimpleNamespace(type="transmission", **common)
    assert connection_identity(qb) != connection_identity(tr)


def test_auto_download_rejects_connection_changed_mid_task(monkeypatch):
    from services.scheduler import auto_download_torrents

    factory = _factory()
    db = factory()
    downloader = _downloader(db, active=True)
    account = Account(username=f"acc-{uuid4().hex[:6]}", api_key="token")
    db.add(account)
    db.commit()
    db.add(FilterRule(
        account_id=account.id,
        name="普通",
        downloader_id=downloader.id,
        is_enabled=True,
        mode="normal",
    ))
    db.commit()
    pushed = []

    class API:
        def __init__(self, _key):
            pass

        async def search_torrents(self, **_kwargs):
            other = factory()
            row = other.query(Downloader).filter(Downloader.id == downloader.id).one()
            row.host = "10.0.0.8"
            other.commit()
            other.close()
            return {
                "success": True,
                "data": {"data": [{"id": "99", "name": "movie", "size": 1}], "total": 1},
            }

        async def query_tracker_history(self, _ids):
            return {"success": True, "data": {"historyMap": {}}}

        async def download_torrent(self, _torrent_id):
            return b"d"

    async def add(*_args, **_kwargs):
        pushed.append(True)
        return "abc"

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.is_task_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr("services.scheduler.MTeamAPI", API)
    monkeypatch.setattr("services.scheduler.parse_torrent", lambda item: item)
    monkeypatch.setattr("services.scheduler.match_torrent", lambda *_args, **_kwargs: True)
    monkeypatch.setattr("services.scheduler._write_torrent_file", lambda *_args, **_kwargs: "unused.torrent")
    monkeypatch.setattr("services.scheduler.discard_torrent_file", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("services.scheduler.add_torrent", add)
    asyncio.run(auto_download_torrents())
    assert pushed == []
    assert factory().query(DownloadHistory).count() == 0
    db.close()


def _two_torrent_push_after_commit(monkeypatch, *, favorite):
    """第一颗推送并提交历史后改地址，第二颗必须停在原来的连接身份上。"""
    factory = _factory()
    db = factory()
    downloader = _downloader(db, active=True)
    account = Account(username=f"acc-{uuid4().hex[:6]}", api_key="token")
    db.add(account)
    db.commit()
    rule = FilterRule(
        account_id=account.id,
        name="两颗",
        downloader_id=downloader.id,
        is_enabled=True,
        mode="normal",
        rule_type="favorite" if favorite else "normal",
        monitor_favorites=favorite,
    )
    db.add(rule)
    db.commit()
    db.refresh(rule)
    db.refresh(account)
    pushed = []
    items = [
        {"id": "1", "name": "one", "size": 1, "is_free": True},
        {"id": "2", "name": "two", "size": 1, "is_free": True},
    ]

    class API:
        def __init__(self, _key):
            pass

        async def search_torrents(self, **_kwargs):
            return {"success": True, "data": {"data": items, "total": 2}}

        async def get_favorites(self, **_kwargs):
            return {"success": True, "data": {"data": items}}

        async def query_tracker_history(self, _ids):
            return {"success": True, "data": {"historyMap": {}}}

        async def download_torrent(self, _torrent_id):
            return b"d"

    async def add(target, *_args, **_kwargs):
        pushed.append(target.host)
        if len(pushed) == 1:
            other = factory()
            row = other.query(Downloader).filter(Downloader.id == downloader.id).one()
            row.host = "10.0.0.8"
            other.commit()
            other.close()
        return f"hash-{len(pushed)}"

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.is_task_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr("services.scheduler.MTeamAPI", API)
    monkeypatch.setattr("services.scheduler.parse_torrent", lambda item: item)
    monkeypatch.setattr("services.scheduler.match_torrent", lambda *_args, **_kwargs: True)
    monkeypatch.setattr("services.scheduler._write_torrent_file", lambda *_args, **_kwargs: "unused.torrent")
    monkeypatch.setattr("services.scheduler.discard_torrent_file", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("services.scheduler.add_torrent", add)
    if favorite:
        from services.scheduler import process_favorite_rule
        asyncio.run(process_favorite_rule(rule, account, db))
    else:
        from services.scheduler import auto_download_torrents
        asyncio.run(auto_download_torrents())
    assert pushed == ["127.0.0.1"]
    assert factory().query(DownloadHistory).count() == 1
    db.close()


def test_auto_download_second_torrent_keeps_frozen_identity(monkeypatch):
    _two_torrent_push_after_commit(monkeypatch, favorite=False)


def test_favorite_second_torrent_keeps_frozen_identity(monkeypatch):
    _two_torrent_push_after_commit(monkeypatch, favorite=True)


def _managed_rule(db, downloader, tags=None):
    account = Account(username=f"acc-{uuid4().hex[:6]}", api_key="token")
    db.add(account)
    db.commit()
    rule = FilterRule(
        account_id=account.id,
        name="动态",
        downloader_id=downloader.id,
        is_enabled=True,
        mode="normal",
        tags=tags,
    )
    db.add(rule)
    db.commit()
    return rule


def _bind_managed_history(db, downloader, rule, info_hash):
    db.add(DownloadHistory(
        account_id=rule.account_id,
        torrent_id=f"t-{info_hash}-{uuid4().hex[:4]}",
        torrent_name=info_hash,
        torrent_size=1,
        rule_id=rule.id,
        downloader_id=downloader.id,
        status="seeding",
        info_hash=info_hash,
    ))
    db.commit()


def _echo_torrent_lookup(monkeypatch, listing):
    """删除前复核读到的是列表里的同一份种子，旧测试仍能删到原目标。"""
    async def lookup(_downloader, info_hash, fresh=False):
        rows = await listing(_downloader, fresh=fresh)
        for row in rows:
            if (row.get("hash") or "").lower() == (info_hash or "").lower():
                return dict(row)
        return None

    monkeypatch.setattr("services.scheduler.get_torrent_info_with_tags", lookup)


def test_dynamic_delete_stops_when_downloader_disabled_mid_batch(monkeypatch):
    import json
    from models import SystemSettings
    from services.scheduler import check_dynamic_delete

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    db.add(SystemSettings(
        key="auto_delete_expired",
        value=json.dumps({
            "enable_dynamic_delete": True,
            "downloader_id": downloader.id,
            "max_capacity_gb": 1,
            "min_capacity_gb": 0,
            "delete_strategy": "oldest_first",
            "check_tags": False,
        }),
    ))
    rule = _managed_rule(db, downloader)
    _bind_managed_history(db, downloader, rule, "a")
    _bind_managed_history(db, downloader, rule, "b")
    db.commit()
    deleted = []
    checks = {"n": 0}

    def still(_downloader):
        checks["n"] += 1
        # 每颗种子在复核前、复核后各查一次。第一颗两次都通过，第二颗开始时停用。
        return checks["n"] <= 2

    async def listing(_downloader, fresh=False):
        return [
            {"hash": "a", "name": "one", "size": 1024 ** 3, "progress": 100, "state": "uploading", "added_on": 1, "ratio": 1, "tags": []},
            {"hash": "b", "name": "two", "size": 1024 ** 3, "progress": 100, "state": "uploading", "added_on": 2, "ratio": 1, "tags": []},
        ]

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append(info_hash)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    _echo_torrent_lookup(monkeypatch, listing)
    monkeypatch.setattr("services.downloader.delete_torrent", remove)
    monkeypatch.setattr("services.scheduler.downloader_still_accepts_automation", still)
    asyncio.run(check_dynamic_delete())
    assert deleted == ["a"]
    db.close()


def test_dynamic_delete_skips_torrents_without_rule_history(monkeypatch):
    import json
    from models import SystemSettings
    from services.scheduler import check_dynamic_delete

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    db.add(SystemSettings(
        key="auto_delete_expired",
        value=json.dumps({
            "enable_dynamic_delete": True,
            "downloader_id": downloader.id,
            "max_capacity_gb": 1,
            "min_capacity_gb": 0,
            "delete_strategy": "oldest_first",
            "check_tags": True,
        }),
    ))
    rule = _managed_rule(db, downloader, tags=["mteam"])
    _bind_managed_history(db, downloader, rule, "managed")
    _bind_managed_history(db, downloader, rule, "wrong-tag")
    db.commit()
    deleted = []

    async def listing(_downloader, fresh=False):
        return [
            {"hash": "manual", "name": "手动", "size": 2 * 1024 ** 3, "progress": 100, "state": "uploading", "added_on": 1, "ratio": 1, "tags": ["mteam"]},
            {"hash": "managed", "name": "规则", "size": 2 * 1024 ** 3, "progress": 100, "state": "uploading", "added_on": 2, "ratio": 1, "tags": ["mteam"]},
            {"hash": "wrong-tag", "name": "标签不符", "size": 2 * 1024 ** 3, "progress": 100, "state": "uploading", "added_on": 3, "ratio": 1, "tags": ["other"]},
        ]

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append(info_hash)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    _echo_torrent_lookup(monkeypatch, listing)
    monkeypatch.setattr("services.downloader.delete_torrent", remove)
    monkeypatch.setattr("services.scheduler.downloader_still_accepts_automation", lambda *_args, **_kwargs: True)
    asyncio.run(check_dynamic_delete())
    assert deleted == ["managed"]
    db.close()


def test_dynamic_delete_frees_down_to_remaining_capacity(monkeypatch):
    """占用超过容量阈值时，释放量是当前占用减剩余容量，不是两个阈值的差。"""
    import json
    from models import SystemSettings
    from services.scheduler import check_dynamic_delete

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    db.add(SystemSettings(
        key="auto_delete_expired",
        value=json.dumps({
            "enable_dynamic_delete": True,
            "downloader_id": downloader.id,
            "max_capacity_gb": 2,
            "min_capacity_gb": 1,
            "delete_strategy": "oldest_first",
            "check_tags": False,
        }),
    ))
    rule = _managed_rule(db, downloader)
    for info_hash in ("a", "b", "c"):
        _bind_managed_history(db, downloader, rule, info_hash)
    db.commit()
    deleted = []

    async def listing(_downloader, fresh=False):
        return [
            {"hash": "a", "name": "one", "size": 1024 ** 3, "progress": 100, "state": "uploading", "added_on": 1, "ratio": 1, "tags": []},
            {"hash": "b", "name": "two", "size": 1024 ** 3, "progress": 100, "state": "uploading", "added_on": 2, "ratio": 1, "tags": []},
            {"hash": "c", "name": "three", "size": 1024 ** 3, "progress": 100, "state": "uploading", "added_on": 3, "ratio": 1, "tags": []},
        ]

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append(info_hash)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    _echo_torrent_lookup(monkeypatch, listing)
    monkeypatch.setattr("services.downloader.delete_torrent", remove)
    monkeypatch.setattr("services.scheduler.downloader_still_accepts_automation", lambda *_args, **_kwargs: True)
    asyncio.run(check_dynamic_delete())
    assert deleted == ["a", "b"]
    db.close()


def test_dynamic_delete_starts_when_usage_reaches_threshold(monkeypatch):
    import json
    from models import SystemSettings
    from services.scheduler import check_dynamic_delete

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    db.add(SystemSettings(
        key="auto_delete_expired",
        value=json.dumps({
            "enable_dynamic_delete": True,
            "downloader_id": downloader.id,
            "max_capacity_gb": 2,
            "min_capacity_gb": 1,
            "delete_strategy": "oldest_first",
            "check_tags": False,
        }),
    ))
    rule = _managed_rule(db, downloader)
    _bind_managed_history(db, downloader, rule, "a")
    _bind_managed_history(db, downloader, rule, "b")
    db.commit()
    deleted = []

    async def listing(_downloader, fresh=False):
        return [
            {"hash": "a", "name": "one", "size": 1024 ** 3, "progress": 100, "state": "uploading", "added_on": 1, "ratio": 1, "tags": []},
            {"hash": "b", "name": "two", "size": 1024 ** 3, "progress": 100, "state": "uploading", "added_on": 2, "ratio": 1, "tags": []},
        ]

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append(info_hash)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    _echo_torrent_lookup(monkeypatch, listing)
    monkeypatch.setattr("services.downloader.delete_torrent", remove)
    monkeypatch.setattr("services.scheduler.downloader_still_accepts_automation", lambda *_args, **_kwargs: True)
    asyncio.run(check_dynamic_delete())
    assert deleted == ["a"]
    db.close()


def test_unregistered_delete_stops_when_downloader_disabled_mid_batch(monkeypatch):
    import json
    from models import SystemSettings
    from services.scheduler import check_unregistered_torrents

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    db.add(SystemSettings(
        key="auto_delete_expired",
        value=json.dumps({"auto_delete_unregistered": True}),
    ))
    db.commit()
    deleted = []
    checks = {"n": 0}

    def still(_downloader):
        checks["n"] += 1
        return checks["n"] == 1

    async def listing(_downloader, fresh=False):
        return [
            {"hash": "a", "name": "one"},
            {"hash": "b", "name": "two"},
        ]

    async def flags(_downloader, hashes):
        return {item: True for item in hashes}

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append(info_hash)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    _echo_torrent_lookup(monkeypatch, listing)
    monkeypatch.setattr("services.scheduler.check_torrents_unregistered", flags)
    monkeypatch.setattr("services.scheduler.delete_torrent", remove)
    monkeypatch.setattr("services.scheduler.downloader_still_accepts_automation", still)
    asyncio.run(check_unregistered_torrents())
    assert deleted == ["a"]
    db.close()


def test_placeholder_secrets_rejected():
    from utils.runtime_secrets import validate_runtime_secrets

    public = validate_runtime_secrets(
        host="0.0.0.0",
        init_token="请替换为足够长的随机串",
        secret_key="请替换为足够长的随机串",
    )
    assert any("MTEAM_INIT_TOKEN" in item for item in public)
    assert any("MTEAM_SECRET_KEY" in item for item in public)
    assert validate_runtime_secrets(host="127.0.0.1", init_token="", secret_key="") == []
    local = validate_runtime_secrets(
        host="127.0.0.1",
        init_token="",
        secret_key="请替换为足够长的随机串",
    )
    assert any("MTEAM_SECRET_KEY" in item for item in local)


def test_auto_download_skips_when_disk_free_below_floor(monkeypatch):
    import json
    from models import SystemSettings
    from services.scheduler import auto_download_torrents

    factory = _factory()
    db = factory()
    downloader = _downloader(db, active=True)
    account = Account(username=f"acc-{uuid4().hex[:6]}", api_key="token")
    db.add(account)
    db.commit()
    db.add(FilterRule(
        account_id=account.id,
        name="普通",
        downloader_id=downloader.id,
        is_enabled=True,
        mode="normal",
        save_path="/mnt/small",
    ))
    db.add(SystemSettings(
        key="auto_delete_expired",
        value=json.dumps({"min_free_space_gb": 50}),
    ))
    db.commit()
    pushed = []

    class API:
        def __init__(self, _key):
            pass

        async def search_torrents(self, **_kwargs):
            return {"success": True, "data": {"data": [{"id": "99", "name": "movie", "size": 1}], "total": 1}}

        async def query_tracker_history(self, _ids):
            return {"success": True, "data": {"historyMap": {}}}

        async def download_torrent(self, _torrent_id):
            return b"d"

    async def add(*_args, **_kwargs):
        pushed.append(True)
        return "abc"

    seen_paths = []

    async def disk(_downloader, fresh=False, save_path=None):
        seen_paths.append(save_path)
        return {"free_space_gb": 3}

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.is_task_allowed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr("services.scheduler.MTeamAPI", API)
    monkeypatch.setattr("services.scheduler.parse_torrent", lambda item: item)
    monkeypatch.setattr("services.scheduler.match_torrent", lambda *_args, **_kwargs: True)
    monkeypatch.setattr("services.scheduler._write_torrent_file", lambda *_args, **_kwargs: "unused.torrent")
    monkeypatch.setattr("services.scheduler.discard_torrent_file", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("services.scheduler.add_torrent", add)
    monkeypatch.setattr("services.scheduler.get_disk_space_info", disk)
    asyncio.run(auto_download_torrents())
    assert seen_paths == ["/mnt/small"]
    assert pushed == []
    assert factory().query(DownloadHistory).count() == 0
    db.close()


def test_dynamic_delete_skips_keep_tag(monkeypatch):
    import json
    from models import SystemSettings
    from services.scheduler import check_dynamic_delete

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    db.add(SystemSettings(
        key="auto_delete_expired",
        value=json.dumps({
            "enable_dynamic_delete": True,
            "downloader_id": downloader.id,
            "max_capacity_gb": 1,
            "min_capacity_gb": 0,
            "delete_strategy": "oldest_first",
            "check_tags": False,
            "keep_tags": ["保留"],
        }),
    ))
    rule = _managed_rule(db, downloader)
    _bind_managed_history(db, downloader, rule, "keep")
    _bind_managed_history(db, downloader, rule, "plain")
    db.commit()
    deleted = []

    async def listing(_downloader, fresh=False):
        return [
            {"hash": "keep", "name": "keep", "size": 1024 ** 3, "progress": 100, "added_on": 1, "tags": ["保留"]},
            {"hash": "plain", "name": "plain", "size": 1024 ** 3, "progress": 100, "added_on": 2, "tags": []},
        ]

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append(info_hash)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    _echo_torrent_lookup(monkeypatch, listing)
    monkeypatch.setattr("services.downloader.delete_torrent", remove)
    monkeypatch.setattr("services.scheduler.downloader_still_accepts_automation", lambda *_args, **_kwargs: True)
    asyncio.run(check_dynamic_delete())
    assert deleted == ["plain"]
    db.close()


def test_seed_goal_any_deletes_ratio_match_and_skips_keep_tag(monkeypatch):
    import json
    from models import SystemSettings
    from services.scheduler import check_seed_goal_delete

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    db.add(SystemSettings(
        key="auto_delete_expired",
        value=json.dumps({
            "enable_seed_goal_delete": True,
            "seed_goal_match": "any",
            "seed_goal_ratio": 2,
            "seed_goal_hours": 0,
            "seed_goal_inactive_hours": 0,
            "keep_tags": ["保留"],
        }),
    ))
    rule = _managed_rule(db, downloader)
    _bind_managed_history(db, downloader, rule, "high")
    _bind_managed_history(db, downloader, rule, "low")
    _bind_managed_history(db, downloader, rule, "kept")
    db.commit()
    deleted = []
    torrents = [
        {"hash": "high", "name": "high", "progress": 100, "is_completed": True, "ratio": 3, "seeding_time": 0, "tags": [], "upspeed": 0, "dlspeed": 0, "last_activity": 0},
        {"hash": "low", "name": "low", "progress": 100, "is_completed": True, "ratio": 0.2, "seeding_time": 0, "tags": [], "upspeed": 0, "dlspeed": 0, "last_activity": 0},
        {"hash": "kept", "name": "kept", "progress": 100, "is_completed": True, "ratio": 9, "seeding_time": 0, "tags": ["保留"], "upspeed": 0, "dlspeed": 0, "last_activity": 0},
    ]

    async def listing(_downloader, fresh=False):
        return torrents

    async def lookup(_downloader, info_hash, fresh=False):
        return next(item for item in torrents if item["hash"] == info_hash)

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append(info_hash)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    monkeypatch.setattr("services.scheduler.get_torrent_info_with_tags", lookup)
    monkeypatch.setattr("services.scheduler.delete_torrent", remove)
    monkeypatch.setattr("services.scheduler.downloader_still_accepts_automation", lambda *_args, **_kwargs: True)
    asyncio.run(check_seed_goal_delete())
    assert deleted == ["high"]
    kept = factory().query(DownloadHistory).filter(DownloadHistory.info_hash == "high").one()
    assert kept.status == "seed_goal_deleted"
    db.close()


def test_seed_goal_all_waits_until_every_condition(monkeypatch):
    import json
    from models import SystemSettings
    from services.scheduler import check_seed_goal_delete

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    db.add(SystemSettings(
        key="auto_delete_expired",
        value=json.dumps({
            "enable_seed_goal_delete": True,
            "seed_goal_match": "all",
            "seed_goal_ratio": 2,
            "seed_goal_hours": 10,
            "seed_goal_inactive_hours": 0,
            "keep_tags": [],
        }),
    ))
    rule = _managed_rule(db, downloader)
    _bind_managed_history(db, downloader, rule, "partial")
    db.commit()
    deleted = []

    async def listing(_downloader, fresh=False):
        return [{
            "hash": "partial",
            "name": "partial",
            "progress": 100,
            "is_completed": True,
            "ratio": 3,
            "seeding_time": 3600,
            "tags": [],
            "upspeed": 0,
            "dlspeed": 0,
            "last_activity": 0,
        }]

    async def lookup(_downloader, info_hash, fresh=False):
        rows = await listing(_downloader, fresh)
        return rows[0]

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append(info_hash)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    monkeypatch.setattr("services.scheduler.get_torrent_info_with_tags", lookup)
    monkeypatch.setattr("services.scheduler.delete_torrent", remove)
    asyncio.run(check_seed_goal_delete())
    assert deleted == []
    db.close()


def test_secret_box_rejects_placeholder(monkeypatch):
    import utils.secret_box as box

    monkeypatch.setenv("MTEAM_SECRET_KEY", "请替换为足够长的随机串")
    box._fernet = None
    try:
        with pytest.raises(RuntimeError):
            box.get_fernet()
    finally:
        box._fernet = None


def _completed(info_hash, added_on, tags=None):
    return {
        "hash": info_hash,
        "name": info_hash,
        "size": 1024 ** 3,
        "progress": 100,
        "state": "uploading",
        "added_on": added_on,
        "ratio": 1,
        "tags": list(tags or []),
    }


def _enable_capacity(db, downloader):
    import json
    from models import SystemSettings

    db.add(SystemSettings(
        key="auto_delete_expired",
        value=json.dumps({
            "enable_dynamic_delete": True,
            "downloader_id": downloader.id,
            "max_capacity_gb": 1,
            "min_capacity_gb": 0,
            "delete_strategy": "oldest_first",
            "check_tags": False,
            "keep_tags": ["保留"],
        }),
    ))
    db.commit()


def test_capacity_delete_rechecks_keep_tag_on_qb(monkeypatch):
    """列表里还没有保留标签，真正删除前 qB 读到了新标签，就不能删。"""
    from services.scheduler import check_dynamic_delete

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    _enable_capacity(db, downloader)
    rule = _managed_rule(db, downloader)
    _bind_managed_history(db, downloader, rule, "a")
    _bind_managed_history(db, downloader, rule, "b")
    db.commit()
    deleted = []
    rows = [_completed("a", 1), _completed("b", 2)]

    async def listing(_downloader, fresh=False):
        return rows

    def lookup(_downloader, info_hash, fresh=False):
        assert fresh is True
        assert _downloader.type == "qbittorrent"
        row = dict(next(item for item in rows if item["hash"] == info_hash))
        if info_hash == "a":
            row["tags"] = ["保留"]
        return row

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append(info_hash)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    monkeypatch.setattr("services.downloader.lookup_torrent", lookup)
    monkeypatch.setattr("services.downloader.delete_torrent", remove)
    monkeypatch.setattr("services.scheduler.downloader_still_accepts_automation", lambda *_args, **_kwargs: True)
    asyncio.run(check_dynamic_delete())
    assert deleted == ["b"]
    db.close()


def test_capacity_delete_stops_if_disabled_during_recheck(monkeypatch):
    """异步复核期间停用下载器后，不再删除当前种子，也不再删后面的种子。"""
    from services.scheduler import check_dynamic_delete

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    _enable_capacity(db, downloader)
    rule = _managed_rule(db, downloader)
    _bind_managed_history(db, downloader, rule, "a")
    _bind_managed_history(db, downloader, rule, "b")
    db.commit()
    deleted = []
    rows = [_completed("a", 1), _completed("b", 2)]
    accepts = {"ok": True}

    async def listing(_downloader, fresh=False):
        return rows

    def lookup(_downloader, info_hash, fresh=False):
        accepts["ok"] = False
        return dict(next(item for item in rows if item["hash"] == info_hash))

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append(info_hash)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    monkeypatch.setattr("services.downloader.lookup_torrent", lookup)
    monkeypatch.setattr("services.downloader.delete_torrent", remove)
    monkeypatch.setattr(
        "services.scheduler.downloader_still_accepts_automation",
        lambda *_args, **_kwargs: accepts["ok"],
    )
    asyncio.run(check_dynamic_delete())
    assert deleted == []
    db.close()


def test_unregistered_delete_rechecks_keep_tag_on_qb(monkeypatch):
    import json
    from models import SystemSettings
    from services.scheduler import check_unregistered_torrents

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    db.add(SystemSettings(
        key="auto_delete_expired",
        value=json.dumps({"auto_delete_unregistered": True, "keep_tags": ["保留"]}),
    ))
    db.commit()
    deleted = []
    rows = [
        {"hash": "a", "name": "a", "tags": []},
        {"hash": "b", "name": "b", "tags": []},
    ]

    async def listing(_downloader, fresh=False):
        return rows

    def lookup(_downloader, info_hash, fresh=False):
        assert fresh is True
        if info_hash == "a":
            return {"hash": "a", "name": "a", "tags": ["保留"]}
        return {"hash": info_hash, "name": info_hash, "tags": []}

    async def flags(_downloader, hashes):
        return {item: True for item in hashes}

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append(info_hash)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    monkeypatch.setattr("services.downloader.lookup_torrent", lookup)
    monkeypatch.setattr("services.scheduler.check_torrents_unregistered", flags)
    monkeypatch.setattr("services.scheduler.delete_torrent", remove)
    monkeypatch.setattr("services.scheduler.downloader_still_accepts_automation", lambda *_args, **_kwargs: True)
    asyncio.run(check_unregistered_torrents())
    assert deleted == ["b"]
    db.close()


def _tr_client_that_fails_first_hash():
    class Torrent:
        def __init__(self, info_hash):
            self.hashString = info_hash
            self.name = info_hash
            self.total_size = 1024 ** 3
            self.progress = 100
            self.status = "seeding"
            self.downloaded_ever = 1024 ** 3
            self.ratio = 1
            self.seconds_seeding = 0

    class Client:
        def get_torrents(self, ids=None):
            info_hash = (ids or ["missing"])[0]
            if info_hash == "a":
                raise TimeoutError("tr down")
            return [Torrent(info_hash)]

    return Client()


def test_capacity_delete_skips_when_transmission_recheck_fails(monkeypatch):
    from services.scheduler import check_dynamic_delete

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="transmission")
    _enable_capacity(db, downloader)
    rule = _managed_rule(db, downloader)
    _bind_managed_history(db, downloader, rule, "a")
    _bind_managed_history(db, downloader, rule, "b")
    db.commit()
    deleted = []

    async def listing(_downloader, fresh=False):
        return [_completed("a", 1), _completed("b", 2)]

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append(info_hash)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    monkeypatch.setattr("services.downloader._get_tr_client", lambda _downloader: _tr_client_that_fails_first_hash())
    monkeypatch.setattr("services.downloader.delete_torrent", remove)
    monkeypatch.setattr("services.scheduler.downloader_still_accepts_automation", lambda *_args, **_kwargs: True)
    asyncio.run(check_dynamic_delete())
    assert deleted == ["b"]
    db.close()


def test_unregistered_delete_skips_when_transmission_recheck_fails(monkeypatch):
    import json
    from models import SystemSettings
    from services.scheduler import check_unregistered_torrents

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="transmission")
    db.add(SystemSettings(
        key="auto_delete_expired",
        value=json.dumps({"auto_delete_unregistered": True, "keep_tags": ["保留"]}),
    ))
    db.commit()
    deleted = []

    async def listing(_downloader, fresh=False):
        return [
            {"hash": "a", "name": "a", "tags": []},
            {"hash": "b", "name": "b", "tags": []},
        ]

    async def flags(_downloader, hashes):
        return {item: True for item in hashes}

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append(info_hash)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    monkeypatch.setattr("services.downloader._get_tr_client", lambda _downloader: _tr_client_that_fails_first_hash())
    monkeypatch.setattr("services.scheduler.check_torrents_unregistered", flags)
    monkeypatch.setattr("services.scheduler.delete_torrent", remove)
    monkeypatch.setattr("services.scheduler.downloader_still_accepts_automation", lambda *_args, **_kwargs: True)
    asyncio.run(check_unregistered_torrents())
    assert deleted == ["b"]
    db.close()


def test_qb_disk_gate_does_not_reuse_default_disk(monkeypatch):
    from services.downloader import _sync_get_qb_disk_space_info
    from services.scheduler import disk_free_blocks_push

    monkeypatch.setattr(
        "services.downloader.get_qb_snapshot",
        lambda *_args, **_kwargs: {"disk_info": {"free_space_gb": 500, "free_space_bytes": 1}},
    )
    monkeypatch.setattr("services.downloader._qb_default_save_path", lambda _downloader: r"D:\downloads")
    downloader = SimpleNamespace(type="qbittorrent", id=1)
    other = _sync_get_qb_disk_space_info(downloader, fresh=True, save_path="/mnt/small")
    assert other["path_unsupported"] is True
    assert "free_space_gb" not in other
    same = _sync_get_qb_disk_space_info(downloader, fresh=True, save_path="D:/downloads/")
    assert same["free_space_gb"] == 500
    monkeypatch.setattr("services.downloader._qb_default_save_path", lambda _downloader: "")
    unknown = _sync_get_qb_disk_space_info(downloader, fresh=True, save_path="/mnt/small")
    assert unknown["path_unsupported"] is True
    assert "free_space_gb" not in unknown
    blocked = asyncio.run(disk_free_blocks_push(downloader, {"min_free_space_gb": 50}, "/mnt/small"))
    assert blocked is True


def test_transmission_disk_gate_queries_save_path(monkeypatch):
    from services.downloader import _sync_get_tr_disk_space_info
    from services.scheduler import disk_free_blocks_push

    calls = []

    class Client:
        def get_session(self):
            return SimpleNamespace(download_dir="/downloads")

        def free_space(self, path):
            calls.append(path)
            if path == "/mnt/small":
                return 5 * 1024 ** 3
            if path == "/downloads":
                return 500 * 1024 ** 3
            return None

    monkeypatch.setattr("services.downloader._get_tr_client", lambda _downloader: Client())
    downloader = SimpleNamespace(type="transmission", id=1)
    info = _sync_get_tr_disk_space_info(downloader, "/mnt/small")
    assert info["free_space_gb"] == 5
    assert info["checked_path"] == "/mnt/small"
    blocked = asyncio.run(disk_free_blocks_push(downloader, {"min_free_space_gb": 50}, "/mnt/small"))
    default_ok = asyncio.run(disk_free_blocks_push(downloader, {"min_free_space_gb": 50}, None))
    failed = _sync_get_tr_disk_space_info(downloader, "/mnt/missing")
    assert blocked is True
    assert default_ok is False
    assert "free_space_gb" not in failed
    assert calls == ["/mnt/small", "/mnt/small", "/downloads", "/mnt/missing"]


class _Stamp:
    def __init__(self, ts):
        self._ts = ts

    def timestamp(self):
        return self._ts


def _tr_goal_torrent(seeded_seconds, finished_at):
    class Torrent:
        hashString = "goalhash"
        name = "goal"
        total_size = 10
        date_added = _Stamp(finished_at - 3600)
        ratio = 0.2
        status = "seeding"
        progress = 100
        downloaded_ever = 10
        uploaded_ever = 1
        date_done = _Stamp(finished_at)
        activity_date = _Stamp(finished_at)
        seconds_seeding = seeded_seconds
        rate_upload = 0
        rate_download = 0

    class Client:
        def get_torrents(self, ids=None):
            return [Torrent()]

    return Client()


def test_transmission_seed_goal_recheck_uses_real_seeding_time(monkeypatch):
    import json
    from models import SystemSettings
    from services.downloader import _sync_get_tr_all_torrents, _sync_get_tr_torrent_info_with_tags
    from services.scheduler import check_seed_goal_delete

    finished_at = 1_700_000_000 - 48 * 3600
    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="transmission")
    db.add(SystemSettings(
        key="auto_delete_expired",
        value=json.dumps({
            "enable_seed_goal_delete": True,
            "seed_goal_match": "any",
            "seed_goal_hours": 24,
            "seed_goal_ratio": 0,
            "seed_goal_inactive_hours": 0,
            "keep_tags": [],
        }),
    ))
    rule = _managed_rule(db, downloader)
    _bind_managed_history(db, downloader, rule, "goalhash")
    db.commit()
    deleted = []
    client = _tr_goal_torrent(24 * 3600, finished_at)
    monkeypatch.setattr("services.downloader._get_tr_client", lambda _downloader: client)
    batch = _sync_get_tr_all_torrents(downloader)
    single = _sync_get_tr_torrent_info_with_tags(downloader, "goalhash")
    assert single["seeding_time"] == batch[0]["seeding_time"] == 24 * 3600
    assert single["ratio"] == batch[0]["ratio"] == 0.2
    assert single["completion_on"] == batch[0]["completion_on"] == finished_at
    assert single["last_activity"] == batch[0]["last_activity"] == finished_at
    assert single["upspeed"] == single["dlspeed"] == 0

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append(info_hash)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.delete_torrent", remove)
    asyncio.run(check_seed_goal_delete())
    assert deleted == ["goalhash"]
    db.close()


def test_transmission_zero_seeding_time_is_not_completion_age(monkeypatch):
    import json
    from models import SystemSettings
    from services.downloader import _sync_get_tr_all_torrents, _sync_get_tr_torrent_info_with_tags
    from services.scheduler import check_seed_goal_delete

    finished_at = 1_700_000_000 - 48 * 3600
    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="transmission")
    db.add(SystemSettings(
        key="auto_delete_expired",
        value=json.dumps({
            "enable_seed_goal_delete": True,
            "seed_goal_match": "any",
            "seed_goal_hours": 24,
            "seed_goal_ratio": 0,
            "seed_goal_inactive_hours": 0,
            "keep_tags": [],
        }),
    ))
    rule = _managed_rule(db, downloader)
    _bind_managed_history(db, downloader, rule, "goalhash")
    db.commit()
    deleted = []
    client = _tr_goal_torrent(0, finished_at)
    monkeypatch.setattr("services.downloader._get_tr_client", lambda _downloader: client)
    batch = _sync_get_tr_all_torrents(downloader)
    single = _sync_get_tr_torrent_info_with_tags(downloader, "goalhash")
    assert batch[0]["seeding_time"] == single["seeding_time"] == 0
    assert batch[0]["completion_on"] == finished_at

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append(info_hash)
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.delete_torrent", remove)
    asyncio.run(check_seed_goal_delete())
    assert deleted == []
    db.close()


def test_seed_goal_master_switch_blocks_delete(monkeypatch):
    """总开关关闭时，做种达标即使单独打开也不删。"""
    import json
    from models import SystemSettings
    from services.scheduler import check_seed_goal_delete

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    db.add(SystemSettings(
        key="auto_delete_expired",
        value=json.dumps({
            "enabled": False,
            "enable_seed_goal_delete": True,
            "seed_goal_match": "any",
            "seed_goal_ratio": 2,
            "keep_tags": [],
        }),
    ))
    rule = _managed_rule(db, downloader)
    _bind_managed_history(db, downloader, rule, "high")
    db.commit()
    deleted = []

    async def listing(_downloader, fresh=False):
        return [{
            "hash": "high",
            "name": "high",
            "progress": 100,
            "is_completed": True,
            "ratio": 3,
            "seeding_time": 0,
            "tags": [],
        }]

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append((info_hash, delete_files))
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    monkeypatch.setattr("services.scheduler.delete_torrent", remove)
    asyncio.run(check_seed_goal_delete())
    assert deleted == []
    db.close()


def test_seed_goal_stops_when_switch_turns_off_before_delete(monkeypatch):
    """这一轮已经开始后关掉做种达标，删文件前会再看一次，不再删。"""
    import json
    from models import SystemSettings
    from services.scheduler import check_seed_goal_delete

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="qbittorrent")
    db.add(SystemSettings(
        key="auto_delete_expired",
        value=json.dumps({
            "enabled": True,
            "enable_seed_goal_delete": True,
            "seed_goal_match": "any",
            "seed_goal_ratio": 2,
            "keep_tags": [],
        }),
    ))
    rule = _managed_rule(db, downloader)
    _bind_managed_history(db, downloader, rule, "high")
    db.commit()
    deleted = []

    async def listing(_downloader, fresh=False):
        return [{
            "hash": "high",
            "name": "high",
            "progress": 100,
            "is_completed": True,
            "ratio": 3,
            "seeding_time": 0,
            "tags": [],
        }]

    async def lookup(_downloader, info_hash, fresh=False):
        probe = factory()
        row = probe.query(SystemSettings).filter(SystemSettings.key == "auto_delete_expired").one()
        saved = json.loads(row.value)
        saved["enable_seed_goal_delete"] = False
        row.value = json.dumps(saved)
        probe.commit()
        probe.close()
        return {
            "hash": info_hash,
            "name": info_hash,
            "progress": 100,
            "is_completed": True,
            "ratio": 3,
            "seeding_time": 0,
            "tags": [],
        }

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append((info_hash, delete_files))
        return True

    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.get_all_torrents_with_details", listing)
    monkeypatch.setattr("services.scheduler.get_torrent_info_with_tags", lookup)
    monkeypatch.setattr("services.scheduler.delete_torrent", remove)
    asyncio.run(check_seed_goal_delete())
    assert deleted == []
    db.close()


def test_transmission_labels_protect_keep_tag(monkeypatch):
    import json
    from models import SystemSettings
    from services.downloader import _sync_get_tr_all_torrents, _sync_get_tr_torrent_info_with_tags
    from services.scheduler import check_seed_goal_delete

    class Torrent:
        hashString = "goalhash"
        name = "goal"
        total_size = 10
        progress = 100
        status = "seeding"
        downloaded_ever = 10
        ratio = 3
        seconds_seeding = 0
        labels = ["保留"]

    class Bare:
        hashString = "bare"
        name = "bare"
        total_size = 10
        progress = 100
        status = "seeding"
        downloaded_ever = 10
        ratio = 1

    class Client:
        def __init__(self, torrent):
            self.torrent = torrent

        def get_torrents(self, ids=None):
            return [self.torrent]

    factory = _factory()
    db = factory()
    downloader = _downloader(db, kind="transmission")
    db.add(SystemSettings(
        key="auto_delete_expired",
        value=json.dumps({
            "enabled": True,
            "enable_seed_goal_delete": True,
            "seed_goal_match": "any",
            "seed_goal_ratio": 2,
        }),
    ))
    rule = _managed_rule(db, downloader)
    _bind_managed_history(db, downloader, rule, "goalhash")
    db.commit()
    labeled = Client(Torrent())
    monkeypatch.setattr("services.downloader._get_tr_client", lambda _downloader: labeled)
    batch = _sync_get_tr_all_torrents(downloader)
    single = _sync_get_tr_torrent_info_with_tags(downloader, "goalhash")
    assert batch[0]["tags"] == single["tags"] == ["保留"]
    bare = Client(Bare())
    monkeypatch.setattr("services.downloader._get_tr_client", lambda _downloader: bare)
    assert _sync_get_tr_all_torrents(downloader)[0]["tags"] == []

    deleted = []

    async def remove(_downloader, info_hash, delete_files=True, **_kwargs):
        deleted.append((info_hash, delete_files))
        return True

    monkeypatch.setattr("services.downloader._get_tr_client", lambda _downloader: labeled)
    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    monkeypatch.setattr("services.scheduler.delete_torrent", remove)
    asyncio.run(check_seed_goal_delete())
    assert deleted == []
    db.close()


def _shared_factory():
    from sqlalchemy.pool import StaticPool

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine)


class _TrackedTorrent:
    def __init__(self, labels=None, ratio=3):
        self.hashString = "goalhash"
        self.name = "goal"
        self.total_size = 10
        self.progress = 100
        self.status = "seeding"
        self.downloaded_ever = 10
        self.ratio = ratio
        self.seconds_seeding = 0
        self.labels = list(labels or [])


class _TrackedClient:
    def __init__(self, torrent):
        self.torrent = torrent
        self.removed = []

    def get_torrents(self, ids=None):
        return [self.torrent]

    def remove_torrent(self, ids=None, delete_data=None):
        self.removed.append({"ids": ids, "delete_data": delete_data})


def _seed_goal_settings(db, **extra):
    import json
    from models import SystemSettings

    payload = {
        "enabled": True,
        "enable_seed_goal_delete": True,
        "seed_goal_match": "any",
        "seed_goal_ratio": 2,
        "seed_goal_hours": 0,
        "seed_goal_inactive_hours": 0,
        "keep_tags": ["保留"],
    }
    payload.update(extra)
    db.add(SystemSettings(key="auto_delete_expired", value=json.dumps(payload)))
    db.commit()


def _save_seed_goal_settings(factory, **changes):
    import json
    from models import SystemSettings

    probe = factory()
    row = probe.query(SystemSettings).filter(SystemSettings.key == "auto_delete_expired").one()
    saved = json.loads(row.value)
    saved.update(changes)
    row.value = json.dumps(saved)
    probe.commit()
    probe.close()


def test_seed_goal_rechecks_new_keep_tag_and_ratio_before_send(monkeypatch):
    """复核期间改成保留「归档」，或把分享率门槛从 2 调到 4，都不再发删除。"""
    from services.downloader import _sync_get_tr_torrent_info_with_tags
    from services.scheduler import check_seed_goal_delete

    def run(labels, mutate):
        factory = _shared_factory()
        db = factory()
        downloader = _downloader(db, kind="transmission")
        _seed_goal_settings(db)
        rule = _managed_rule(db, downloader)
        _bind_managed_history(db, downloader, rule, "goalhash")
        db.commit()
        client = _TrackedClient(_TrackedTorrent(labels=labels, ratio=3))
        changed = {"done": False}

        def read_one(dl, info_hash):
            info = _sync_get_tr_torrent_info_with_tags(dl, info_hash)
            if not changed["done"]:
                changed["done"] = True
                mutate(factory)
            return info

        monkeypatch.setattr("services.downloader._get_tr_client", lambda _dl: client)
        monkeypatch.setattr("services.downloader._sync_get_tr_torrent_info_with_tags", read_one)
        monkeypatch.setattr("services.scheduler.SessionLocal", factory)
        asyncio.run(check_seed_goal_delete())
        db.close()
        return client.removed

    assert run(["归档"], lambda factory: _save_seed_goal_settings(factory, keep_tags=["保留", "归档"])) == []
    assert run([], lambda factory: _save_seed_goal_settings(factory, seed_goal_ratio=4)) == []


def test_queued_seed_goal_delete_uses_settings_at_send_time(monkeypatch):
    """删除已排进线程池后把分享率门槛调高，工作线程发出请求前不再删除。"""
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from services.downloader import delete_torrent
    from services.scheduler import seed_goal_send_allowed

    factory = _shared_factory()
    db = factory()
    downloader = _downloader(db, kind="transmission")
    _seed_goal_settings(db)
    db.commit()
    for field in ("type", "host", "port", "username", "password", "use_ssl", "id", "is_active"):
        getattr(downloader, field, None)
    client = _TrackedClient(_TrackedTorrent(ratio=3))
    monkeypatch.setattr("services.downloader._get_tr_client", lambda _dl: client)
    monkeypatch.setattr("services.scheduler.SessionLocal", factory)

    async def main():
        loop = asyncio.get_running_loop()
        pool = ThreadPoolExecutor(max_workers=1)
        loop.set_default_executor(pool)
        started = threading.Event()
        release = threading.Event()
        queued = threading.Event()
        submits = {"n": 0}
        original_submit = pool.submit

        def tracking_submit(fn, /, *args, **kwargs):
            future = original_submit(fn, *args, **kwargs)
            submits["n"] += 1
            if submits["n"] >= 2:
                queued.set()
            return future

        pool.submit = tracking_submit

        def occupy():
            started.set()
            release.wait(5)

        occupy_task = loop.run_in_executor(None, occupy)
        while not started.is_set():
            await asyncio.sleep(0.01)
        delete_task = asyncio.create_task(delete_torrent(
            downloader,
            "goalhash",
            delete_files=True,
            before_send=lambda client: seed_goal_send_allowed(downloader, "goalhash", "normal", client),
        ))
        for _ in range(200):
            if queued.is_set():
                break
            await asyncio.sleep(0.01)
        assert queued.is_set()
        _save_seed_goal_settings(factory, seed_goal_ratio=4)
        release.set()
        result = await delete_task
        await occupy_task
        pool.shutdown(wait=True)
        return result

    assert asyncio.run(main()) is False
    assert client.removed == []
    db.close()


def test_seed_goal_send_still_deletes_when_latest_settings_match(monkeypatch):
    from services.downloader import delete_torrent
    from services.scheduler import seed_goal_send_allowed

    factory = _shared_factory()
    db = factory()
    downloader = _downloader(db, kind="transmission")
    _seed_goal_settings(db)
    db.commit()
    for field in ("type", "host", "port", "username", "password", "use_ssl", "id", "is_active"):
        getattr(downloader, field, None)
    client = _TrackedClient(_TrackedTorrent(ratio=3))
    monkeypatch.setattr("services.downloader._get_tr_client", lambda _dl: client)
    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    result = asyncio.run(delete_torrent(
        downloader,
        "goalhash",
        delete_files=True,
        before_send=lambda client: seed_goal_send_allowed(downloader, "goalhash", "normal", client),
    ))
    assert result is True
    assert client.removed == [{"ids": ["goalhash"], "delete_data": True}]
    db.close()


def _prepare_goal_downloader(kind):
    factory = _shared_factory()
    db = factory()
    downloader = _downloader(db, kind=kind)
    _seed_goal_settings(db)
    for field in ("type", "host", "port", "username", "password", "use_ssl", "id", "is_active"):
        getattr(downloader, field, None)
    return factory, db, downloader


def _goal_before_send(downloader):
    from services.scheduler import seed_goal_send_allowed

    return lambda client: seed_goal_send_allowed(downloader, "goalhash", "normal", client)


def test_manual_delete_ignores_seed_goal_settings(monkeypatch):
    """手动删除不读做种达标设置，总开关关掉也照常发出删除。"""
    from services.downloader import delete_torrent

    factory = _shared_factory()
    db = factory()
    downloader = _downloader(db, kind="transmission")
    _seed_goal_settings(db, enabled=False)
    for field in ("type", "host", "port", "username", "password", "use_ssl", "id", "is_active"):
        getattr(downloader, field, None)
    client = _TrackedClient(_TrackedTorrent(ratio=3))
    monkeypatch.setattr("services.downloader._get_tr_client", lambda _dl: client)
    result = asyncio.run(delete_torrent(downloader, "goalhash", delete_files=True))
    assert result is True
    assert client.removed == [{"ids": ["goalhash"], "delete_data": True}]
    db.close()


def test_last_torrent_lookup_sees_settings_saved_during_the_read(monkeypatch):
    """最后一次查种子期间关掉开关、加上保留标签或提高门槛，两种下载器都不发删除。"""
    from services.downloader import delete_torrent
    from services import qb_pool

    cases = (
        ("transmission", {}, lambda factory: _save_seed_goal_settings(factory, enabled=False)),
        ("qbittorrent", {}, lambda factory: _save_seed_goal_settings(factory, enabled=False)),
        (
            "transmission",
            {"labels": ["归档"]},
            lambda factory: _save_seed_goal_settings(factory, keep_tags=["保留", "归档"]),
        ),
        (
            "qbittorrent",
            {"tags": "归档"},
            lambda factory: _save_seed_goal_settings(factory, keep_tags=["保留", "归档"]),
        ),
        ("transmission", {}, lambda factory: _save_seed_goal_settings(factory, seed_goal_ratio=4)),
        ("qbittorrent", {}, lambda factory: _save_seed_goal_settings(factory, seed_goal_ratio=4)),
    )

    for kind, torrent_kwargs, mutate in cases:
        factory, db, downloader = _prepare_goal_downloader(kind)
        monkeypatch.setattr("services.scheduler.SessionLocal", factory)
        if kind == "transmission":
            client = _TrackedClient(_TrackedTorrent(ratio=3, **torrent_kwargs))

            def get_torrents(ids=None, _client=client, _mutate=mutate, _factory=factory):
                _mutate(_factory)
                return [_client.torrent]

            client.get_torrents = get_torrents
            monkeypatch.setattr("services.downloader._get_tr_client", lambda _dl, _client=client: _client)
            result = asyncio.run(delete_torrent(
                downloader, "goalhash", delete_files=True, before_send=_goal_before_send(downloader),
            ))
            assert result is False
            assert client.removed == []
        else:
            qb_pool.reset_for_tests()
            deleted = []

            class QbTorrent:
                hash = "goalhash"
                name = "goal"
                size = 10
                added_on = 1
                ratio = 3
                state = "uploading"
                progress = 1
                downloaded = 10
                uploaded = 30
                tags = torrent_kwargs.get("tags", "")
                completion_on = 1
                last_activity = 1
                seeding_time = 0
                upspeed = 0
                dlspeed = 0

            class QbClient:
                def auth_log_in(self):
                    return None

                def torrents_info(self, torrent_hashes=None):
                    mutate(factory)
                    return [QbTorrent()]

                def torrents_delete(self, torrent_hashes=None, delete_files=None):
                    deleted.append({"hashes": torrent_hashes, "delete_files": delete_files})

            monkeypatch.setattr(qb_pool, "_new_client", lambda _dl: QbClient())
            result = asyncio.run(delete_torrent(
                downloader, "goalhash", delete_files=True, before_send=_goal_before_send(downloader),
            ))
            assert result is False
            assert deleted == []
            qb_pool.reset_for_tests()
        db.close()


def test_transmission_client_init_uses_settings_saved_while_connecting(monkeypatch):
    """Transmission 删除客户端还在初始化时关掉总开关，建连完成并查完种子后不再删除。"""
    from services.downloader import delete_torrent

    factory, db, downloader = _prepare_goal_downloader("transmission")
    client = _TrackedClient(_TrackedTorrent(ratio=3))

    def connect(_dl):
        _save_seed_goal_settings(factory, enabled=False)
        return client

    monkeypatch.setattr("services.downloader._get_tr_client", connect)
    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    result = asyncio.run(delete_torrent(
        downloader, "goalhash", delete_files=True, before_send=_goal_before_send(downloader),
    ))
    assert result is False
    assert client.removed == []
    db.close()


def test_qb_retry_rechecks_settings_before_the_second_delete(monkeypatch):
    """qB 第一次删除因登录失效失败后，重新登录期间关掉开关，第二次不再发删除。"""
    from services.downloader import delete_torrent
    from services import qb_pool

    class Forbidden403Error(Exception):
        pass

    factory, db, downloader = _prepare_goal_downloader("qbittorrent")
    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    qb_pool.reset_for_tests()
    clients = []

    class QbTorrent:
        hash = "goalhash"
        name = "goal"
        size = 10
        added_on = 1
        ratio = 3
        state = "uploading"
        progress = 1
        downloaded = 10
        uploaded = 30
        tags = ""
        completion_on = 1
        last_activity = 1
        seeding_time = 0
        upspeed = 0
        dlspeed = 0

    class QbClient:
        def __init__(self):
            self.deleted = []

        def auth_log_in(self):
            if len(clients) >= 2:
                _save_seed_goal_settings(factory, enabled=False)

        def torrents_info(self, torrent_hashes=None):
            return [QbTorrent()]

        def torrents_delete(self, torrent_hashes=None, delete_files=None):
            self.deleted.append({"hashes": torrent_hashes, "delete_files": delete_files})
            if len(clients) == 1:
                raise Forbidden403Error("forbidden")

    def new_client(_dl):
        client = QbClient()
        clients.append(client)
        return client

    monkeypatch.setattr(qb_pool, "_new_client", new_client)
    result = asyncio.run(delete_torrent(
        downloader, "goalhash", delete_files=True, before_send=_goal_before_send(downloader),
    ))
    assert result is False
    assert clients[0].deleted == [{"hashes": "goalhash", "delete_files": True}]
    assert clients[1].deleted == []
    qb_pool.reset_for_tests()
    db.close()


def test_qb_seed_goal_send_still_deletes_when_latest_settings_match(monkeypatch):
    from services.downloader import delete_torrent
    from services import qb_pool

    factory, db, downloader = _prepare_goal_downloader("qbittorrent")
    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    qb_pool.reset_for_tests()
    deleted = []

    class QbTorrent:
        hash = "goalhash"
        name = "goal"
        size = 10
        added_on = 1
        ratio = 3
        state = "uploading"
        progress = 1
        downloaded = 10
        uploaded = 30
        tags = ""
        completion_on = 1
        last_activity = 1
        seeding_time = 0
        upspeed = 0
        dlspeed = 0

    class QbClient:
        def auth_log_in(self):
            return None

        def torrents_info(self, torrent_hashes=None):
            return [QbTorrent()]

        def torrents_delete(self, torrent_hashes=None, delete_files=None):
            deleted.append({"hashes": torrent_hashes, "delete_files": delete_files})

    monkeypatch.setattr(qb_pool, "_new_client", lambda _dl: QbClient())
    result = asyncio.run(delete_torrent(
        downloader, "goalhash", delete_files=True, before_send=_goal_before_send(downloader),
    ))
    assert result is True
    assert deleted == [{"hashes": "goalhash", "delete_files": True}]
    qb_pool.reset_for_tests()
    db.close()


def _install_qb_sdk_http(monkeypatch, on_second_login=None):
    """用真实 qB SDK 的请求层做桩。403 由 HTTP 响应返回，不在 torrents_delete 外面抛。"""
    import json
    from requests import Response, Session

    seen = {"login": 0, "info": 0, "delete": []}
    torrent = {
        "hash": "goalhash",
        "name": "goal",
        "size": 10,
        "added_on": 1,
        "ratio": 3,
        "state": "uploading",
        "progress": 1,
        "downloaded": 10,
        "uploaded": 30,
        "tags": "",
        "completion_on": 1,
        "last_activity": 1,
        "seeding_time": 0,
        "upspeed": 0,
        "dlspeed": 0,
    }

    def request(_self, method, url, **kwargs):
        target = str(url)
        response = Response()
        response.status_code = 200
        response.encoding = "utf-8"
        response.url = target
        response.reason = "OK"
        body = b""
        if str(method).lower() == "head":
            pass
        elif target.endswith("/auth/login"):
            seen["login"] += 1
            if seen["login"] == 2 and on_second_login is not None:
                on_second_login()
            body = b"Ok."
        elif target.endswith("/torrents/info"):
            seen["info"] += 1
            body = json.dumps([torrent]).encode()
        elif target.endswith("/torrents/delete"):
            payload = dict(kwargs.get("data") or {})
            seen["delete"].append(payload)
            if len(seen["delete"]) == 1:
                response.status_code = 403
                response.reason = "Forbidden"
                body = b"Forbidden"
        response._content = body
        return response

    monkeypatch.setattr(Session, "request", request)
    return seen


def _wrap_qb_clients(monkeypatch):
    from services import qb_pool

    created = []
    original = qb_pool._new_client

    def new_client(downloader):
        client = original(downloader)
        created.append(client)
        return client

    monkeypatch.setattr(qb_pool, "_new_client", new_client)
    qb_pool.reset_for_tests()
    return created


def _delete_files_requested(payload):
    value = payload.get("deleteFiles")
    return value is True or str(value).lower() == "true"


def test_seed_goal_qb_sdk_403_does_not_replay_after_switch_off(monkeypatch):
    """真实 SDK 收到删除 403 后会自己重登重发。重登期间关掉总开关时，不能再发第二次。"""
    from services.downloader import delete_torrent

    factory, db, downloader = _prepare_goal_downloader("qbittorrent")
    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    created = _wrap_qb_clients(monkeypatch)
    seen = _install_qb_sdk_http(
        monkeypatch,
        on_second_login=lambda: _save_seed_goal_settings(factory, enabled=False),
    )
    result = asyncio.run(delete_torrent(
        downloader, "goalhash", delete_files=True, before_send=_goal_before_send(downloader),
    ))
    assert result is False
    assert len(created) == 2
    assert seen["info"] == 2
    assert len(seen["delete"]) == 1
    assert _delete_files_requested(seen["delete"][0])
    from services import qb_pool
    qb_pool.reset_for_tests()
    db.close()


def test_seed_goal_qb_sdk_403_retries_only_after_recheck(monkeypatch):
    """403 之后设置仍然达标时，可以再发一次，但必须先再查一次种子。"""
    from services.downloader import delete_torrent
    from services import qb_pool

    factory, db, downloader = _prepare_goal_downloader("qbittorrent")
    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    created = _wrap_qb_clients(monkeypatch)
    seen = _install_qb_sdk_http(monkeypatch)
    result = asyncio.run(delete_torrent(
        downloader, "goalhash", delete_files=True, before_send=_goal_before_send(downloader),
    ))
    assert result is True
    assert len(created) == 2
    assert seen["info"] == 2
    assert len(seen["delete"]) == 2
    assert all(_delete_files_requested(item) for item in seen["delete"])
    qb_pool.reset_for_tests()
    db.close()


def test_manual_qb_delete_still_allows_sdk_403_replay(monkeypatch):
    """手动删除仍走 SDK。同一次删除调用里的 403 重发不经过做种达标复核。"""
    from services.downloader import delete_torrent
    from services import qb_pool

    factory, db, downloader = _prepare_goal_downloader("qbittorrent")
    created = _wrap_qb_clients(monkeypatch)
    seen = _install_qb_sdk_http(
        monkeypatch,
        on_second_login=lambda: _save_seed_goal_settings(factory, enabled=False),
    )
    result = asyncio.run(delete_torrent(downloader, "goalhash", delete_files=True))
    assert result is True
    assert len(created) == 1
    assert seen["info"] == 0
    assert len(seen["delete"]) == 2
    assert all(_delete_files_requested(item) for item in seen["delete"])
    qb_pool.reset_for_tests()
    db.close()


def _install_qb_adapter_redirect(monkeypatch, status, on_first_redirect=None):
    """在 HTTPAdapter.send 返回同源 307/308，让 Requests 自己的跳转逻辑有机会重发 POST。"""
    import json
    from requests import Response
    from requests.adapters import HTTPAdapter
    from requests.structures import CaseInsensitiveDict

    seen = {"info": 0, "delete": []}
    torrent = {
        "hash": "goalhash",
        "name": "goal",
        "size": 10,
        "added_on": 1,
        "ratio": 3,
        "state": "uploading",
        "progress": 1,
        "downloaded": 10,
        "uploaded": 30,
        "tags": "",
        "completion_on": 1,
        "last_activity": 1,
        "seeding_time": 0,
        "upspeed": 0,
        "dlspeed": 0,
    }

    def send(_self, request, **_kwargs):
        url = str(request.url)
        response = Response()
        response.request = request
        response.url = url
        response.encoding = "utf-8"
        response.status_code = 200
        response.reason = "OK"
        response.headers = CaseInsensitiveDict()
        body = b""
        if str(request.method).lower() == "head":
            pass
        elif url.endswith("/auth/login"):
            body = b"Ok."
        elif url.endswith("/torrents/info"):
            seen["info"] += 1
            body = json.dumps([torrent]).encode()
        elif url.endswith("/torrents/delete"):
            raw = request.body or b""
            if isinstance(raw, str):
                raw = raw.encode()
            seen["delete"].append(raw)
            if len(seen["delete"]) == 1:
                response.status_code = status
                response.reason = "Redirect"
                response.headers["Location"] = url
                if on_first_redirect is not None:
                    on_first_redirect()
            else:
                body = b"Ok."
        response._content = body
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    return seen


def _body_deletes_files(raw):
    text = raw.decode() if isinstance(raw, bytes) else str(raw)
    lowered = text.lower()
    return "deletefiles=true" in lowered


@pytest.mark.parametrize("status", [307, 308])
def test_seed_goal_qb_redirect_is_not_replayed(monkeypatch, status):
    """反代返回 307/308 时不自动重发删除，也不把这次跳转记成删除成功。"""
    from services.downloader import delete_torrent
    from services import qb_pool

    factory, db, downloader = _prepare_goal_downloader("qbittorrent")
    monkeypatch.setattr("services.scheduler.SessionLocal", factory)
    created = _wrap_qb_clients(monkeypatch)
    seen = _install_qb_adapter_redirect(
        monkeypatch,
        status,
        on_first_redirect=lambda: _save_seed_goal_settings(factory, enabled=False),
    )
    result = asyncio.run(delete_torrent(
        downloader, "goalhash", delete_files=True, before_send=_goal_before_send(downloader),
    ))
    assert result is False
    assert len(created) == 1
    assert seen["info"] == 1
    assert len(seen["delete"]) == 1
    assert _body_deletes_files(seen["delete"][0])
    qb_pool.reset_for_tests()
    db.close()


def test_manual_qb_delete_still_follows_redirect(monkeypatch):
    """手动删除仍允许 HTTP 客户端跟随 307，不走做种达标的禁跳转。"""
    from services.downloader import delete_torrent
    from services import qb_pool

    factory, db, downloader = _prepare_goal_downloader("qbittorrent")
    created = _wrap_qb_clients(monkeypatch)
    seen = _install_qb_adapter_redirect(
        monkeypatch,
        307,
        on_first_redirect=lambda: _save_seed_goal_settings(factory, enabled=False),
    )
    result = asyncio.run(delete_torrent(downloader, "goalhash", delete_files=True))
    assert result is True
    assert len(created) == 1
    assert seen["info"] == 0
    assert len(seen["delete"]) == 2
    assert all(_body_deletes_files(item) for item in seen["delete"])
    qb_pool.reset_for_tests()
    db.close()
