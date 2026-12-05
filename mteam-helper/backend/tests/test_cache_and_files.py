"""缓存键忽略数据库会话；日志从尾部读；过期种子文件会被清掉。"""
import asyncio
import os
import time

from config import TORRENT_DIR
from routers.logs import _read_log_tail
from utils.cache import cache, cached
from utils.torrent_files import cleanup_old_torrent_files, discard_torrent_file


def test_cache_key_ignores_db_session():
    cache.clear()
    hits = {"n": 0}

    class Session:
        pass

    @cached(ttl=60)
    async def load_stats(db=None):
        hits["n"] += 1
        return {"ok": True}

    assert asyncio.run(load_stats(db=Session())) == {"ok": True}
    assert asyncio.run(load_stats(db=Session())) == {"ok": True}
    assert hits["n"] == 1
    cache.clear()


def test_log_tail_does_not_load_the_head():
    path = TORRENT_DIR.parent / "tail-test.log"
    path.write_bytes(b"HEAD-MARKER\n" + (b"x" * 2000) + b"\nTAIL-MARKER\n")
    try:
        text = "".join(_read_log_tail(path, max_bytes=80))
    finally:
        path.unlink(missing_ok=True)
    assert "TAIL-MARKER" in text
    assert "HEAD-MARKER" not in text


def test_cleanup_removes_only_old_torrent_files():
    old_file = TORRENT_DIR / "old-cleanup.torrent"
    fresh_file = TORRENT_DIR / "fresh-cleanup.torrent"
    old_file.write_bytes(b"old")
    fresh_file.write_bytes(b"new")
    old_stamp = time.time() - 5 * 24 * 3600
    os.utime(old_file, (old_stamp, old_stamp))

    removed = cleanup_old_torrent_files()
    assert removed >= 1
    assert not old_file.exists()
    assert fresh_file.exists()

    discard_torrent_file(fresh_file)
    assert not fresh_file.exists()
