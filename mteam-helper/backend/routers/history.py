from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File, Form
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional, List
from datetime import datetime
import os
import time

from database import get_db
from models import DownloadHistory, Account, Downloader, FilterRule, beijing_now
from services.scheduler import check_expired_torrents, cancel_precise_delete
from services.downloader import (
    get_torrent_info,
    get_torrent_info_with_tags,
    get_all_torrents_with_details,
    add_torrent,
    get_tags,
    create_tags,
    pause_torrent,
    resume_torrent,
    delete_torrent,
    normalize_torrent_status,
    torrent_is_completed,
)
from config import TORRENT_DIR
from utils.beijing_time import parse_to_beijing_naive
from utils.torrent_files import discard_torrent_file
from utils.cache import cached, cache_key_with_params
from utils.logger import api_logger as logger
from utils.path_safety import resolve_under_dir, sanitize_upload_filename
from utils.http_errors import reraise_http_or_generic
from utils.history_records import (
    apply_history_fields,
    commit_history_or_cleanup_orphan,
    find_account_torrent_history,
    is_reusable_status,
)

router = APIRouter(prefix="/history", tags=["下载历史"])

MAX_TORRENT_UPLOAD_BYTES = 20 * 1024 * 1024

class HistoryResponse(BaseModel):
    id: int
    account_id: Optional[int]
    torrent_id: str
    torrent_name: str
    torrent_size: float
    rule_id: Optional[int]
    downloader_id: Optional[int]
    status: str
    info_hash: Optional[str]
    discount_type: Optional[str]
    discount_end_time: Optional[datetime]
    images: Optional[List[str]] = None  # 种子封面图片 URL 列表
    created_at: datetime
    
    class Config:
        from_attributes = True

class HistoryListResponse(BaseModel):
    total: int
    data: List[HistoryResponse]

class TorrentStatusResponse(BaseModel):
    """种子状态响应"""
    id: int
    torrent_name: str
    status: str
    discount_type: Optional[str]
    discount_end_time: Optional[datetime]
    is_expired: bool
    torrent_info: Optional[dict]  # 下载器中的种子信息
    rule_tags: List[str]
    torrent_tags: List[str]
    should_delete: bool


class RemoveTorrentRequest(BaseModel):
    delete_files: bool = False


async def refresh_history_status(record: DownloadHistory, downloader: Downloader) -> str:
    """根据下载器实时状态刷新历史状态。"""
    if not record.info_hash:
        return record.status

    torrent_info = await get_torrent_info(downloader, record.info_hash)
    if torrent_info is None:
        return "deleted"

    return normalize_torrent_status(
        torrent_info.get("state"),
        torrent_info.get("progress"),
        torrent_info.get("is_completed", False)
    )

def get_history_count(db: Session, account_id: Optional[int] = None, status: Optional[str] = None) -> int:
    """获取历史记录总数（带缓存）"""
    # 生成缓存键
    cache_key = f"history_count:{account_id}:{status}"
    
    # 尝试从缓存获取
    from utils.cache import cache
    cached_result = cache.get(cache_key)
    if cached_result is not None:
        return cached_result
    
    # 缓存未命中，执行查询
    query = db.query(DownloadHistory)
    
    if account_id:
        query = query.filter(DownloadHistory.account_id == account_id)
    if status:
        query = query.filter(DownloadHistory.status == status)
    
    result = query.count()
    
    # 存入缓存（30秒）
    cache.set(cache_key, result, 30)
    
    return result

