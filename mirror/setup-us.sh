#!/usr/bin/env bash
# 美国 VPS：把一键安装源（主源）挂到现有的 relay-caddy 上 —— https://m.yaml.uk:18443/asmr/
# 用法（在本仓库目录里，root）：bash mirror/setup-us.sh
# 只改 18443 端口上的 relay-caddy：加一个只读挂载 /root/asmr-mirror -> /srv/asmr，
# 并换成带 /asmr/ 的 Caddyfile。80/443 上的其他服务不受影响。可重复执行。
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $EUID -eq 0 ]] || { echo "请用 root 运行"; exit 1; }
MIRROR=/root/asmr-mirror
CONF=/root/relay/Caddyfile.us
CERTS=/root/.acme.sh/m.yaml.uk_ecc
mkdir -p "$MIRROR"
BAK="$CONF.bak.$(date +%s)"
cp "$CONF" "$BAK"
cp relay/panel/Caddyfile "$CONF"
if ! docker run --rm -v "$CONF:/etc/caddy/Caddyfile:ro" -v "$CERTS:/certs:ro" -v "$MIRROR:/srv/asmr:ro" caddy:2 \
     caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/tmp/caddy-validate.log 2>&1; then
  echo "Caddyfile 校验失败，已恢复原配置："; tail -5 /tmp/caddy-validate.log
  cp "$BAK" "$CONF"; exit 1
fi
has_mount=$(docker inspect relay-caddy --format '{{range .Mounts}}{{.Destination}} {{end}}' 2>/dev/null || true)
if [[ "$has_mount" != *"/srv/asmr"* ]]; then
  # recreate with the same settings plus the mirror mount (a few seconds of relay downtime)
  docker rm -f relay-caddy >/dev/null 2>&1 || true
  docker run -d --name relay-caddy --restart unless-stopped --network host \
    -v "$CONF:/etc/caddy/Caddyfile:ro" -v "$CERTS:/certs:ro" -v "$MIRROR:/srv/asmr:ro" \
    caddy:2 caddy run --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null
  echo "relay-caddy 已重建（增加安装源挂载）"
else
  docker restart relay-caddy >/dev/null
fi
sleep 3
for u in https://m.yaml.uk:18443/panel/ https://m.yaml.uk:18443/asmr/; do
  echo "$u -> HTTP $(curl -sS -m 10 -o /dev/null -w '%{http_code}' "$u" || echo 000)"
done
