#!/usr/bin/env bash
# 准备一键更新：共享目录 run/（面板容器以 uid 10001 写入更新请求）和每分钟运行的 updater cron。
# install.sh 与 upgrade.sh 都会调用；可重复执行。
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT=$(pwd)
mkdir -p run
chown 10001:10001 run
chmod 755 run
chmod +x deploy/*.sh 2>/dev/null || true
cat > /etc/cron.d/asmr-updater <<EOF
* * * * * root bash $ROOT/deploy/updater.sh >/dev/null 2>&1
EOF
chmod 644 /etc/cron.d/asmr-updater
bash deploy/updater.sh || true      # writes the first heartbeat
