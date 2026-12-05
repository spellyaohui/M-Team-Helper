"""API 鉴权中间件：保护业务接口，放行认证与健康检查"""
from fastapi import HTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from utils.auth_deps import resolve_token_from_credentials
from utils.session_tokens import validate_token

# 与 main.API_PREFIXES 对齐（不含 /health）
_PROTECTED_PREFIXES = (
    "/accounts",
    "/downloaders",
    "/torrents",
    "/rules",
    "/history",
    "/settings",
    "/dashboard",
    "/logs",
)


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.method == "OPTIONS":
            return await call_next(request)

        path = request.url.path
        if not any(path.startswith(p) for p in _PROTECTED_PREFIXES):
            return await call_next(request)

        auth_header = request.headers.get("Authorization")
        credentials = None
        if auth_header and auth_header.lower().startswith("bearer "):
            from fastapi.security import HTTPAuthorizationCredentials

            credentials = HTTPAuthorizationCredentials(
                scheme="Bearer",
                credentials=auth_header[7:].strip(),
            )

        try:
            token = resolve_token_from_credentials(credentials)
            validate_token(token)
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

        return await call_next(request)
