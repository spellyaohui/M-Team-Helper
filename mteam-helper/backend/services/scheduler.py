from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.date import DateTrigger
from sqlalchemy.orm import Session
from sqlalchemy import func
import json

from database import SessionLocal
from models import Account, FilterRule, DownloadHistory, Downloader, SystemSettings, beijing_now
from services.scraper import MTeamAPI, parse_torrent
from services.downloader import add_torrent, get_torrent_info, delete_torrent, get_downloading_count, get_torrent_info_with_tags, get_all_torrents_with_details, delete_torrents_by_free_space, check_torrents_unregistered, normalize_torrent_status, torrent_is_completed, get_disk_space_info
from services.automation_policy import (
    keep_tag_names,
    load_auto_delete_config,
    seed_goal_reason,
    torrent_has_keep_tag,
)
from services.qb_pool import connection_identity
from services.rule_matcher import match_torrent
from services.schedule_control import is_task_allowed, get_schedule_control, parse_hhmm_to_minutes
from config import settings, TORRENT_DIR
from utils.beijing_time import parse_to_beijing_naive
from utils.logger import scheduler_logger as logger
from utils.path_safety import torrent_path_in_dir
from utils.torrent_files import cleanup_old_torrent_files, discard_torrent_file
from utils.history_records import (
    apply_history_fields,
    commit_history_or_cleanup_orphan,
    find_account_torrent_history,
    should_skip_existing_favorite,
)

scheduler = AsyncIOScheduler()


def load_automation_downloader(db: Session, downloader_id):
    """自动推送和自动删种只使用启用中的下载器。

    停用会停掉自动任务，包括已经排队的精准删种。
    界面上手动添加、暂停、删除不经过这里。
    """
    if not downloader_id:
        return None
    return (
        db.query(Downloader)
        .populate_existing()
        .filter(Downloader.id == downloader_id, Downloader.is_active == True)
        .first()
    )


def downloader_still_accepts_automation(downloader) -> bool:
    """用新会话读取启用状态，避免任务会话看不到执行中的停用。"""
    if downloader is None or not getattr(downloader, "id", None):
        return False
    probe = SessionLocal()
    try:
        current = load_automation_downloader(probe, downloader.id)
        if current is None:
            return False
        return connection_identity(current) == connection_identity(downloader)
    finally:
        probe.close()


def take_automation_downloader(downloader_id, original_identity=None):
    """取出当前仍启用、且连接身份未变的下载器，供马上发出的推送使用。

    original_identity 是任务开始时冻结的身份元组。提交历史会使 ORM 属性过期，
    不能事后再从原对象读取，否则会把改过的新地址当成原来的连接。
    """
    if not downloader_id:
        return None
    probe = SessionLocal()
    try:
        current = load_automation_downloader(probe, downloader_id)
        if current is None:
            return None
        if original_identity is not None and connection_identity(current) != original_identity:
            return None
        probe.expunge(current)
        return current
    finally:
        probe.close()


async def disk_free_blocks_push(downloader, config, save_path=None) -> bool:
    """磁盘剩余低于下限时不推送。0 表示关闭。查不到目标路径的剩余也跳过。"""
    floor = float((config or {}).get("min_free_space_gb") or 0)
    if floor <= 0 or downloader is None:
        return False
    try:
        info = await get_disk_space_info(downloader, fresh=True, save_path=save_path)
    except Exception as exc:
        logger.warning("读取磁盘剩余失败，跳过推送: %s", exc)
        return True
    if info and info.get("path_unsupported"):
        logger.info("无法确认保存路径 %s 的剩余空间，跳过推送", save_path)
        return True
    free = None if not info else info.get("free_space_gb")
    if free is None:
        logger.info("保存路径 %s 的磁盘剩余未知，跳过推送", save_path or "默认目录")
        return True
    if float(free) < floor:
        logger.info("磁盘剩余 %.2f GB，低于下限 %s GB，跳过推送", float(free), floor)
        return True
    return False


def tag_protects_from_delete(torrent_info, rule_tags, check_tags: bool) -> bool:
    """规则要求标签、而种子已不再带这些标签时，不删除。"""
    if not check_tags or not rule_tags or not torrent_info:
        return False
    torrent_tags = set(torrent_info.get("tags") or [])
    return not set(rule_tags).intersection(torrent_tags)

# 到期前提前删除的时间（秒）
EXPIRE_DELETE_ADVANCE_SECONDS = 300  # 5分钟

# 自动规则搜索分页配置
AUTO_RULE_SEARCH_PAGE_SIZE = 50
AUTO_RULE_MAX_PAGES = 5

# 记录任务上次执行时间
last_execution_times = {}


def _write_torrent_file(torrent_id: str, content: bytes):
    """把种子写入 TORRENT_DIR，torrent_id 必须是安全文件名。"""
    path = torrent_path_in_dir(TORRENT_DIR, str(torrent_id))
    path.write_bytes(content)
    return path


def schedule_precise_delete(history_id: int, torrent_name: str, discount_end_time: datetime, info_hash: str):
    """为单个种子调度精准删种任务
    
    使用 APScheduler 的 date 触发器，在促销到期前 5 分钟执行删除。
    APScheduler 内部使用堆结构管理任务，即使有大量任务也不会阻塞。
    
    Args:
        history_id: 下载历史记录 ID
        torrent_name: 种子名称（用于日志）
        discount_end_time: 促销到期时间
        info_hash: 种子的 info_hash
    """
    # 计算删除时间：到期前 5 分钟
    delete_time = discount_end_time - timedelta(seconds=EXPIRE_DELETE_ADVANCE_SECONDS)
    now = beijing_now()
    
    # 如果删除时间已经过了
    if delete_time <= now:
        # 检查促销是否还没到期，如果还没到期则立即调度删除（10秒后执行）
        if discount_end_time > now:
            logger.info(f"种子 {torrent_name} 距离促销到期不足5分钟，将在10秒后立即删除")
            # 使用 history_id 作为 job_id
            job_id = f"precise_delete_{history_id}"
            
            # 检查是否已存在相同任务
            existing_job = scheduler.get_job(job_id)
            if existing_job:
                logger.debug(f"种子 {torrent_name} 的精准删种任务已存在，跳过")
                return
            
            # 10秒后执行删除
            immediate_delete_time = now + timedelta(seconds=10)
            scheduler.add_job(
                execute_precise_delete,
                trigger=DateTrigger(run_date=immediate_delete_time),
                id=job_id,
                args=[history_id, torrent_name, info_hash],
                replace_existing=True,
                misfire_grace_time=60
            )
            logger.info(f"已调度立即删种: {torrent_name}, 将在 {immediate_delete_time.strftime('%Y-%m-%d %H:%M:%S')} 执行")
        else:
            # 促销已经过期，让定时检查任务处理
            logger.info(f"种子 {torrent_name} 的促销已过期，跳过精准调度（由定时任务处理）")
        return
    
    # 使用 history_id 作为 job_id，确保唯一性和可追踪
    job_id = f"precise_delete_{history_id}"
    
    # 检查是否已存在相同任务，避免重复调度
    existing_job = scheduler.get_job(job_id)
    if existing_job:
        logger.debug(f"种子 {torrent_name} 的精准删种任务已存在，跳过")
        return
    
    # 添加一次性任务
    scheduler.add_job(
        execute_precise_delete,
        trigger=DateTrigger(run_date=delete_time),
        id=job_id,
        args=[history_id, torrent_name, info_hash],
        replace_existing=True,
        misfire_grace_time=60  # 允许 60 秒的延迟执行
    )
    
    logger.info(f"已调度精准删种: {torrent_name}, 将在 {delete_time.strftime('%Y-%m-%d %H:%M:%S')} 执行")


