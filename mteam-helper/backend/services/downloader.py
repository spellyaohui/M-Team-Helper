"""下载器服务模块

支持 qBittorrent 和 Transmission 下载器。
注意：transmission_rpc 是同步库，所有调用都需要通过 asyncio.to_thread() 包装以避免阻塞事件循环。
"""
from typing import Optional, List, Dict, Any
import asyncio
from transmission_rpc import Client as TransmissionClient

from utils.logger import downloader_logger as logger
from utils.secret_box import decrypt_secret, mask_secret
from services.qb_pool import get_qb_snapshot, invalidate_snapshot, lookup_torrent, qb_call


def torrent_is_completed(info: Optional[Dict[str, Any]]) -> bool:
    """已完成则不能按「下载中过期」删除。

    批量结果可能缺 is_completed。进度按 0–100 计，达到 100 也视为完成。
    """
    if not info:
        return False
    if info.get("is_completed"):
        return True
    try:
        return float(info.get("progress")) >= 100
    except (TypeError, ValueError):
        return False


def _get_tr_client(downloader):
    """获取 Transmission 客户端（同步）"""
    protocol = "https" if getattr(downloader, 'use_ssl', False) else "http"
    return TransmissionClient(
        host=downloader.host,
        port=downloader.port,
        username=downloader.username,
        password=decrypt_secret(downloader.password),
        protocol=protocol,
        timeout=10  # 10秒超时
    )


def normalize_torrent_status(state: Optional[str], progress: Optional[float], is_completed: bool = False) -> str:
    """将下载器原始状态归一化为业务状态。"""
    raw_state = str(state or "").strip().lower()

    try:
        progress_value = float(progress or 0)
    except (TypeError, ValueError):
        progress_value = 0.0

    paused_states = {"paused", "pauseddl", "pausedup"}
    stopped_states = {"stopped", "stoppeddl", "stoppedup"}
    queued_states = {"queueddl", "allocating", "download pending"}
    seeding_states = {"uploading", "stalledup", "queuedup", "forcedup", "seeding", "seed_wait"}
    downloading_states = {
        "downloading", "stalleddl", "metadl", "forceddl", "checkingdl", "checkingup", "checkingresume"
    }

    if raw_state in paused_states:
        return "paused"

    if raw_state in stopped_states:
        return "pending"

    if is_completed or progress_value >= 100:
        if raw_state in seeding_states:
            return "seeding"
        return "completed"

    if raw_state in queued_states:
        return "queued"

    if raw_state in downloading_states or progress_value > 0:
        return "downloading"

    return "pending"


def _sync_test_qb_connection(downloader) -> dict:
    version = qb_call(downloader, lambda client: client.app.version)
    return {"success": True, "message": f"连接成功，版本: {version}"}


def _sync_test_tr_connection(downloader) -> dict:
    """同步测试 Transmission 连接"""
    client = _get_tr_client(downloader)
    session = client.get_session()
    return {"success": True, "message": f"连接成功，版本: {session.version}"}


async def test_downloader_connection(downloader) -> dict:
    """测试下载器连接"""
    try:
        if downloader.type == "qbittorrent":
            return await asyncio.to_thread(_sync_test_qb_connection, downloader)
        
        elif downloader.type == "transmission":
            # 使用 asyncio.to_thread 包装同步调用，避免阻塞事件循环
            return await asyncio.to_thread(_sync_test_tr_connection, downloader)
        
        else:
            return {"success": False, "message": "不支持的下载器类型"}
    
    except Exception as e:
        logger.exception("测试下载器连接失败: %s", e)
        return {"success": False, "message": "连接失败"}


def _extract_torrent_info_hash(torrent_content: bytes) -> Optional[str]:
    import hashlib
    try:
        import bencodepy
        torrent_data = bencodepy.decode(torrent_content)
        info = torrent_data[b'info']
        return hashlib.sha1(bencodepy.encode(info)).hexdigest()
    except Exception:
        return None


def _apply_qb_torrent_limits(client, info_hash: str, download_limit_kbps: Optional[int] = None, upload_limit_kbps: Optional[int] = None) -> None:
    if not info_hash:
        return

    if download_limit_kbps:
        client.torrents_set_download_limit(limit=int(download_limit_kbps) * 1024, torrent_hashes=info_hash)

    if upload_limit_kbps:
        client.torrents_set_upload_limit(limit=int(upload_limit_kbps) * 1024, torrent_hashes=info_hash)


def _sync_add_tr_torrent(
    downloader,
    torrent_content: bytes,
    save_path: Optional[str] = None,
    download_limit_kbps: Optional[int] = None,
    upload_limit_kbps: Optional[int] = None
) -> Optional[str]:
    """同步添加种子到 Transmission
    
    注意：transmission_rpc 的 add_torrent 方法直接接受种子内容（bytes），不需要 base64 编码
    """
    client = _get_tr_client(downloader)
    
    kwargs = {}
    if save_path:
        kwargs["download_dir"] = save_path
    # Transmission 不支持标签
    
    # 直接传入种子内容，transmission_rpc 会自动处理
    result = client.add_torrent(torrent_content, **kwargs)
    if not result:
        return None

    limit_kwargs = {}
    if download_limit_kbps:
        limit_kwargs["download_limit"] = int(download_limit_kbps)
        limit_kwargs["download_limited"] = True
    if upload_limit_kbps:
        limit_kwargs["upload_limit"] = int(upload_limit_kbps)
        limit_kwargs["upload_limited"] = True

    if limit_kwargs:
        client.change_torrent(ids=[result.hashString], **limit_kwargs)

    return result.hashString


def _sync_add_qb_torrent(
    downloader,
    torrent_path: str,
    save_path: Optional[str] = None,
    tags: Optional[List[str]] = None,
    download_limit_kbps: Optional[int] = None,
    upload_limit_kbps: Optional[int] = None,
) -> Optional[str]:
    with open(torrent_path, "rb") as f:
        torrent_content = f.read()

    def run(client):
        if tags:
            existing_tags = set(client.torrents_tags() or [])
            new_tags = [t for t in tags if t not in existing_tags]
            if new_tags:
                client.torrents_create_tags(tags=new_tags)
        kwargs = {"torrent_files": torrent_content}
        if save_path:
            kwargs["save_path"] = save_path
        if tags:
            kwargs["tags"] = ",".join(tags)
        client.torrents_add(**kwargs)
        info_hash = _extract_torrent_info_hash(torrent_content) or "unknown"
        if info_hash != "unknown":
            _apply_qb_torrent_limits(client, info_hash, download_limit_kbps, upload_limit_kbps)
        return info_hash

    info_hash = qb_call(downloader, run)
    invalidate_snapshot(downloader)
    return info_hash


