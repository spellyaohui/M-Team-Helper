"""敏感字段应用层加密（Fernet）。兼容已有明文，读写统一加解密。"""
import base64
import hashlib
import logging
import os
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger("secret_box")

ENC_PREFIX = "enc:v1:"

_fernet: Optional[Fernet] = None
_derived_from_datadir = False


def _build_fernet_from_secret(secret: str) -> Fernet:
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def _data_dir() -> Path:
    from config import DATA_DIR
    return Path(DATA_DIR)


def get_fernet() -> Fernet:
    """获取 Fernet 实例。优先 MTEAM_SECRET_KEY，否则从数据目录派生并持久化。"""
    global _fernet, _derived_from_datadir
    if _fernet is not None:
        return _fernet

    secret = (os.environ.get("MTEAM_SECRET_KEY") or "").strip()
    if not secret:
        try:
            from config import settings
            secret = (getattr(settings, "MTEAM_SECRET_KEY", None) or "").strip()
        except Exception:
            secret = ""

    if secret:
        from utils.runtime_secrets import is_public_placeholder

        if is_public_placeholder(secret):
            raise RuntimeError("MTEAM_SECRET_KEY 仍是模板占位值，不能当作加密密钥")
        _fernet = _build_fernet_from_secret(secret)
        _derived_from_datadir = False
        return _fernet

    data_dir = _data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    key_file = data_dir / ".secret_key"
    if key_file.exists():
        file_secret = key_file.read_text(encoding="utf-8").strip()
    else:
        file_secret = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")
        key_file.write_text(file_secret, encoding="utf-8")
        try:
            os.chmod(key_file, 0o600)
        except OSError:
            pass

    _fernet = _build_fernet_from_secret(file_secret)
    _derived_from_datadir = True
    db_file = data_dir / "mteam.db"
    same_dir = key_file.resolve().parent == db_file.resolve().parent
    if same_dir:
        logger.warning(
            "未设置 MTEAM_SECRET_KEY：密钥文件与数据库位于同一目录（%s 与 %s）。"
            "拷贝/丢失数据目录都会导致密文无法解密。生产环境（尤其 Docker）必须设置 MTEAM_SECRET_KEY。",
            key_file,
            db_file,
        )
    else:
        logger.warning(
            "未设置 MTEAM_SECRET_KEY，已从数据目录派生密钥（%s）。"
            "丢失该文件或更换数据目录将无法解密已有密文，请尽快设置环境变量并备份密钥。",
            key_file,
        )
    return _fernet


def is_using_derived_key() -> bool:
    get_fernet()
    return _derived_from_datadir


def is_encrypted(value: Optional[str]) -> bool:
    return bool(value) and value.startswith(ENC_PREFIX)


def encrypt_secret(value: Optional[str]) -> Optional[str]:
    """明文加密；已是密文则原样返回。"""
    if value is None:
        return None
    if value == "":
        return ""
    if is_encrypted(value):
        return value
    token = get_fernet().encrypt(value.encode("utf-8")).decode("ascii")
    return f"{ENC_PREFIX}{token}"


def _looks_like_ciphertext(value: str) -> bool:
    """前缀不对但仍像密文：禁止当明文使用。"""
    if value.startswith("enc:"):
        return True
    # Fernet token 常见前缀
    if value.startswith("gAAAA"):
        return True
    return False


def decrypt_secret(value: Optional[str]) -> Optional[str]:
    """密文解密；明文原样返回（兼容旧数据）。疑似密文但前缀不对则拒绝当明文。"""
    if value is None:
        return None
    if value == "":
        return ""
    if is_encrypted(value):
        token = value[len(ENC_PREFIX):]
        try:
            return get_fernet().decrypt(token.encode("ascii")).decode("utf-8")
        except (InvalidToken, ValueError) as exc:
            logger.error("敏感字段解密失败，请检查 MTEAM_SECRET_KEY 是否与加密时一致: %s", exc)
            raise
    if _looks_like_ciphertext(value):
        logger.error("敏感字段疑似密文但前缀无法识别，拒绝当明文使用")
        raise ValueError("无法识别的密文格式")
    return value


def migrate_plaintext_secrets() -> int:
    """启动时把仍为明文的 api_key / password 转为密文。"""
    from database import SessionLocal
    from models import Account, Downloader

    db = SessionLocal()
    updated = 0
    try:
        for acc in db.query(Account).all():
            if acc.api_key and not is_encrypted(acc.api_key):
                acc.api_key = encrypt_secret(acc.api_key)
                updated += 1
            if acc.password and not is_encrypted(acc.password):
                acc.password = encrypt_secret(acc.password)
                updated += 1
            # cookies 为遗留字段，当前账号 API 未读写；库中若仍有值则一并转密文
            if acc.cookies and not is_encrypted(acc.cookies):
                acc.cookies = encrypt_secret(acc.cookies)
                updated += 1
        for downloader in db.query(Downloader).all():
            if downloader.password and not is_encrypted(downloader.password):
                downloader.password = encrypt_secret(downloader.password)
                updated += 1
        if updated:
            db.commit()
            logger.info("已将 %s 个明文敏感字段转为密文", updated)
    finally:
        db.close()
    return updated


def mask_secret(value: Optional[str], keep: int = 2) -> str:
    """日志用截断，避免完整密钥落盘。"""
    if not value:
        return ""
    text = str(value)
    if len(text) <= keep * 2:
        return "***"
    return f"{text[:keep]}***{text[-keep:]}"