async def execute_precise_delete(history_id: int, torrent_name: str, info_hash: str):
    """执行精准删种
    
    这是 APScheduler 调度的回调函数，在促销到期前执行。
    """
    logger.info(f"执行精准删种: {torrent_name}")
    
    db = SessionLocal()
    try:
        # 获取下载历史记录
        record = db.query(DownloadHistory).filter(DownloadHistory.id == history_id).first()
        
        if not record:
            logger.warning(f"精准删种: 找不到历史记录 {history_id}")
            return
        
        # 检查状态，只删除下载中的种子
        downloading_statuses = ["downloading", "pending", "pushing", "queued", "paused"]
        if record.status not in downloading_statuses:
            logger.info(f"精准删种: 种子 {torrent_name} 状态为 {record.status}，跳过删除")
            return
        
        # 获取下载器
        if not record.downloader_id:
            logger.warning(f"精准删种: 种子 {torrent_name} 没有关联下载器")
            return
        
        downloader = load_automation_downloader(db, record.downloader_id)
        if not downloader:
            logger.info(f"精准删种: 下载器已停用或不存在，跳过 {torrent_name}")
            return
        
        # 获取自动删种设置，检查是否启用
        auto_delete_config = load_auto_delete_config(db)
        
        if not auto_delete_config.get("enabled", True):
            logger.info(f"精准删种: 自动删种功能已禁用，跳过 {torrent_name}")
            return
        
        # 检查删种范围与标签保护。精准删种和批量过期删种使用同一标准。
        delete_scope = auto_delete_config.get("delete_scope", "all")
        check_tags = bool(auto_delete_config.get("check_tags", True))
        rule_tags = set()
        if record.rule_id:
            rule = db.query(FilterRule).filter(FilterRule.id == record.rule_id).first()
            if rule:
                rule_tags = set(rule.tags or [])
                if delete_scope == "normal" and rule.mode == "adult":
                    logger.info(f"精准删种: 跳过成人种子 {torrent_name}")
                    return
                elif delete_scope == "adult" and rule.mode == "normal":
                    logger.info(f"精准删种: 跳过正常种子 {torrent_name}")
                    return
        
        # 删种决策读实时数据，不使用仪表盘缓存。查询失败不改历史状态。
        try:
            torrent_info = await get_torrent_info_with_tags(downloader, info_hash, fresh=True)
        except Exception as exc:
            logger.warning(f"精准删种: 查询失败，保留记录 {torrent_name}: {exc}")
            return

        if torrent_info is None:
            record.status = "expired_deleted"
            logger.info(f"精准删种: 种子 {torrent_name} 已不存在")
            db.commit()
            return

        if torrent_is_completed(torrent_info):
            record.status = "completed"
            logger.info(f"精准删种: 种子 {torrent_name} 已完成下载")
            db.commit()
            return

        if tag_protects_from_delete(torrent_info, rule_tags, check_tags):
            logger.info(f"精准删种: 标签保护，跳过 {torrent_name}")
            return

        try:
            latest = await get_torrent_info_with_tags(downloader, info_hash, fresh=True)
        except Exception as exc:
            logger.warning(f"精准删种: 删除前复核失败，保留记录 {torrent_name}: {exc}")
            return
        if latest is None:
            record.status = "expired_deleted"
            logger.info(f"精准删种: 种子 {torrent_name} 已不存在")
            db.commit()
            return
        if torrent_is_completed(latest):
            record.status = "completed"
            logger.info(f"精准删种: 种子 {torrent_name} 删除前已完成，取消删除")
            db.commit()
            return
        if tag_protects_from_delete(latest, rule_tags, check_tags):
            logger.info(f"精准删种: 删除前标签已变化，取消删除 {torrent_name}")
            return
        if torrent_has_keep_tag(latest, keep_tag_names(auto_delete_config)):
            logger.info(f"精准删种: 命中保留标签，跳过 {torrent_name}")
            return
        if not downloader_still_accepts_automation(downloader):
            logger.info(f"精准删种: 删除前下载器已停用或连接已变更，跳过 {torrent_name}")
            return

        progress = latest.get("progress", 0) or 0
        logger.info(f"精准删种: 删除种子 {torrent_name} (进度: {progress:.1f}%)")

        success = await delete_torrent(downloader, info_hash, delete_files=True)
        
        if success:
            record.status = "expired_deleted"
            logger.info(f"精准删种: 已删除种子 {torrent_name}")
        else:
            logger.warning(f"精准删种: 删除种子失败 {torrent_name}")
        
        db.commit()
        
    except Exception as e:
        logger.error(f"精准删种执行失败 {torrent_name}: {e}")
    finally:
        db.close()

def get_rule_ordering():
    """规则排序：按 sort_order，再按 id"""
    return [
        func.coalesce(FilterRule.sort_order, 1000000),
        FilterRule.id.asc()
    ]


async def process_favorite_rule(rule: FilterRule, account: Account, db: Session):
    """处理单条收藏监控规则"""
    bound_downloader = None
    original_identity = None
    if rule.downloader_id:
        bound_downloader = load_automation_downloader(db, rule.downloader_id)
        if bound_downloader is None:
            logger.info(f"收藏监控规则 '{rule.name}' 的下载器已停用或不存在，跳过")
            return
        original_identity = connection_identity(bound_downloader)

    push_policy = load_auto_delete_config(db)
    api = MTeamAPI(account.api_key)
    queue_base = None
    favorite_pushed = 0
    if rule.downloader_id and rule.max_downloading:
        queue_downloader = bound_downloader
        if queue_downloader:
            try:
                queue_base = await get_downloading_count(queue_downloader)
            except Exception as e:
                logger.error(f"检查下载器队列失败: {e}")
                return
            if queue_base >= rule.max_downloading:
                logger.info(
                    f"收藏监控规则 '{rule.name}' 下载队列已满 ({queue_base}/{rule.max_downloading})，跳过"
                )
                return

    # 获取收藏列表
    logger.info(f"收藏监控规则 '{rule.name}' 开始检查收藏，模式={rule.mode}")
    result = await api.get_favorites(mode=rule.mode, page=1, page_size=100)

    if not result["success"]:
        logger.warning(f"获取收藏列表失败: {result.get('error')}")
        return

    favorites = [parse_torrent(t) for t in result["data"].get("data", [])]
    logger.info(f"收藏监控规则 '{rule.name}' 获取到 {len(favorites)} 个收藏种子")

    for torrent in favorites:
        # 第一道：push_failed / failed / unregistered_deleted 放行复用重试；deleted 等终态仍跳过
        existing = find_account_torrent_history(db, account.id, torrent["id"])
        if existing and should_skip_existing_favorite(existing.status):
            logger.info(f"跳过收藏种子 {torrent['name']}: 已存在下载记录 (状态: {existing.status})")
            continue

        # 检查是否为免费种子
        if not torrent.get("is_free"):
            logger.info(f"跳过收藏种子 {torrent['name']}: 不是免费种子 (促销: {torrent.get('discount')})")
            continue

        # 检查是否匹配其他筛选条件
        if not match_torrent(torrent, rule):
            logger.info(f"跳过收藏种子 {torrent['name']}: 不匹配筛选条件")
            continue

        expire_time = parse_to_beijing_naive(torrent.get("discount_end_time"))
        if expire_time is not None:
            remaining_seconds = (expire_time - beijing_now()).total_seconds()
            if remaining_seconds < 600:
                logger.info(f"跳过收藏种子 {torrent['name']}: 促销仅剩 {remaining_seconds:.0f} 秒")
                continue

        if queue_base is not None and queue_base + favorite_pushed >= rule.max_downloading:
            logger.info("下载队列已满，停止处理更多收藏种子")
            break

        logger.info(f"收藏监控匹配: {torrent['name']} (免费)")

        # 下载种子文件
        torrent_content = await api.download_torrent(torrent["id"])
        if not torrent_content:
            logger.warning(f"下载种子文件失败: {torrent['name']}")
            continue

        # 保存种子文件
        try:
            torrent_path = _write_torrent_file(torrent["id"], torrent_content)
        except ValueError:
            logger.warning("非法 torrent_id，跳过收藏种子: %s", torrent.get("id"))
            continue

        # 推送到下载器。中途停用则不推送，也不写会挡住下次重试的历史。
        status = "downloaded"
        info_hash = None
        downloader = None
        if rule.downloader_id:
            downloader = take_automation_downloader(
                rule.downloader_id, original_identity=original_identity
            )
            if downloader is None:
                logger.info(f"收藏种子推送前下载器已停用，跳过且不记历史: {torrent['name']}")
                discard_torrent_file(torrent_path)
                continue

            if downloader:
                if await disk_free_blocks_push(downloader, push_policy, rule.save_path):
                    discard_torrent_file(torrent_path)
                    continue
                info_hash = await add_torrent(
                    downloader,
                    str(torrent_path),
                    rule.save_path,
                    rule.tags,
                    rule.download_limit_kbps,
                    rule.upload_limit_kbps
                )
                status = "pushing" if info_hash else "push_failed"
                logger.info(f"推送到下载器: {bool(info_hash)}, hash: {info_hash}")

        discount_end_time = parse_to_beijing_naive(torrent.get("discount_end_time"))

        # 记录下载历史：复用已存在的 (account_id, torrent_id) 行，避免唯一约束冲突
        history_fields = dict(
            torrent_name=torrent["name"],
            torrent_size=torrent["size"],
            rule_id=rule.id,
            downloader_id=rule.downloader_id,
            status=status,
            info_hash=info_hash,
            discount_type=torrent.get("discount"),
            discount_end_time=discount_end_time,
            images=torrent.get("images"),
            is_favorited=True,
            created_at=beijing_now(),
        )
        existing_row = find_account_torrent_history(db, account.id, torrent["id"])
        if existing_row:
            history = apply_history_fields(existing_row, **history_fields)
        else:
            history = DownloadHistory(
                account_id=account.id,
                torrent_id=torrent["id"],
                **history_fields,
            )
            db.add(history)
        orphan_downloader = None
        if rule.downloader_id:
            orphan_downloader = load_automation_downloader(db, rule.downloader_id)
        saved = await commit_history_or_cleanup_orphan(
            db,
            info_hash=info_hash,
            downloader=orphan_downloader,
            torrent_name=torrent["name"],
        )
        if not saved:
            continue

        if info_hash:
            favorite_pushed += 1
            discard_torrent_file(torrent_path)

        # 调度精准删种任务
        if discount_end_time and info_hash:
            schedule_precise_delete(
                history_id=history.id,
                torrent_name=torrent["name"],
                discount_end_time=discount_end_time,
                info_hash=info_hash
            )