async def add_torrent(
    downloader,
    torrent_path: str,
    save_path: Optional[str] = None,
    tags: Optional[List[str]] = None,
    download_limit_kbps: Optional[int] = None,
    upload_limit_kbps: Optional[int] = None
) -> Optional[str]:
    """添加种子到下载器
    
    Args:
        downloader: 下载器配置对象
        torrent_path: 种子文件路径
        save_path: 保存路径
        tags: 要添加的标签列表
    
    Returns:
        成功返回种子的 info_hash，失败返回 None
    """
    try:
        if downloader.type == "qbittorrent":
            return await asyncio.to_thread(
                _sync_add_qb_torrent,
                downloader,
                torrent_path,
                save_path,
                tags,
                download_limit_kbps,
                upload_limit_kbps,
            )

        with open(torrent_path, "rb") as f:
            torrent_content = f.read()

        if downloader.type == "transmission":
            # 使用 asyncio.to_thread 包装同步调用
            return await asyncio.to_thread(
                _sync_add_tr_torrent,
                downloader,
                torrent_content,
                save_path,
                download_limit_kbps,
                upload_limit_kbps
            )
        
        return None
    
    except Exception as e:
        logger.info(f"[Downloader] 添加种子失败: {e}")
        return None


def _sync_get_tr_torrent_info(downloader, info_hash: str) -> Optional[Dict[str, Any]]:
    """同步获取 Transmission 种子信息"""
    client = _get_tr_client(downloader)
    torrents = client.get_torrents(ids=[info_hash])
    
    if torrents:
        t = torrents[0]
        return {
            "hash": t.hashString,
            "name": t.name,
            "progress": t.progress,
            "state": t.status,
            "size": t.total_size,
            "downloaded": t.downloaded_ever,
            "is_completed": t.progress >= 100
        }
    return None


def _sync_get_qb_torrent_info(downloader, info_hash: str) -> Optional[Dict[str, Any]]:
    return lookup_torrent(downloader, info_hash)


async def get_torrent_info(downloader, info_hash: str) -> Optional[Dict[str, Any]]:
    """获取种子信息
    
    Args:
        downloader: 下载器配置对象
        info_hash: 种子哈希
    
    Returns:
        种子信息字典，包含 progress（进度 0-100）、state（状态）等
    """
    try:
        if downloader.type == "qbittorrent":
            return await asyncio.to_thread(_sync_get_qb_torrent_info, downloader, info_hash)

        elif downloader.type == "transmission":
            return await asyncio.to_thread(_sync_get_tr_torrent_info, downloader, info_hash)
        
        return None
    
    except Exception as e:
        logger.info(f"[Downloader] 获取种子信息失败: {e}")
        return None


def _allow_send(before_send, client) -> bool:
    """客户端已经可用。复核未通过或复核出错时不发删除。

    qBittorrent 登录失效要原样抛出，让 qb_call 重新登录后再复核一次。
    """
    if before_send is None:
        return True
    try:
        allowed = before_send(client)
    except Exception as exc:
        from services.qb_pool import _is_auth_error

        if _is_auth_error(exc):
            raise
        logger.info(f"[Downloader] 删除发出前复核失败，取消发送: {exc}")
        return False
    if not allowed:
        logger.info("[Downloader] 删除发出前复核未通过，取消发送")
        return False
    return True


def _sync_delete_tr_torrent(downloader, info_hash: str, delete_files: bool, before_send=None) -> bool:
    """同步删除 Transmission 种子。

    先建好客户端，再把复核交给 before_send。复核自己查完种子后才读设置。
    手动删除不传 before_send。
    """
    client = _get_tr_client(downloader)
    if not _allow_send(before_send, client):
        return False
    client.remove_torrent(ids=[info_hash], delete_data=delete_files)
    logger.info(f"[Downloader] 已删除种子: {mask_secret(info_hash, 4)}")
    return True


def _qb_delete_once(client, info_hash: str, delete_files: bool) -> bool:
    """做种达标只发一次删除请求。

    qbittorrent-api 的 torrents_delete 收到 403 后，会在同一次调用里重新登录并重发。
    那次重发不经过应用的复核。这里绕开那条自动重放，失败交回 qb_call，
    由下一轮复核决定要不要再发。这次请求本身也不让 HTTP 适配器再重试。

    反代若返回 307 或 308，Requests 会保留原来的 POST 再发一次。做种达标关闭自动跳转，
    并把 3xx 视为未删除，不再跟着跳。
    """
    from requests.adapters import HTTPAdapter

    session = client._session
    previous = dict(session.adapters)
    session.mount("https://", HTTPAdapter(max_retries=0))
    session.mount("http://", HTTPAdapter(max_retries=0))
    try:
        response = client._request(
            http_method="post",
            api_namespace="torrents",
            api_method="delete",
            requests_args={"allow_redirects": False},
            data={
                "hashes": client._list2string(info_hash, "|"),
                "deleteFiles": bool(delete_files),
            },
        )
    finally:
        for prefix, adapter in previous.items():
            session.mount(prefix, adapter)
    status = int(getattr(response, "status_code", 0) or 0)
    if 300 <= status < 400:
        logger.info(f"[Downloader] 做种达标删除被重定向（{status}），视为未删除")
        return False
    return True


def _send_qb_delete(client, info_hash: str, delete_files: bool, *, recheck_each_send: bool) -> bool:
    """手动删除仍走 SDK。做种达标改走单次请求，避免库里自行重发。"""
    if recheck_each_send and hasattr(client, "_request"):
        return _qb_delete_once(client, info_hash, delete_files)
    client.torrents_delete(torrent_hashes=info_hash, delete_files=delete_files)
    return True


