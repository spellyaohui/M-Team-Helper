"""本地种子文件：推送成功后删除，失败文件保留一段时间再清理。"""
import time
from pathlib import Path

from config import TORRENT_DIR
from utils.logger import app_logger as logger


def discard_torrent_file(path) -> None:
    """删除已成功推送的本地种子文件。"""
    if not path:
        return
    file_path = Path(path)
    try:
        file_path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("删除本地种子文件失败 %s: %s", file_path, exc)


def cleanup_old_torrent_files(max_age_seconds: int = 2 * 24 * 3600) -> int:
    """删除超过保留期的 .torrent。默认保留 2 天，覆盖推送失败后的重试窗口。"""
    if not TORRENT_DIR.exists():
        return 0

    now = time.time()
    removed = 0
    for file_path in TORRENT_DIR.glob("*.torrent"):
        try:
            if now - file_path.stat().st_mtime >= max_age_seconds:
                file_path.unlink()
                removed += 1
        except OSError:
            continue

    if removed:
        logger.info("已清理 %s 个超过保留期的本地种子文件", removed)
    return removed