def cancel_precise_delete(history_id: int):
    """取消精准删种任务
    
    当种子下载完成或被手动删除时调用。
    """
    job_id = f"precise_delete_{history_id}"
    try:
        job = scheduler.get_job(job_id)
        if job:
            scheduler.remove_job(job_id)
            logger.debug(f"已取消精准删种任务: {job_id}")
    except Exception as e:
        logger.debug(f"取消精准删种任务失败: {e}")


def get_precise_delete_jobs() -> List[Dict[str, Any]]:
    """获取所有精准删种任务的信息"""
    jobs = []
    for job in scheduler.get_jobs():
        if job.id.startswith("precise_delete_"):
            jobs.append({
                "id": job.id,
                "next_run": job.next_run_time.isoformat() if job.next_run_time else None,
                "args": job.args
            })
    return jobs


def get_refresh_intervals() -> Dict[str, int]:
    """获取刷新间隔设置"""
    db = SessionLocal()
    try:
        setting = db.query(SystemSettings).filter(
            SystemSettings.key == "refresh_intervals"
        ).first()
        
        # 默认间隔设置
        default_intervals = {
            "account_refresh_interval": 300,  # 5分钟
            "torrent_check_interval": 180,   # 3分钟
            "expired_check_interval": 60     # 1分钟
        }
        
        if setting:
            try:
                intervals = json.loads(setting.value)
                # 合并默认值，确保所有必需的键都存在
                default_intervals.update(intervals)
                return default_intervals
            except json.JSONDecodeError:
                logger.warning("解析刷新间隔设置失败，使用默认值")
                return default_intervals
        
        return default_intervals
    finally:
        db.close()


async def refresh_all_accounts():
    """刷新所有账号信息"""
    # 记录执行时间
    last_execution_times["refresh_accounts"] = beijing_now()
    
    # 检查是否允许执行
    if not is_task_allowed("account_refresh"):
        logger.info("账号刷新任务在当前时间段被禁用，跳过")
        return
    
    db = SessionLocal()
    try:
        accounts = db.query(Account).filter(Account.is_active == True).all()
        for account in accounts:
            if account.api_key:
                try:
                    api = MTeamAPI(account.api_key)
                    result = await api.get_profile()
                    if result["success"]:
                        data = result["data"]
                        member_count = data.get("memberCount", {})
                        account.upload = int(member_count.get("uploaded", 0))
                        account.download = int(member_count.get("downloaded", 0))
                        account.ratio = float(member_count.get("shareRate", 0))
                        account.bonus = float(member_count.get("bonus", 0))
                        account.last_login = beijing_now()
                        logger.info(f"刷新账号 {account.username} 成功")
                except Exception as e:
                    logger.error(f"刷新账号 {account.username} 失败: {e}")
        db.commit()
    finally:
        db.close()

