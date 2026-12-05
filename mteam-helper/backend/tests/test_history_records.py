"""同账号同 torrent_id：复用已删/失败行，不重复 add。"""
import asyncio
import inspect
from unittest.mock import AsyncMock, patch

from sqlalchemy.exc import IntegrityError

from utils.history_records import (
    REUSABLE_HISTORY_STATUSES,
    apply_history_fields,
    commit_history_or_cleanup_orphan,
    is_reusable_status,
    should_skip_existing_favorite,
)



class _Row:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def test_reusable_statuses():
    for status in (
        "deleted",
        "expired_deleted",
        "dynamic_deleted",
        "unregistered_deleted",
        "failed",
        "push_failed",
    ):
        assert is_reusable_status(status) is True
    assert is_reusable_status("downloading") is False
    assert is_reusable_status("pushing") is False
    assert "deleted" in REUSABLE_HISTORY_STATUSES
    assert "push_failed" in REUSABLE_HISTORY_STATUSES


def test_apply_history_fields_updates_existing():
    row = _Row(status="deleted", info_hash="old", torrent_name="old")
    apply_history_fields(row, status="downloading", info_hash="new", torrent_name="fresh")
    assert row.status == "downloading"
    assert row.info_hash == "new"
    assert row.torrent_name == "fresh"


def test_favorite_first_filter_retries_failed_not_terminal():
    """push_failed / failed / unregistered_deleted 走进复用；deleted 等终态仍跳过。"""
    assert should_skip_existing_favorite("push_failed") is False
    assert should_skip_existing_favorite("failed") is False
    assert should_skip_existing_favorite("unregistered_deleted") is False
    for status in ("deleted", "expired_deleted", "dynamic_deleted", "downloading", "seeding"):
        assert should_skip_existing_favorite(status) is True


class _FakeDB:
    def __init__(self, fail: bool = True, info_hash=None):
        self.fail = fail
        self.committed = False
        self.rolled = False
        self.new = [_Row(account_id=1, torrent_id="42", info_hash=info_hash)]

    def commit(self):
        if self.fail:
            # 对齐 SQLAlchemy 2：IntegrityError 后 session.new 被清空
            self.new = []
            raise IntegrityError("INSERT", {}, Exception("UNIQUE"))
        self.committed = True

    def rollback(self):
        self.rolled = True


def _lookup_after_rollback(db, existing):
    def _lookup(session, account_id, torrent_id):
        assert session is db
        assert db.rolled is True
        assert account_id == 1
        assert str(torrent_id) == "42"
        return existing

    return _lookup


def _run_conflict_commit(*, info_hash, existing, downloader=None):
    db = _FakeDB(fail=True, info_hash=info_hash)
    downloader = downloader or object()

    async def run():
        with patch(
            "services.downloader.delete_torrent",
            new=AsyncMock(return_value=True),
        ) as mocked, patch(
            "utils.history_records.find_account_torrent_history",
            side_effect=_lookup_after_rollback(db, existing),
        ) as lookup:
            ok = await commit_history_or_cleanup_orphan(
                db,
                info_hash=info_hash,
                downloader=downloader,
                torrent_name="demo",
            )
            return ok, mocked, lookup

    ok, mocked, lookup = asyncio.run(run())
    assert ok is False
    assert db.rolled is True
    lookup.assert_called_once()
    return mocked, downloader


def test_commit_history_same_hash_conflict_does_not_delete():
    """已有行 info_hash 与本次相同：回滚即可，不得删下载器任务。"""
    mocked, _downloader = _run_conflict_commit(
        info_hash="abc123",
        existing=_Row(info_hash="abc123"),
    )
    mocked.assert_not_awaited()


def test_commit_history_existing_empty_hash_does_not_delete():
    """已有行没有 hash 但是同一 torrent：不得当孤儿删。"""
    mocked, _downloader = _run_conflict_commit(
        info_hash="abc123",
        existing=_Row(info_hash=None),
    )
    mocked.assert_not_awaited()