@router.get("/", response_model=HistoryListResponse)
async def list_history(
    account_id: Optional[int] = None,
    status: Optional[str] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),  # 默认从 20 改为 50，最大 200
    db: Session = Depends(get_db)
):
    """获取下载历史"""
    start_time = time.time()
    
    # 构建基础查询
    query = db.query(DownloadHistory)
    
    # 应用过滤条件
    if account_id:
        query = query.filter(DownloadHistory.account_id == account_id)
    if status:
        query = query.filter(DownloadHistory.status == status)
    
    # 使用缓存的总数查询
    count_start = time.time()
    total = get_history_count(db, account_id, status)
    count_time = (time.time() - count_start) * 1000
    
    # 计算偏移量
    offset = (page - 1) * page_size
    
    # 对于大偏移量，使用基于 ID 的分页优化查询性能
    if offset > 100 and total > 100:
        # 先获取起始位置的记录
        cursor_query = query.order_by(DownloadHistory.created_at.desc(), DownloadHistory.id.desc())\
            .offset(offset)\
            .limit(1)
        cursor_result = cursor_query.first()
        
        if cursor_result:
            # 使用基于时间和 ID 的查询（性能更好）
            items = query.filter(
                (DownloadHistory.created_at < cursor_result.created_at) |
                ((DownloadHistory.created_at == cursor_result.created_at) & 
                 (DownloadHistory.id <= cursor_result.id))
            ).order_by(DownloadHistory.created_at.desc(), DownloadHistory.id.desc())\
            .limit(page_size)\
            .all()
        else:
            items = []
    else:
        # 对于小偏移量或小数据集，使用传统分页
        items = query.order_by(DownloadHistory.created_at.desc())\
            .offset(offset)\
            .limit(page_size)\
            .all()
    
    total_time = (time.time() - start_time) * 1000
    
    logger.info(f"[History] 第{page}页查询性能: 总耗时={total_time:.2f}ms, 计数={count_time:.2f}ms, 记录数={len(items)}, 总数={total}")
    
    return HistoryListResponse(total=total, data=items)

@router.get("/check-expired")
async def check_expired_status(db: Session = Depends(get_db)):
    """检查所有种子的过期状态（调试用）"""
    now = beijing_now()
    
    # 获取所有有促销信息的记录
    records = db.query(DownloadHistory).filter(
        DownloadHistory.discount_end_time != None,
        DownloadHistory.info_hash != None,
        DownloadHistory.rule_id != None
    ).all()
    
    result = []

    rule_ids = {record.rule_id for record in records if record.rule_id}
    rules_by_id = {}
    if rule_ids:
        rules_by_id = {
            rule.id: rule
            for rule in db.query(FilterRule).filter(FilterRule.id.in_(rule_ids)).all()
        }
    downloader_ids = {record.downloader_id for record in records if record.downloader_id}
    torrent_maps = {}
    if downloader_ids:
        downloaders = db.query(Downloader).filter(Downloader.id.in_(downloader_ids)).all()
        for downloader in downloaders:
            try:
                torrents = await get_all_torrents_with_details(downloader)
                torrent_maps[downloader.id] = {
                    (item.get("hash") or "").lower(): item for item in torrents
                }
            except Exception as exc:
                logger.info("[History] 查询下载器种子失败: %s", exc)
                torrent_maps[downloader.id] = None

    for record in records:
        is_expired = record.discount_end_time < now if record.discount_end_time else False
        rule = rules_by_id.get(record.rule_id)
        rule_tags = rule.tags if rule and rule.tags else []

        torrent_info = None
        torrent_tags = []
        should_delete = False
        torrent_map = torrent_maps.get(record.downloader_id) if record.downloader_id else {}
        if torrent_map is None:
            torrent_info = {"error": "查询失败"}
        elif torrent_map:
            torrent_info = torrent_map.get((record.info_hash or "").lower())
            if torrent_info:
                torrent_tags = torrent_info.get("tags") or []
                if (
                    is_expired
                    and not torrent_info.get("is_completed", False)
                    and record.status not in ["completed", "expired_deleted", "failed"]
                ):
                    rule_tags_set = set(rule_tags)
                    torrent_tags_set = set(torrent_tags)
                    if not rule_tags_set or rule_tags_set.intersection(torrent_tags_set):
                        should_delete = True

        result.append(TorrentStatusResponse(
            id=record.id,
            torrent_name=record.torrent_name,
            status=record.status,
            discount_type=record.discount_type,
            discount_end_time=record.discount_end_time,
            is_expired=is_expired,
            torrent_info=torrent_info,
            rule_tags=rule_tags,
            torrent_tags=torrent_tags,
            should_delete=should_delete
        ))
    
    return {
        "total": len(result),
        "current_time": now,
        "torrents": result
    }

