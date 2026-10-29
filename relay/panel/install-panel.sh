#!/usr/bin/env bash
# 在美国 VPS 上安装 / 升级 API 中转面板：  bash install-panel.sh
set -euo pipefail
cd "$(dirname "$0")"
[[ $EUID -eq 0 ]] || { echo "请用 root 运行"; exit 1; }
PORT=18090
if ss -ltnH "sport = :$PORT" | grep -q . && ! docker ps --format '{{.Names}}' | grep -qx relay-panel; then
  echo "端口 $PORT 已被其他程序占用，安装中止"; exit 1
fi
mkdir -p /root/relay-panel/data /root/relay
cp relay_panel.py /root/relay-panel/relay_panel.py
BAK=""
if [[ -f /root/relay/Caddyfile.us ]]; then BAK="/root/relay/Caddyfile.us.bak.$(date +%s)"; cp /root/relay/Caddyfile.us "$BAK"; fi
cp Caddyfile /root/relay/Caddyfile.us
if ! docker run --rm -v /root/relay/Caddyfile.us:/etc/caddy/Caddyfile:ro -v /root/.acme.sh/m.yaml.uk_ecc:/certs:ro caddy:2 \
     caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/tmp/caddy-validate.log 2>&1; then
  echo "Caddyfile 校验失败，已恢复原配置："; tail -5 /tmp/caddy-validate.log
  [[ -n "$BAK" ]] && cp "$BAK" /root/relay/Caddyfile.us
  exit 1
fi
docker rm -f relay-panel >/dev/null 2>&1 || true
docker run -d --name relay-panel --restart unless-stopped --network host \
  -e LISTEN=127.0.0.1:$PORT -e PUBLIC_BASE=https://m.yaml.uk:18443 -e DEFAULT_ALLOW_IPS=154.12.17.159 -e DATA_DIR=/data \
  -v /root/relay-panel/relay_panel.py:/app/relay_panel.py:ro -v /root/relay-panel/data:/data \
  --memory 256m python:3.12-slim python3 /app/relay_panel.py >/dev/null
docker restart relay-caddy >/dev/null
sleep 4
code=$(curl -sS -m 10 -o /dev/null -w '%{http_code}' https://m.yaml.uk:18443/panel/ || echo 000)
echo "面板访问：HTTP $code  →  https://m.yaml.uk:18443/panel/"
if [[ -f /root/relay-panel/data/initial_password.txt ]]; then
  echo "初始管理密码保存在 /root/relay-panel/data/initial_password.txt ，查看：cat /root/relay-panel/data/initial_password.txt"
fi
