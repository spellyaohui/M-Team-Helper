"""qBittorrent WebUI 会话池与种子快照。

同一组地址/账号只登录一次，后续请求复用 SID。
读路径共用一份短 TTL 快照，避免每个种子、每个统计项各登录一次。
"""
import threading
import time
from typing import Any, Callable, Dict, Optional

import qbittorrentapi

from utils.logger import downloader_logger as logger
from utils.secret_box import decrypt_secret

SNAPSHOT_TTL_SECONDS = 20.0


class SnapshotStale(RuntimeError):
    """刷新过程中快照已作废。这个结果不能写回缓存，也不能交给删种判断。"""

# qB 队列占用：含暂停、排队、停滞。用于 max_downloading。
QB_QUEUE_STATES = {
    "downloading",
    "queuedDL",
    "stalledDL",
    "metaDL",
    "pausedDL",
    "forcedDL",
    "allocating",
    "checkingDL",
}

# 仪表盘「未完成」列表：对应 WebAPI filter=downloading，不含暂停。
QB_ACTIVE_DOWNLOAD_STATES = {
    "downloading",
    "queuedDL",
    "stalledDL",
    "metaDL",
    "forcedDL",
    "allocating",
    "checkingDL",
}

# 做种。旧代码传 filter=uploading，qB 并不识别该过滤器。
QB_SEEDING_STATES = {
    "uploading",
    "stalledUP",
    "queuedUP",
    "forcedUP",
    "checkingUP",
}

_guard = threading.Lock()
_op_locks: Dict[tuple, threading.Lock] = {}
_clients: Dict[tuple, Any] = {}
_refresh_locks: Dict[tuple, threading.Lock] = {}
_snapshots: Dict[tuple, tuple] = {}
_generations: Dict[Any, int] = {}


def reset_for_tests() -> None:
    """清空进程内客户端和快照。仅测试使用。"""
    with _guard:
        _clients.clear()
        _snapshots.clear()
        _generations.clear()
        _op_locks.clear()
        _refresh_locks.clear()


def _generation_locked(key) -> int:
    return _generations.get(key, 0) + _generations.get("*", 0)


def _bump_generation_locked(key=None) -> None:
    if key is None:
        _generations["*"] = _generations.get("*", 0) + 1
        return
    _generations[key] = _generations.get(key, 0) + 1


def invalidate_snapshot(downloader=None) -> None:
    """丢弃快照。downloader 为空时清空全部。进行中的刷新不能把旧数据写回。"""
    with _guard:
        if downloader is None:
            _snapshots.clear()
            _bump_generation_locked(None)
            return
        key = _snapshot_key(downloader)
        _snapshots.pop(key, None)
        _bump_generation_locked(key)


def invalidate_credentials() -> None:
    """地址、密码或启停变化后丢弃全部会话和快照。"""
    with _guard:
        _clients.clear()
        _snapshots.clear()
        _bump_generation_locked(None)


def _qb_key(downloader) -> tuple:
    protocol = "https" if getattr(downloader, "use_ssl", False) else "http"
    return (
        protocol,
        str(getattr(downloader, "host", "") or ""),
        int(getattr(downloader, "port", 0) or 0),
        str(getattr(downloader, "username", "") or ""),
        decrypt_secret(getattr(downloader, "password", None)) or "",
    )


def connection_identity(downloader) -> tuple:
    """类型、协议、地址、端口、账号和密码。用来识别任务开始后连接有没有被改掉。"""
    return (str(getattr(downloader, "type", "") or ""),) + _qb_key(downloader)


def _snapshot_key(downloader) -> tuple:
    identity = connection_identity(downloader)
    downloader_id = getattr(downloader, "id", None)
    if downloader_id is not None:
        return ("id", int(downloader_id), identity)
    return ("ephemeral", identity)


def _op_lock(key: tuple) -> threading.Lock:
    with _guard:
        lock = _op_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _op_locks[key] = lock
        return lock


def _refresh_lock(key: tuple) -> threading.Lock:
    with _guard:
        lock = _refresh_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _refresh_locks[key] = lock
        return lock


def _is_auth_error(exc: BaseException) -> bool:
    name = type(exc).__name__
    if name in {"Forbidden403Error", "LoginFailed", "Unauthorized401Error"}:
        return True
    text = str(exc).lower()
    return "403" in text or "forbidden" in text or "unauthorized" in text