@router.post("/upload-torrent")
async def upload_torrent_file(
    file: UploadFile = File(...),
    downloader_id: int = Form(...),
    account_id: Optional[int] = Form(None),
    save_path: Optional[str] = Form(None),
    tags: Optional[str] = Form(None),
    db: Session = Depends(get_db)
):
    """上传种子文件并添加到下载器"""
    
    # 验证文件类型：只用 basename，禁止路径穿越
    try:
        safe_name = sanitize_upload_filename(file.filename)
    except ValueError:
        raise HTTPException(status_code=400, detail="无效的文件名")
    if not safe_name.lower().endswith('.torrent'):
        raise HTTPException(status_code=400, detail="只支持.torrent文件")
    
    # 获取下载器
    downloader = db.query(Downloader).filter(Downloader.id == downloader_id).first()
    if not downloader:
        raise HTTPException(status_code=404, detail="下载器不存在")
    
    try:
        # 读取文件内容并限制大小
        content = await file.read(MAX_TORRENT_UPLOAD_BYTES + 1)
        if len(content) > MAX_TORRENT_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="种子文件过大")
        
        # 从种子文件中提取种子ID和促销信息
        torrent_id = None
        torrent_internal_name = None
        discount_type = None
        discount_end_time = None
        torrent_size = 0.0
        torrent_images = None
        
        try:
            # 解析种子文件
            import bencodepy
            torrent_data = bencodepy.decode(content)
            
            # M-Team种子的ID在comment字段中
            comment = torrent_data.get(b'comment', b'')
            if isinstance(comment, bytes):
                comment = comment.decode('utf-8')
            
            # comment字段直接就是种子ID（纯数字）
            if comment and comment.isdigit():
                torrent_id = comment
                logger.info(f"[Upload] 从comment字段提取到种子ID: {torrent_id}")
            
            # 获取种子内部名称（下载器使用的名称）
            info = torrent_data.get(b'info', {})
            internal_name = info.get(b'name', b'')
            if isinstance(internal_name, bytes):
                torrent_internal_name = internal_name.decode('utf-8')
                logger.info(f"[Upload] 种子内部名称: {torrent_internal_name}")
            
            # 获取种子大小
            if b'length' in info:
                torrent_size = float(info[b'length'])
            elif b'files' in info:
                # 多文件种子
                torrent_size = sum(f.get(b'length', 0) for f in info[b'files'])
            
            # 如果有关联账号和种子ID，通过API查询促销信息和图片
            if account_id and torrent_id:
                account = db.query(Account).filter(Account.id == account_id).first()
                if account and account.api_key:
                    try:
                        from services.scraper import MTeamAPI, parse_torrent
                        api = MTeamAPI(account.api_key)
                        detail_result = await api.get_torrent_detail(torrent_id)
                        
                        if detail_result["success"]:
                            torrent_detail = detail_result["data"]
                            status = torrent_detail.get("status", {})
                            discount_type = status.get("discount", "NORMAL")
                            discount_end_time_raw = status.get("discountEndTime")
                            
                            discount_end_time = parse_to_beijing_naive(discount_end_time_raw)
                            
                            # 获取封面图片
                            parsed_torrent = parse_torrent(torrent_detail)
                            torrent_images = parsed_torrent.get("images")
                            
                            logger.info(f"[Upload] 查询到促销信息: {discount_type}, 到期时间: {discount_end_time}, 图片数: {len(torrent_images) if torrent_images else 0}")
                        else:
                            logger.info(f"[Upload] 查询种子详情失败: {detail_result.get('error')}")
                    except Exception as e:
                        logger.info(f"[Upload] 查询促销信息失败: {e}")
                        
        except Exception as e:
            logger.info(f"[Upload] 解析种子文件失败: {e}")

        resolved_torrent_id = torrent_id or None
        reusable_row = None
        if account_id and resolved_torrent_id:
            reusable_row = find_account_torrent_history(db, account_id, resolved_torrent_id)
            if reusable_row and not is_reusable_status(reusable_row.status):
                raise HTTPException(status_code=409, detail="该种子已存在下载记录")
        
        # 保存种子文件（resolve 后必须仍在 TORRENT_DIR）
        torrent_filename = f"upload_{beijing_now().strftime('%Y%m%d_%H%M%S')}_{safe_name}"
        try:
            torrent_path = resolve_under_dir(TORRENT_DIR, torrent_filename)
        except ValueError:
            raise HTTPException(status_code=400, detail="非法的种子保存路径")
        
        with open(torrent_path, "wb") as f:
            f.write(content)
        
        # 处理标签
        tag_list = []
        if tags:
            tag_list = [tag.strip() for tag in tags.split(',') if tag.strip()]
            
            # 确保标签在下载器中存在
            existing_tags = await get_tags(downloader)
            new_tags = [tag for tag in tag_list if tag not in existing_tags]
            if new_tags:
                await create_tags(downloader, new_tags)
        
        # 添加到下载器
        info_hash = await add_torrent(downloader, str(torrent_path), save_path, tag_list)
        
        if not info_hash:
            raise HTTPException(status_code=500, detail="添加种子到下载器失败")
        
        # 使用种子内部名称（与下载器一致），如果没有则使用文件名
        display_name = torrent_internal_name or safe_name.replace('.torrent', '').replace('[M-TEAM]', '')
        
        # 创建或复用下载历史（同账号同 torrent_id 的已删/失败行）
        final_torrent_id = torrent_id or f"upload_{info_hash[:8]}"
        history_fields = dict(
            torrent_name=display_name,
            torrent_size=torrent_size,
            rule_id=None,
            downloader_id=downloader_id,
            status="downloading",
            info_hash=info_hash if info_hash != "unknown" else None,
            discount_type=discount_type,
            discount_end_time=discount_end_time,
            images=torrent_images,
            created_at=beijing_now(),
        )
        if reusable_row:
            history_record = apply_history_fields(reusable_row, **history_fields)
        else:
            # 推送后可能才有 upload_xxx 作为 torrent_id，再查一次
            existing_after = find_account_torrent_history(db, account_id, final_torrent_id)
            if existing_after and is_reusable_status(existing_after.status):
                history_record = apply_history_fields(existing_after, **history_fields)
            elif existing_after:
                raise HTTPException(status_code=409, detail="该种子已存在下载记录")
            else:
                history_record = DownloadHistory(
                    account_id=account_id,
                    torrent_id=final_torrent_id,
                    **history_fields,
                )
                db.add(history_record)
        saved = await commit_history_or_cleanup_orphan(
            db,
            info_hash=info_hash if info_hash != "unknown" else None,
            downloader=downloader,
            torrent_name=display_name,
        )
        if not saved:
            raise HTTPException(status_code=409, detail="该种子已存在下载记录")

        discard_torrent_file(torrent_path)

        return {
            "success": True,
            "message": "种子文件上传成功",
            "data": {
                "filename": safe_name,
                "torrent_name": display_name,
                "info_hash": info_hash,
                "downloader": downloader.name,
                "tags": tag_list,
                "history_id": history_record.id,
                "torrent_id": torrent_id,
                "discount_type": discount_type,
                "discount_end_time": discount_end_time.isoformat() if discount_end_time else None
            }
        }
        
    except Exception as e:
        db.rollback()
        # 清理已保存的文件
        if 'torrent_path' in locals() and torrent_path.exists():
            os.remove(torrent_path)
        reraise_http_or_generic(e, detail="上传失败")