async def auto_download_torrents():
    """根据规则自动下载种子"""
    # 记录执行时间
    last_execution_times["auto_download"] = beijing_now()

    # 检查是否允许执行
    if not is_task_allowed("auto_download"):
        logger.info("自动下载任务在当前时间段被禁用，跳过")
        return

    db = SessionLocal()
    try:
        push_policy = load_auto_delete_config(db)
        # 获取所有启用的规则（收藏优先 + sort_order）
        rules = db.query(FilterRule).filter(
            FilterRule.is_enabled == True
        ).order_by(*get_rule_ordering()).all()
        
        for rule in rules:
            account = db.query(Account).filter(Account.id == rule.account_id).first()
            if not account or not account.api_key:
                continue
            
            # 收藏规则优先处理
            if rule.rule_type == "favorite":
                if not rule.monitor_favorites:
                    continue
                try:
                    await process_favorite_rule(rule, account, db)
                except Exception as e:
                    logger.error(f"处理收藏监控规则 '{rule.name}' 失败: {e}")
                continue

            # 停用的下载器不参与自动下载。手动操作不受此限制。
            # original_identity 在任务开始时冻结，提交历史后不再从 ORM 重新读取。
            bound_downloader = None
            original_identity = None
            if rule.downloader_id:
                bound_downloader = load_automation_downloader(db, rule.downloader_id)
                if bound_downloader is None:
                    logger.info(f"规则 '{rule.name}' 的下载器已停用或不存在，跳过")
                    continue
                original_identity = connection_identity(bound_downloader)

            # 提前检查下载队列限制，避免不必要的网站访问
            queue_base = None
            if rule.downloader_id and rule.max_downloading:
                downloader = bound_downloader

                if downloader:
                    try:
                        current_downloading = await get_downloading_count(downloader)
                        queue_base = current_downloading
                        if current_downloading >= rule.max_downloading:
                            logger.info(f"规则 '{rule.name}' 下载队列已满 ({current_downloading}/{rule.max_downloading})，跳过网站访问")
                            continue
                        else:
                            logger.info(f"规则 '{rule.name}' 下载队列状态: {current_downloading}/{rule.max_downloading}，继续检查种子")
                    except Exception as e:
                        logger.error(f"规则 '{rule.name}' 检查下载器 {downloader.name} 队列状态失败: {e}，跳过此规则")
                        continue
                else:
                    logger.warning(f"规则 '{rule.name}' 关联的下载器不存在，跳过")
                    continue
            
            try:
                api = MTeamAPI(account.api_key)
                
                # 构建搜索参数
                discount = None
                if rule.free_only:
                    discount = "FREE"
                elif rule.double_upload:
                    discount = "_2X"

                # 统一分类类型，避免 int/string 混用导致接口筛选异常
                normalized_categories = None
                if isinstance(rule.categories, list) and rule.categories:
                    normalized_categories = [str(category_id) for category_id in rule.categories if category_id is not None]
                
                logger.info(f"规则 '{rule.name}' 开始访问网站搜索种子，discount={discount}")
                torrents = []
                for page in range(1, AUTO_RULE_MAX_PAGES + 1):
                    result = await api.search_torrents(
                        page=page,
                        page_size=AUTO_RULE_SEARCH_PAGE_SIZE,
                        mode=rule.mode,  # 使用规则的模式（normal 或 adult）
                        categories=normalized_categories,
                        discount=discount
                    )

                    if not result["success"]:
                        logger.warning(f"规则 '{rule.name}' 搜索种子失败（第{page}页）: {result.get('error', '未知错误')}")
                        break

                    page_data = result.get("data", {})
                    page_torrents_raw = page_data.get("data", [])
                    page_torrents = [parse_torrent(t) for t in page_torrents_raw]
                    torrents.extend(page_torrents)

                    total_count = int(page_data.get("total", 0) or 0)
                    logger.info(
                        f"规则 '{rule.name}' 第{page}页获取 {len(page_torrents)} 个种子，"
                        f"累计 {len(torrents)} 个，总数 {total_count}"
                    )

                    # 当前页已不足一页，说明已到末页
                    if len(page_torrents_raw) < AUTO_RULE_SEARCH_PAGE_SIZE:
                        break

                    # 根据 total 提前终止
                    if total_count > 0 and page * AUTO_RULE_SEARCH_PAGE_SIZE >= total_count:
                        break

                if not torrents:
                    logger.info(f"规则 '{rule.name}' 未获取到可处理的种子")
                    continue

                logger.info(f"规则 '{rule.name}' 共获取到 {len(torrents)} 个种子（最多扫描 {AUTO_RULE_MAX_PAGES} 页）")
                
                # 批量查询这些种子在 M-Team 网站的下载历史
                tracker_history = {}
                if torrents:
                    torrent_ids = [t["id"] for t in torrents]
                    history_result = await api.query_tracker_history(torrent_ids)
                    if history_result["success"]:
                        tracker_history = history_result["data"].get("historyMap", {})
                        if tracker_history:
                            logger.info(f"规则 '{rule.name}' 查询到 {len(tracker_history)} 个种子有网站下载历史")
                
                # 本次任务已推送的种子数量（用于精确控制下载数量）
                pushed_count_this_run = 0
                
                # 统计过滤原因
                skip_local_history = 0
                skip_tracker_history = 0
                skip_rule_mismatch = 0

                existing_ids = set()
                raw_ids = [t["id"] for t in torrents if t.get("id") is not None]
                for start in range(0, len(raw_ids), 400):
                    chunk = raw_ids[start:start + 400]
                    rows = db.query(DownloadHistory.torrent_id).filter(
                        DownloadHistory.account_id == account.id,
                        DownloadHistory.torrent_id.in_(chunk),
                    ).all()
                    for row in rows:
                        existing_ids.add(row[0])
                        existing_ids.add(str(row[0]))
                
                for torrent in torrents:
                    if torrent.get("id") in existing_ids or str(torrent.get("id")) in existing_ids:
                        skip_local_history += 1
                        continue
                    
                    # 检查是否在 M-Team 网站有下载历史（曾经下载过）
                    if torrent["id"] in tracker_history:
                        skip_tracker_history += 1
                        continue
                    
                    # 检查是否匹配规则
                    if not match_torrent(torrent, rule):
                        skip_rule_mismatch += 1
                        continue
                    
                    expire_time = parse_to_beijing_naive(torrent.get("discount_end_time"))
                    if expire_time is not None:
                        remaining_seconds = (expire_time - beijing_now()).total_seconds()
                        if remaining_seconds < 600:
                            logger.info(f"跳过种子 {torrent['name']}: 促销仅剩 {remaining_seconds:.0f} 秒到期，不足10分钟")
                            continue

                    if queue_base is not None and queue_base + pushed_count_this_run >= rule.max_downloading:
                        logger.info(
                            f"下载队列已满 ({queue_base}+{pushed_count_this_run}/{rule.max_downloading})，停止处理更多种子"
                        )
                        break
                    
                    # 先增加计数，再推送（确保并发安全）
                    pushed_count_this_run += 1
                    
                    logger.info(f"匹配规则 '{rule.name}': {torrent['name']}")
                    
                    # 下载种子文件
                    torrent_content = await api.download_torrent(torrent["id"])
                    if not torrent_content:
                        logger.warning(f"下载种子文件失败: {torrent['name']}")
                        pushed_count_this_run -= 1
                        continue
                    
                    # 保存种子文件
                    try:
                        torrent_path = _write_torrent_file(torrent["id"], torrent_content)
                    except ValueError:
                        logger.warning("非法 torrent_id，跳过种子: %s", torrent.get("id"))
                        pushed_count_this_run -= 1
                        continue
                    
                    # 推送到下载器。中途停用则不推送，也不写会挡住下次重试的历史。
                    status = "downloaded"
                    info_hash = None
                    downloader = None
                    if rule.downloader_id:
                        downloader = take_automation_downloader(
                            rule.downloader_id, original_identity=original_identity
                        )
                        if downloader is None:
                            logger.info(f"推送前下载器已停用，跳过且不记历史: {torrent['name']}")
                            discard_torrent_file(torrent_path)
                            pushed_count_this_run -= 1
                            continue

                        if downloader:
                            if await disk_free_blocks_push(downloader, push_policy, rule.save_path):
                                discard_torrent_file(torrent_path)
                                pushed_count_this_run -= 1
                                continue
                            info_hash = await add_torrent(
                                downloader,
                                str(torrent_path),
                                rule.save_path,
                                rule.tags,
                                rule.download_limit_kbps,
                                rule.upload_limit_kbps
                            )
                            status = "pushing" if info_hash else "push_failed"
                            logger.info(f"推送到下载器: {bool(info_hash)}, hash: {info_hash}")
                            
                            # 如果推送失败，回退计数
                            if not info_hash:
                                pushed_count_this_run -= 1
                    
                    discount_end_time = parse_to_beijing_naive(torrent.get("discount_end_time"))
                    
                    # 记录下载历史（包含封面图片）
                    history = DownloadHistory(
                        account_id=account.id,
                        torrent_id=torrent["id"],
                        torrent_name=torrent["name"],
                        torrent_size=torrent["size"],
                        rule_id=rule.id,
                        downloader_id=rule.downloader_id,
                        status=status,
                        info_hash=info_hash,
                        discount_type=torrent.get("discount"),
                        discount_end_time=discount_end_time,
                        images=torrent.get("images")  # 保存封面图片 URL
                    )
                    db.add(history)
                    orphan_downloader = downloader if rule.downloader_id else None
                    saved = await commit_history_or_cleanup_orphan(
                        db,
                        info_hash=info_hash,
                        downloader=orphan_downloader,
                        torrent_name=torrent["name"],
                    )
                    if not saved:
                        pushed_count_this_run -= 1
                        continue

                    if info_hash:
                        discard_torrent_file(torrent_path)
                    
                    # 如果有促销到期时间且推送成功，调度精准删种任务
                    if discount_end_time and info_hash:
                        schedule_precise_delete(
                            history_id=history.id,
                            torrent_name=torrent["name"],
                            discount_end_time=discount_end_time,
                            info_hash=info_hash
                        )
                
                # 输出过滤统计
                logger.info(f"规则 '{rule.name}' 过滤统计: 本地历史={skip_local_history}, 网站历史={skip_tracker_history}, 规则不匹配={skip_rule_mismatch}, 本次推送={pushed_count_this_run}")
                    
            except Exception as e:
                logger.error(f"处理规则 '{rule.name}' 失败: {e}")
                
    finally:
        db.close()


