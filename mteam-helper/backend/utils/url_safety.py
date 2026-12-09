"""下载器与种子下载 URL 校验。

自托管场景必须允许 RFC1918 局域网；只拦截云元数据与链路本地。
"""
import ipaddress
import socket
from typing import Optional
from urllib.parse import urlparse

# 云元数据主机名（大小写不敏感）
_METADATA_HOSTS = {
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "169.254.169.254",
    "fd00:ec2::254",
}

_LINK_LOCAL_V4 = ipaddress.ip_network("169.254.0.0/16")
_LINK_LOCAL_V6 = ipaddress.ip_network("fe80::/10")
_AWS_IMDS_V6 = ipaddress.ip_address("fd00:ec2::254")

# 站点域名，以及种子文件 CDN。下载接口会 302 到 halomt.com 的区域节点。
_MTEAM_SUFFIXES = ("m-team.cc", "m-team.io", "halomt.com")


def _normalize_host(host: Optional[str]) -> str:
    h = (host or "").strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if "%" in h:
        h = h.split("%", 1)[0]
    return h.rstrip(".")


def _extract_hostname(raw: str) -> str:
    """从用户输入解析真正 hostname：去掉 scheme、user:pass、端口、路径、末尾点。"""
    s = (raw or "").strip()
    if not s:
        return ""

    # 整段就是 IP（含未加括号的 IPv6），不要先拼 http:// 以免被当成 host:port
    direct = _normalize_host(s)
    try:
        ipaddress.ip_address(direct)
        return direct
    except ValueError:
        pass

    to_parse = s if "://" in s else "http://" + s.lstrip("/")
    try:
        host = urlparse(to_parse).hostname
    except ValueError:
        host = None
    if host:
        return _normalize_host(host)

    authority = s
    if "://" in authority:
        authority = authority.split("://", 1)[1]
    if "@" in authority:
        authority = authority.rsplit("@", 1)[-1]
    authority = authority.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if authority.startswith("["):
        end = authority.find("]")
        authority = authority[1:end] if end != -1 else authority[1:]
    else:
        try:
            ipaddress.ip_address(authority)
        except ValueError:
            if authority.count(":") == 1:
                maybe_host, maybe_port = authority.rsplit(":", 1)
                if maybe_port.isdigit():
                    authority = maybe_host
    return _normalize_host(authority)


def _is_blocked_ip(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return _is_blocked_ip(ip.ipv4_mapped)
    if ip in _LINK_LOCAL_V4:
        return True
    if ip in _LINK_LOCAL_V6:
        return True
    if ip == _AWS_IMDS_V6:
        return True
    return False


def _host_blocked_by_name(host: str) -> bool:
    if host in _METADATA_HOSTS:
        return True
    if host.endswith(".google.internal"):
        return True
    return False


def validate_downloader_host(host: str) -> None:
    """校验下载器主机。非法则抛 ValueError。不封 RFC1918。"""
    raw = _extract_hostname(host)
    if not raw:
        raise ValueError("下载器地址不能为空")
    if _host_blocked_by_name(raw):
        raise ValueError("不允许连接到云元数据或链路本地地址")

    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        ip = None

    if ip is not None:
        if _is_blocked_ip(ip):
            raise ValueError("不允许连接到云元数据或链路本地地址")
        return

    try:
        infos = socket.getaddrinfo(raw, None)
    except OSError as exc:
        raise ValueError("无法解析下载器主机名") from exc

    if not infos:
        raise ValueError("无法解析下载器主机名")

    for info in infos:
        try:
            resolved = ipaddress.ip_address(info[4][0])
        except (ValueError, IndexError):
            continue
        if _is_blocked_ip(resolved):
            raise ValueError("不允许连接到云元数据或链路本地地址")


def _host_is_mteam(host: str, base_host: str) -> bool:
    if not host:
        return False
    if base_host and host == base_host:
        return True
    for suffix in _MTEAM_SUFFIXES:
        if host == suffix or host.endswith("." + suffix):
            return True
    return False


def is_allowed_download_url(url: str, base_url: str) -> bool:
    """种子下载 URL：仅 http(s)，且 host 为站点域名或种子 CDN。"""
    if not url or not isinstance(url, str):
        return False
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    host = _normalize_host(parsed.hostname)
    if not host:
        return False
    if _host_blocked_by_name(host):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if _is_blocked_ip(ip):
            return False
    except ValueError:
        pass
    base_host = _normalize_host(urlparse(base_url or "").hostname)
    return _host_is_mteam(host, base_host)