@router.get("/downloader-tags/{downloader_id}")
async def get_downloader_tags(downloader_id: int, db: Session = Depends(get_db)):
    """获取下载器的所有标签"""
    downloader = db.query(Downloader).filter(Downloader.id == downloader_id).first()
    if not downloader:
        raise HTTPException(status_code=404, detail="下载器不存在")
    
    try:
        tags = await get_tags(downloader)
        return {
            "success": True,
            "tags": tags
        }
    except Exception as e:
        reraise_http_or_generic(e, detail="获取标签失败")


@router.post("/sync-status")
async def sync_download_status(
    import_first: bool = Query(False, description="是否先从下载器导入新种子"),
    db: Session = Depends(get_db)
):
    """同步所有下载历史的状态
    
    Args:
        import_first: 如果为 True，先从下载器导入新种子再同步状态
    """
    from services.downloader import get_all_torrents_with_details
    
    imported_count = 0
    
    # 如果需要先导入种子
    if import_first:
        downloaders = db.query(Downloader).filter(Downloader.is_active == True).all()
        
        # 获取数据库中已有的 info_hash
        existing_hashes = set(
            h[0].lower() for h in db.query(DownloadHistory.info_hash).filter(
                DownloadHistory.info_hash != None
            ).all()
        )
        
        for downloader in downloaders:
            try:
                torrents = await get_all_torrents_with_details(downloader)
                logger.info(f"[Import] 下载器 {downloader.name} 中有 {len(torrents)} 个种子")
                
                for torrent in torrents:
                    info_hash = torrent.get("hash", "").lower()
                    
                    if info_hash in existing_hashes:
                        continue
                    
                    # 根据种子状态确定记录状态
                    status = normalize_torrent_status(
                        torrent.get("state", ""),
                        torrent.get("progress", 0),
                        torrent.get("progress", 0) >= 100
                    )
                    
                    history_record = DownloadHistory(
                        account_id=None,
                        torrent_id=f"import_{info_hash[:8]}",
                        torrent_name=torrent.get("name", "未知"),
                        torrent_size=float(torrent.get("size", 0)),
                        rule_id=None,
                        downloader_id=downloader.id,
                        status=status,
                        info_hash=info_hash,
                        discount_type=None,
                        discount_end_time=None,
                        created_at=beijing_now()
                    )
                    
                    db.add(history_record)
                    existing_hashes.add(info_hash)
                    imported_count += 1
                    
            except Exception as e:
                logger.info(f"[Import] 从下载器 {downloader.name} 导入失败: {e}")
                continue
        
        if imported_count > 0:
            db.commit()
            logger.info(f"[Import] 导入完成，新增 {imported_count} 条记录")
    
    # 同步状态 - 优化：使用 JOIN 查询避免 N+1 问题
    from sqlalchemy.orm import joinedload
    
    records = db.query(DownloadHistory).options(
        joinedload(DownloadHistory.account)  # 预加载关联数据
    ).filter(
        DownloadHistory.info_hash != None,
        DownloadHistory.downloader_id != None,
        DownloadHistory.status.notin_(["failed", "expired_deleted", "dynamic_deleted"])
    ).all()
    
    # 按下载器分组，减少下载器查询次数
    downloader_cache = {}
    records_by_downloader = {}
    
    for record in records:
        if record.downloader_id not in downloader_cache:
            downloader = db.query(Downloader).filter(Downloader.id == record.downloader_id).first()
            downloader_cache[record.downloader_id] = downloader
        
        if record.downloader_id not in records_by_downloader:
            records_by_downloader[record.downloader_id] = []
        records_by_downloader[record.downloader_id].append(record)
    
    updated_count = 0
    
    # 按下载器批量处理
    for downloader_id, downloader_records in records_by_downloader.items():
        downloader = downloader_cache.get(downloader_id)
        if not downloader:
            continue
        
        try:
            # 同步会把缺失种子标成已删除，必须读实时列表
            all_torrents = await get_all_torrents_with_details(downloader, fresh=True)
            torrent_info_map = {t.get("hash", "").lower(): t for t in all_torrents}
            
            # 批量更新该下载器的所有记录
            for record in downloader_records:
                try:
                    torrent_info = torrent_info_map.get(record.info_hash.lower() if record.info_hash else "")
                    
                    if torrent_info is None:
                        if record.status != "deleted":
                            record.status = "deleted"
                            updated_count += 1
                    else:
                        new_status = normalize_torrent_status(
                            torrent_info.get("state", ""),
                            torrent_info.get("progress", 0),
                            torrent_is_completed(torrent_info),
                        )
                        
                        if new_status and record.status != new_status:
                            record.status = new_status
                            updated_count += 1
                            
                except Exception as e:
                    logger.info(f"[History] 同步种子状态失败 {record.torrent_name}: {e}")
                    continue
                    
        except Exception as e:
            logger.info(f"[History] 获取下载器 {downloader.name} 种子列表失败: {e}")
            continue
    
    db.commit()
    
    message = f"状态同步完成，更新了 {updated_count} 条记录"
    if import_first and imported_count > 0:
        message = f"导入 {imported_count} 条新记录，更新了 {updated_count} 条状态"
    
    return {
        "success": True,
        "message": message,
        "imported_count": imported_count,
        "updated_count": updated_count,
        "total_checked": len(records)
    }


