"""拒绝把模板里的公开占位符当成安装令牌或加密密钥。"""

PLACEHOLDER_SECRET = "请替换为足够长的随机串"


def is_public_placeholder(value: str) -> bool:
    text = (value or "").strip()
    if not text:
        return False
    if text == PLACEHOLDER_SECRET:
        return True
    return "请替换" in text


def _is_public_bind(host: str) -> bool:
    return (host or "").strip() not in {"", "127.0.0.1", "localhost", "::1"}


def validate_runtime_secrets(host: str, init_token: str, secret_key: str) -> list:
    """返回必须拒绝启动的原因。本机空密钥仍允许从数据目录派生。"""
    reasons = []
    if is_public_placeholder(init_token):
        reasons.append("MTEAM_INIT_TOKEN 仍是模板占位值，不能当作安装令牌")
    elif _is_public_bind(host) and not (init_token or "").strip():
        reasons.append("对外监听必须设置 MTEAM_INIT_TOKEN")

    if is_public_placeholder(secret_key):
        reasons.append("MTEAM_SECRET_KEY 仍是模板占位值，不能当作加密密钥")
    elif _is_public_bind(host) and not (secret_key or "").strip():
        reasons.append("对外监听必须设置 MTEAM_SECRET_KEY")
    return reasons
