"""下载历史：在 (account_id, torrent_id) 唯一约束下复用已删/失败行。"""
from typing import Any, Optional

from sqlalchemy.exc import IntegrityError

from utils.logger import scheduler_logger as logger

REUSABLE_HISTORY_STATUSES = frozenset({
    "deleted",
    "expired_deleted",
    "dynamic_deleted",
    "unregistered_deleted",
    "failed",
    "push_failed",
})

# 收藏监控第一道：调度器失败写入 push_failed；failed 仅兼容旧数据
FAVORITE_RETRY_STATUSES = frozenset({
    "failed",
    "push_failed",
    "unregistered_deleted",
})


def is_reusable_status(status: Optional[str]) -> bool:
    return (status or "") in REUSABLE_HISTORY_STATUSES


def should_skip_existing_favorite(status: Optional[str]) -> bool:
    """收藏监控第一道过滤：push_failed / failed / unregistered_deleted 不跳过，终态仍跳过。"""
    return (status or "") not in FAVORITE_RETRY_STATUSES


def _normalize_info_hash(value: Optional[str]) -> str:
    return (value or "").strip().lower()


def _pending_history_snapshot(db, fallback_info_hash=None):
    """commit 前从待插入历史行取出身份与 hash。

    SQLAlchemy 2 在 IntegrityError 后会清空 session.new，冲突后不能再读 pending。
    """
    account_id = None
    torrent_id = None
    info_hash = fallback_info_hash
    pending = getattr(db, "new", None)
    if pending:
        for obj in pending:
            obj_account_id = getattr(obj, "account_id", None)
            obj_torrent_id = getattr(obj, "torrent_id", None)
            if obj_account_id is not None and obj_torrent_id:
                account_id = obj_account_id
                torrent_id = obj_torrent_id
                obj_hash = getattr(obj, "info_hash", None)
                if obj_hash:
                    info_hash = obj_hash
                break
    return account_id, torrent_id, info_hash


def _should_delete_orphan_hash(existing, info_hash) -> bool:
    """仅当本次 hash 非空且与已有行 hash 不同，才把本次 hash 当孤儿。"""
    current = _normalize_info_hash(info_hash)
    if not current or existing is None:
        return False
    existing_hash = _normalize_info_hash(getattr(existing, "info_hash", None))
    if not existing_hash:
        return False
    return existing_hash != current


async def commit_history_or_cleanup_orphan(db, *, info_hash, downloader, torrent_name) -> bool:
    """提交历史。唯一约束冲突时，仅当本次 hash 与已有行不同才删孤儿。"""
    # IntegrityError 后 session.new 会被清空，必须在 commit 前固化身份与本次 hash
    account_id, torrent_id, current_hash = _pending_history_snapshot(db, info_hash)
    try:
        db.commit()
        return True
    except IntegrityError:
        db.rollback()
        logger.warning("种子已存在下载记录，跳过写入: %s", torrent_name)
        existing = find_account_torrent_history(db, account_id, torrent_id)
        if downloader and _should_delete_orphan_hash(existing, current_hash):
            try:
                from services.downloader import delete_torrent
                removed = await delete_torrent(downloader, current_hash, delete_files=True)
                if removed:
                    logger.warning("已删除刚推送的种子，避免下载器孤儿: %s", torrent_name)
                else:
                    logger.error(
                        "下载记录冲突且无法删除刚推送的种子，下载器可能残留孤儿: %s hash=%s",
                        torrent_name,
                        current_hash,
                    )
            except Exception as exc:
                logger.error("清理刚推送种子失败 %s: %s", torrent_name, exc)
        return False


def apply_history_fields(row: Any, **fields: Any) -> Any:
    """把字段写到已有行上（不 commit）。"""
    for key, value in fields.items():
        setattr(row, key, value)
    return row


def find_account_torrent_history(db, account_id, torrent_id):
    """查找同账号同 torrent_id 的最新一行。"""
    from models import DownloadHistory

    if account_id is None or not torrent_id:
        return None
    return (
        db.query(DownloadHistory)
        .filter(
            DownloadHistory.account_id == account_id,
            DownloadHistory.torrent_id == str(torrent_id),
        )
        .order_by(DownloadHistory.created_at.desc(), DownloadHistory.id.desc())
        .first()
    )