@router.post("/import-from-downloader")
async def import_from_downloader(
    downloader_id: Optional[int] = None,
    db: Session = Depends(get_db)
):
    """从下载器导入种子到下载历史
    
    如果指定 downloader_id，只导入该下载器的种子；否则导入所有下载器的种子。
    只导入数据库中不存在的种子（根据 info_hash 判断）。
    """
    from services.downloader import get_all_torrents_with_details
    
    # 获取要导入的下载器列表
    if downloader_id:
        downloaders = db.query(Downloader).filter(
            Downloader.id == downloader_id,
            Downloader.is_active == True
        ).all()
    else:
        downloaders = db.query(Downloader).filter(Downloader.is_active == True).all()
    
    if not downloaders:
        return {
            "success": False,
            "message": "没有找到可用的下载器",
            "imported_count": 0
        }
    
    # 获取数据库中已有的 info_hash
    existing_hashes = set(
        h[0].lower() for h in db.query(DownloadHistory.info_hash).filter(
            DownloadHistory.info_hash != None
        ).all()
    )
    
    imported_count = 0
    error_count = 0
    
    for downloader in downloaders:
        try:
            # 获取下载器中的所有种子
            torrents = await get_all_torrents_with_details(downloader)
            logger.info(f"[Import] 下载器 {downloader.name} 中有 {len(torrents)} 个种子")
            
            for torrent in torrents:
                info_hash = torrent.get("hash", "").lower()
                
                # 跳过已存在的种子
                if info_hash in existing_hashes:
                    continue
                
                # 根据种子状态确定记录状态
                status = normalize_torrent_status(
                    torrent.get("state", ""),
                    torrent.get("progress", 0),
                    torrent.get("progress", 0) >= 100
                )
                
                # 创建下载历史记录
                history_record = DownloadHistory(
                    account_id=None,  # 导入的种子没有关联账号
                    torrent_id=f"import_{info_hash[:8]}",
                    torrent_name=torrent.get("name", "未知"),
                    torrent_size=float(torrent.get("size", 0)),
                    rule_id=None,
                    downloader_id=downloader.id,
                    status=status,
                    info_hash=info_hash,
                    discount_type=None,
                    discount_end_time=None,
                    created_at=beijing_now()
                )
                
                db.add(history_record)
                existing_hashes.add(info_hash)  # 防止重复导入
                imported_count += 1
                
        except Exception as e:
            logger.info(f"[Import] 从下载器 {downloader.name} 导入失败: {e}")
            error_count += 1
            continue
    
    db.commit()
    
    return {
        "success": True,
        "message": f"导入完成，新增 {imported_count} 条记录" + (f"，{error_count} 个下载器导入失败" if error_count > 0 else ""),
        "imported_count": imported_count,
        "error_count": error_count
    }


