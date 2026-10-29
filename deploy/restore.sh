#!/usr/bin/env bash
# 从备份恢复数据库：  sudo bash deploy/restore.sh backups/daily/asmr-db-XXXX.sql.gz
# 恢复演练建议：先在测试机上用同一个 secrets/master_key 执行一次，确认能登录、能看到直播源。
set -euo pipefail
cd "$(dirname "$0")/.."
f="${1:?用法: restore.sh <备份文件.sql.gz>}"
[[ -s "$f" ]] || { echo "文件不存在: $f"; exit 1; }
[[ -s secrets/master_key ]] || { echo "缺少 secrets/master_key：没有备份时的主密钥，加密的配置无法解密"; exit 1; }
read -r -p "将用 $f 覆盖当前数据库，并短暂停止所有服务。输入 yes 继续: " ok
[[ "$ok" == "yes" ]] || exit 1
bash deploy/backup.sh || true          # 先给当前状态留一份
docker compose --profile run stop scheduler recorder worker publisher notifier web
gunzip -c "$f" | docker compose exec -T db psql -U asmr -d asmr -v ON_ERROR_STOP=1 -q
docker compose run --rm web migrate
docker compose up -d web caddy
docker compose --profile run up -d
echo "恢复完成。请登录网页检查直播源、模板与频道。"
