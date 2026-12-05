"""删除账号时同时删除规则，历史记录只解除关联。"""
from uuid import uuid4

from database import SessionLocal, init_db
from models import Account, DownloadHistory, FilterRule
from routers.accounts import delete_account_with_relations


def test_delete_account_removes_rules_and_detaches_history():
    init_db()
    db = SessionLocal()
    try:
        suffix = uuid4().hex[:8]
        account = Account(username=f"delete-me-{suffix}", api_key="plain-token")
        db.add(account)
        db.commit()
        db.refresh(account)

        torrent_id = f"torrent-{suffix}"
        db.add(FilterRule(account_id=account.id, name=f"免费规则-{suffix}"))
        db.add(DownloadHistory(
            account_id=account.id,
            torrent_id=torrent_id,
            torrent_name="demo",
            torrent_size=1,
            status="downloading",
        ))
        db.commit()
        account_id = account.id

        delete_account_with_relations(db, account)

        assert db.query(Account).filter(Account.id == account_id).first() is None
        assert db.query(FilterRule).filter(FilterRule.account_id == account_id).count() == 0
        history = db.query(DownloadHistory).filter(DownloadHistory.torrent_id == torrent_id).one()
        assert history.account_id is None
    finally:
        db.close()
