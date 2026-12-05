"""口令：argon2 哈希，兼容旧 SHA256 并标记需重哈希。"""
import hashlib

from utils.password import hash_password, needs_rehash, verify_password


def test_hash_and_verify_argon2():
    hashed = hash_password("correct-horse")
    assert hashed.startswith("$argon2")
    assert verify_password("correct-horse", hashed) is True
    assert verify_password("wrong", hashed) is False
    assert needs_rehash(hashed) is False


def test_legacy_sha256_still_verifies_and_needs_rehash():
    legacy = hashlib.sha256("legacy-pass".encode()).hexdigest()
    assert verify_password("legacy-pass", legacy) is True
    assert verify_password("nope", legacy) is False
    assert needs_rehash(legacy) is True


def test_empty_password_rejected():
    import pytest
    from utils.password import hash_password

    assert verify_password("", "x" * 64) is False
    legacy_empty = hashlib.sha256(b"").hexdigest()
    assert verify_password("", legacy_empty) is False
    with pytest.raises(ValueError):
        hash_password("")
    with pytest.raises(ValueError):
        hash_password("   ")