@router.get("/status-mapping")
async def get_status_mapping():
    """获取状态映射说明"""
    return {
        "status_mapping": {
            "pending": "等待中",
            "downloading": "下载中", 
            "paused": "已暂停",
            "queued": "队列中",
            "completed": "已完成",
            "seeding": "做种中",
            "deleted": "已删除",
            "failed": "失败",
            "expired_deleted": "过期已删"
        },
        "qbittorrent_states": {
            "downloading": "下载中",
            "stalledDL": "下载停滞",
            "queuedDL": "下载队列",
            "pausedDL": "下载暂停",
            "uploading": "上传中",
            "stalledUP": "上传停滞", 
            "queuedUP": "上传队列",
            "pausedUP": "上传暂停",
            "metaDL": "获取元数据",
            "allocating": "分配空间",
            "error": "错误",
            "missingFiles": "文件丢失",
            "unknown": "未知状态"
        }
    }

@router.delete("/deleted")
async def clear_deleted_history(db: Session = Depends(get_db)):
    """清空已删除状态的历史记录（下载器中已不存在的种子）"""
    # 查询所有已删除状态的记录
    records = db.query(DownloadHistory).filter(
        DownloadHistory.status == "deleted"
    ).all()
    
    count = len(records)
    for record in records:
        db.delete(record)
    db.commit()
    
    return {
        "success": True,
        "message": f"已清空 {count} 条已删除记录",
        "deleted_count": count
    }


