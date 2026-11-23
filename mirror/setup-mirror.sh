#!/usr/bin/env bash
# 更新源 VPS（64.83.19.162，nginx + certbot）：https://1.ylove.cc/asmr/ —— 一键安装与一键更新的唯一来源
# 用法（root）：bash mirror/setup-mirror.sh
# - 新建独立的 nginx 站点 /etc/nginx/sites-available/asmr-mirror（只响应 1.ylove.cc），不改动机器上其他站点；
# - 证书用 certbot webroot 方式签发，certbot.timer 自动续期，续期后重载 nginx；
# - 文件放在 /var/www/asmr-mirror，发布时先传安装包，最后替换 latest.json 和 MANIFEST.sha256。
set -euo pipefail
DOMAIN=${DOMAIN:-1.ylove.cc}
MIRROR=${MIRROR:-/var/www/asmr-mirror}
ACME=/var/www/asmr-acme
SITE=/etc/nginx/sites-available/asmr-mirror
mkdir -p "$MIRROR" "$ACME"
chmod 755 "$MIRROR" "$ACME"

http_block() {
cat <<EOF
server {
    listen 80;
    listen [::]:80;
    server_name $DOMAIN;
    location ^~ /.well-known/acme-challenge/ { root $ACME; try_files \$uri =404; }
    location / { return 301 https://\$host\$request_uri; }
}
EOF
}

# 1) port 80 only, so certbot can verify the domain
if [[ ! -s /etc/letsencrypt/live/$DOMAIN/fullchain.pem ]]; then
  http_block > "$SITE"
  ln -sf "$SITE" /etc/nginx/sites-enabled/asmr-mirror
  nginx -t && systemctl reload nginx
  certbot certonly --webroot -w "$ACME" -d "$DOMAIN" --non-interactive --agree-tos \
    --register-unsafely-without-email --deploy-hook "systemctl reload nginx" 2>&1 | tail -5 || true
fi
[[ -s /etc/letsencrypt/live/$DOMAIN/fullchain.pem ]] || { echo "证书签发失败"; exit 1; }

# 2) the mirror over HTTPS
{ http_block; cat <<EOF

server {
    listen 443 ssl http2;
    listen [::]:443 ssl http2;
    server_name $DOMAIN;
    ssl_certificate /etc/letsencrypt/live/$DOMAIN/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/$DOMAIN/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    access_log /var/log/nginx/asmr-mirror.log;

    location = / { return 302 /asmr/; }
    # ASMR 一键安装 / 更新源
    location ^~ /asmr/ {
        alias $MIRROR/;
        autoindex off;
        add_header Cache-Control "no-cache" always;
        add_header X-Content-Type-Options "nosniff" always;
        types { application/json json; text/plain sha256 sh; application/gzip gz; text/html html; text/css css; application/javascript js; }
    }
    location / { return 404; }
}
EOF
} > "$SITE"
ln -sf "$SITE" /etc/nginx/sites-enabled/asmr-mirror
nginx -t
systemctl reload nginx
echo ok > "$MIRROR/probe.json"
sleep 1
code=$(curl -s -o /dev/null -w '%{http_code}' --resolve "$DOMAIN:443:127.0.0.1" "https://$DOMAIN/asmr/probe.json" || true)
rm -f "$MIRROR/probe.json"
echo "https://$DOMAIN/asmr/ 测试：HTTP $code"
