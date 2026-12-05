from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import Optional, Dict, Any
import json

from database import get_db
from models import SystemSettings
from services.schedule_control import validate_time_ranges
from utils.http_errors import reraise_http_or_generic
from utils.logger import api_logger as logger

router = APIRouter(prefix="/settings", tags=["系统设置"])

class SettingResponse(BaseModel):
    key: str
    value: Any
    description: Optional[str]
    
    class Config:
        from_attributes = True

class AutoDeleteSettings(BaseModel):
    """自动删种设置"""
    enabled: bool = True  # 是否启用自动删种
    delete_scope: str = "all"  # 删种范围：all(全部), normal(仅正常), adult(仅成人)
    check_tags: bool = True  # 是否检查标签匹配
    # 新增：指定下载器设置
    downloader_id: Optional[int] = None  # 指定下载器ID，None表示所有下载器
    # 新增：动态删种设置
    enable_dynamic_delete: bool = False  # 是否启用动态删种
    max_capacity_gb: float = 1000.0  # 容量阈值（GB）：种子占用达到后开始删
    min_capacity_gb: float = 800.0   # 剩余容量（GB）：删到种子占用降到这个值
    delete_strategy: str = "oldest_first"  # 删除策略：oldest_first(最旧优先), largest_first(最大优先), lowest_ratio(最低分享率优先)
    # 新增：自动删除被站点删除的种子
    auto_delete_unregistered: bool = False  # 是否自动删除被站点删除的种子（Tracker 返回 unregistered）
    # 带这些标签的种子，所有自动删除都跳过
    keep_tags: list = ["保留"]
    # 推送前检查磁盘剩余。0 表示不检查。这是磁盘空闲，不是种子占用
    min_free_space_gb: float = 0
    # 做种达标后删除。未填写的条件不参与；没有任何条件时不删
    enable_seed_goal_delete: bool = False
    seed_goal_match: str = "any"  # any 满足任一，all 全部满足
    seed_goal_hours: float = 0
    seed_goal_ratio: float = 0
    seed_goal_inactive_hours: float = 0

class RefreshIntervalSettings(BaseModel):
    """刷新间隔设置"""
    account_refresh_interval: int = 300  # 账号信息刷新间隔（秒），默认5分钟
    torrent_check_interval: int = 180   # 种子检查间隔（秒），默认3分钟
    expired_check_interval: int = 60    # 过期检查间隔（秒），默认1分钟

class TimeRange(BaseModel):
    """时间段"""
    start: str  # 开始时间，格式 HH:MM
    end: str    # 结束时间，格式 HH:MM

class ScheduleSettings(BaseModel):
    """定时运行设置"""
    enabled: bool = False  # 是否启用定时控制
    time_ranges: list = []  # 时间段列表，每个元素包含 start, end, auto_download, expired_check
    
class UpdateSettingRequest(BaseModel):
    value: Any
    description: Optional[str] = None

@router.get("/auto-delete")
async def get_auto_delete_settings(db: Session = Depends(get_db)):
    """获取自动删种设置"""
    setting = db.query(SystemSettings).filter(
        SystemSettings.key == "auto_delete_expired"
    ).first()
    
    if not setting:
        # 返回默认设置
        default_settings = AutoDeleteSettings()
        return {
            "key": "auto_delete_expired",
            "value": default_settings.dict(),
            "description": "自动删除过期促销种子的设置"
        }
    
    try:
        value = json.loads(setting.value)
        merged = AutoDeleteSettings().dict()
        if isinstance(value, dict):
            merged.update(value)
        return {
            "key": setting.key,
            "value": merged,
            "description": setting.description
        }
    except json.JSONDecodeError:
        # 如果解析失败，返回默认设置
        default_settings = AutoDeleteSettings()
        return {
            "key": "auto_delete_expired",
            "value": default_settings.dict(),
            "description": "自动删除过期促销种子的设置"
        }

