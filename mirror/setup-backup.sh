#!/usr/bin/env bash
# 备用源 VPS（宝塔 nginx）：https://sui.yaml.uk:18443/asmr/ —— 一键安装的备用源
# 用法（root）：bash mirror/setup-backup.sh
# - 证书：certbot webroot 申请 Let's Encrypt 证书（certbot 自带定时任务自动续期，续期后重载 nginx）
# - 只新增 18443 端口的独立 server，不改动现有 sui.yaml.uk 站点的 443 配置；
#   仅在宝塔预留的“证书文件验证”include 里让 /.well-known/acme-challenge/ 走本地目录
# - 每 10 分钟从主源同步一次（mirror/sync-from-primary.sh），主源发布新版本后自动跟上
# 可重复执行。
set -euo pipefail
cd "$(dirname "$0")/.."
[[ $EUID -eq 0 ]] || { echo "请用 root 运行"; exit 1; }
DOMAIN=${DOMAIN:-sui.yaml.uk}
PORT=${PORT:-18443}
MIRROR=/www/wwwroot/asmr-mirror
WEBROOT=/www/wwwroot/$DOMAIN
NGINX=/www/server/nginx/sbin/nginx
VHOST=/www/server/panel/vhost/nginx
WELL=$VHOST/well-known/$DOMAIN.conf

mkdir -p "$MIRROR" "$WEBROOT/.well-known/acme-challenge" /etc/asmr-mirror
chown -R www:www "$MIRROR" 2>/dev/null || true

# 1) ACME http-01 served locally (the site proxies everything else elsewhere)
if ! grep -q "acme-challenge" "$WELL" 2>/dev/null; then
  cp -a "$WELL" "$WELL.bak.$(date +%s)" 2>/dev/null || true
  cat > "$WELL" <<EOF
location ^~ /.well-known/acme-challenge/ {
    root $WEBROOT;
    default_type text/plain;
    allow all;
}
EOF
  $NGINX -t && $NGINX -s reload
fi

# 2) certificate (certbot.timer renews it; the hook reloads nginx)
mkdir -p /etc/letsencrypt/renewal-hooks/deploy
cat > /etc/letsencrypt/renewal-hooks/deploy/reload-bt-nginx.sh <<EOF
#!/bin/sh
$NGINX -s reload
EOF
chmod +x /etc/letsencrypt/renewal-hooks/deploy/reload-bt-nginx.sh
if [[ ! -s /etc/letsencrypt/live/$DOMAIN/fullchain.pem ]]; then
  certbot certonly --webroot -w "$WEBROOT" -d "$DOMAIN" --non-interactive --agree-tos \
    --register-unsafely-without-email --keep-until-expiring
fi
systemctl enable --now certbot.timer >/dev/null 2>&1 || \
  { echo "17 3,15 * * * root certbot renew -q" > /etc/cron.d/certbot-asmr; chmod 644 /etc/cron.d/certbot-asmr; }

# 3) the mirror server on its own port
cat > "$VHOST/asmr-mirror.conf" <<EOF
# ASMR 一键安装备用源（mirror/setup-backup.sh 生成）
server {
    listen $PORT ssl;
    server_name $DOMAIN;
    ssl_certificate     /etc/letsencrypt/live/$DOMAIN/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/$DOMAIN/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    access_log /www/wwwlogs/asmr-mirror.log;
    location = / { return 302 /asmr/; }
    location = /asmr { return 302 /asmr/; }
    location /asmr/ {
        alias $MIRROR/;
        index index.html;
        add_header Cache-Control "no-cache";
        types { text/html html; text/css css; application/javascript js; application/json json;
                application/gzip gz; text/plain sh txt sha256; }
    }
    location / { return 404; }
}
EOF
$NGINX -t && $NGINX -s reload
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then ufw allow "$PORT"/tcp >/dev/null; fi

# 4) follow the primary mirror
install -m 755 mirror/sync-from-primary.sh /usr/local/bin/asmr-mirror-sync
cat > /etc/cron.d/asmr-mirror-sync <<EOF
*/10 * * * * root MIRROR_DIR=$MIRROR /usr/local/bin/asmr-mirror-sync >> /var/log/asmr-mirror-sync.log 2>&1
EOF
chmod 644 /etc/cron.d/asmr-mirror-sync
echo "https://$DOMAIN:$PORT/asmr/ -> HTTP $(curl -sS -m 10 -o /dev/null -w '%{http_code}' "https://$DOMAIN:$PORT/asmr/" || echo 000)"
echo "提示：如果 VPS 服务商有网页防火墙/安全组，请放行 TCP $PORT"
