"""下载器 SSRF：只拦云元数据/链路本地，局域网 RFC1918 必须放行。"""
import socket

import pytest

from utils.url_safety import (
    is_allowed_download_url,
    validate_downloader_host,
)


def test_lan_downloader_hosts_allowed():
    for host in ("192.168.1.10", "10.0.0.5", "172.16.0.8", "127.0.0.1"):
        validate_downloader_host(host)


def test_cloud_metadata_and_link_local_blocked():
    for host in (
        "169.254.169.254",
        "169.254.0.1",
        "metadata.google.internal",
        "fd00:ec2::254",
        "[fd00:ec2::254]",
    ):
        with pytest.raises(ValueError):
            validate_downloader_host(host)


def test_download_url_only_http_and_mteam_host():
    base = "https://api.m-team.cc"
    assert is_allowed_download_url("https://api.m-team.cc/dl?x=1", base) is True
    assert is_allowed_download_url("https://kp.m-team.cc/dl", base) is True
    assert is_allowed_download_url("https://fr1.halomt.com/file.torrent", base) is True
    assert is_allowed_download_url("https://halomt.com/file.torrent", base) is True
    assert is_allowed_download_url("https://fr1.halomt.com.evil.example/x", base) is False
    assert is_allowed_download_url("http://evil.example/x", base) is False
    assert is_allowed_download_url("file:///etc/passwd", base) is False
    assert is_allowed_download_url("https://169.254.169.254/latest", base) is False


def test_downloader_host_parses_out_scheme_userinfo_port_path():
    """必须解析出真正 hostname，不能只认整段纯 IP。"""
    blocked = (
        "169.254.169.254/latest/meta-data",
        "169.254.169.254:80",
        "user:pass@169.254.169.254",
        "http://169.254.169.254",
        "http://user:pass@169.254.169.254:80/latest/meta-data",
        "metadata.google.internal.",
        "http://metadata.google.internal./",
    )
    for host in blocked:
        with pytest.raises(ValueError):
            validate_downloader_host(host)


def test_rfc1918_downloader_still_allowed_with_url_wrappers():
    for host in (
        "192.168.1.10",
        "http://192.168.1.10",
        "192.168.1.10:8080",
        "http://192.168.1.10:8080",
        "user:pass@192.168.1.10",
    ):
        validate_downloader_host(host)


def test_unresolvable_downloader_host_is_rejected(monkeypatch):
    """getaddrinfo 失败不得默认放行（不依赖本机 DNS / Fake-IP）。"""
    def boom(*args, **kwargs):
        raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

    monkeypatch.setattr("utils.url_safety.socket.getaddrinfo", boom)
    with pytest.raises(ValueError):
        validate_downloader_host("this-host-must-not-resolve.invalid")


def test_hostname_allowed_when_resolved_to_lan(monkeypatch):
    monkeypatch.setattr(
        "utils.url_safety.socket.getaddrinfo",
        lambda *args, **kwargs: [(0, 0, 0, "", ("192.168.1.10", 0))],
    )
    validate_downloader_host("qb.local")


def test_hostname_blocked_when_resolved_to_metadata(monkeypatch):
    monkeypatch.setattr(
        "utils.url_safety.socket.getaddrinfo",
        lambda *args, **kwargs: [(0, 0, 0, "", ("169.254.169.254", 0))],
    )
    with pytest.raises(ValueError):
        validate_downloader_host("evil.example")
