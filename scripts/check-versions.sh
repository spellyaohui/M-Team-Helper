#!/usr/bin/env bash
# 检查桌面 / Docker compose / 后端 main.py 版本号是否一致
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DESKTOP=$(node -p "require('$ROOT/mteam-helper-desktop/package.json').version")
COMPOSE=$(grep -oE 'mteam-helper:[0-9]+\.[0-9]+\.[0-9]+' "$ROOT/mteam-helper-docker/docker-compose.yml" | head -1 | cut -d: -f2)
BACKEND=$(grep -oE 'version="[0-9]+\.[0-9]+\.[0-9]+"' "$ROOT/mteam-helper/backend/main.py" | head -1 | cut -d'"' -f2)

if [ "$DESKTOP" != "$COMPOSE" ] || [ "$DESKTOP" != "$BACKEND" ]; then
  echo "版本不一致: desktop=$DESKTOP compose=$COMPOSE backend=$BACKEND"
  exit 1
fi
echo "版本一致: $DESKTOP"