@router.delete("/{history_id}")
async def delete_history(history_id: int, db: Session = Depends(get_db)):
    """删除下载历史记录，同时删除下载器中的种子"""
    history = db.query(DownloadHistory).filter(DownloadHistory.id == history_id).first()
    if not history:
        raise HTTPException(status_code=404, detail="记录不存在")
    
    logger.info(f"[History] 删除记录: id={history_id}, status={history.status}, info_hash={history.info_hash}, downloader_id={history.downloader_id}")
    
    # 如果有关联的下载器和 info_hash，尝试删除下载器中的种子
    torrent_deleted = False
    if history.info_hash and history.downloader_id:
        downloader = db.query(Downloader).filter(Downloader.id == history.downloader_id).first()
        if downloader:
            try:
                torrent_deleted = await delete_torrent(downloader, history.info_hash, delete_files=True)
                if torrent_deleted:
                    logger.info(f"[History] 已从下载器删除种子: {history.torrent_name}")
            except Exception as e:
                # 下载器中种子可能已被删除，忽略错误
                logger.info(f"[History] 删除下载器种子时出错（可能已不存在）: {e}")
    
    # 无论下载器删除是否成功，都删除数据库记录
    try:
        db.delete(history)
        db.commit()
        logger.info(f"[History] 数据库记录删除成功: {history.torrent_name}")
    except Exception as e:
        db.rollback()
        logger.info(f"[History] 数据库记录删除失败: {e}")
        reraise_http_or_generic(e, detail="删除数据库记录失败")
    
    message = "删除成功"
    if history.info_hash and history.downloader_id:
        message = "删除成功，种子已从下载器移除" if torrent_deleted else "删除成功，种子在下载器中不存在"
    
    return {"success": True, "message": message, "torrent_deleted": torrent_deleted}


@router.post("/{history_id}/pause")
async def pause_history_torrent(history_id: int, db: Session = Depends(get_db)):
    """暂停历史记录对应的下载器任务。"""
    history = db.query(DownloadHistory).filter(DownloadHistory.id == history_id).first()
    if not history:
        raise HTTPException(status_code=404, detail="记录不存在")

    if not history.info_hash or not history.downloader_id:
        raise HTTPException(status_code=400, detail="当前记录缺少下载器任务信息")

    downloader = db.query(Downloader).filter(Downloader.id == history.downloader_id).first()
    if not downloader:
        raise HTTPException(status_code=404, detail="下载器不存在")

    success = await pause_torrent(downloader, history.info_hash)
    if not success:
        raise HTTPException(status_code=500, detail="暂停失败")

    history.status = await refresh_history_status(history, downloader)
    db.commit()
    db.refresh(history)

    return {
        "success": True,
        "message": "已暂停任务",
        "history_id": history.id,
        "status": history.status,
    }