async def check_expired_torrents():
    """检查需要删除的种子：下载中且（促销过期或非免费）的种子
    
    这个功能很重要，因为 PT 网站对分享率要求很高。
    需要删除的情况（仅针对下载中的种子）：
    1. 促销已过期且未完成的种子
    2. 非免费促销（如50%、无优惠）且未完成的种子
    
    做种中的种子不需要删除，因为已经下载完成，不会产生下载量。
    """
    # 记录执行时间
    last_execution_times["check_expired"] = beijing_now()
    
    # 检查是否允许执行
    if not is_task_allowed("expired_check"):
        logger.info("过期检查任务在当前时间段被禁用，跳过")
        return
    
    db = SessionLocal()
    try:
        auto_delete_config = load_auto_delete_config(db)
        
        # 如果禁用了自动删种，直接返回
        if not auto_delete_config.get("enabled", True):
            logger.info(f" 自动删种功能已禁用")
            return
        
        now = beijing_now()
        
        # 免费促销类型列表
        FREE_DISCOUNT_TYPES = ["FREE", "_2X_FREE"]
        
        # 只查找"下载中"状态的记录
        # 下载中的状态包括：downloading, pending, pushing, queued, paused
        downloading_statuses = ["downloading", "pending", "pushing", "queued", "paused"]
        
        all_records = db.query(DownloadHistory).filter(
            DownloadHistory.status.in_(downloading_statuses),
            DownloadHistory.info_hash != None,
            DownloadHistory.downloader_id != None
        ).all()
        
        # 筛选需要删除的记录
        records_to_check = []
        for record in all_records:
            should_check = False
            reason = ""
            
            # 情况1：有促销到期时间且已过期
            if record.discount_end_time and record.discount_end_time < now:
                should_check = True
                reason = "促销已过期"
            
            # 情况2：促销类型不是免费的（非FREE和_2X_FREE）
            elif record.discount_type and record.discount_type not in FREE_DISCOUNT_TYPES:
                should_check = True
                reason = f"非免费促销({record.discount_type})"
            
            if should_check:
                records_to_check.append((record, reason))
        
        logger.info(f" 检查下载中的非免费/过期种子，找到 {len(records_to_check)} 个需要处理")
        logger.info(f" 删种设置: 启用={auto_delete_config['enabled']}, 范围={auto_delete_config['delete_scope']}, 检查标签={auto_delete_config['check_tags']}")
        
        if not records_to_check:
            return
        
        rule_ids = {record.rule_id for record, _reason in records_to_check if record.rule_id}
        rules_by_id = {}
        if rule_ids:
            rules_by_id = {
                rule.id: rule
                for rule in db.query(FilterRule).filter(FilterRule.id.in_(rule_ids)).all()
            }
        downloader_ids = {record.downloader_id for record, _reason in records_to_check if record.downloader_id}
        downloaders_by_id = {}
        if downloader_ids:
            downloaders_by_id = {
                item.id: item
                for item in db.query(Downloader).filter(Downloader.id.in_(downloader_ids)).all()
            }

        grouped_records = {}
        for record, reason in records_to_check:
            grouped_records.setdefault(record.downloader_id, []).append((record, reason))

        delete_scope = auto_delete_config.get("delete_scope", "all")
        check_tags = auto_delete_config.get("check_tags", True)

        for downloader_id, grouped in grouped_records.items():
            downloader = downloaders_by_id.get(downloader_id)
            torrent_map = None
            if downloader and not downloader.is_active:
                logger.info(" 下载器已停用，跳过自动删种: %s", downloader.name)
                continue
            if downloader:
                try:
                    torrents = await get_all_torrents_with_details(downloader, fresh=True)
                    torrent_map = {(item.get("hash") or "").lower(): item for item in torrents}
                except Exception as exc:
                    logger.info(" 获取下载器 %s 种子列表失败，本轮跳过: %s", downloader.name, exc)
                    continue

            for record, reason in grouped:
                if not downloader or torrent_map is None:
                    logger.info(f" 下载器不存在: {record.torrent_name}")
                    continue

                rule = rules_by_id.get(record.rule_id) if record.rule_id else None
                rule_tags = set(rule.tags) if rule and rule.tags else set()
                rule_mode = rule.mode if rule else None

                if rule_mode:
                    if delete_scope == "normal" and rule_mode == "adult":
                        logger.info(f" 跳过成人种子（设置为仅删除正常种子）: {record.torrent_name}")
                        continue
                    if delete_scope == "adult" and rule_mode == "normal":
                        logger.info(f" 跳过正常种子（设置为仅删除成人种子）: {record.torrent_name}")
                        continue

                try:
                    torrent_info = torrent_map.get((record.info_hash or "").lower())

                    if torrent_info is None:
                        record.status = "expired_deleted"
                        logger.info(f" 种子已不存在: {record.torrent_name}")
                        continue

                    if torrent_is_completed(torrent_info):
                        record.status = "completed"
                        logger.info(f" 种子已完成: {record.torrent_name}")
                        continue

                    if tag_protects_from_delete(torrent_info, rule_tags, check_tags):
                        logger.info(
                            f" 种子标签不匹配规则，跳过删除: {record.torrent_name} "
                            f"(规则标签: {rule_tags})"
                        )
                        continue

                    try:
                        latest = await get_torrent_info_with_tags(
                            downloader, record.info_hash, fresh=True
                        )
                    except Exception as exc:
                        logger.info(f" 删除前复核失败，跳过 {record.torrent_name}: {exc}")
                        continue
                    if latest is None:
                        record.status = "expired_deleted"
                        logger.info(f" 种子已不存在: {record.torrent_name}")
                        continue
                    if torrent_is_completed(latest):
                        record.status = "completed"
                        logger.info(f" 删除前种子已完成，取消删除: {record.torrent_name}")
                        continue
                    if tag_protects_from_delete(latest, rule_tags, check_tags):
                        logger.info(f" 删除前标签已变化，取消删除: {record.torrent_name}")
                        continue
                    if torrent_has_keep_tag(latest, keep_tag_names(auto_delete_config)):
                        logger.info(f" 命中保留标签，跳过: {record.torrent_name}")
                        continue
                    if not downloader_still_accepts_automation(downloader):
                        logger.info(f" 删除前下载器已停用或连接已变更，跳过: {record.torrent_name}")
                        continue

                    progress = latest.get("progress", 0) or 0
                    mode_info = f"模式: {rule_mode}" if rule_mode else "手动上传"
                    logger.info(
                        f" 删除种子: {record.torrent_name} (原因: {reason}, {mode_info}, 进度: {progress:.1f}%)"
                    )

                    success = await delete_torrent(downloader, record.info_hash, delete_files=True)
                    if success:
                        record.status = "expired_deleted"
                        logger.info(f" 已删除种子: {record.torrent_name}")
                    else:
                        logger.info(f" 删除种子失败: {record.torrent_name}")
                except Exception as e:
                    logger.info(f" 处理过期种子失败 {record.torrent_name}: {e}")
        
        db.commit()
        
    except Exception as e:
        logger.info(f" 检查过期种子任务失败: {e}")
    finally:
        db.close()


