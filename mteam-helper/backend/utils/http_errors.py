"""把异常转成客户端可见的 HTTP 错误：HTTPException 原样抛出，其它只给泛化文案。"""
import logging

from fastapi import HTTPException

logger = logging.getLogger("http_errors")


def reraise_http_or_generic(
    exc: Exception,
    *,
    status_code: int = 500,
    detail: str = "操作失败",
) -> None:
    """HTTPException 原样抛出；其它异常记日志后抛泛化 HTTPException。"""
    if isinstance(exc, HTTPException):
        raise exc
    logger.exception("接口异常（已对客户端泛化）: %s", exc)
    raise HTTPException(status_code=status_code, detail=detail)
