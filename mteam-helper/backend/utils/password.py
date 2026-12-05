"""登录口令哈希：argon2，兼容旧 SHA256。"""
import hashlib
import hmac

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError, InvalidHashError

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    """生成 argon2 哈希。空口令拒绝。"""
    if not password or not str(password).strip():
        raise ValueError("口令不能为空")
    return _hasher.hash(password)


def verify_password(password: str, stored_hash: str) -> bool:
    """校验口令。支持 argon2 与旧版 SHA256 十六进制摘要。"""
    if not password or not stored_hash:
        return False
    if stored_hash.startswith("$argon2"):
        try:
            return _hasher.verify(stored_hash, password)
        except (VerifyMismatchError, InvalidHashError):
            return False
    legacy = hashlib.sha256(password.encode()).hexdigest()
    if len(legacy) != len(stored_hash):
        hmac.compare_digest(legacy, legacy)
        return False
    return hmac.compare_digest(legacy, stored_hash)


def needs_rehash(stored_hash: str) -> bool:
    """旧 SHA256 或过期 argon2 参数需要在登录成功后重哈希。"""
    if not stored_hash or not stored_hash.startswith("$argon2"):
        return True
    try:
        return _hasher.check_needs_rehash(stored_hash)
    except Exception:
        return True
