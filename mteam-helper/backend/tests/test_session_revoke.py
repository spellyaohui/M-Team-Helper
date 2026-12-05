"""登出应能吊销该用户全部会话。"""
from database import SessionLocal, init_db
from models import AuthSession
from utils.session_tokens import create_session, revoke_sessions_for_user, validate_token


def test_revoke_all_sessions_for_user():
    init_db()
    create_session(42, "alice", "a" * 64)
    create_session(42, "alice", "b" * 64)
    create_session(99, "bob", "c" * 64)

    n = revoke_sessions_for_user(42)
    assert n >= 2

    db = SessionLocal()
    try:
        left = db.query(AuthSession).filter(AuthSession.user_id == 42).count()
        bob = db.query(AuthSession).filter(AuthSession.user_id == 99).count()
    finally:
        db.close()
    assert left == 0
    assert bob >= 1

    from fastapi import HTTPException
    import pytest
    with pytest.raises(HTTPException):
        validate_token("a" * 64)
