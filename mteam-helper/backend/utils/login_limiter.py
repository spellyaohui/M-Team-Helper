"""登录/注册限速：按 IP + 用户名滑动窗口，限制键数量防内存撑爆。"""
import time
from collections import defaultdict
from typing import Dict, List

_WINDOW_SECONDS = 60
_MAX_FAILURES = 5
_MAX_KEYS = 4096


class LoginLimiter:
    """内存滑动窗口。进程重启后计数清零，足以挡住在线爆破。"""

    def __init__(
        self,
        window_seconds: int = _WINDOW_SECONDS,
        max_failures: int = _MAX_FAILURES,
        max_keys: int = _MAX_KEYS,
    ):
        self.window_seconds = window_seconds
        self.max_failures = max_failures
        self.max_keys = max_keys
        self._hits: Dict[str, List[float]] = defaultdict(list)

    def _key(self, ip: str, username: str) -> str:
        return f"{ip or '-'}|{(username or '').strip().lower()}"

    def _prune_all_expired(self) -> None:
        now = time.time()
        empty_keys = []
        for key, times in list(self._hits.items()):
            kept = [t for t in times if now - t < self.window_seconds]
            if kept:
                self._hits[key] = kept
            else:
                empty_keys.append(key)
        for key in empty_keys:
            self._hits.pop(key, None)

    def _is_in_block_window(self, times: List[float]) -> bool:
        now = time.time()
        recent = [t for t in times if now - t < self.window_seconds]
        return len(recent) >= self.max_failures

    def _evict_if_needed(self) -> None:
        if len(self._hits) <= self.max_keys:
            return
        self._prune_all_expired()
        overflow = len(self._hits) - self.max_keys
        if overflow <= 0:
            return
        # 优先淘汰未超限/过期的键；封禁窗口内的项不挤掉
        def evict_order(kv):
            _key, times = kv
            blocked = self._is_in_block_window(times)
            last = times[-1] if times else 0.0
            return (blocked, last)

        evicted = 0
        for key, times in sorted(self._hits.items(), key=evict_order):
            if evicted >= overflow:
                break
            if self._is_in_block_window(times):
                continue
            self._hits.pop(key, None)
            evicted += 1

    def _prune(self, key: str) -> List[float]:
        now = time.time()
        hits = [t for t in self._hits.get(key, []) if now - t < self.window_seconds]
        if hits:
            self._hits[key] = hits
        else:
            self._hits.pop(key, None)
        return hits

    def is_blocked(self, ip: str, username: str) -> bool:
        hits = self._prune(self._key(ip, username))
        return len(hits) >= self.max_failures

    def record_failure(self, ip: str, username: str) -> None:
        key = self._key(ip, username)
        hits = self._prune(key)
        hits.append(time.time())
        self._hits[key] = hits
        self._evict_if_needed()

    def reset(self, ip: str, username: str) -> None:
        self._hits.pop(self._key(ip, username), None)


login_limiter = LoginLimiter()
