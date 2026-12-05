"""注册/登录口令最短 8 位；check-init 不暴露令牌策略。"""
import pytest
from pydantic import ValidationError

from routers.auth import LoginRequest, RegisterRequest


def test_password_min_length_8():
    with pytest.raises(ValidationError):
        RegisterRequest(username="admin", password="1234567")
    with pytest.raises(ValidationError):
        LoginRequest(username="admin", password="short")
    RegisterRequest(username="admin", password="12345678")
    LoginRequest(username="admin", password="12345678")


def test_check_init_schema_has_need_init_only():
    import inspect
    from routers import auth as auth_mod

    source = inspect.getsource(auth_mod.check_init)
    assert "need_init" in source
    assert "require_init_token" not in source
