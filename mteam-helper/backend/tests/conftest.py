"""测试环境：在导入业务模块前固定数据目录与密钥。"""
import os
import tempfile
from pathlib import Path

_tmp = Path(tempfile.mkdtemp(prefix="mteam-test-"))
os.environ.setdefault("MTEAM_DATA_DIR", str(_tmp / "data"))
os.environ.setdefault("MTEAM_SECRET_KEY", "unit-test-secret-key")
os.environ.setdefault("HOST", "127.0.0.1")
os.environ.setdefault("DEBUG", "false")
os.environ.setdefault("MTEAM_INIT_TOKEN", "")