def _sync_delete_qb_torrent(downloader, info_hash: str, delete_files: bool, before_send=None) -> bool:
    """同步删除 qBittorrent 种子。

    复核放在 qb_call 交给我们的那个客户端上，查种子不再进 qb_call。
    做种达标的删除失败后，由 qb_call 重新登录并再次进入这里，重发前会再复核。
    手动删除不传 before_send，仍由 SDK 自己处理 403。
    """
    def attempt(client):
        if not _allow_send(before_send, client):
            return False
        return _send_qb_delete(
            client,
            info_hash,
            delete_files,
            recheck_each_send=before_send is not None,
        )

    if not qb_call(downloader, attempt):
        return False
    invalidate_snapshot(downloader)
    logger.info(f"[Downloader] 已删除种子: {mask_secret(info_hash, 4)}")
    return True


async def delete_torrent(downloader, info_hash: str, delete_files: bool = True, before_send=None) -> bool:
    """删除种子。

    before_send 只给自动删种使用。工作线程拿到可用客户端后才会调用它，
    参数就是这个客户端。手动删除不传它。已经发出的请求不会撤回。
    """
    try:
        if downloader.type == "qbittorrent":
            return await asyncio.to_thread(
                _sync_delete_qb_torrent, downloader, info_hash, delete_files, before_send
            )

        elif downloader.type == "transmission":
            return await asyncio.to_thread(
                _sync_delete_tr_torrent, downloader, info_hash, delete_files, before_send
            )
        
        return False
    
    except Exception as e:
        logger.info(f"[Downloader] 删除种子失败: {e}")
        return False


def _sync_pause_tr_torrent(downloader, info_hash: str) -> bool:
    """同步暂停 Transmission 种子。"""
    client = _get_tr_client(downloader)
    client.stop_torrent(ids=[info_hash])
    logger.info(f"[Downloader] 已暂停种子: {info_hash}")
    return True


def _sync_pause_qb_torrent(downloader, info_hash: str) -> bool:
    qb_call(downloader, lambda client: client.torrents_pause(torrent_hashes=info_hash))
    invalidate_snapshot(downloader)
    logger.info(f"[Downloader] 已暂停种子: {info_hash}")
    return True


async def pause_torrent(downloader, info_hash: str) -> bool:
    """暂停种子。"""
    try:
        if downloader.type == "qbittorrent":
            return await asyncio.to_thread(_sync_pause_qb_torrent, downloader, info_hash)

        if downloader.type == "transmission":
            return await asyncio.to_thread(_sync_pause_tr_torrent, downloader, info_hash)

        return False

    except Exception as e:
        logger.info(f"[Downloader] 暂停种子失败: {e}")
        return False


def _sync_resume_tr_torrent(downloader, info_hash: str) -> bool:
    """同步恢复 Transmission 种子。"""
    client = _get_tr_client(downloader)
    client.start_torrent(ids=[info_hash])
    logger.info(f"[Downloader] 已恢复种子: {info_hash}")
    return True


def _sync_resume_qb_torrent(downloader, info_hash: str) -> bool:
    qb_call(downloader, lambda client: client.torrents_resume(torrent_hashes=info_hash))
    invalidate_snapshot(downloader)
    logger.info(f"[Downloader] 已恢复种子: {info_hash}")
    return True


async def resume_torrent(downloader, info_hash: str) -> bool:
    """恢复种子。"""
    try:
        if downloader.type == "qbittorrent":
            return await asyncio.to_thread(_sync_resume_qb_torrent, downloader, info_hash)

        if downloader.type == "transmission":
            return await asyncio.to_thread(_sync_resume_tr_torrent, downloader, info_hash)

        return False

    except Exception as e:
        logger.info(f"[Downloader] 恢复种子失败: {e}")
        return False


def _sync_get_tr_incomplete_torrents(downloader) -> List[Dict[str, Any]]:
    """同步获取 Transmission 未完成种子"""
    client = _get_tr_client(downloader)
    torrents = client.get_torrents()
    
    return [{
        "hash": t.hashString,
        "name": t.name,
        "progress": t.progress,
        "state": t.status,
        "size": t.total_size
    } for t in torrents if t.progress < 100]


def _sync_get_qb_incomplete_torrents(downloader) -> List[Dict[str, Any]]:
    return list(get_qb_snapshot(downloader)["incomplete"])


async def get_incomplete_torrents(downloader) -> List[Dict[str, Any]]:
    """获取所有未完成的种子列表
    
    Returns:
        未完成种子列表
    """
    try:
        if downloader.type == "qbittorrent":
            return await asyncio.to_thread(_sync_get_qb_incomplete_torrents, downloader)

        elif downloader.type == "transmission":
            return await asyncio.to_thread(_sync_get_tr_incomplete_torrents, downloader)
        
        return []
    
    except Exception as e:
        logger.info(f"[Downloader] 获取未完成种子列表失败: {e}")
        return []


def _sync_get_qb_tags(downloader) -> List[str]:
    tags = qb_call(downloader, lambda client: client.torrents_tags())
    return list(tags) if tags else []


def _sync_create_qb_tags(downloader, tags: List[str]) -> bool:
    def run(client):
        existing_tags = set(client.torrents_tags() or [])
        new_tags = [t for t in tags if t not in existing_tags]
        if new_tags:
            client.torrents_create_tags(tags=new_tags)
            logger.info(f"[Downloader] 创建标签: {new_tags}")
        return True

    return qb_call(downloader, run)


async def get_tags(downloader) -> List[str]:
    """获取下载器中的所有标签
    
    Returns:
        标签列表
    """
    try:
        if downloader.type == "qbittorrent":
            return await asyncio.to_thread(_sync_get_qb_tags, downloader)

        elif downloader.type == "transmission":
            # Transmission 不支持标签功能
            return []
        
        return []
    
    except Exception as e:
        logger.info(f"[Downloader] 获取标签列表失败: {e}")
        return []


async def create_tags(downloader, tags: List[str]) -> bool:
    """在下载器中创建标签
    
    Args:
        downloader: 下载器配置对象
        tags: 要创建的标签列表
    
    Returns:
        是否成功
    """
    try:
        if downloader.type == "qbittorrent":
            return await asyncio.to_thread(_sync_create_qb_tags, downloader, tags)

        elif downloader.type == "transmission":
            # Transmission 不支持标签功能
            return True
        
        return False
    
    except Exception as e:
        logger.info(f"[Downloader] 创建标签失败: {e}")
        return False


