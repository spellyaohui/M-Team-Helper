from pydantic_settings import BaseSettings
from pathlib import Path


class Settings(BaseSettings):
    # 应用配置
    APP_NAME: str = "M-Team Helper"
    DEBUG: bool = False

    # 监听地址：本地默认仅本机；Docker 入口应设 HOST=0.0.0.0
    HOST: str = "127.0.0.1"
    PORT: int = 8001

    # CORS 允许来源（逗号分隔）；开发默认含 Vite 与本地后端
    CORS_ORIGINS: str = "http://localhost:5173,http://127.0.0.1:5173,http://localhost:8001,http://127.0.0.1:8001"

    # 数据目录（支持 Electron 传入的路径）
    MTEAM_DATA_DIR: str = "./data"

    # 数据库（如果未设置，将基于 MTEAM_DATA_DIR 动态生成）
    DATABASE_URL: str = ""

    # 空库首用户注册令牌；HOST 非本机时必须设置，仅本机监听时可不设
    MTEAM_INIT_TOKEN: str = ""

    # 敏感字段加密密钥；未设置时从数据目录派生（有丢失风险）
    MTEAM_SECRET_KEY: str = ""

    # qBittorrent WebUI 证书校验，默认开启；自签证书可设为 False
    QB_VERIFY_WEBUI_CERTIFICATE: bool = True

    # M-Team 配置
    MTEAM_BASE_URL: str = "https://api.m-team.cc"

    # 定时任务间隔（秒）
    REFRESH_INTERVAL: int = 300

    class Config:
        env_file = ".env"


settings = Settings()


def get_cors_origins() -> list[str]:
    raw = (settings.CORS_ORIGINS or "").strip()
    if not raw:
        return []
    return [o.strip() for o in raw.split(",") if o.strip()]


# 使用环境变量或默认路径
DATA_DIR = Path(settings.MTEAM_DATA_DIR).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
TORRENT_DIR = DATA_DIR / "torrents"
TORRENT_DIR.mkdir(parents=True, exist_ok=True)
LOG_DIR = DATA_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

# 动态生成数据库 URL（如果未显式设置）
if not settings.DATABASE_URL:
    db_path = DATA_DIR / "mteam.db"
    # Windows 路径需要使用正斜杠，并且绝对路径需要 4 个斜杠
    settings.DATABASE_URL = f"sqlite:///{db_path.as_posix()}"

print(f"[Config] 数据目录: {DATA_DIR}")
print(f"[Config] 监听: {settings.HOST}:{settings.PORT}")