@router.put("/auto-delete")
async def update_auto_delete_settings(
    settings: AutoDeleteSettings,
    db: Session = Depends(get_db)
):
    """更新自动删种设置"""
    
    # 验证删种范围参数
    if settings.delete_scope not in ["all", "normal", "adult"]:
        raise HTTPException(
            status_code=400, 
            detail="删种范围必须是 'all'(全部)、'normal'(仅正常) 或 'adult'(仅成人) 之一"
        )
    
    # 验证删除策略参数
    if settings.delete_strategy not in ["oldest_first", "largest_first", "lowest_ratio"]:
        raise HTTPException(
            status_code=400,
            detail="删除策略必须是 'oldest_first'(最旧优先)、'largest_first'(最大优先) 或 'lowest_ratio'(最低分享率优先) 之一"
        )
    
    if settings.seed_goal_match not in ("any", "all"):
        raise HTTPException(status_code=400, detail="做种达标必须是满足任一或全部满足")
    if settings.min_free_space_gb < 0:
        raise HTTPException(status_code=400, detail="磁盘剩余下限不能小于 0")
    if min(settings.seed_goal_hours, settings.seed_goal_ratio, settings.seed_goal_inactive_hours) < 0:
        raise HTTPException(status_code=400, detail="做种时长、分享率和未活动时长不能小于 0")
    if settings.enable_seed_goal_delete and not any((
        settings.seed_goal_hours > 0,
        settings.seed_goal_ratio > 0,
        settings.seed_goal_inactive_hours > 0,
    )):
        raise HTTPException(status_code=400, detail="开启做种达标删种时，至少填写做种时长、分享率或未活动时长")
    if isinstance(settings.keep_tags, str):
        settings.keep_tags = [part.strip() for part in settings.keep_tags.split(",") if part.strip()]
    settings.keep_tags = [str(item).strip() for item in (settings.keep_tags or []) if str(item).strip()]

    # 验证动态删种设置
    if settings.enable_dynamic_delete:
        if settings.downloader_id is None:
            raise HTTPException(
                status_code=400,
                detail="启用动态删种时必须指定下载器"
            )
        if settings.max_capacity_gb <= settings.min_capacity_gb:
            raise HTTPException(
                status_code=400,
                detail="容量阈值必须大于剩余容量"
            )
        if settings.min_capacity_gb <= 0 or settings.max_capacity_gb <= 0:
            raise HTTPException(
                status_code=400,
                detail="容量阈值必须大于0"
            )
    
    # 验证下载器ID是否存在（如果指定了的话）
    if settings.downloader_id is not None:
        from models import Downloader
        downloader = db.query(Downloader).filter(Downloader.id == settings.downloader_id).first()
        if not downloader:
            raise HTTPException(
                status_code=400,
                detail=f"下载器ID {settings.downloader_id} 不存在"
            )
    
    setting = db.query(SystemSettings).filter(
        SystemSettings.key == "auto_delete_expired"
    ).first()
    
    if setting:
        # 更新现有设置
        setting.value = json.dumps(settings.dict(), ensure_ascii=False)
        setting.description = "自动删除过期促销种子的设置"
    else:
        # 创建新设置
        setting = SystemSettings(
            key="auto_delete_expired",
            value=json.dumps(settings.dict(), ensure_ascii=False),
            description="自动删除过期促销种子的设置"
        )
        db.add(setting)
    
    db.commit()
    db.refresh(setting)
    
    return {
        "success": True,
        "message": "自动删种设置已更新",
        "data": {
            "key": setting.key,
            "value": json.loads(setting.value),
            "description": setting.description
        }
    }

