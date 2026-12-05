"""API 鉴权依赖"""
from fastapi import HTTPException, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from utils.session_tokens import validate_token

_bearer = HTTPBearer(auto_error=False)


def resolve_token_from_credentials(
    credentials: HTTPAuthorizationCredentials | None,
) -> str:
    if not credentials or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="未登录或登录已过期")
    return credentials.credentials


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer),
) -> dict:
    token = resolve_token_from_credentials(credentials)
    return validate_token(token)
