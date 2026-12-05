from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from sqlalchemy import Column, Integer, String, DateTime, Boolean, text
from pydantic import BaseModel, Field
from typing import Optional

from database import get_db, Base, engine
from config import settings
from utils.session_tokens import (
    beijing_now,
    create_session,
    revoke_session,
    revoke_sessions_for_user,
    validate_token,
)
from utils.auth_deps import resolve_token_from_credentials
from utils.auth_guard import evaluate_register_access
from utils.login_limiter import login_limiter
from utils.password import hash_password, needs_rehash, verify_password
import secrets

router = APIRouter(prefix="/auth", tags=["认证"])
_bearer = HTTPBearer(auto_error=False)


class User(Base):
    """系统用户"""
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(50), unique=True, index=True)
    password_hash = Column(String(255))
    is_admin = Column(Boolean, default=False)
    created_at = Column(DateTime, default=beijing_now)
    last_login = Column(DateTime, nullable=True)


Base.metadata.create_all(bind=engine)


class LoginRequest(BaseModel):
    username: str
    # 旧账号可能短于 8 位。长度限制只加在注册和新密码上，否则无法登录并升级哈希。
    password: str = Field(min_length=1)


class LoginResponse(BaseModel):
    success: bool
    message: str
    token: str = ""
    username: str = ""


class RegisterRequest(BaseModel):
    username: str
    password: str = Field(min_length=8)
    init_token: Optional[str] = None


def generate_token() -> str:
    return secrets.token_hex(32)


def _client_ip(request: Request) -> str:
    if request.client and request.client.host:
        return request.client.host
    return ""


@router.post("/login", response_model=LoginResponse)
async def login(req: LoginRequest, request: Request, db: Session = Depends(get_db)):
    ip = _client_ip(request)
    if login_limiter.is_blocked(ip, req.username):
        raise HTTPException(status_code=429, detail="登录失败次数过多，请稍后再试")

    user = db.query(User).filter(User.username == req.username).first()

    if not user or not verify_password(req.password, user.password_hash):
        login_limiter.record_failure(ip, req.username)
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    login_limiter.reset(ip, req.username)

    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(req.password)

    token = generate_token()
    create_session(user.id, user.username, token)

    user.last_login = beijing_now()
    db.commit()

    return LoginResponse(
        success=True,
        message="登录成功",
        token=token,
        username=user.username,
    )


@router.post("/register", response_model=LoginResponse)
async def register(req: RegisterRequest, request: Request, db: Session = Depends(get_db)):
    ip = _client_ip(request)
    if login_limiter.is_blocked(ip, req.username):
        raise HTTPException(status_code=429, detail="操作过于频繁，请稍后再试")

    # 空表 UPDATE 仍会拿到 SQLite 写锁，把 count 与 insert 放进同一事务
    db.execute(text("UPDATE users SET id = id WHERE 0"))
    user_count = db.query(User).count()
    access = evaluate_register_access(
        user_count=user_count,
        init_token_configured=settings.MTEAM_INIT_TOKEN,
        provided_token=req.init_token,
        client_host=ip,
        bind_host=settings.HOST,
    )
    if not access.allowed:
        login_limiter.record_failure(ip, req.username)
        raise HTTPException(status_code=access.status_code, detail=access.detail)

    existing = db.query(User).filter(User.username == req.username).first()
    if existing:
        login_limiter.record_failure(ip, req.username)
        raise HTTPException(status_code=400, detail="用户名已存在")

    user = User(
        username=req.username,
        password_hash=hash_password(req.password),
        is_admin=True,
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        login_limiter.record_failure(ip, req.username)
        raise HTTPException(status_code=409, detail="初始化未能完成，请刷新后重试")
    db.refresh(user)

    login_limiter.reset(ip, req.username)
    token = generate_token()
    create_session(user.id, user.username, token)

    return LoginResponse(
        success=True,
        message="注册成功",
        token=token,
        username=user.username,
    )


@router.post("/logout")
async def logout(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
):
    """登出：只认 Authorization Bearer。"""
    token = resolve_token_from_credentials(credentials)
    try:
        data = validate_token(token)
        revoke_sessions_for_user(data["user_id"])
    except HTTPException:
        revoke_session(token)
    return {"success": True, "message": "已登出"}


@router.get("/verify")
async def verify_token(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
):
    """校验会话：只认 Authorization Bearer。"""
    token = resolve_token_from_credentials(credentials)
    data = validate_token(token)
    return {"success": True, "username": data["username"]}


@router.get("/check-init")
async def check_init(db: Session = Depends(get_db)):
    user_count = db.query(User).count()
    return {
        "need_init": user_count == 0,
    }
