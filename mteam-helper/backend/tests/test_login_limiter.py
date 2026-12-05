"""登录限速：清理空键、限制键数量。"""
from utils.login_limiter import LoginLimiter


def test_prune_removes_empty_keys():
    limiter = LoginLimiter(window_seconds=60, max_failures=5, max_keys=100)
    limiter.record_failure("1.1.1.1", "alice")
    limiter.reset("1.1.1.1", "alice")
    assert limiter._key("1.1.1.1", "alice") not in limiter._hits


def test_max_keys_prevents_unbounded_growth():
    limiter = LoginLimiter(window_seconds=60, max_failures=5, max_keys=8)
    for i in range(30):
        limiter.record_failure(f"10.0.0.{i}", f"user{i}")
    assert len(limiter._hits) <= 8


def test_blocked_after_max_failures():
    limiter = LoginLimiter(window_seconds=60, max_failures=3, max_keys=100)
    for _ in range(3):
        limiter.record_failure("8.8.8.8", "bob")
    assert limiter.is_blocked("8.8.8.8", "bob") is True
    assert limiter.is_blocked("8.8.8.8", "other") is False


def test_eviction_keeps_blocked_key_when_flooded():
    """灌满随机用户名后，已达失败上限的键仍应留在封禁窗口。"""
    limiter = LoginLimiter(window_seconds=60, max_failures=5, max_keys=8)
    for _ in range(5):
        limiter.record_failure("1.1.1.1", "victim")
    assert limiter.is_blocked("1.1.1.1", "victim") is True
    for i in range(40):
        limiter.record_failure(f"10.0.0.{i % 250}", f"rand{i}")
    assert limiter.is_blocked("1.1.1.1", "victim") is True
