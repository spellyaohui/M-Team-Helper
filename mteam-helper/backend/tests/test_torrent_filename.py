"""上传种子文件名只取 basename，resolve 后必须仍在目标目录内。"""
from pathlib import Path

import pytest

from utils.path_safety import resolve_under_dir, sanitize_upload_filename


def test_sanitize_uses_basename_only():
    assert sanitize_upload_filename("../../etc/passwd.torrent") == "passwd.torrent"
    assert sanitize_upload_filename("C:\\\\temp\\\\a.torrent") == "a.torrent"
    assert sanitize_upload_filename("ok.torrent") == "ok.torrent"


def test_sanitize_rejects_empty_or_dots():
    with pytest.raises(ValueError):
        sanitize_upload_filename("")
    with pytest.raises(ValueError):
        sanitize_upload_filename("..")
    with pytest.raises(ValueError):
        sanitize_upload_filename("/")


def test_resolve_stays_inside_base(tmp_path: Path):
    dest = resolve_under_dir(tmp_path, "foo.torrent")
    assert dest.parent == tmp_path.resolve()
    assert dest.name == "foo.torrent"


def test_resolve_rejects_escape(tmp_path: Path):
    with pytest.raises(ValueError):
        resolve_under_dir(tmp_path, "..")
    # 路径前缀会被 basename 剥掉，最终仍落在目标目录内
    dest = resolve_under_dir(tmp_path, "../outside.torrent")
    assert dest.parent == tmp_path.resolve()
    assert dest.name == "outside.torrent"


def test_sanitize_torrent_id_and_path(tmp_path: Path):
    from utils.path_safety import sanitize_torrent_id, torrent_path_in_dir

    assert sanitize_torrent_id("12345") == "12345"
    dest = torrent_path_in_dir(tmp_path, "12345")
    assert dest.parent == tmp_path.resolve()
    assert dest.name == "12345.torrent"
    with pytest.raises(ValueError):
        sanitize_torrent_id("../etc/passwd")
    with pytest.raises(ValueError):
        sanitize_torrent_id("a/b")
    with pytest.raises(ValueError):
        sanitize_torrent_id("")


def test_log_filename_must_be_log_suffix():
    from utils.path_safety import sanitize_log_filename

    assert sanitize_log_filename("app.log") == "app.log"
    # 路径前缀会被 basename 剥掉，只要最终是 .log 即可
    assert sanitize_log_filename("../app.log") == "app.log"
    with pytest.raises(ValueError):
        sanitize_log_filename("app.txt")
    with pytest.raises(ValueError):
        sanitize_log_filename("..")
