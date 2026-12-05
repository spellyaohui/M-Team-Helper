"""新建口令最短 8 位；旧账号登录不套用该限制。"""
import pytest
from pydantic import ValidationError

from routers.auth import LoginRequest, RegisterRequest


def test_new_password_min_length_8_login_accepts_legacy_short_password():
    with pytest.raises(ValidationError):
        RegisterRequest(username="admin", password="1234567")
    RegisterRequest(username="admin", password="12345678")
    LoginRequest(username="admin", password="short")
    LoginRequest(username="admin", password="12345678")
    with pytest.raises(ValidationError):
        LoginRequest(username="admin", password="")


def test_check_init_schema_has_need_init_only():
    import inspect
    from routers import auth as auth_mod

    source = inspect.getsource(auth_mod.check_init)
    assert "need_init" in source
    assert "require_init_token" not in source
