#!/usr/bin/env bash
# 回滚到升级前的镜像；如果新版本执行过数据库迁移，可附带备份文件一起恢复：
#   sudo bash deploy/rollback.sh [backups/daily/asmr-db-XXXX.sql.gz]
set -euo pipefail
cd "$(dirname "$0")/.."
docker image inspect asmr-autopub:previous >/dev/null 2>&1 || { echo "没有可回滚的旧镜像"; exit 1; }
docker tag asmr-autopub:previous asmr-autopub:current
if [[ -n "${1:-}" ]]; then
  bash deploy/restore.sh "$1"
else
  docker compose up -d --no-build web caddy
  docker compose --profile run up -d --no-build
fi
echo "已回滚到旧版本镜像。"
