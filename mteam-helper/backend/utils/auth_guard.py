"""首用户注册门禁：安装令牌或仅本机；对外监听时必须有令牌。"""
import hashlib
import hmac
from dataclasses import dataclass
from typing import Optional

LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "0:0:0:0:0:0:0:1"}
# 绑定这些地址视为对外监听（含全部接口）
PUBLIC_BIND_HOSTS = {"0.0.0.0", "::", "[::]"}


def is_localhost(host: Optional[str]) -> bool:
    if not host:
        return False
    h = host.strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if h.startswith("::ffff:"):
        h = h[7:]
    return h in LOCAL_HOSTS


def is_loopback_bind(host: Optional[str]) -> bool:
    """HOST 是否仅绑定本机。0.0.0.0 / :: / 非 loopback 视为对外。"""
    if not host:
        return False
    h = host.strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if h in PUBLIC_BIND_HOSTS:
        return False
    return is_localhost(h)


def tokens_equal(configured: str, provided: Optional[str]) -> bool:
    """恒定时间比较安装令牌（先哈希再比较，避免长度泄漏）。"""
    a = (configured or "").encode("utf-8")
    b = (provided or "").strip().encode("utf-8")
    return hmac.compare_digest(hashlib.sha256(a).digest(), hashlib.sha256(b).digest())


@dataclass
class RegisterAccess:
    allowed: bool
    status_code: int = 200
    detail: str = ""


def evaluate_register_access(
    user_count: int,
    init_token_configured: Optional[str],
    provided_token: Optional[str],
    client_host: Optional[str],
    bind_host: Optional[str] = None,
) -> RegisterAccess:
    """判断空库注册是否放行。已有用户则永久关闭。"""
    if user_count > 0:
        return RegisterAccess(
            allowed=False,
            status_code=403,
            detail="注册已关闭，请联系管理员",
        )

    configured = (init_token_configured or "").strip()
    public_bind = bind_host is not None and not is_loopback_bind(bind_host)

    if public_bind:
        if not configured:
            return RegisterAccess(
                allowed=False,
                status_code=403,
                detail="对外监听时必须配置安装令牌才能初始化管理员",
            )
        if not tokens_equal(configured, provided_token):
            return RegisterAccess(
                allowed=False,
                status_code=403,
                detail="需要有效的安装令牌才能初始化管理员",
            )
        return RegisterAccess(allowed=True)

    if configured:
        if not tokens_equal(configured, provided_token):
            return RegisterAccess(
                allowed=False,
                status_code=403,
                detail="需要有效的安装令牌才能初始化管理员",
            )
        return RegisterAccess(allowed=True)

    if is_localhost(client_host):
        return RegisterAccess(allowed=True)

    return RegisterAccess(
        allowed=False,
        status_code=403,
        detail="未设置安装令牌时，仅允许本机（127.0.0.1）完成首次注册",
    )