def _sync_get_qb_downloading_count(downloader) -> int:
    """同步获取 qBittorrent 下载中种子数量
    
    统计所有未完成的种子，包括：
    - downloading: 正在下载
    - queuedDL: 排队等待下载
    - stalledDL: 下载停滞（无可用peer）
    - metaDL: 获取元数据中
    - pausedDL: 暂停下载
    - forcedDL: 强制下载
    - allocating: 分配磁盘空间
    - checkingDL: 检查中（下载）
    """
    return int(get_qb_snapshot(downloader)["downloading_count"])


def _sync_get_tr_downloading_count(downloader) -> int:
    """同步获取 Transmission 下载中种子数量
    
    统计所有未完成的种子（进度小于100%），包括：
    - downloading: 正在下载
    - download pending: 等待下载
    - stopped: 已停止（但未完成）
    """
    client = _get_tr_client(downloader)
    torrents = client.get_torrents()
    # 统计所有未完成的种子（进度小于100%）
    return len([t for t in torrents if t.progress < 100])


async def get_downloading_count(downloader) -> int:
    """获取未完成的种子数量（用于下载队列限制判断）
    
    统计所有未完成的种子，包括：正在下载、排队等待、暂停、停滞等状态。
    这样可以准确控制下载队列的总数量，避免添加过多种子。
    
    Returns:
        未完成种子的数量
    """
    try:
        if downloader.type == "qbittorrent":
            return await asyncio.to_thread(_sync_get_qb_downloading_count, downloader)
        
        elif downloader.type == "transmission":
            return await asyncio.to_thread(_sync_get_tr_downloading_count, downloader)
        
        return 0
    
    except Exception as e:
        logger.info(f"[Downloader] 获取下载中种子数量失败: {e}")
        return 0


def _sync_get_qb_seeding_count(downloader) -> int:
    """同步获取 qBittorrent 做种中种子数量"""
    return int(get_qb_snapshot(downloader)["seeding_count"])


def _sync_get_tr_seeding_count(downloader) -> int:
    """同步获取 Transmission 做种中种子数量"""
    client = _get_tr_client(downloader)
    torrents = client.get_torrents()
    return len([t for t in torrents if t.progress >= 100 and t.status in ['seeding', 'seed_wait']])


async def get_seeding_count(downloader) -> int:
    """获取正在做种的种子数量
    
    Returns:
        做种中的种子数量
    """
    try:
        if downloader.type == "qbittorrent":
            return await asyncio.to_thread(_sync_get_qb_seeding_count, downloader)
        
        elif downloader.type == "transmission":
            return await asyncio.to_thread(_sync_get_tr_seeding_count, downloader)
        
        return 0
    
    except Exception as e:
        logger.info(f"[Downloader] 获取做种中种子数量失败: {e}")
        return 0


def _tr_optional(torrent, name, default=0):
    """读 Transmission 字段。属性不存在或字段缺失时用默认值，不拿别的时间顶替。"""
    try:
        value = getattr(torrent, name)
    except Exception:
        return default
    return default if value is None else value


def _tr_timestamp(value) -> int:
    if not value:
        return 0
    try:
        return int(value.timestamp())
    except Exception:
        return 0


def _tr_labels(torrent) -> list:
    """Transmission 的 labels 就是保留标签要看的标签。旧版本没有这个字段时按没有标签处理。"""
    try:
        value = getattr(torrent, "labels")
    except Exception:
        return []
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    try:
        return [str(item).strip() for item in value if str(item).strip()]
    except TypeError:
        return []


def _tr_torrent_dict(torrent) -> Dict[str, Any]:
    """批量列表和单种子复核使用同一套字段。"""
    progress = torrent.progress
    completed = progress >= 100
    return {
        "hash": torrent.hashString,
        "name": torrent.name,
        "size": torrent.total_size,
        "added_on": _tr_timestamp(_tr_optional(torrent, "date_added", None)),
        "ratio": _tr_optional(torrent, "ratio", 0),
        "state": torrent.status,
        "progress": progress,
        "downloaded": torrent.downloaded_ever,
        "uploaded": _tr_optional(torrent, "uploaded_ever", 0),
        "tags": _tr_labels(torrent),
        "is_completed": completed,
        "completion_on": _tr_timestamp(_tr_optional(torrent, "date_done", None)),
        "last_activity": _tr_timestamp(_tr_optional(torrent, "activity_date", None)),
        "seeding_time": int(_tr_optional(torrent, "seconds_seeding", 0) or 0),
        "upspeed": int(_tr_optional(torrent, "rate_upload", 0) or 0),
        "dlspeed": int(_tr_optional(torrent, "rate_download", 0) or 0),
    }


def torrent_from_ready_client(downloader, info_hash: str, client) -> Optional[Dict[str, Any]]:
    """用已经就绪的客户端读一颗种子。qB 不再申请操作锁。"""
    if client is None:
        return None
    kind = getattr(downloader, "type", None)
    if kind == "qbittorrent":
        from services.qb_pool import qb_torrent_from_client

        return qb_torrent_from_client(client, info_hash)
    if kind == "transmission":
        torrents = client.get_torrents(ids=[info_hash])
        if not torrents:
            return None
        return _tr_torrent_dict(torrents[0])
    return None


def _sync_get_tr_torrent_info_with_tags(downloader, info_hash: str) -> Optional[Dict[str, Any]]:
    """同步获取 Transmission 种子信息。字段与批量查询一致。"""
    client = _get_tr_client(downloader)
    torrents = client.get_torrents(ids=[info_hash])
    if not torrents:
        return None
    return _tr_torrent_dict(torrents[0])


def _sync_get_qb_torrent_info_with_tags(downloader, info_hash: str, fresh: bool = False) -> Optional[Dict[str, Any]]:
    """同步获取 qBittorrent 种子信息（包含标签）。fresh 时不读展示缓存。"""
    return lookup_torrent(downloader, info_hash, fresh=fresh)