async def check_dynamic_delete():
    """检查动态删种：根据容量阈值自动删除种子"""
    # 记录执行时间
    last_execution_times["dynamic_delete"] = beijing_now()
    
    db = SessionLocal()
    try:
        auto_delete_config = load_auto_delete_config(db)
        
        # 如果禁用了动态删种，直接返回
        if not auto_delete_config.get("enable_dynamic_delete", False):
            return
        
        # 动态删种必须指定下载器
        if not auto_delete_config.get("downloader_id"):
            logger.info(f" 动态删种功能已启用，但未指定下载器，跳过")
            return
        
        logger.info(
            f" 开始检查动态删种，容量阈值: {auto_delete_config['max_capacity_gb']} GB，"
            f"剩余容量: {auto_delete_config['min_capacity_gb']} GB"
        )
        
        # 获取指定的下载器
        downloader = db.query(Downloader).filter(
            Downloader.id == auto_delete_config["downloader_id"],
            Downloader.is_active == True
        ).first()
        
        if not downloader:
            logger.info(f" 指定的下载器不存在或未激活: {auto_delete_config['downloader_id']}")
            return
        
        try:
            logger.info(f" 检查下载器: {downloader.name}")
            
            # 容量看的是全部种子的占用体积，不是磁盘空闲空间。
            # max_capacity_gb：占用达到这个值就开始删
            # min_capacity_gb：一直删到占用降到这个剩余容量
            all_torrents = await get_all_torrents_with_details(downloader, fresh=True)
            if not all_torrents:
                logger.info(f" 下载器 {downloader.name} 没有种子")
                return

            total_size_gb = sum(int(item.get("size") or 0) for item in all_torrents) / (1024 ** 3)
            trigger_threshold_gb = float(auto_delete_config["max_capacity_gb"])
            target_size_gb = float(auto_delete_config["min_capacity_gb"])

            logger.info(f" 下载器 {downloader.name} 当前种子占用 {total_size_gb:.2f} GB")

            if total_size_gb < trigger_threshold_gb:
                logger.info(
                    f" 下载器 {downloader.name} 占用未到容量阈值"
                    f"（{total_size_gb:.2f} < {trigger_threshold_gb} GB），跳过"
                )
                return

            need_to_free_gb = total_size_gb - target_size_gb
            logger.info(
                f" 下载器 {downloader.name} 占用已达到容量阈值 {trigger_threshold_gb} GB，"
                f"开始删除，直到占用降到剩余容量 {target_size_gb} GB，需要释放 {need_to_free_gb:.2f} GB"
            )

            # 只删本程序按筛选规则推送、并且能对上下载记录的种子。
            # 手动添加、或没有规则的记录，不进入删除集合。
            filtered_torrents = []
            skipped_unmanaged = 0
            delete_scope = auto_delete_config.get("delete_scope", "all")
            check_tags = auto_delete_config.get("check_tags", True)
            keep_tags = keep_tag_names(auto_delete_config)

            for torrent in all_torrents:
                history_record = db.query(DownloadHistory).filter(
                    DownloadHistory.info_hash == torrent["hash"],
                    DownloadHistory.downloader_id == downloader.id
                ).first()

                if not history_record or not history_record.rule_id:
                    skipped_unmanaged += 1
                    continue

                rule = db.query(FilterRule).filter(FilterRule.id == history_record.rule_id).first()
                if not rule:
                    skipped_unmanaged += 1
                    continue

                if delete_scope == "normal" and rule.mode == "adult":
                    continue
                elif delete_scope == "adult" and rule.mode == "normal":
                    continue

                if check_tags and rule.tags:
                    rule_tags = set(rule.tags)
                    torrent_tags = set(torrent.get("tags", []))
                    if not rule_tags.intersection(torrent_tags):
                        continue

                if torrent_has_keep_tag(torrent, keep_tags):
                    continue

                filtered_torrents.append(torrent)

            if skipped_unmanaged:
                logger.info(f" 跳过 {skipped_unmanaged} 个非本程序规则管理的种子")
            
            if not filtered_torrents:
                logger.info(f" 下载器 {downloader.name} 没有符合删除条件的种子")
                return
            
            # 执行删种
            delete_strategy = auto_delete_config.get("delete_strategy", "oldest_first")
            async def confirm_not_kept(torrent):
                latest = await get_torrent_info_with_tags(downloader, torrent["hash"], fresh=True)
                if not latest:
                    logger.info(f" 容量删除前没有读到种子，跳过 {torrent.get('name')}")
                    return False
                if torrent_has_keep_tag(latest, keep_tags):
                    logger.info(f" 容量删除前命中保留标签，跳过 {torrent.get('name')}")
                    return False
                return True

            deleted_hashes = await delete_torrents_by_free_space(
                downloader,
                filtered_torrents,
                need_to_free_gb,
                delete_strategy,
                allow_delete=lambda: downloader_still_accepts_automation(downloader),
                confirm_delete=confirm_not_kept,
            )
            
            # 更新下载历史状态
            if deleted_hashes:
                for hash_value in deleted_hashes:
                    history_record = db.query(DownloadHistory).filter(
                        DownloadHistory.info_hash == hash_value,
                        DownloadHistory.downloader_id == downloader.id
                    ).first()
                    if history_record:
                        history_record.status = "dynamic_deleted"
                
                db.commit()
                logger.info(f" 下载器 {downloader.name} 动态删种完成，删除了 {len(deleted_hashes)} 个种子")
            
        except Exception as e:
            logger.info(f" 处理下载器 {downloader.name} 失败: {e}")
        
    except Exception as e:
        logger.info(f" 动态删种任务失败: {e}")
    finally:
        db.close()


async def check_unregistered_torrents():
    """检查并删除被站点删除的种子（Tracker 返回 unregistered）
    
    当种子被站点删除后，Tracker 会返回 "torrent not registered" 等错误消息。
    这个任务会检查所有种子的 Tracker 状态，自动删除已被站点删除的种子。
    """
    # 记录执行时间
    last_execution_times["check_unregistered"] = beijing_now()
    
    db = SessionLocal()
    try:
        auto_delete_config = load_auto_delete_config(db)
        
        # 如果未启用自动删除未注册种子，直接返回
        if not auto_delete_config.get("auto_delete_unregistered", False):
            return
        
        logger.info("开始检查被站点删除的种子（Tracker unregistered）")
        
        # 获取所有活跃的下载器
        downloaders = db.query(Downloader).filter(Downloader.is_active == True).all()
        
        if not downloaders:
            logger.info("没有活跃的下载器，跳过检查")
            return
        
        total_deleted = 0
        keep_tags = keep_tag_names(auto_delete_config)
        
        for downloader in downloaders:
            try:
                logger.info(f"检查下载器: {downloader.name}")
                
                # 获取该下载器的所有种子（删种不用展示缓存）
                all_torrents = await get_all_torrents_with_details(downloader, fresh=True)
                
                if not all_torrents:
                    continue
                
                logger.info(f"下载器 {downloader.name} 共有 {len(all_torrents)} 个种子")

                flags = await check_torrents_unregistered(
                    downloader,
                    [torrent.get("hash") for torrent in all_torrents],
                )

                for torrent in all_torrents:
                    try:
                        is_unregistered = flags.get(torrent.get("hash"), False)

                        if is_unregistered:
                            if torrent_has_keep_tag(torrent, keep_tags):
                                logger.info(f"命中保留标签，跳过未注册种子: {torrent['name']}")
                                continue
                            try:
                                latest = await get_torrent_info_with_tags(
                                    downloader, torrent.get("hash"), fresh=True
                                )
                            except Exception as exc:
                                logger.warning(f"未注册删除前复核失败，跳过 {torrent.get('name')}: {exc}")
                                continue
                            if not latest or torrent_has_keep_tag(latest, keep_tags):
                                logger.info(f"未注册删除前复核未通过，跳过 {torrent.get('name')}")
                                continue
                            if not downloader_still_accepts_automation(downloader):
                                logger.info(f"下载器已停用或连接已变更，停止删除未注册种子: {downloader.name}")
                                break
                            logger.info(f"发现被站点删除的种子: {torrent['name']}")
                            
                            # 删除种子（包含文件）
                            success = await delete_torrent(downloader, torrent["hash"], delete_files=True)
                            
                            if success:
                                total_deleted += 1
                                logger.info(f"已删除被站点删除的种子: {torrent['name']}")
                                
                                # 更新下载历史状态
                                history_record = db.query(DownloadHistory).filter(
                                    DownloadHistory.info_hash == torrent["hash"],
                                    DownloadHistory.downloader_id == downloader.id
                                ).first()
                                
                                if history_record:
                                    history_record.status = "unregistered_deleted"
                            else:
                                logger.warning(f"删除种子失败: {torrent['name']}")
                    
                    except Exception as e:
                        logger.error(f"检查种子 {torrent['name']} 失败: {e}")
                        continue
                
            except Exception as e:
                logger.error(f"处理下载器 {downloader.name} 失败: {e}")
                continue
        
        db.commit()
        
        if total_deleted > 0:
            logger.info(f"检查完成，共删除 {total_deleted} 个被站点删除的种子")
        else:
            logger.info("检查完成，没有发现被站点删除的种子")
        
    except Exception as e:
        logger.error(f"检查未注册种子任务失败: {e}")
    finally:
        db.close()


