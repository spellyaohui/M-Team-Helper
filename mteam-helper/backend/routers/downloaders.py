from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional, List
import asyncio

from database import get_db
from models import Downloader
from utils.secret_box import encrypt_secret
from utils.url_safety import validate_downloader_host
from services.downloader import (
    test_downloader_connection,
    get_tags,
    get_disk_space_info,
    get_server_stats,
    build_live_downloader_stats,
)
from services.qb_pool import invalidate_credentials
from utils.cache import cache

router = APIRouter(prefix="/downloaders", tags=["下载器管理"])

class DownloaderCreate(BaseModel):
    name: str
    type: str  # qbittorrent / transmission
    host: str
    port: int
    username: Optional[str] = None
    password: Optional[str] = None
    use_ssl: bool = False  # 是否使用 HTTPS

class DownloaderResponse(BaseModel):
    id: int
    name: str
    type: str
    host: str
    port: int
    username: Optional[str]
    use_ssl: bool
    is_active: bool
    
    class Config:
        from_attributes = True

@router.get("/", response_model=List[DownloaderResponse])
async def list_downloaders(db: Session = Depends(get_db)):
    """获取所有下载器"""
    return db.query(Downloader).all()

def _ensure_downloader_host(host: str) -> None:
    try:
        validate_downloader_host(host)
    except ValueError:
        raise HTTPException(status_code=400, detail="不允许连接到云元数据或链路本地地址")


@router.post("/", response_model=DownloaderResponse)
async def create_downloader(data: DownloaderCreate, db: Session = Depends(get_db)):
    """添加下载器"""
    _ensure_downloader_host(data.host)
    payload = data.model_dump()
    if payload.get("password"):
        payload["password"] = encrypt_secret(payload["password"])
    downloader = Downloader(**payload)
    db.add(downloader)
    db.commit()
    db.refresh(downloader)
    return downloader

@router.post("/test")
async def test_connection_direct(data: DownloaderCreate):
    """直接测试下载器连接（不需要先保存）"""
    _ensure_downloader_host(data.host)
    # 创建临时下载器对象用于测试
    class TempDownloader:
        pass
    
    temp = TempDownloader()
    temp.type = data.type
    temp.host = data.host
    temp.port = data.port
    temp.username = data.username
    temp.password = data.password
    temp.use_ssl = data.use_ssl
    
    result = await test_downloader_connection(temp)
    return result


@router.post("/{downloader_id}/test")
async def test_connection(downloader_id: int, db: Session = Depends(get_db)):
    """测试已保存的下载器连接"""
    downloader = db.query(Downloader).filter(Downloader.id == downloader_id).first()
    if not downloader:
        raise HTTPException(status_code=404, detail="下载器不存在")
    _ensure_downloader_host(downloader.host)
    
    result = await test_downloader_connection(downloader)
    return result

@router.delete("/{downloader_id}")
async def delete_downloader(downloader_id: int, db: Session = Depends(get_db)):
    """删除下载器"""
    downloader = db.query(Downloader).filter(Downloader.id == downloader_id).first()
    if not downloader:
        raise HTTPException(status_code=404, detail="下载器不存在")
    
    db.delete(downloader)
    db.commit()
    invalidate_credentials()
    cache.clear()
    return {"success": True}


class DownloaderUpdate(BaseModel):
    name: Optional[str] = None
    type: Optional[str] = None
    host: Optional[str] = None
    port: Optional[int] = None
    username: Optional[str] = None
    password: Optional[str] = None
    use_ssl: Optional[bool] = None
    is_active: Optional[bool] = None


@router.put("/{downloader_id}", response_model=DownloaderResponse)
async def update_downloader(
    downloader_id: int,
    data: DownloaderUpdate,
    db: Session = Depends(get_db),
):
    """更新下载器。密码留空表示不修改。"""
    downloader = db.query(Downloader).filter(Downloader.id == downloader_id).first()
    if not downloader:
        raise HTTPException(status_code=404, detail="下载器不存在")

    payload = data.model_dump(exclude_unset=True)
    if "host" in payload and payload["host"] is not None:
        _ensure_downloader_host(payload["host"])
    if "password" in payload:
        if payload["password"]:
            payload["password"] = encrypt_secret(payload["password"])
        else:
            payload.pop("password")

    for field, value in payload.items():
        setattr(downloader, field, value)
    db.commit()
    db.refresh(downloader)
    invalidate_credentials()
    cache.clear()
    return downloader


@router.get("/{downloader_id}/tags")
async def get_downloader_tags(downloader_id: int, db: Session = Depends(get_db)):
    """获取下载器的标签列表"""
    downloader = db.query(Downloader).filter(Downloader.id == downloader_id).first()
    if not downloader:
        raise HTTPException(status_code=404, detail="下载器不存在")
    
    tags = await get_tags(downloader)
    return {"tags": tags}


@router.get("/{downloader_id}/disk-space")
async def get_downloader_disk_space(downloader_id: int, db: Session = Depends(get_db)):
    """获取下载器磁盘空间信息"""
    downloader = db.query(Downloader).filter(Downloader.id == downloader_id).first()
    if not downloader:
        raise HTTPException(status_code=404, detail="下载器不存在")
    
    disk_info = await get_disk_space_info(downloader)
    if disk_info is None:
        raise HTTPException(status_code=500, detail="无法获取磁盘空间信息")
    
    return disk_info


@router.get("/{downloader_id}/stats")
async def get_downloader_stats(downloader_id: int, db: Session = Depends(get_db)):
    """获取下载器服务器统计信息"""
    downloader = db.query(Downloader).filter(Downloader.id == downloader_id).first()
    if not downloader:
        raise HTTPException(status_code=404, detail="下载器不存在")
    
    stats = await get_server_stats(downloader)
    if stats is None:
        raise HTTPException(status_code=500, detail="无法获取服务器统计信息")
    
    return stats


@router.get("/stats")
async def get_all_downloaders_stats(db: Session = Depends(get_db)):
    """获取所有下载器的状态信息（与仪表盘共用同一份快照实现）"""
    downloaders = db.query(Downloader).all()
    downloader_stats = await asyncio.gather(
        *[build_live_downloader_stats(downloader) for downloader in downloaders],
        return_exceptions=True,
    )
    valid_stats = [stats for stats in downloader_stats if isinstance(stats, dict)]
    return {"downloader_stats": valid_stats}