async def get_torrent_info_with_tags(downloader, info_hash: str, fresh: bool = False) -> Optional[Dict[str, Any]]:
    """获取种子信息（包含标签）。

    种子不在下载器里时返回 None。连接失败抛出异常，调用方不得当成「已不存在」。
    fresh=True 用于删种等会改数据的判断，不走 20 秒展示缓存。
    """
    if downloader.type == "qbittorrent":
        return await asyncio.to_thread(
            _sync_get_qb_torrent_info_with_tags, downloader, info_hash, fresh
        )

    if downloader.type == "transmission":
        return await asyncio.to_thread(_sync_get_tr_torrent_info_with_tags, downloader, info_hash)

    return None


def _normalize_save_path(path) -> str:
    text = str(path or "").strip().replace("\\", "/")
    while len(text) > 1 and text.endswith("/"):
        text = text[:-1]
    return text


def _same_save_path(left, right) -> bool:
    a = _normalize_save_path(left)
    b = _normalize_save_path(right)
    return bool(a) and a == b


def _qb_default_save_path(downloader) -> str:
    try:
        return qb_call(downloader, lambda client: client.app_default_save_path() or "") or ""
    except Exception as exc:
        logger.info(f"[Downloader] 读取 qBittorrent 默认保存路径失败: {exc}")
        return ""


def _apply_free_bytes(disk_info: Dict[str, Any], free_bytes) -> None:
    if free_bytes is None:
        return
    disk_info["free_space_bytes"] = int(free_bytes)
    disk_info["free_space_gb"] = round(int(free_bytes) / (1024 ** 3), 2)