def _new_client(downloader):
    from config import settings

    protocol = "https" if getattr(downloader, "use_ssl", False) else "http"
    return qbittorrentapi.Client(
        host=f"{protocol}://{downloader.host}",
        port=downloader.port,
        username=downloader.username,
        password=decrypt_secret(downloader.password),
        VERIFY_WEBUI_CERTIFICATE=settings.QB_VERIFY_WEBUI_CERTIFICATE,
        REQUESTS_ARGS={"timeout": (3, 20)},
    )


def _drop_client(key: tuple) -> None:
    with _guard:
        _clients.pop(key, None)


def _ensure_client(key: tuple, downloader, force_new: bool = False):
    """登录放在锁外的网络调用里；同一 key 由 qb_call 的操作锁串行。"""
    if not force_new:
        with _guard:
            client = _clients.get(key)
        if client is not None:
            return client

    client = _new_client(downloader)
    client.auth_log_in()
    with _guard:
        _clients[key] = client
    logger.info(
        "[Downloader] qBittorrent 会话已建立 %s:%s",
        getattr(downloader, "host", ""),
        getattr(downloader, "port", ""),
    )
    return client


def qb_call(downloader, fn: Callable):
    """在已登录客户端上执行 fn。403 时丢弃会话并重新登录一次。"""
    key = _qb_key(downloader)
    with _op_lock(key):
        last_error = None
        for attempt in (1, 2):
            client = _ensure_client(key, downloader, force_new=(attempt == 2))
            try:
                return fn(client)
            except Exception as exc:
                last_error = exc
                if attempt == 1 and _is_auth_error(exc):
                    logger.info("[Downloader] qBittorrent 会话失效，重新登录")
                    _drop_client(key)
                    continue
                raise
        raise last_error


def _split_tags(raw) -> list:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    return [part.strip() for part in str(raw).split(",") if part.strip()]


def _torrent_dict(torrent) -> Dict[str, Any]:
    progress_raw = float(getattr(torrent, "progress", 0) or 0)
    state = getattr(torrent, "state", "") or ""
    return {
        "hash": getattr(torrent, "hash", "") or "",
        "name": getattr(torrent, "name", "") or "",
        "size": int(getattr(torrent, "size", 0) or 0),
        "added_on": getattr(torrent, "added_on", 0) or 0,
        "ratio": getattr(torrent, "ratio", 0) or 0,
        "state": state,
        "progress": progress_raw * 100,
        "downloaded": getattr(torrent, "downloaded", 0) or 0,
        "uploaded": getattr(torrent, "uploaded", 0) or 0,
        "tags": _split_tags(getattr(torrent, "tags", "") or ""),
        "is_completed": progress_raw >= 1.0,
        "completion_on": int(getattr(torrent, "completion_on", 0) or 0),
        "last_activity": int(getattr(torrent, "last_activity", 0) or 0),
        "seeding_time": int(getattr(torrent, "seeding_time", 0) or 0),
        "upspeed": int(getattr(torrent, "upspeed", 0) or 0),
        "dlspeed": int(getattr(torrent, "dlspeed", 0) or 0),
    }


def _empty_server_stats() -> Dict[str, Any]:
    return {
        "connection_status": "unknown",
        "dht_nodes": 0,
        "dl_info_speed": 0,
        "up_info_speed": 0,
        "dl_info_data": 0,
        "up_info_data": 0,
        "dl_rate_limit": 0,
        "up_rate_limit": 0,
        "queueing": False,
        "free_space_bytes": 0,
        "free_space_gb": 0.0,
    }


def _server_stats_from_maindata(maindata, torrents: list) -> Dict[str, Any]:
    stats = _empty_server_stats()
    server_state = {}
    if isinstance(maindata, dict):
        server_state = maindata.get("server_state") or {}
    elif maindata is not None:
        server_state = getattr(maindata, "server_state", None) or {}
        if not isinstance(server_state, dict):
            server_state = dict(server_state) if server_state else {}

    for key in (
        "connection_status",
        "dht_nodes",
        "dl_info_speed",
        "up_info_speed",
        "dl_info_data",
        "up_info_data",
        "dl_rate_limit",
        "up_rate_limit",
        "queueing",
    ):
        if key in server_state:
            stats[key] = server_state.get(key)

    free_bytes = int(server_state.get("free_space_on_disk") or 0)
    stats["free_space_bytes"] = free_bytes
    stats["free_space_gb"] = round(free_bytes / (1024 ** 3), 2) if free_bytes else 0.0

    used_bytes = sum(int(item.get("size") or 0) for item in torrents)
    used_gb = used_bytes / (1024 ** 3)
    stats["used_space_gb"] = round(used_gb, 2)
    if free_bytes:
        stats["total_space_gb"] = round(stats["free_space_gb"] + used_gb, 2)
    return stats


