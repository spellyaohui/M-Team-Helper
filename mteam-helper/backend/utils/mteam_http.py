"""共享 httpx 异步客户端（M-Team API 等）"""
import httpx

_client: httpx.AsyncClient | None = None


def get_mteam_http_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=20.0)
    return _client


async def close_mteam_http_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None
