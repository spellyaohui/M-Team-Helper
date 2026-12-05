"""空库注册：无安装令牌且非本机必须拒绝；有用户后永久关闭。"""
from utils.auth_guard import evaluate_register_access


def test_register_closed_after_first_user():
    result = evaluate_register_access(
        user_count=1,
        init_token_configured="secret",
        provided_token="secret",
        client_host="127.0.0.1",
    )
    assert result.allowed is False
    assert result.status_code == 403


def test_register_without_token_from_remote_rejected():
    result = evaluate_register_access(
        user_count=0,
        init_token_configured="",
        provided_token=None,
        client_host="203.0.113.10",
    )
    assert result.allowed is False
    assert result.status_code == 403


def test_register_without_token_from_localhost_allowed():
    result = evaluate_register_access(
        user_count=0,
        init_token_configured="",
        provided_token=None,
        client_host="127.0.0.1",
        bind_host="127.0.0.1",
    )
    assert result.allowed is True


def test_public_bind_requires_init_token_even_from_localhost():
    """HOST=0.0.0.0 时不能只靠 client.host==127.0.0.1 绕过令牌。"""
    result = evaluate_register_access(
        user_count=0,
        init_token_configured="",
        provided_token=None,
        client_host="127.0.0.1",
        bind_host="0.0.0.0",
    )
    assert result.allowed is False
    assert result.status_code == 403


def test_public_bind_with_correct_token_allowed():
    result = evaluate_register_access(
        user_count=0,
        init_token_configured="install-token",
        provided_token="install-token",
        client_host="127.0.0.1",
        bind_host="0.0.0.0",
    )
    assert result.allowed is True


def test_register_wrong_init_token_rejected():
    result = evaluate_register_access(
        user_count=0,
        init_token_configured="install-token",
        provided_token="wrong",
        client_host="127.0.0.1",
    )
    assert result.allowed is False


def test_register_correct_init_token_from_remote_allowed():
    result = evaluate_register_access(
        user_count=0,
        init_token_configured="install-token",
        provided_token="install-token",
        client_host="203.0.113.10",
    )
    assert result.allowed is True