@router.post("/{history_id}/resume")
async def resume_history_torrent(history_id: int, db: Session = Depends(get_db)):
    """恢复历史记录对应的下载器任务。"""
    history = db.query(DownloadHistory).filter(DownloadHistory.id == history_id).first()
    if not history:
        raise HTTPException(status_code=404, detail="记录不存在")

    if not history.info_hash or not history.downloader_id:
        raise HTTPException(status_code=400, detail="当前记录缺少下载器任务信息")

    downloader = db.query(Downloader).filter(Downloader.id == history.downloader_id).first()
    if not downloader:
        raise HTTPException(status_code=404, detail="下载器不存在")

    success = await resume_torrent(downloader, history.info_hash)
    if not success:
        raise HTTPException(status_code=500, detail="继续失败")

    history.status = await refresh_history_status(history, downloader)
    db.commit()
    db.refresh(history)

    return {
        "success": True,
        "message": "已继续任务",
        "history_id": history.id,
        "status": history.status,
    }


@router.post("/{history_id}/remove-torrent")
async def remove_history_torrent(
    history_id: int,
    data: RemoveTorrentRequest,
    db: Session = Depends(get_db)
):
    """从下载器移除任务，可选是否删除源文件。"""
    history = db.query(DownloadHistory).filter(DownloadHistory.id == history_id).first()
    if not history:
        raise HTTPException(status_code=404, detail="记录不存在")

    if not history.info_hash or not history.downloader_id:
        raise HTTPException(status_code=400, detail="当前记录缺少下载器任务信息")

    downloader = db.query(Downloader).filter(Downloader.id == history.downloader_id).first()
    if not downloader:
        raise HTTPException(status_code=404, detail="下载器不存在")

    success = await delete_torrent(downloader, history.info_hash, delete_files=data.delete_files)
    if not success:
        raise HTTPException(status_code=500, detail="删除任务失败")

    history.status = "deleted"
    cancel_precise_delete(history.id)
    db.commit()
    db.refresh(history)

    return {
        "success": True,
        "message": "已从下载器移除任务",
        "history_id": history.id,
        "status": history.status,
        "delete_files": data.delete_files,
    }

@router.delete("/")
async def clear_history(
    account_id: Optional[int] = None,
    db: Session = Depends(get_db)
):
    """清空下载历史，同时删除下载器中的种子"""
    from services.downloader import delete_torrent
    
    query = db.query(DownloadHistory)
    if account_id:
        query = query.filter(DownloadHistory.account_id == account_id)
    
    # 获取所有要删除的记录
    records = query.all()
    
    # 先尝试删除下载器中的种子
    torrent_deleted_count = 0
    for record in records:
        if record.info_hash and record.downloader_id:
            downloader = db.query(Downloader).filter(Downloader.id == record.downloader_id).first()
            if downloader:
                try:
                    deleted = await delete_torrent(downloader, record.info_hash, delete_files=True)
                    if deleted:
                        torrent_deleted_count += 1
                        logger.info(f"[History] 已从下载器删除种子: {record.torrent_name}")
                except Exception as e:
                    # 下载器中种子可能已被删除，忽略错误
                    logger.info(f"[History] 删除下载器种子时出错（可能已不存在）: {e}")
    
    # 删除数据库记录
    count = len(records)
    for record in records:
        db.delete(record)
    db.commit()
    
    return {
        "success": True, 
        "message": f"已删除 {count} 条记录，{torrent_deleted_count} 个种子已从下载器移除",
        "deleted_count": count,
        "torrent_deleted_count": torrent_deleted_count
    }
