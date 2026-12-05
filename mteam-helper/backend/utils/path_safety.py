"""种子上传路径净化：只用 basename，resolve 后必须仍在目标目录。"""
import os
import re
from pathlib import Path
from typing import Optional

_SAFE_TORRENT_ID = re.compile(r"^[A-Za-z0-9._-]{1,80}$")


def sanitize_upload_filename(filename: Optional[str] = None) -> str:
    """只保留文件名本身，拒绝空名与路径穿越。"""
    raw = filename or ""
    name = os.path.basename(raw.replace("\\", "/"))
    name = name.strip()
    if not name or name in {".", ".."}:
        raise ValueError("无效的文件名")
    if "/" in name or "\\" in name:
        raise ValueError("无效的文件名")
    return name


def resolve_under_dir(base: Path, filename: str) -> Path:
    """将 filename 解析到 base 下，若逃逸则抛错。"""
    safe_name = sanitize_upload_filename(filename)
    base_resolved = Path(base).resolve()
    dest = (base_resolved / safe_name).resolve()
    if dest.parent != base_resolved:
        raise ValueError("路径逃逸：目标不在允许目录内")
    return dest


def sanitize_torrent_id(torrent_id: str) -> str:
    """torrent_id 只能是安全文件名（字母数字、点、短横、下划线）。"""
    tid = (torrent_id or "").strip()
    if not _SAFE_TORRENT_ID.fullmatch(tid):
        raise ValueError("非法的种子 ID")
    return tid


def torrent_path_in_dir(base: Path, torrent_id: str) -> Path:
    """将 torrent_id 解析为 TORRENT_DIR 下的 .torrent 路径。"""
    return resolve_under_dir(base, f"{sanitize_torrent_id(torrent_id)}.torrent")


def sanitize_log_filename(filename: Optional[str] = None) -> str:
    """日志文件名：basename 后必须仍是 .log。"""
    name = sanitize_upload_filename(filename)
    if not name.lower().endswith(".log") or name.lower() == ".log":
        raise ValueError("仅允许 .log 文件")
    return name
