"""qBittorrent 会话复用与快照单次刷新。"""
import threading
import time
from types import SimpleNamespace

from services import qb_pool


class _Torrent:
    def __init__(self, state="downloading"):
        self.hash = "ABC"
        self.name = "demo"
        self.size = 10
        self.added_on = 1
        self.ratio = 0
        self.state = state
        self.progress = 0.2
        self.downloaded = 1
        self.uploaded = 0
        self.tags = "free, keep"


class _Client:
    def __init__(self, calls):
        self.calls = calls

    def auth_log_in(self):
        self.calls["login"] += 1

    def torrents_info(self):
        self.calls["info"] += 1
        time.sleep(0.05)
        return [_Torrent()]

    def sync_maindata(self):
        return {"server_state": {"dl_info_speed": 8, "free_space_on_disk": 1024 ** 3}}


def _downloader():
    return SimpleNamespace(
        id=7,
        host="127.0.0.1",
        port=8080,
        username="admin",
        password="secret",
        use_ssl=False,
        type="qbittorrent",
    )


def test_qb_call_logs_in_once(monkeypatch):
    calls = {"login": 0, "info": 0}
    monkeypatch.setattr(qb_pool, "_new_client", lambda _downloader: _Client(calls))
    qb_pool.reset_for_tests()
    downloader = _downloader()

    qb_pool.qb_call(downloader, lambda client: client.torrents_info())
    qb_pool.qb_call(downloader, lambda client: client.torrents_info())

    assert calls["login"] == 1
    assert calls["info"] == 2
    qb_pool.reset_for_tests()


def test_forbidden_relogin_once(monkeypatch):
    calls = {"login": 0}

    class Forbidden403Error(Exception):
        pass

    class Flaky(_Client):
        def __init__(self):
            super().__init__(calls)
            self.ready = False

        def auth_log_in(self):
            calls["login"] += 1
            self.ready = True

    clients = []

    def new_client(_downloader):
        client = Flaky()
        clients.append(client)
        return client

    monkeypatch.setattr(qb_pool, "_new_client", new_client)
    qb_pool.reset_for_tests()

    def run(client):
        if len(clients) == 1:
            raise Forbidden403Error("forbidden")
        return "ok"

    assert qb_pool.qb_call(_downloader(), run) == "ok"
    assert calls["login"] == 2
    qb_pool.reset_for_tests()


def test_snapshot_single_flight(monkeypatch):
    calls = {"login": 0, "info": 0}
    monkeypatch.setattr(qb_pool, "_new_client", lambda _downloader: _Client(calls))
    qb_pool.reset_for_tests()
    downloader = _downloader()
    errors = []

    def read_snapshot():
        try:
            qb_pool.get_qb_snapshot(downloader)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=read_snapshot) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert calls["login"] == 1
    assert calls["info"] == 1
    again = qb_pool.get_qb_snapshot(downloader)
    assert again["downloading_count"] == 1
    assert again["by_hash"]["abc"]["tags"] == ["free", "keep"]
    assert calls["info"] == 1
    qb_pool.reset_for_tests()


def test_invalidate_during_refresh_does_not_restore_snapshot(monkeypatch):
    """刷新过程中失效后，旧结果不能写回缓存，也不能返回给调用方。"""
    import pytest

    calls = {"login": 0, "info": 0}
    downloader = _downloader()

    class Slow(_Client):
        def torrents_info(self):
            self.calls["info"] += 1
            if self.calls["info"] == 1:
                qb_pool.invalidate_snapshot(downloader)
            return [_Torrent()]

    monkeypatch.setattr(qb_pool, "_new_client", lambda _downloader: Slow(calls))
    qb_pool.reset_for_tests()
    with pytest.raises(qb_pool.SnapshotStale):
        qb_pool.get_qb_snapshot(downloader)
    qb_pool.get_qb_snapshot(downloader)
    assert calls["info"] == 2
    qb_pool.reset_for_tests()


def test_snapshot_identity_includes_connection(monkeypatch):
    calls = {"login": 0, "info": 0}
    monkeypatch.setattr(qb_pool, "_new_client", lambda _downloader: _Client(calls))
    qb_pool.reset_for_tests()
    old = _downloader()
    old.host = "old.example"
    new = _downloader()
    new.host = "new.example"
    qb_pool.get_qb_snapshot(old)
    qb_pool.get_qb_snapshot(new)
    assert calls["info"] == 2
    qb_pool.reset_for_tests()


def test_fresh_lookup_reads_one_hash_without_server_stats(monkeypatch):
    calls = {"login": 0, "info": 0, "main": 0, "hashes": []}

    class HashClient(_Client):
        def torrents_info(self, torrent_hashes=None):
            self.calls["info"] += 1
            self.calls["hashes"].append(torrent_hashes)
            return [_Torrent()]

        def sync_maindata(self):
            self.calls["main"] += 1
            return {"server_state": {}}

    monkeypatch.setattr(qb_pool, "_new_client", lambda _downloader: HashClient(calls))
    qb_pool.reset_for_tests()
    found = qb_pool.lookup_torrent(_downloader(), "ABC", fresh=True)
    assert found["hash"] == "ABC"
    assert calls["hashes"] == ["ABC"]
    assert calls["main"] == 0
    qb_pool.reset_for_tests()