def _sync_get_tr_disk_space_info(downloader, save_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """查询实际保存路径的剩余空间。指定了路径就不再改用默认目录。"""
    client = _get_tr_client(downloader)
    session = client.get_session()
    download_dir = getattr(session, "download_dir", None)
    target = (save_path or "").strip() or download_dir
    disk_info = {"download_dir": download_dir, "checked_path": target}
    if not target:
        return disk_info
    try:
        free_bytes = client.free_space(target)
    except Exception as exc:
        logger.info(f"[Downloader] Transmission 剩余空间读取失败 {target}: {exc}")
        free_bytes = None
    _apply_free_bytes(disk_info, free_bytes)
    return disk_info


def _sync_get_qb_disk_space_info(downloader, fresh: bool = False, save_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """qB 快照里的剩余空间只属于默认保存路径。其他路径无法查询时不借用这个数。"""
    disk_info = dict(get_qb_snapshot(downloader, force=fresh).get("disk_info") or {})
    target = (save_path or "").strip()
    if not target:
        return disk_info or None
    default_path = _qb_default_save_path(downloader)
    disk_info["checked_path"] = target
    disk_info["default_save_path"] = default_path
    if default_path and _same_save_path(target, default_path):
        return disk_info
    disk_info.pop("free_space_gb", None)
    disk_info.pop("free_space_bytes", None)
    disk_info.pop("total_space_gb", None)
    disk_info["path_unsupported"] = True
    return disk_info


async def get_disk_space_info(downloader, fresh: bool = False, save_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """获取磁盘空间信息。save_path 有值时只代表这个保存路径，不代表默认目录。"""
    try:
        if downloader.type == "qbittorrent":
            return await asyncio.to_thread(_sync_get_qb_disk_space_info, downloader, fresh, save_path)

        elif downloader.type == "transmission":
            return await asyncio.to_thread(_sync_get_tr_disk_space_info, downloader, save_path)
        
        return None
    
    except Exception as e:
        logger.info(f"[Downloader] 获取磁盘空间信息失败: {e}")
        return None


def _sync_get_qb_all_torrents(downloader, fresh: bool = False) -> List[Dict[str, Any]]:
    """同步获取 qBittorrent 所有种子详细信息。fresh 时不读展示缓存。"""
    return list(get_qb_snapshot(downloader, force=fresh)["torrents"])


def _sync_get_tr_all_torrents(downloader) -> List[Dict[str, Any]]:
    """同步获取 Transmission 所有种子详细信息"""
    client = _get_tr_client(downloader)
    torrents = client.get_torrents()
    
    return [_tr_torrent_dict(t) for t in torrents]


async def get_all_torrents_with_details(downloader, fresh: bool = False) -> List[Dict[str, Any]]:
    """获取下载器中所有种子的详细信息。

    连接失败时抛出异常，调用方不得把失败当成「下载器里没有种子」。
    fresh=True 用于自动删种，不复用仪表盘的短时缓存。
    """
    if downloader.type == "qbittorrent":
        return await asyncio.to_thread(_sync_get_qb_all_torrents, downloader, fresh)

    if downloader.type == "transmission":
        return await asyncio.to_thread(_sync_get_tr_all_torrents, downloader)

    return []


async def get_downloader_total_size(downloader) -> float:
    """获取下载器中所有种子的总大小（GB）
    
    Returns:
        总大小（GB）
    """
    try:
        torrents = await get_all_torrents_with_details(downloader)
        total_bytes = sum(t["size"] for t in torrents)
        return total_bytes / (1024 ** 3)
    
    except Exception as e:
        logger.info(f"[Downloader] 获取下载器总大小失败: {e}")
        return 0.0


async def delete_torrents_by_free_space(
    downloader, 
    torrents: List[Dict[str, Any]], 
    need_to_free_gb: float,
    strategy: str = "oldest_first",
    allow_delete=None,
    confirm_delete=None,
) -> List[str]:
    """根据需要释放的空间删除种子
    
    Args:
        downloader: 下载器对象
        torrents: 种子列表
        need_to_free_gb: 需要释放的空间（GB）
        strategy: 删除策略
    
    Returns:
        已删除的种子哈希列表
    """
    try:
        if need_to_free_gb <= 0:
            return []
        
        if not torrents:
            logger.info(f"[DynamicDelete] 没有可删除的种子")
            return []
        
        # 定义下载中的状态（qBittorrent 和 Transmission）
        downloading_states = [
            # qBittorrent 下载中状态
            "downloading", "queuedDL", "stalledDL", "metaDL", 
            "pausedDL", "forcedDL", "allocating", "checkingDL",
            # Transmission 下载中状态
            "downloading", "download pending", "stopped"
        ]
        
        # 过滤掉下载中的种子（进度小于100%或状态为下载中）
        # 只删除已完成做种的种子，保护下载中的种子
        completed_torrents = []
        skipped_downloading = 0
        
        for t in torrents:
            progress = t.get("progress", 0)
            state = str(t.get("state", "")).lower()
            
            # 判断是否为下载中的种子
            is_downloading = progress < 100 or state in downloading_states
            
            if is_downloading:
                skipped_downloading += 1
                logger.info(f"[DynamicDelete] 跳过下载中的种子: {t['name']} (进度: {progress:.1f}%, 状态: {state})")
            else:
                completed_torrents.append(t)
        
        if skipped_downloading > 0:
            logger.info(f"[DynamicDelete] 已跳过 {skipped_downloading} 个下载中的种子")
        
        if not completed_torrents:
            logger.info(f"[DynamicDelete] 没有已完成的种子可删除（所有种子都在下载中）")
            return []
        
        # 计算可删除种子的总大小
        total_size_gb = sum(t["size"] for t in completed_torrents) / (1024 ** 3)
        logger.info(f"[DynamicDelete] 可删除种子总数: {len(completed_torrents)}，总大小: {total_size_gb:.2f} GB")
        
        # 安全检查：如果需要释放的空间大于所有种子总大小，说明配置可能有问题
        if need_to_free_gb > total_size_gb:
            logger.info(f"[DynamicDelete] 警告：需要释放 {need_to_free_gb:.2f} GB，但可删除种子总大小仅 {total_size_gb:.2f} GB")
            logger.info(f"[DynamicDelete] 将只删除到释放 {total_size_gb:.2f} GB 为止")
        
        # 根据策略排序种子
        if strategy == "oldest_first":
            sorted_torrents = sorted(completed_torrents, key=lambda x: x["added_on"])
        elif strategy == "largest_first":
            sorted_torrents = sorted(completed_torrents, key=lambda x: x["size"], reverse=True)
        elif strategy == "lowest_ratio":
            sorted_torrents = sorted(completed_torrents, key=lambda x: x["ratio"])
        else:
            sorted_torrents = completed_torrents
        
        deleted_hashes = []
        freed_space_gb = 0.0
        
        for torrent in sorted_torrents:
            # 已释放足够空间，停止删除
            if freed_space_gb >= need_to_free_gb:
                break
            if allow_delete is not None and not allow_delete():
                logger.info("[DynamicDelete] 下载器已停用或连接已变更，停止后续删除")
                break
            if confirm_delete is not None:
                try:
                    allowed = await confirm_delete(torrent)
                except Exception as exc:
                    logger.info(f"[DynamicDelete] 删除前复核失败，跳过 {torrent.get('name')}: {exc}")
                    continue
                if not allowed:
                    continue
                if allow_delete is not None and not allow_delete():
                    logger.info("[DynamicDelete] 下载器已停用或连接已变更，停止后续删除")
                    break
            
            torrent_size_gb = torrent["size"] / (1024 ** 3)
            logger.info(f"[DynamicDelete] 正在删除: {torrent['name']} ({torrent_size_gb:.2f} GB)")
            
            success = await delete_torrent(downloader, torrent["hash"], delete_files=True)
            if success:
                deleted_hashes.append(torrent["hash"])
                freed_space_gb += torrent_size_gb
                logger.info(f"[DynamicDelete] 已删除种子: {torrent['name']}，累计释放: {freed_space_gb:.2f} GB")
            else:
                logger.info(f"[DynamicDelete] 删除失败: {torrent['name']}")
        
        logger.info(f"[DynamicDelete] 删种完成，共删除 {len(deleted_hashes)} 个种子，释放 {freed_space_gb:.2f} GB 空间")
        return deleted_hashes
    
    except Exception as e:
        logger.info(f"[Downloader] 动态删种失败: {e}")
        return []


async def delete_torrents_by_strategy(
    downloader, 
    torrents: List[Dict[str, Any]], 
    target_size_gb: float,
    strategy: str = "oldest_first"
) -> List[str]:
    """根据策略删除种子直到达到目标大小
    
    Args:
        downloader: 下载器对象
        torrents: 种子列表
        target_size_gb: 目标大小（GB）
        strategy: 删除策略
    
    Returns:
        已删除的种子哈希列表
    """
    try:
        # 定义下载中的状态（qBittorrent 和 Transmission）
        downloading_states = [
            # qBittorrent 下载中状态
            "downloading", "queuedDL", "stalledDL", "metaDL", 
            "pausedDL", "forcedDL", "allocating", "checkingDL",
            # Transmission 下载中状态
            "downloading", "download pending", "stopped"
        ]
        
        # 过滤掉下载中的种子，只删除已完成做种的种子
        completed_torrents = []
        for t in torrents:
            progress = t.get("progress", 0)
            state = str(t.get("state", "")).lower()
            is_downloading = progress < 100 or state in downloading_states
            if not is_downloading:
                completed_torrents.append(t)
        
        if not completed_torrents:
            logger.info(f"[DynamicDelete] 没有已完成的种子可删除")
            return []
        
        current_size_gb = sum(t["size"] for t in completed_torrents) / (1024 ** 3)
        if current_size_gb <= target_size_gb:
            return []
        
        need_to_delete_gb = current_size_gb - target_size_gb
        
        # 根据策略排序种子
        if strategy == "oldest_first":
            sorted_torrents = sorted(completed_torrents, key=lambda x: x["added_on"])
        elif strategy == "largest_first":
            sorted_torrents = sorted(completed_torrents, key=lambda x: x["size"], reverse=True)
        elif strategy == "lowest_ratio":
            sorted_torrents = sorted(completed_torrents, key=lambda x: x["ratio"])
        else:
            sorted_torrents = completed_torrents
        
        deleted_hashes = []
        deleted_size_gb = 0.0
        
        for torrent in sorted_torrents:
            if deleted_size_gb >= need_to_delete_gb:
                break
            
            success = await delete_torrent(downloader, torrent["hash"], delete_files=True)
            if success:
                deleted_hashes.append(torrent["hash"])
                deleted_size_gb += torrent["size"] / (1024 ** 3)
                logger.info(f"[DynamicDelete] 已删除种子: {torrent['name']} ({torrent['size'] / (1024**3):.2f} GB)")
        
        logger.info(f"[DynamicDelete] 共删除 {len(deleted_hashes)} 个种子，释放 {deleted_size_gb:.2f} GB 空间")
        return deleted_hashes
    
    except Exception as e:
        logger.info(f"[Downloader] 动态删种失败: {e}")
        return []


def _sync_get_tr_server_stats(downloader) -> Optional[Dict[str, Any]]:
    """同步获取 Transmission 服务器统计信息"""
    client = _get_tr_client(downloader)
    session = client.get_session()
    
    stats = {
        "version": getattr(session, 'version', 'unknown'),
        "download_dir": getattr(session, 'download_dir', ''),
        "speed_limit_down_enabled": getattr(session, 'speed_limit_down_enabled', False),
        "speed_limit_up_enabled": getattr(session, 'speed_limit_up_enabled', False),
        "speed_limit_down": getattr(session, 'speed_limit_down', 0),
        "speed_limit_up": getattr(session, 'speed_limit_up', 0),
        "connection_status": "connected",  # Transmission 连接成功即为 connected
    }
    
    # 获取统计信息
    try:
        session_stats = client.session_stats()
        if session_stats:
            # 使用 fields 字典获取数据
            f = session_stats.fields if hasattr(session_stats, 'fields') else {}
            
            # 当前速度
            download_speed = f.get("downloadSpeed", 0)
            upload_speed = f.get("uploadSpeed", 0)
            
            # 累计统计
            cumulative = f.get("cumulative-stats", {})
            downloaded_bytes = cumulative.get("downloadedBytes", 0)
            uploaded_bytes = cumulative.get("uploadedBytes", 0)
            
            stats.update({
                "dl_info_speed": download_speed,
                "up_info_speed": upload_speed,
                "dl_info_data": downloaded_bytes,
                "up_info_data": uploaded_bytes,
            })
    except Exception as e:
        logger.info(f"[Downloader] 获取 Transmission 统计信息失败: {e}")
    
    return stats


def _sync_get_qb_server_stats(downloader) -> Optional[Dict[str, Any]]:
    """同步获取 qBittorrent 服务器统计信息"""
    stats = get_qb_snapshot(downloader).get("server_stats")
    return dict(stats) if stats else None


async def get_server_stats(downloader) -> Optional[Dict[str, Any]]:
    """获取下载器服务器统计信息
    
    Args:
        downloader: 下载器配置对象
    
    Returns:
        服务器统计信息字典
    """
    try:
        if downloader.type == "qbittorrent":
            return await asyncio.to_thread(_sync_get_qb_server_stats, downloader)
        
        elif downloader.type == "transmission":
            return await asyncio.to_thread(_sync_get_tr_server_stats, downloader)
        
        return None
    
    except Exception as e:
        logger.info(f"[Downloader] 获取服务器统计信息失败: {e}")
        return None


def _parse_qb_trackers(trackers) -> List[Dict[str, Any]]:
    result = []
    for tracker in trackers or []:
        url = getattr(tracker, "url", None)
        status = getattr(tracker, "status", None)
        msg = getattr(tracker, "msg", "")
        num_peers = getattr(tracker, "num_peers", 0)
        if isinstance(tracker, dict):
            url = tracker.get("url")
            status = tracker.get("status")
            msg = tracker.get("msg", "")
            num_peers = tracker.get("num_peers", 0)
        if url and "http" in str(url):
            result.append({
                "url": url,
                "status": status,
                "msg": msg or "",
                "num_peers": num_peers or 0,
            })
    return result


def _sync_get_qb_torrent_trackers(downloader, info_hash: str) -> List[Dict[str, Any]]:
    """同步获取 qBittorrent 种子的 Tracker 信息"""
    trackers = qb_call(downloader, lambda client: client.torrents_trackers(info_hash))
    return _parse_qb_trackers(trackers)


def _sync_qb_trackers_for_hashes(downloader, info_hashes: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    """一次登录查询多个种子的 Tracker。"""
    def run(client):
        grouped = {}
        for info_hash in info_hashes:
            try:
                grouped[info_hash] = _parse_qb_trackers(client.torrents_trackers(info_hash))
            except Exception as exc:
                logger.info("[Downloader] 获取 Tracker 失败 %s: %s", mask_secret(info_hash, 4), exc)
                grouped[info_hash] = []
        return grouped

    return qb_call(downloader, run)


def _sync_get_tr_torrent_trackers(downloader, info_hash: str) -> List[Dict[str, Any]]:
    """同步获取 Transmission 种子的 Tracker 信息"""
    client = _get_tr_client(downloader)
    torrents = client.get_torrents(ids=[info_hash])
    
    if not torrents:
        return []
    
    t = torrents[0]
    result = []
    
    # Transmission 的 tracker_stats 包含 Tracker 状态信息
    if hasattr(t, 'tracker_stats') and t.tracker_stats:
        for tracker in t.tracker_stats:
            result.append({
                "url": tracker.get('announce', ''),
                "status": 2 if tracker.get('lastAnnounceSucceeded', False) else 4,  # 2=工作中, 4=错误
                "msg": tracker.get('lastAnnounceResult', ''),
                "num_peers": tracker.get('seederCount', 0) + tracker.get('leecherCount', 0)
            })
    
    return result


async def get_torrent_trackers(downloader, info_hash: str) -> List[Dict[str, Any]]:
    """获取种子的 Tracker 信息
    
    Args:
        downloader: 下载器配置对象
        info_hash: 种子哈希
    
    Returns:
        Tracker 信息列表，每个包含 url, status, msg, num_peers
        status: 0=禁用, 1=未联系, 2=工作中, 3=更新中, 4=错误
    """
    try:
        if downloader.type == "qbittorrent":
            return await asyncio.to_thread(_sync_get_qb_torrent_trackers, downloader, info_hash)
        
        elif downloader.type == "transmission":
            return await asyncio.to_thread(_sync_get_tr_torrent_trackers, downloader, info_hash)
        
        return []
    
    except Exception as e:
        logger.info(f"[Downloader] 获取 Tracker 信息失败: {e}")
        return []


def is_torrent_unregistered(tracker_msg: str) -> bool:
    """检查 Tracker 消息是否表示种子已被站点删除
    
    常见的 unregistered 消息：
    - "torrent not registered with this tracker"
    - "Torrent not found"
    - "unregistered torrent"
    - "torrent is not authorized for use on this tracker"
    
    Args:
        tracker_msg: Tracker 返回的消息
    
    Returns:
        是否为 unregistered 状态
    """
    if not tracker_msg:
        return False
    
    msg_lower = tracker_msg.lower()
    unregistered_keywords = [
        "not registered",
        "not found",
        "unregistered",
        "not authorized",
        "torrent not exist",
        "torrent does not exist",
        "invalid torrent",
        "torrent deleted"
    ]
    
    return any(keyword in msg_lower for keyword in unregistered_keywords)


async def check_torrent_unregistered(downloader, info_hash: str) -> bool:
    """检查种子是否已被站点删除（Tracker 返回 unregistered）
    
    Args:
        downloader: 下载器配置对象
        info_hash: 种子哈希
    
    Returns:
        是否已被站点删除
    """
    try:
        trackers = await get_torrent_trackers(downloader, info_hash)
        
        for tracker in trackers:
            # status=4 表示错误状态
            if tracker.get("status") == 4:
                msg = tracker.get("msg", "")
                if is_torrent_unregistered(msg):
                    return True
        
        return False
    
    except Exception as e:
        logger.info(f"[Downloader] 检查种子 unregistered 状态失败: {e}")
        return False


def _flags_from_trackers(grouped: Dict[str, List[Dict[str, Any]]]) -> Dict[str, bool]:
    flags = {}
    for info_hash, trackers in grouped.items():
        flags[info_hash] = any(
            tracker.get("status") == 4 and is_torrent_unregistered(tracker.get("msg", ""))
            for tracker in trackers
        )
    return flags


def _sync_tr_trackers_for_hashes(downloader, info_hashes: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    """一次 Transmission 会话查询多个种子的 Tracker。"""
    client = _get_tr_client(downloader)
    grouped = {}
    for info_hash in info_hashes:
        try:
            torrents = client.get_torrents(ids=[info_hash])
        except Exception as exc:
            logger.info("[Downloader] 获取 Tracker 失败 %s: %s", mask_secret(info_hash, 4), exc)
            grouped[info_hash] = []
            continue
        if not torrents:
            grouped[info_hash] = []
            continue
        torrent = torrents[0]
        result = []
        if hasattr(torrent, "tracker_stats") and torrent.tracker_stats:
            for tracker in torrent.tracker_stats:
                result.append({
                    "url": tracker.get("announce", ""),
                    "status": 2 if tracker.get("lastAnnounceSucceeded", False) else 4,
                    "msg": tracker.get("lastAnnounceResult", ""),
                    "num_peers": tracker.get("seederCount", 0) + tracker.get("leecherCount", 0),
                })
        grouped[info_hash] = result
    return grouped


async def check_torrents_unregistered(downloader, info_hashes: List[str]) -> Dict[str, bool]:
    """批量判断种子是否已被站点删除。qBittorrent 全程只登录一次。"""
    hashes = [info_hash for info_hash in info_hashes if info_hash]
    if not hashes:
        return {}
    try:
        if downloader.type == "qbittorrent":
            grouped = await asyncio.to_thread(_sync_qb_trackers_for_hashes, downloader, hashes)
        elif downloader.type == "transmission":
            grouped = await asyncio.to_thread(_sync_tr_trackers_for_hashes, downloader, hashes)
        else:
            return {}
        return _flags_from_trackers(grouped)
    except Exception as exc:
        logger.info("[Downloader] 批量检查 unregistered 失败: %s", exc)
        return {}


async def build_live_downloader_stats(downloader) -> Dict[str, Any]:
    """汇总单个下载器的实时状态。qBittorrent 只读一份快照。"""
    result = {
        "id": getattr(downloader, "id", None),
        "name": getattr(downloader, "name", ""),
        "type": getattr(downloader, "type", ""),
        "is_active": bool(getattr(downloader, "is_active", False)),
        "downloading_count": 0,
        "seeding_count": 0,
        "incomplete_torrents": [],
        "download_speed": 0,
        "upload_speed": 0,
        "connection_status": "离线" if not getattr(downloader, "is_active", False) else "在线",
        "free_space_gb": 0,
        "free_space_bytes": 0,
    }
    if not result["is_active"]:
        return result

    try:
        if downloader.type == "qbittorrent":
            snapshot = await asyncio.to_thread(get_qb_snapshot, downloader)
            server_stats = snapshot.get("server_stats") or {}
            result.update({
                "downloading_count": snapshot.get("downloading_count", 0),
                "seeding_count": snapshot.get("seeding_count", 0),
                "incomplete_torrents": list(snapshot.get("incomplete") or []),
                "download_speed": server_stats.get("dl_info_speed", 0),
                "upload_speed": server_stats.get("up_info_speed", 0),
                "free_space_gb": server_stats.get("free_space_gb", 0),
                "free_space_bytes": server_stats.get("free_space_bytes", 0),
                "connection_status": "在线",
            })
            return result

        downloading_count, seeding_count, incomplete_torrents, server_stats = await asyncio.gather(
            get_downloading_count(downloader),
            get_seeding_count(downloader),
            get_incomplete_torrents(downloader),
            get_server_stats(downloader),
        )
        result["downloading_count"] = downloading_count or 0
        result["seeding_count"] = seeding_count or 0
        result["incomplete_torrents"] = incomplete_torrents or []
        if server_stats:
            result["download_speed"] = server_stats.get("dl_info_speed", 0)
            result["upload_speed"] = server_stats.get("up_info_speed", 0)
            result["free_space_gb"] = server_stats.get("free_space_gb", 0)
            result["free_space_bytes"] = server_stats.get("free_space_bytes", 0)
        result["connection_status"] = "在线"
        return result
    except Exception as exc:
        logger.info("[Downloader] 获取下载器实时状态失败: %s", exc)
        result["connection_status"] = "错误"
        return result
