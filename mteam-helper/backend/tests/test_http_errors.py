"""HTTPException 原样抛出；其它异常泛化，不回传 str(e)。"""
import pytest
from fastapi import HTTPException

from utils.http_errors import reraise_http_or_generic


def test_httpexception_passthrough_409():
    with pytest.raises(HTTPException) as exc:
        try:
            raise HTTPException(status_code=409, detail="该种子已存在下载记录")
        except Exception as e:
            reraise_http_or_generic(e, detail="上传失败")
    assert exc.value.status_code == 409
    assert exc.value.detail == "该种子已存在下载记录"


def test_generic_exception_does_not_leak_message():
    with pytest.raises(HTTPException) as exc:
        try:
            raise RuntimeError("secret internals /tmp/foo")
        except Exception as e:
            reraise_http_or_generic(e, detail="上传失败")
    assert exc.value.status_code == 500
    assert exc.value.detail == "上传失败"
    assert "secret" not in str(exc.value.detail)
    assert "/tmp/foo" not in str(exc.value.detail)
