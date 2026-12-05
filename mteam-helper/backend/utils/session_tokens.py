"""会话 Token：落 SQLite，带 TTL，重启不掉线。"""
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

from database import SessionLocal
from models import AuthSession

BEIJING_TZ = timezone(timedelta(hours=8))
SESSION_TTL = timedelta(days=7)


def beijing_now():
    return datetime.now(BEIJING_TZ).replace(tzinfo=None)


def create_session(user_id: int, username: str, token: str) -> dict:
    expires = beijing_now() + SESSION_TTL
    db = SessionLocal()
    try:
        db.merge(AuthSession(
            token=token,
            user_id=user_id,
            username=username,
            expires_at=expires,
            created_at=beijing_now(),
        ))
        db.commit()
    finally:
        db.close()
    return {"user_id": user_id, "username": username, "expires": expires}


def revoke_session(token: str) -> None:
    if not token:
        return
    db = SessionLocal()
    try:
        session = db.query(AuthSession).filter(AuthSession.token == token).first()
        if session:
            db.delete(session)
            db.commit()
    finally:
        db.close()


def revoke_sessions_for_user(user_id: int) -> int:
    """吊销该用户全部会话（登出 / 改密）。"""
    if not user_id:
        return 0
    db = SessionLocal()
    try:
        deleted = db.query(AuthSession).filter(AuthSession.user_id == user_id).delete()
        db.commit()
        return int(deleted or 0)
    finally:
        db.close()


def validate_token(token: str) -> dict:
    if not token:
        raise HTTPException(status_code=401, detail="未登录或登录已过期")
    db = SessionLocal()
    try:
        session = db.query(AuthSession).filter(AuthSession.token == token).first()
        if not session:
            raise HTTPException(status_code=401, detail="未登录或登录已过期")
        if beijing_now() > session.expires_at:
            db.delete(session)
            db.commit()
            raise HTTPException(status_code=401, detail="登录已过期")
        return {
            "user_id": session.user_id,
            "username": session.username,
            "expires": session.expires_at,
        }
    finally:
        db.close()


# 兼容旧引用：不再使用内存字典
active_tokens: dict = {}
