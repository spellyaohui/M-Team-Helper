"""敏感字段加密：明文可解密（原样返回），密文可往返。"""
from utils.secret_box import decrypt_secret, encrypt_secret, is_encrypted


def test_plaintext_decrypt_passthrough():
    assert decrypt_secret("plain-api-key") == "plain-api-key"
    assert decrypt_secret(None) is None
    assert decrypt_secret("") == ""
    assert is_encrypted("plain-api-key") is False


def test_encrypt_roundtrip_and_idempotent():
    enc = encrypt_secret("plain-api-key")
    assert enc != "plain-api-key"
    assert is_encrypted(enc) is True
    assert decrypt_secret(enc) == "plain-api-key"
    assert encrypt_secret(enc) == enc


def test_lookalike_ciphertext_not_treated_as_plaintext():
    import pytest

    with pytest.raises(ValueError):
        decrypt_secret("enc:v2:not-a-real-token")
    with pytest.raises(ValueError):
        decrypt_secret("gAAAAABlooks-like-fernet-but-wrong-prefix")