async def sync_download_status():
    """定时同步下载历史状态（按下载器批量拉取，减少 RPC 次数）"""
    last_execution_times["sync_status"] = beijing_now()
    cleanup_old_torrent_files()

    from services.downloader import get_all_torrents_with_details, normalize_torrent_status

    db = SessionLocal()
    try:
        records = db.query(DownloadHistory).filter(
            DownloadHistory.info_hash != None,
            DownloadHistory.downloader_id != None,
            DownloadHistory.status.notin_(["failed", "expired_deleted", "dynamic_deleted"]),
        ).all()

        if not records:
            return

        downloader_cache = {}
        records_by_downloader = {}
        for record in records:
            if record.downloader_id not in downloader_cache:
                downloader_cache[record.downloader_id] = db.query(Downloader).filter(
                    Downloader.id == record.downloader_id
                ).first()
            records_by_downloader.setdefault(record.downloader_id, []).append(record)

        updated_count = 0

        for downloader_id, downloader_records in records_by_downloader.items():
            downloader = downloader_cache.get(downloader_id)
            if not downloader:
                continue
            try:
                all_torrents = await get_all_torrents_with_details(downloader, fresh=True)
                torrent_info_map = {t.get("hash", "").lower(): t for t in all_torrents}
            except Exception:
                continue

            for record in downloader_records:
                try:
                    key = record.info_hash.lower() if record.info_hash else ""
                    torrent_info = torrent_info_map.get(key)

                    if torrent_info is None:
                        if record.status != "deleted":
                            record.status = "deleted"
                            updated_count += 1
                            cancel_precise_delete(record.id)
                        continue

                    new_status = normalize_torrent_status(
                        torrent_info.get("state", ""),
                        torrent_info.get("progress", 0),
                        torrent_is_completed(torrent_info),
                    )

                    if new_status == "seeding":
                        if record.is_favorited and record.rule_id and not record.unfavorited_at:
                            rule = db.query(FilterRule).filter(FilterRule.id == record.rule_id).first()
                            if rule and rule.rule_type == "favorite" and rule.auto_unfavorite_after_seeding:
                                account = db.query(Account).filter(Account.id == record.account_id).first()
                                if account and account.api_key:
                                    try:
                                        from services.scraper import MTeamAPI

                                        api = MTeamAPI(account.api_key)
                                        result = await api.remove_favorite(record.torrent_id)
                                        if result["success"]:
                                            record.unfavorited_at = beijing_now()
                                            logger.info(f"自动取消收藏: {record.torrent_name} (已完成做种)")
                                    except Exception as e:
                                        logger.error(f"取消收藏异常: {record.torrent_name}, {e}")

                    if new_status in ["completed", "seeding"]:
                        cancel_precise_delete(record.id)

                    if new_status and record.status != new_status:
                        record.status = new_status
                        updated_count += 1
                except Exception:
                    continue

        if updated_count > 0:
            db.commit()
            logger.info(f" 状态同步完成，更新了 {updated_count} 条记录")

    except Exception as e:
        logger.info(f" 状态同步任务失败: {e}")
    finally:
        db.close()


def seed_goal_send_allowed(downloader, info_hash: str, rule_mode: str) -> bool:
    """在工作线程里、删除请求发出前，用最新设置和最新种子再判一次。"""
    import time
    from services.downloader import (
        _sync_get_qb_torrent_info_with_tags,
        _sync_get_tr_torrent_info_with_tags,
    )

    probe = SessionLocal()
    try:
        current = load_auto_delete_config(probe)
    except Exception as exc:
        logger.info(f"做种达标: 读取最新设置失败，取消发送: {exc}")
        return False
    finally:
        probe.close()
    if not current.get("enabled", True) or not current.get("enable_seed_goal_delete"):
        return False
    scope = current.get("delete_scope", "all")
    if scope == "normal" and rule_mode == "adult":
        return False
    if scope == "adult" and rule_mode == "normal":
        return False
    if not downloader_still_accepts_automation(downloader):
        return False
    try:
        if getattr(downloader, "type", None) == "qbittorrent":
            latest = _sync_get_qb_torrent_info_with_tags(downloader, info_hash, fresh=True)
        elif getattr(downloader, "type", None) == "transmission":
            latest = _sync_get_tr_torrent_info_with_tags(downloader, info_hash)
        else:
            return False
    except Exception as exc:
        logger.info(f"做种达标: 发送前读取种子失败，取消发送: {exc}")
        return False
    if not latest or torrent_has_keep_tag(latest, keep_tag_names(current)):
        return False
    return seed_goal_reason(latest, current, time.time()) is not None


async def check_seed_goal_delete():
    """已完成、且由本程序规则推送的种子，做种时长、分享率或未活动达到设定后删除。"""
    import time

    last_execution_times["seed_goal_delete"] = beijing_now()
    db = SessionLocal()
    try:
        config = load_auto_delete_config(db)
        if not config.get("enabled", True) or not config.get("enable_seed_goal_delete"):
            return
        keep_tags = keep_tag_names(config)
        delete_scope = config.get("delete_scope", "all")
        downloaders = db.query(Downloader).filter(Downloader.is_active == True).all()
        chosen = config.get("downloader_id")
        if chosen:
            downloaders = [item for item in downloaders if item.id == chosen]
        deleted = 0
        for downloader in downloaders:
            try:
                torrents = await get_all_torrents_with_details(downloader, fresh=True)
            except Exception as exc:
                logger.info(f"做种达标: 读取 {downloader.name} 失败: {exc}")
                continue
            for torrent in torrents:
                if torrent_has_keep_tag(torrent, keep_tags):
                    continue
                if not seed_goal_reason(torrent, config, time.time()):
                    continue
                info_hash = torrent.get("hash")
                if not info_hash:
                    continue
                history = db.query(DownloadHistory).filter(
                    DownloadHistory.info_hash == info_hash,
                    DownloadHistory.downloader_id == downloader.id,
                ).first()
                if not history or not history.rule_id:
                    continue
                rule = db.query(FilterRule).filter(FilterRule.id == history.rule_id).first()
                if not rule:
                    continue
                if delete_scope == "normal" and rule.mode == "adult":
                    continue
                if delete_scope == "adult" and rule.mode == "normal":
                    continue
                try:
                    latest = await get_torrent_info_with_tags(downloader, info_hash, fresh=True)
                except Exception as exc:
                    logger.info(f"做种达标: 删除前复核失败，跳过 {torrent.get('name')}: {exc}")
                    continue
                if not latest:
                    continue
                probe = SessionLocal()
                try:
                    current = load_auto_delete_config(probe)
                finally:
                    probe.close()
                if not current.get("enabled", True) or not current.get("enable_seed_goal_delete"):
                    logger.info("做种达标: 自动删种或做种达标已关闭，停止后续删除")
                    break
                if torrent_has_keep_tag(latest, keep_tag_names(current)):
                    logger.info(f"做种达标: 最新保留标签命中，跳过 {torrent.get('name')}")
                    continue
                reason = seed_goal_reason(latest, current, time.time())
                if not reason:
                    logger.info(f"做种达标: 按最新条件未达标，跳过 {torrent.get('name')}")
                    continue
                scope = current.get("delete_scope", "all")
                if scope == "normal" and rule.mode == "adult":
                    continue
                if scope == "adult" and rule.mode == "normal":
                    continue
                if not downloader_still_accepts_automation(downloader):
                    logger.info(f"做种达标: 下载器已停用或连接已变更，停止 {downloader.name}")
                    break
                rule_mode = rule.mode
                success = await delete_torrent(
                    downloader,
                    info_hash,
                    delete_files=True,
                    before_send=lambda dl=downloader, ih=info_hash, mode=rule_mode: seed_goal_send_allowed(dl, ih, mode),
                )
                if success:
                    history.status = "seed_goal_deleted"
                    deleted += 1
                    logger.info(f"做种达标: 已删除 {torrent.get('name')}（{reason}）")
        if deleted:
            db.commit()
            logger.info(f"做种达标删除完成，共 {deleted} 个")
    except Exception as exc:
        logger.info(f"做种达标删除任务失败: {exc}")
    finally:
        db.close()


