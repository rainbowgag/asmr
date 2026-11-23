#!/usr/bin/env bash
# 更新源 VPS（64.83.19.162，nginx + certbot）：https://auti.win/asmr/ —— 一键安装与一键更新的唯一来源
# 用法（root）：bash mirror/setup-auti.sh
# - 只在现有 auti.win 站点（/etc/nginx/sites-available/auti-win）的 443 server 里加一个 /asmr/ 路径，
#   站点原有内容、证书（/etc/letsencrypt/live/auti.win，certbot.timer 自动续期）不改动；
# - 文件放在 /var/www/asmr-mirror，发布时先传安装包，最后替换 latest.json 和 MANIFEST.sha256。
set -euo pipefail
CONF=${CONF:-$(readlink -f /etc/nginx/sites-enabled/auti-win)}
MIRROR=${MIRROR:-/var/www/asmr-mirror}
mkdir -p "$MIRROR"
chmod 755 "$MIRROR"
if grep -q 'location \^~ /asmr/' "$CONF"; then
  echo "已配置过 /asmr/"
else
  cp -a "$CONF" "$CONF.bak-$(date +%Y%m%d%H%M%S)"
  # insert before the first "location / {" that follows "listen 443"
  awk -v dir="$MIRROR" '
    /listen 443/ { in443=1 }
    in443 && !done && /^[[:space:]]*location \/ \{/ {
      print "    # ASMR 一键安装 / 更新源（mirror/setup-auti.sh）"
      print "    location ^~ /asmr/ {"
      print "        alias " dir "/;"
      print "        autoindex off;"
      print "        add_header Cache-Control \"no-cache\" always;"
      print "        add_header X-Content-Type-Options \"nosniff\" always;"
      print "        types { application/json json; text/plain sha256 sh; application/gzip gz; text/html html; text/css css; application/javascript js; }"
      print "    }"
      print ""
      done=1
    }
    { print }' "$CONF" > "$CONF.new"
  grep -q 'location \^~ /asmr/' "$CONF.new" || { rm -f "$CONF.new"; echo "没找到 443 server 的 location /，未修改"; exit 1; }
  mv "$CONF.new" "$CONF"
fi
nginx -t
systemctl reload nginx
echo "ok" > "$MIRROR/probe.json"
code=$(curl -s -o /dev/null -w '%{http_code}' https://auti.win/asmr/probe.json || true)
rm -f "$MIRROR/probe.json"
echo "https://auti.win/asmr/ 测试：HTTP $code"