def _build_snapshot(downloader) -> Dict[str, Any]:
    def run(client):
        torrents = list(client.torrents_info() or [])
        try:
            maindata = client.sync_maindata()
        except Exception as exc:
            logger.info("[Downloader] 读取服务器状态失败，种子列表仍可用: %s", exc)
            maindata = None
        return torrents, maindata

    raw_torrents, maindata = qb_call(downloader, run)
    torrents = [_torrent_dict(item) for item in raw_torrents]
    by_hash = {}
    for item in torrents:
        info_hash = (item.get("hash") or "").lower()
        if info_hash:
            by_hash[info_hash] = item

    downloading_count = sum(1 for item in torrents if item.get("state") in QB_QUEUE_STATES)
    seeding_count = sum(1 for item in torrents if item.get("state") in QB_SEEDING_STATES)
    incomplete = [
        {
            "hash": item["hash"],
            "name": item["name"],
            "progress": item["progress"],
            "state": item["state"],
            "size": item["size"],
        }
        for item in torrents
        if item.get("state") in QB_ACTIVE_DOWNLOAD_STATES
    ]
    server_stats = _server_stats_from_maindata(maindata, torrents)
    disk_info = {
        "free_space_bytes": server_stats.get("free_space_bytes", 0),
        "free_space_gb": server_stats.get("free_space_gb", 0),
        "used_space_gb": server_stats.get("used_space_gb", 0),
        "total_space_gb": server_stats.get("total_space_gb", 0),
        "download_speed": server_stats.get("dl_info_speed", 0),
        "upload_speed": server_stats.get("up_info_speed", 0),
        "total_downloaded": server_stats.get("dl_info_data", 0),
        "total_uploaded": server_stats.get("up_info_data", 0),
    }
    return {
        "torrents": torrents,
        "by_hash": by_hash,
        "downloading_count": downloading_count,
        "seeding_count": seeding_count,
        "incomplete": incomplete,
        "server_stats": server_stats,
        "disk_info": disk_info,
    }


def get_qb_snapshot(downloader, max_age: float = SNAPSHOT_TTL_SECONDS, force: bool = False) -> Dict[str, Any]:
    """返回种子与服务器状态快照。并发刷新合并成一次登录。"""
    key = _snapshot_key(downloader)
    now = time.monotonic()
    if not force:
        with _guard:
            cached = _snapshots.get(key)
        if cached and now - cached[0] < max_age:
            return cached[1]

    with _refresh_lock(key):
        now = time.monotonic()
        if not force:
            with _guard:
                cached = _snapshots.get(key)
            if cached and now - cached[0] < max_age:
                return cached[1]
        with _guard:
            seen = _generation_locked(key)
        payload = _build_snapshot(downloader)
        with _guard:
            if _generation_locked(key) != seen:
                logger.info("[Downloader] 快照刷新期间已失效，丢弃本次结果")
                raise SnapshotStale("快照在刷新期间已失效")
            _snapshots[key] = (time.monotonic(), payload)
        return payload


def qb_torrent_from_client(client, info_hash: str) -> Optional[Dict[str, Any]]:
    """用调用方已经拿到的客户端读一颗种子。

    不再进入 qb_call。删种复核已经持有这把操作锁，这里再抢一次会死锁。
    """
    wanted = (info_hash or "").lower()
    if not wanted:
        return None
    for item in list(client.torrents_info(torrent_hashes=info_hash) or []):
        if (getattr(item, "hash", "") or "").lower() == wanted:
            return _torrent_dict(item)
    return None


def lookup_torrent_live(downloader, info_hash: str) -> Optional[Dict[str, Any]]:
    """按哈希读一颗种子。复用登录会话，不拉全量列表，也不读服务器统计。"""
    if not (info_hash or "").strip():
        return None
    return qb_call(downloader, lambda client: qb_torrent_from_client(client, info_hash))


def lookup_torrent(downloader, info_hash: str, fresh: bool = False) -> Optional[Dict[str, Any]]:
    if not info_hash:
        return None
    if fresh:
        return lookup_torrent_live(downloader, info_hash)
    snapshot = get_qb_snapshot(downloader, force=False)
    return snapshot["by_hash"].get(info_hash.lower())