def test_commit_history_cleans_orphan_on_integrity_error():
    """本次 hash 非空且与已有行不同：只删本次孤儿 hash。"""
    mocked, downloader = _run_conflict_commit(
        info_hash="newhash",
        existing=_Row(info_hash="oldhash"),
    )
    mocked.assert_awaited_once()
    assert mocked.await_args.args[0] is downloader
    assert mocked.await_args.args[1] == "newhash"
    assert mocked.await_args.kwargs.get("delete_files") is True


def test_commit_history_success_does_not_delete():
    db = _FakeDB(fail=False)

    async def run():
        with patch(
            "services.downloader.delete_torrent",
            new=AsyncMock(return_value=True),
        ) as mocked:
            ok = await commit_history_or_cleanup_orphan(
                db,
                info_hash="abc123",
                downloader=object(),
                torrent_name="demo",
            )
            return ok, mocked

    ok, mocked = asyncio.run(run())
    assert ok is True
    assert db.committed is True
    mocked.assert_not_awaited()


def test_history_and_torrents_routers_use_shared_orphan_cleanup():
    from routers import history, torrents

    hist_src = inspect.getsource(history)
    torr_src = inspect.getsource(torrents)
    assert "commit_history_or_cleanup_orphan" in hist_src
    assert "commit_history_or_cleanup_orphan" in torr_src
    assert "is_reusable_status" in torr_src


def test_scheduler_favorite_uses_retry_filter():
    from services import scheduler

    src = inspect.getsource(scheduler.process_favorite_rule)
    assert "should_skip_existing_favorite" in src
    assert "commit_history_or_cleanup_orphan" in src


def _sqlite_session():
    """真实 SQLAlchemy 2 Session + 内存 SQLite，用于复现 IntegrityError 清空 session.new。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from database import Base
    from models import Account, DownloadHistory  # noqa: F401

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    return sessionmaker(bind=engine, autocommit=False, autoflush=False)()


def _seed_account_and_history(db, *, info_hash):
    from models import Account, DownloadHistory

    account = Account(username="hist-orphan")
    db.add(account)
    db.commit()
    db.refresh(account)
    row = DownloadHistory(
        account_id=account.id,
        torrent_id="42",
        torrent_name="seed",
        torrent_size=1,
        status="downloading",
        info_hash=info_hash,
    )
    db.add(row)
    db.commit()
    return account


def _add_conflicting_history(db, account, *, info_hash, name):
    from models import DownloadHistory

    pending = DownloadHistory(
        account_id=account.id,
        torrent_id="42",
        torrent_name=name,
        torrent_size=1,
        status="downloading",
        info_hash=info_hash,
    )
    db.add(pending)
    return pending


def test_real_session_orphan_cleanup_uses_precommit_identity():
    """真实 Session：IntegrityError 清空 session.new 后，异 hash 仍删 B，同 hash 不删。"""
    db = _sqlite_session()
    account = _seed_account_and_history(db, info_hash="hashA")
    downloader = object()

    async def run(info_hash, torrent_name):
        with patch(
            "services.downloader.delete_torrent",
            new=AsyncMock(return_value=True),
        ) as mocked:
            ok = await commit_history_or_cleanup_orphan(
                db,
                info_hash=info_hash,
                downloader=downloader,
                torrent_name=torrent_name,
            )
            return ok, mocked

    _add_conflicting_history(db, account, info_hash="hashB", name="orphan-b")
    ok_b, mocked_b = asyncio.run(run("hashB", "orphan-b"))
    assert ok_b is False
    mocked_b.assert_awaited_once()
    assert mocked_b.await_args.args[0] is downloader
    assert mocked_b.await_args.args[1] == "hashB"
    assert mocked_b.await_args.kwargs.get("delete_files") is True

    _add_conflicting_history(db, account, info_hash="hashA", name="same-a")
    ok_a, mocked_a = asyncio.run(run("hashA", "same-a"))
    assert ok_a is False
    mocked_a.assert_not_awaited()