@router.get("/refresh-intervals")
async def get_refresh_intervals(db: Session = Depends(get_db)):
    """获取刷新间隔设置"""
    setting = db.query(SystemSettings).filter(
        SystemSettings.key == "refresh_intervals"
    ).first()
    
    if not setting:
        # 返回默认设置
        default_settings = RefreshIntervalSettings()
        return {
            "key": "refresh_intervals",
            "value": default_settings.dict(),
            "description": "系统各项任务的刷新间隔设置"
        }
    
    try:
        value = json.loads(setting.value)
        return {
            "key": setting.key,
            "value": value,
            "description": setting.description
        }
    except json.JSONDecodeError:
        # 如果解析失败，返回默认设置
        default_settings = RefreshIntervalSettings()
        return {
            "key": "refresh_intervals",
            "value": default_settings.dict(),
            "description": "系统各项任务的刷新间隔设置"
        }


@router.put("/refresh-intervals")
async def update_refresh_intervals(
    settings: RefreshIntervalSettings,
    db: Session = Depends(get_db)
):
    """更新刷新间隔设置"""
    
    # 验证间隔参数（最小30秒，最大24小时）
    if not (30 <= settings.account_refresh_interval <= 86400):
        raise HTTPException(
            status_code=400, 
            detail="账号刷新间隔必须在30秒到24小时之间"
        )
    
    if not (30 <= settings.torrent_check_interval <= 86400):
        raise HTTPException(
            status_code=400, 
            detail="种子检查间隔必须在30秒到24小时之间"
        )
    
    if not (30 <= settings.expired_check_interval <= 3600):
        raise HTTPException(
            status_code=400, 
            detail="过期检查间隔必须在30秒到1小时之间"
        )
    
    setting = db.query(SystemSettings).filter(
        SystemSettings.key == "refresh_intervals"
    ).first()
    
    if setting:
        # 更新现有设置
        setting.value = json.dumps(settings.dict(), ensure_ascii=False)
        setting.description = "系统各项任务的刷新间隔设置"
    else:
        # 创建新设置
        setting = SystemSettings(
            key="refresh_intervals",
            value=json.dumps(settings.dict(), ensure_ascii=False),
            description="系统各项任务的刷新间隔设置"
        )
        db.add(setting)
    
    db.commit()
    db.refresh(setting)
    
    # 重新启动调度器以应用新的间隔设置
    from services.scheduler import restart_scheduler_with_new_intervals
    try:
        await restart_scheduler_with_new_intervals(settings.dict())
    except Exception as e:
        logger.exception("重启调度器失败: %s", e)
    
    return {
        "success": True,
        "message": "刷新间隔设置已更新，调度器已重启",
        "data": {
            "key": setting.key,
            "value": json.loads(setting.value),
            "description": setting.description
        }
    }


@router.get("/scheduler-status")
async def get_scheduler_status_api():
    """获取调度器状态"""
    from services.scheduler import get_scheduler_status
    return get_scheduler_status()


@router.get("/schedule-control")
async def get_schedule_control(db: Session = Depends(get_db)):
    """获取定时运行控制设置"""
    setting = db.query(SystemSettings).filter(
        SystemSettings.key == "schedule_control"
    ).first()
    
    if not setting:
        # 返回默认设置
        default_settings = {
            "enabled": False,
            "time_ranges": []
        }
        return {
            "key": "schedule_control",
            "value": default_settings,
            "description": "定时运行控制设置"
        }
    
    try:
        value = json.loads(setting.value)
        return {
            "key": setting.key,
            "value": value,
            "description": setting.description
        }
    except json.JSONDecodeError:
        default_settings = {
            "enabled": False,
            "time_ranges": []
        }
        return {
            "key": "schedule_control",
            "value": default_settings,
            "description": "定时运行控制设置"
        }


