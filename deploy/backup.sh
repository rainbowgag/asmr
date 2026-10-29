#!/usr/bin/env bash
# 数据库每日备份：保留最近 7 份每日备份 + 4 份每周（周日）备份。
# 注意：数据库中的 Cookie / API 密钥 / OAuth 令牌是用 secrets/master_key 加密的，
# 恢复时必须使用同一个主密钥。主密钥不放进备份文件，请单独保管。
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p backups/daily backups/weekly
chmod 700 backups
ts=$(date +%Y%m%d-%H%M)
out="backups/daily/asmr-db-$ts.sql.gz"
docker compose exec -T db pg_dump -U asmr -d asmr --no-owner --clean --if-exists | gzip -9 > "$out.partial"
mv "$out.partial" "$out"
chmod 600 "$out"
if [[ $(date +%u) == 7 ]]; then cp "$out" backups/weekly/; fi
# keep the newest N files (find never fails on an empty folder, unlike ls with a glob)
find backups/daily -maxdepth 1 -name '*.sql.gz' -printf '%T@ %p\n' | sort -rn | tail -n +8 | cut -d' ' -f2- | xargs -r rm -f --
find backups/weekly -maxdepth 1 -name '*.sql.gz' -printf '%T@ %p\n' | sort -rn | tail -n +5 | cut -d' ' -f2- | xargs -r rm -f --
echo "$(date '+%F %T') backup ok: $out ($(du -h "$out" | cut -f1))"
