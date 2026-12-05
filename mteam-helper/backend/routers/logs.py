"""
日志查看 API

提供日志文件的查看和管理功能
"""

from fastapi import APIRouter, Query, HTTPException
from typing import List, Optional
from datetime import datetime
import os

from config import LOG_DIR
from utils.path_safety import resolve_under_dir, sanitize_log_filename
from utils.http_errors import reraise_http_or_generic
from utils.logger import api_logger as logger

router = APIRouter(prefix="/logs", tags=["logs"])


def _read_log_tail(path, max_bytes: int = 8 * 1024 * 1024) -> list:
    """从文件尾部读取，避免把整天的日志一次性载入内存。"""
    size = path.stat().st_size
    with open(path, "rb") as handle:
        if size > max_bytes:
            handle.seek(size - max_bytes)
            handle.readline()
        data = handle.read()
    text = data.decode("utf-8", errors="replace")
    if text.startswith("\ufeff"):
        text = text.lstrip("\ufeff")
    return text.splitlines(keepends=True)


def _safe_log_path(filename: str):
    """filename 必须 resolve 后仍在 LOG_DIR，且仅 .log。"""
    try:
        safe_name = sanitize_log_filename(filename)
        path = resolve_under_dir(LOG_DIR, safe_name)
    except ValueError:
        raise HTTPException(status_code=400, detail="无效的文件名")
    return path


@router.get("")
async def list_log_files():
    """获取所有日志文件列表"""
    if not LOG_DIR.exists():
        return {"files": []}
    
    files = []
    for f in LOG_DIR.iterdir():
        if f.is_file() and f.suffix == ".log":
            stat = f.stat()
            files.append({
                "name": f.name,
                "size": stat.st_size,
                "modified": datetime.fromtimestamp(stat.st_mtime).isoformat()
            })
    
    # 按修改时间倒序
    files.sort(key=lambda x: x["modified"], reverse=True)
    return {"files": files}


@router.get("/{filename}")
async def get_log_content(
    filename: str,
    lines: int = Query(default=200, ge=1, le=5000, description="返回的行数"),
    level: Optional[str] = Query(default=None, description="过滤日志级别"),
    search: Optional[str] = Query(default=None, description="搜索关键词")
):
    """获取日志文件内容
    
    Args:
        filename: 日志文件名
        lines: 返回最后 N 行
        level: 过滤日志级别 (DEBUG/INFO/WARNING/ERROR)
        search: 搜索关键词
    """
    log_file = _safe_log_path(filename)
    if not log_file.exists():
        raise HTTPException(status_code=404, detail="日志文件不存在")
    
    try:
        all_lines = _read_log_tail(log_file)
    except Exception as e:
        reraise_http_or_generic(e, detail="读取日志失败")
    
    # 过滤日志级别
    if level:
        level_upper = level.upper()
        all_lines = [line for line in all_lines if f"[{level_upper}]" in line]
    
    # 搜索关键词
    if search:
        all_lines = [line for line in all_lines if search.lower() in line.lower()]
    
    # 取最后 N 行
    result_lines = all_lines[-lines:] if len(all_lines) > lines else all_lines
    
    return {
        "filename": filename,
        "total_lines": len(all_lines),
        "returned_lines": len(result_lines),
        "content": "".join(result_lines)
    }


@router.delete("/{filename}")
async def delete_log_file(filename: str):
    """删除日志文件"""
    log_file = _safe_log_path(filename)
    if not log_file.exists():
        raise HTTPException(status_code=404, detail="日志文件不存在")
    
    try:
        os.remove(log_file)
        return {"message": "已删除日志文件"}
    except Exception as e:
        reraise_http_or_generic(e, detail="删除失败")


@router.delete("")
async def clear_old_logs(days: int = Query(default=7, ge=1, le=365)):
    """清理指定天数前的日志文件"""
    if not LOG_DIR.exists():
        return {"deleted": 0}
    
    deleted = 0
    now = datetime.now()
    
    for f in LOG_DIR.iterdir():
        if f.is_file() and f.suffix == ".log":
            mtime = datetime.fromtimestamp(f.stat().st_mtime)
            if (now - mtime).days > days:
                try:
                    os.remove(f)
                    deleted += 1
                except OSError as e:
                    logger.warning("清理旧日志失败: %s", e)
    
    return {"deleted": deleted, "message": f"已清理 {days} 天前的日志"}
