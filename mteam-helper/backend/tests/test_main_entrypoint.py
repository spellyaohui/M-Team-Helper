"""容器用 python main.py 启动。入口必须读配置里的监听地址，不能读到路由模块。"""
import runpy
import sys
import types
from pathlib import Path


def test_main_entrypoint_uses_config_host(monkeypatch):
    called = {}
    uvicorn = types.ModuleType("uvicorn")

    def run(app, host, port, **kwargs):
        called["app"] = app
        called["host"] = host
        called["port"] = port

    uvicorn.run = run
    monkeypatch.setitem(sys.modules, "uvicorn", uvicorn)
    runpy.run_path(str(Path(__file__).resolve().parents[1] / "main.py"), run_name="__main__")
    assert called["host"] == "127.0.0.1"
    assert called["port"] == 8001
    assert called["app"] is not None