@router.put("/schedule-control")
async def update_schedule_control(
    settings: ScheduleSettings,
    db: Session = Depends(get_db)
):
    """更新定时运行控制设置
    
    time_ranges 格式示例：
    [
        {
            "start": "00:00",
            "end": "08:00",
            "auto_download": false,
            "expired_check": true,
            "account_refresh": true
        },
        {
            "start": "08:00",
            "end": "24:00",
            "auto_download": true,
            "expired_check": true,
            "account_refresh": true
        }
    ]
    """
    try:
        validate_time_ranges(settings.time_ranges)
    except ValueError:
        raise HTTPException(status_code=400, detail="时间段必须是合法的 HH:MM")

    setting = db.query(SystemSettings).filter(
        SystemSettings.key == "schedule_control"
    ).first()
    
    settings_dict = {
        "enabled": settings.enabled,
        "time_ranges": settings.time_ranges
    }
    
    if setting:
        setting.value = json.dumps(settings_dict, ensure_ascii=False)
        setting.description = "定时运行控制设置"
    else:
        setting = SystemSettings(
            key="schedule_control",
            value=json.dumps(settings_dict, ensure_ascii=False),
            description="定时运行控制设置"
        )
        db.add(setting)
    
    db.commit()
    db.refresh(setting)
    
    return {
        "success": True,
        "message": "定时运行控制设置已更新",
        "data": {
            "key": setting.key,
            "value": json.loads(setting.value),
            "description": setting.description
        }
    }


@router.post("/restart-scheduler")
async def restart_scheduler():
    """重启调度器（应用当前设置）"""
    from services.scheduler import restart_scheduler_with_new_intervals, get_refresh_intervals
    
    try:
        current_intervals = get_refresh_intervals()
        await restart_scheduler_with_new_intervals(current_intervals)
        return {
            "success": True,
            "message": "调度器已重启",
            "intervals": current_intervals
        }
    except Exception as e:
        reraise_http_or_generic(e, detail="重启调度器失败")

@router.get("/")
async def list_all_settings(db: Session = Depends(get_db)):
    """获取所有系统设置"""
    settings = db.query(SystemSettings).all()
    
    result = {}
    for setting in settings:
        try:
            value = json.loads(setting.value)
        except json.JSONDecodeError:
            value = setting.value
        
        result[setting.key] = {
            "value": value,
            "description": setting.description
        }
    
    return result

@router.get("/{key}")
async def get_setting(key: str, db: Session = Depends(get_db)):
    """获取指定设置"""
    setting = db.query(SystemSettings).filter(SystemSettings.key == key).first()
    
    if not setting:
        raise HTTPException(status_code=404, detail="设置不存在")
    
    try:
        value = json.loads(setting.value)
    except json.JSONDecodeError:
        value = setting.value
    
    return {
        "key": setting.key,
        "value": value,
        "description": setting.description
    }

@router.put("/{key}")
async def update_setting(
    key: str,
    request: UpdateSettingRequest,
    db: Session = Depends(get_db)
):
    """更新指定设置"""
    setting = db.query(SystemSettings).filter(SystemSettings.key == key).first()
    
    # 将值转换为 JSON 字符串
    if isinstance(request.value, (dict, list)):
        value_str = json.dumps(request.value, ensure_ascii=False)
    else:
        value_str = str(request.value)
    
    if setting:
        # 更新现有设置
        setting.value = value_str
        if request.description is not None:
            setting.description = request.description
    else:
        # 创建新设置
        setting = SystemSettings(
            key=key,
            value=value_str,
            description=request.description or f"系统设置: {key}"
        )
        db.add(setting)
    
    db.commit()
    db.refresh(setting)
    
    try:
        parsed_value = json.loads(setting.value)
    except json.JSONDecodeError:
        parsed_value = setting.value
    
    return {
        "success": True,
        "message": f"设置 {key} 已更新",
        "data": {
            "key": setting.key,
            "value": parsed_value,
            "description": setting.description
        }
    }

@router.delete("/{key}")
async def delete_setting(key: str, db: Session = Depends(get_db)):
    """删除指定设置"""
    setting = db.query(SystemSettings).filter(SystemSettings.key == key).first()
    
    if not setting:
        raise HTTPException(status_code=404, detail="设置不存在")
    
    db.delete(setting)
    db.commit()
    
    return {"success": True, "message": f"设置 {key} 已删除"}