def start_scheduler():
    """启动定时任务"""
    intervals = get_refresh_intervals()
    
    # 账号信息刷新任务
    scheduler.add_job(
        refresh_all_accounts,
        IntervalTrigger(seconds=intervals["account_refresh_interval"]),
        id="refresh_accounts",
        replace_existing=True,
        max_instances=1,
    )
    
    # 自动下载检查任务
    scheduler.add_job(
        auto_download_torrents,
        IntervalTrigger(seconds=intervals["torrent_check_interval"]),
        id="auto_download",
        replace_existing=True,
        max_instances=1,
    )
    
    # 过期种子检查任务
    scheduler.add_job(
        check_expired_torrents,
        IntervalTrigger(seconds=intervals["expired_check_interval"]),
        id="check_expired",
        replace_existing=True,
        max_instances=1,
    )
    
    # 动态删种检查任务（每30分钟执行一次）
    scheduler.add_job(
        check_dynamic_delete,
        IntervalTrigger(seconds=1800),  # 30分钟
        id="dynamic_delete",
        replace_existing=True,
        max_instances=1,
    )

    # 做种达标删除（每30分钟）
    scheduler.add_job(
        check_seed_goal_delete,
        IntervalTrigger(seconds=1800),
        id="seed_goal_delete",
        replace_existing=True,
        max_instances=1,
    )
    
    # 下载状态同步任务（每60秒执行一次）
    scheduler.add_job(
        sync_download_status,
        IntervalTrigger(seconds=60),  # 1分钟
        id="sync_status",
        replace_existing=True,
        max_instances=1,
    )
    
    # 检查被站点删除的种子任务（每10分钟执行一次）
    scheduler.add_job(
        check_unregistered_torrents,
        IntervalTrigger(seconds=600),  # 10分钟
        id="check_unregistered",
        replace_existing=True,
        max_instances=1,
    )


    scheduler.start()
    logger.info(f" 定时任务已启动")
    logger.info(f" 账号刷新间隔: {intervals['account_refresh_interval']}秒")
    logger.info(f" 种子检查间隔: {intervals['torrent_check_interval']}秒")
    logger.info(f" 过期检查间隔: {intervals['expired_check_interval']}秒")
    logger.info(f" 状态同步间隔: 60秒")
    
    # 恢复精准删种任务（服务重启后需要重新调度）
    restore_precise_delete_jobs()


def restore_precise_delete_jobs():
    """恢复精准删种任务
    
    服务重启后，需要为所有下载中且有到期时间的种子重新调度精准删种任务。
    """
    db = SessionLocal()
    try:
        now = beijing_now()
        downloading_statuses = ["downloading", "pending", "pushing", "queued", "paused"]
        
        # 查找所有下载中且有到期时间的记录
        records = db.query(DownloadHistory).filter(
            DownloadHistory.status.in_(downloading_statuses),
            DownloadHistory.info_hash != None,
            DownloadHistory.discount_end_time != None
        ).all()
        
        scheduled_count = 0
        for record in records:
            # 只调度还未到期的种子
            if record.discount_end_time > now:
                schedule_precise_delete(
                    history_id=record.id,
                    torrent_name=record.torrent_name,
                    discount_end_time=record.discount_end_time,
                    info_hash=record.info_hash
                )
                scheduled_count += 1
        
        if scheduled_count > 0:
            logger.info(f"已恢复 {scheduled_count} 个精准删种任务")
    except Exception as e:
        logger.error(f"恢复精准删种任务失败: {e}")
    finally:
        db.close()


def stop_scheduler():
    """停止定时任务"""
    scheduler.shutdown()
    logger.info("定时任务已停止")


async def restart_scheduler_with_new_intervals(new_intervals: Dict[str, int]):
    """使用新的间隔设置重启调度器"""
    logger.info(f" 正在应用新的刷新间隔设置: {new_intervals}")
    
    # 更新现有任务的间隔
    if scheduler.running:
        # 更新账号刷新任务
        if "account_refresh_interval" in new_intervals:
            scheduler.reschedule_job(
                "refresh_accounts",
                trigger=IntervalTrigger(seconds=new_intervals["account_refresh_interval"])
            )
            logger.info(f" 账号刷新间隔已更新为: {new_intervals['account_refresh_interval']}秒")
        
        # 更新种子检查任务
        if "torrent_check_interval" in new_intervals:
            scheduler.reschedule_job(
                "auto_download",
                trigger=IntervalTrigger(seconds=new_intervals["torrent_check_interval"])
            )
            logger.info(f" 种子检查间隔已更新为: {new_intervals['torrent_check_interval']}秒")
        
        # 更新过期检查任务
        if "expired_check_interval" in new_intervals:
            scheduler.reschedule_job(
                "check_expired",
                trigger=IntervalTrigger(seconds=new_intervals["expired_check_interval"])
            )
            logger.info(f" 过期检查间隔已更新为: {new_intervals['expired_check_interval']}秒")
    else:
        logger.warning("调度器未运行，无法更新间隔")


def get_scheduler_status() -> Dict[str, Any]:
    """获取调度器状态信息"""
    if not scheduler.running:
        return {
            "running": False,
            "jobs": [],
            "schedule_control": {
                "enabled": False,
                "current_status": {}
            }
        }
    
    jobs = []
    for job in scheduler.get_jobs():
        next_run = job.next_run_time
        
        # 获取上次执行时间
        last_run = last_execution_times.get(job.id)
        
        jobs.append({
            "id": job.id,
            "name": job.name or job.id,
            "next_run": next_run.isoformat() if next_run else None,
            "last_run": last_run.isoformat() if last_run else None,
            "trigger": str(job.trigger)
        })
    
    # 获取时间段控制状态
    schedule_control = get_schedule_control()
    current_status = {}
    
    if schedule_control.get("enabled", False):
        # 检查当前各任务的允许状态
        current_status = {
            "auto_download": is_task_allowed("auto_download"),
            "expired_check": is_task_allowed("expired_check"),
            "account_refresh": is_task_allowed("account_refresh"),
            "current_time": beijing_now().strftime("%H:%M"),
            "current_time_range": get_current_time_range()
        }
    
    return {
        "running": True,
        "jobs": jobs,
        "current_intervals": get_refresh_intervals(),
        "schedule_control": {
            "enabled": schedule_control.get("enabled", False),
            "current_status": current_status,
            "time_ranges": schedule_control.get("time_ranges", [])
        },
        "precise_delete": {
            "advance_seconds": EXPIRE_DELETE_ADVANCE_SECONDS,
            "pending_jobs": len(get_precise_delete_jobs()),
            "jobs": get_precise_delete_jobs()
        }
    }


def get_current_time_range() -> Dict[str, Any]:
    """获取当前时间所在的时间段信息"""
    control = get_schedule_control()
    
    if not control.get("enabled", False):
        return {"in_range": False, "description": "时间段控制未启用"}
    
    time_ranges = control.get("time_ranges", [])
    if not time_ranges:
        return {"in_range": False, "description": "未配置时间段"}
    
    now = beijing_now()
    current_minutes = now.hour * 60 + now.minute
    
    for i, time_range in enumerate(time_ranges):
        start = time_range.get("start", "00:00")
        end = time_range.get("end", "24:00")
        
        start_minutes = parse_hhmm_to_minutes(start)
        end_minutes = parse_hhmm_to_minutes(end)
        if start_minutes is None or end_minutes is None:
            continue
        
        # 处理跨天的情况
        if start_minutes <= end_minutes:
            in_range = start_minutes <= current_minutes < end_minutes
        else:
            in_range = current_minutes >= start_minutes or current_minutes < end_minutes
        
        if in_range:
            return {
                "in_range": True,
                "range_index": i,
                "start": start,
                "end": end,
                "description": f"当前时间段: {start} - {end}",
                "settings": {
                    "auto_download": time_range.get("auto_download", True),
                    "expired_check": time_range.get("expired_check", True),
                    "account_refresh": time_range.get("account_refresh", True)
                }
            }
    
    return {
        "in_range": False,
        "description": "当前时间不在任何配置的时间段内"
    }
