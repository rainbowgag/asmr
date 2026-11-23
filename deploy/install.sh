#!/usr/bin/env bash
# ASMR 自动生产系统 — 安装 / 首次部署（Ubuntu 22.04 / 24.04，x86_64 或 arm64）
# 用法：  sudo bash deploy/install.sh [--domain 2.yaml.uk] [--yes]
# 可重复执行：已存在的 .env / 密钥不会被覆盖；已有的其他服务不会被修改。
set -Eeuo pipefail

cd "$(dirname "$0")/.."
ROOT=$(pwd)
DOMAIN_ARG=""
ASSUME_YES=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --domain) DOMAIN_ARG="$2"; shift 2 ;;
    --yes|-y) ASSUME_YES=1; shift ;;
    *) echo "未知参数 $1"; exit 2 ;;
  esac
done

c_ok()   { printf '\033[32m✓\033[0m %s\n' "$*"; }
c_warn() { printf '\033[33m!\033[0m %s\n' "$*"; }
c_err()  { printf '\033[31m✗\033[0m %s\n' "$*"; }
step()   { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }
die()    { c_err "$*"; exit 1; }
trap 'c_err "第 $LINENO 行出错，安装中止。修复后可直接重新运行本脚本。"' ERR

[[ $EUID -eq 0 ]] || die "请用 root 运行（sudo bash deploy/install.sh）"

# ------------------------------------------------------------------ 1 ---
step "检查系统"
. /etc/os-release
[[ "${ID:-}" == "ubuntu" ]] || c_warn "检测到 ${PRETTY_NAME:-未知系统}；脚本针对 Ubuntu 编写，继续尝试"
case "${VERSION_ID:-}" in 20.04|22.04|24.04|24.10|25.04|25.10) c_ok "系统 ${PRETTY_NAME}";; *) c_warn "未测试的版本 ${VERSION_ID:-?}";; esac
ARCH=$(uname -m); [[ "$ARCH" == "x86_64" || "$ARCH" == "aarch64" ]] || die "不支持的架构 $ARCH"
c_ok "架构 $ARCH"
CPUS=$(nproc); MEM_MB=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
DISK_GB=$(df -BG --output=avail / | tail -1 | tr -dc 0-9)
c_ok "CPU ${CPUS} 核，内存 ${MEM_MB} MB，根分区可用 ${DISK_GB} GB"
(( MEM_MB < 1800 )) && c_warn "内存不足 2GB，合成 1080p 可能很慢或失败"
(( DISK_GB < 40 )) && c_warn "可用磁盘少于 40GB：1 小时直播约 2GB，请缩短保留时间或扩容"

# ------------------------------------------------------------------ 2 ---
step "检查端口占用（不会改动已有服务）"
envget() { [[ -f .env ]] && grep -E "^$1=" .env | tail -1 | cut -d= -f2- || true; }
# port_owner P -> "" (free), "self" (this system's Caddy) or the other program's name
port_owner() {
  ss -ltnH "sport = :$1" | grep -q . || { echo ""; return; }
  local o; o=$(ss -ltnpH "sport = :$1" | sed -E 's/.*users:\(\("([^"]+)".*/\1/' | head -1)
  if [[ "$o" == "docker-proxy" ]] && docker ps --format '{{.Names}}' 2>/dev/null | grep -q '^asmr-caddy'; then echo self
  else echo "${o:-其他程序}"; fi
}
# a free port for a loopback-only mapping (the Caddy container still listens on 80/443 inside)
local_port() {
  local p o; for p in "$@"; do o=$(port_owner "$p"); [[ -z "$o" || "$o" == self ]] && { echo "$p"; return; }; done; echo "$1"
}
HTTP_BUSY=""; HTTPS_BUSY=""
for p in 80 443; do
  o=$(port_owner $p)
  case "$o" in
    "")   c_ok "端口 $p 空闲" ;;
    self) c_ok "端口 $p 已由本系统使用" ;;
    *)    c_warn "端口 $p 已被 $o 占用，不会改动它，本系统改用其他端口"
          [[ $p == 80 ]] && HTTP_BUSY=$o || HTTPS_BUSY=$o ;;
  esac
done
ADMIN_PORT=$(envget ADMIN_PORT); ADMIN_PORT=${ADMIN_PORT:-8443}
o=$(port_owner "$ADMIN_PORT")
if [[ -n "$o" && "$o" != self ]]; then
  old_admin=$ADMIN_PORT; ADMIN_PORT=""
  for p in 8443 9443 10443 18443 20443 28443 38443 48443; do
    [[ -z "$(port_owner $p)" ]] && { ADMIN_PORT=$p; break; }
  done
  [[ -n "$ADMIN_PORT" ]] || die "端口 $old_admin 已被 $o 占用，备选端口也都被占用。请在 .env 中把 ADMIN_PORT 改成一个空闲端口后重新运行。"
  c_warn "端口 $old_admin 已被 $o 占用，面板改用端口 $ADMIN_PORT"
else
  if [[ -n "$o" ]]; then c_ok "面板端口 $ADMIN_PORT 已由本系统使用"; else c_ok "面板端口 $ADMIN_PORT 空闲"; fi
fi
HTTP_PORT=80; HTTPS_PORT=443; ASMR_TLS=""; ASMR_SITE_TLS=""; ASMR_CERT_DIR=""
[[ -n "$HTTP_BUSY" ]] && HTTP_PORT="127.0.0.1:$(local_port 18080 18081 18082)"
[[ -n "$HTTPS_BUSY" ]] && HTTPS_PORT="127.0.0.1:$(local_port 18444 18445 18446)"
# the domain is known only after .env exists on a re-run; on a first run it comes from --domain
CERT_DOMAIN=${DOMAIN_ARG:-$(envget DOMAIN)}
if [[ -n "$HTTP_BUSY" && -n "$HTTPS_BUSY" && -n "$CERT_DOMAIN" && -s "/etc/letsencrypt/live/$CERT_DOMAIN/fullchain.pem" ]]; then
  # the program on 80/443 (usually nginx + certbot) already keeps a valid certificate for this domain
  ASMR_CERT_DIR=/etc/letsencrypt
  ASMR_SITE_TLS="tls /certs/live/$CERT_DOMAIN/fullchain.pem /certs/live/$CERT_DOMAIN/privkey.pem"
  c_ok "80 和 443 都被占用，使用本机已有的 $CERT_DOMAIN 正式证书（certbot 续期后自动重启 Caddy 生效）"
elif [[ -n "$HTTP_BUSY" && -n "$HTTPS_BUSY" ]]; then
  # Let's Encrypt can only verify the domain on port 80 or 443
  ASMR_TLS=local_certs
  c_warn "80 和 443 都被占用，无法申请公开证书，将使用自签名证书：浏览器会提示“不安全”，点“高级 → 继续访问”即可使用。"
  c_warn "以后释放 80 或 443 中任意一个后重新运行本脚本，即可自动换成正式证书。"
elif [[ -n "$HTTP_BUSY" ]]; then
  c_ok "HTTPS 证书将通过 443 端口验证（不需要 80 端口）"
elif [[ -n "$HTTPS_BUSY" ]]; then
  c_ok "HTTPS 证书将通过 80 端口验证；网页、OAuth 回调都使用端口 $ADMIN_PORT"
fi

# ------------------------------------------------------------------ 3 ---
step "检查出站网络"
need_net() { curl -sS -m 10 -o /dev/null -w '%{http_code}' "$1" 2>/dev/null || echo 000; }
for u in https://registry-1.docker.io/v2/ https://pypi.org/simple/fastapi/ https://www.googleapis.com/discovery/v1/apis https://live.douyin.com/ https://acme-v02.api.letsencrypt.org/directory; do
  code=$(need_net "$u")
  if [[ "$code" == "000" ]]; then c_warn "无法访问 $u"; else c_ok "可访问 ${u%%/v2/*} (HTTP $code)"; fi
done

# ------------------------------------------------------------------ 4 ---
step "安装 Docker"
if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  # A fresh VPS often runs unattended-upgrades for its first 30+ minutes and
  # holds the dpkg lock; wait for it instead of failing straight away.
  if pgrep -f '/usr/bin/unattended-upgrade$' >/dev/null || pgrep -x 'apt|apt-get|dpkg' >/dev/null; then
    c_warn "系统正在自动更新（占用 apt 锁），等待其完成，最长 30 分钟…"
    for i in $(seq 1 180); do
      pgrep -f '/usr/bin/unattended-upgrade$' >/dev/null || pgrep -x 'apt|apt-get|dpkg' >/dev/null || break
      sleep 10
    done
  fi
  APT=(apt-get -o DPkg::Lock::Timeout=600)
  "${APT[@]}" update -y
  if ! "${APT[@]}" install -y docker.io docker-compose-v2; then
    c_warn "apt 安装失败，改用 Docker 官方脚本"
    curl -fsSL https://get.docker.com | sh
  fi
  systemctl enable --now docker
fi
docker compose version >/dev/null || die "docker compose 不可用"
c_ok "$(docker --version)；$(docker compose version | head -1)"

# ------------------------------------------------------------------ 5 ---
step "生成配置与密钥"
mkdir -p secrets plugins backups
chmod 700 secrets backups
if [[ ! -f .env ]]; then
  cp .env.example .env
  pg=$(openssl rand -hex 24)
  sed -i "s/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD=$pg/" .env
  if [[ -n "$DOMAIN_ARG" ]]; then
    sed -i "s/2\.yaml\.uk/$DOMAIN_ARG/g" .env
  fi
  chmod 600 .env
  c_ok "已生成 .env（数据库密码随机生成）"
else
  c_ok "保留现有 .env"
  old=$(grep -E '^DOMAIN=' .env | cut -d= -f2)
  if [[ -n "$DOMAIN_ARG" && -n "$old" && "$old" != "$DOMAIN_ARG" ]]; then
    sed -i "s#${old//./\\.}#$DOMAIN_ARG#g" .env
    c_ok "域名已从 $old 改为 $DOMAIN_ARG（Google OAuth 的重定向 URI 也要同步修改）"
  fi
fi
if [[ -n "${ASMR_ADMIN_USER:-}" ]]; then
  # the panel's name in alert e-mails ("[用户名@域名] ...")
  if grep -q '^PANEL_NAME=' .env; then sed -i "s/^PANEL_NAME=.*/PANEL_NAME=$ASMR_ADMIN_USER/" .env
  else printf '\n# 通知邮件里显示的面板名（安装时设置的用户名）\nPANEL_NAME=%s\n' "$ASMR_ADMIN_USER" >> .env; fi
fi
if [[ -n "${ASMR_CONTACT_EMAIL:-}" ]]; then
  # contact on the public /privacy and /terms pages (editable later on the channel page)
  if grep -q '^BRAND_CONTACT_EMAIL=' .env; then sed -i "s|^BRAND_CONTACT_EMAIL=.*|BRAND_CONTACT_EMAIL=$ASMR_CONTACT_EMAIL|" .env
  else printf 'BRAND_CONTACT_EMAIL=%s\n' "$ASMR_CONTACT_EMAIL" >> .env; fi
fi
# ports chosen in step 2 (default ports are written too, so a later re-run can switch back)
envset() {
  if grep -q "^$1=" .env; then sed -i "s|^$1=.*|$1=$2|" .env; else printf '%s=%s\n' "$1" "$2" >> .env; fi
}
grep -q '^HTTP_PORT=' .env || printf '\n# 80/443 被其他程序占用时，安装脚本会改成只在本机监听的端口\n' >> .env
envset ADMIN_PORT "$ADMIN_PORT"
envset HTTP_PORT "$HTTP_PORT"
envset HTTPS_PORT "$HTTPS_PORT"
envset ASMR_TLS "$ASMR_TLS"
envset ASMR_SITE_TLS "\"$ASMR_SITE_TLS\""
envset ASMR_CERT_DIR "$ASMR_CERT_DIR"
HOOK=/etc/letsencrypt/renewal-hooks/deploy/asmr-caddy.sh
if [[ -n "$ASMR_CERT_DIR" ]]; then
  mkdir -p "$(dirname "$HOOK")"
  printf '#!/bin/sh\n# ASMR 面板复用本机证书：certbot 续期后重启 Caddy 读入新证书\ncd %s && docker compose restart caddy >/dev/null 2>&1 || true\n' "$ROOT" > "$HOOK"
  chmod 755 "$HOOK"
else
  rm -f "$HOOK"
fi
D=$(envget DOMAIN)
# the public origin is the standard port, or the panel port while 443 belongs to another program
if [[ -n "$HTTPS_BUSY" ]]; then ORIGIN="https://$D:$ADMIN_PORT"; else ORIGIN="https://$D"; fi
pub=$(envget PUBLIC_BASE_URL)
if [[ "$pub" =~ ^https://${D//./\\.}:[0-9]+/?$ ]]; then envset PUBLIC_BASE_URL "https://$D:$ADMIN_PORT"; fi
cb=$(envget OAUTH_REDIRECT_URI)
if [[ "$cb" =~ ^https://${D//./\\.}(:[0-9]+)?/api/v1/oauth/youtube/callback$ && "$cb" != "$ORIGIN/api/v1/oauth/youtube/callback" ]]; then
  envset OAUTH_REDIRECT_URI "$ORIGIN/api/v1/oauth/youtube/callback"
  c_warn "OAuth 回调地址已改为 $ORIGIN/api/v1/oauth/youtube/callback —— 如果已在 Google Cloud 填过旧地址，请同步修改"
fi
set -a; . ./.env; set +a
if [[ ! -s secrets/master_key ]]; then
  # Fernet key = url-safe base64 of 32 random bytes
  openssl rand -base64 32 | tr '+/' '-_' > secrets/master_key
  c_ok "已生成主密钥 secrets/master_key —— 请另行备份；丢失后已保存的 Cookie / API 密钥 / OAuth 令牌将无法解密"
else
  c_ok "保留现有主密钥"
fi
chown 10001:10001 secrets/master_key && chmod 400 secrets/master_key

# ------------------------------------------------------------------ 6 ---
step "检查域名解析 ${DOMAIN}"
MY4=$(curl -4 -sS -m 8 https://api.ipify.org 2>/dev/null || true)
MY6=$(curl -6 -sS -m 8 https://api64.ipify.org 2>/dev/null || true)
A=$(getent ahostsv4 "$DOMAIN" | awk '{print $1}' | sort -u | tr '\n' ' ')
AAAA=$(getent ahostsv6 "$DOMAIN" 2>/dev/null | awk '{print $1}' | grep ':' | grep -v '^::ffff:' | sort -u | tr '\n' ' ' || true)
echo "  本机 IPv4: ${MY4:-未知}   IPv6: ${MY6:-无}"
echo "  ${DOMAIN} A: ${A:-无}   AAAA: ${AAAA:-无}"
if [[ -n "$MY4" && " $A " == *" $MY4 "* ]]; then c_ok "A 记录指向本机"; else c_warn "A 记录没有指向本机 ${MY4}，HTTPS 证书将无法签发"; fi
if [[ -n "$AAAA" && ( -z "$MY6" || " $AAAA " != *" $MY6 "* ) ]]; then
  c_warn "存在不指向本机的 AAAA 记录（${AAAA}）。IPv6 访客与证书验证可能失败：请删除或修正该 AAAA 记录"
fi

# ------------------------------------------------------------------ 7 ---
step "防火墙"
OPEN_PORTS=()
[[ -z "$HTTP_BUSY" ]] && OPEN_PORTS+=(80)
[[ -z "$HTTPS_BUSY" ]] && OPEN_PORTS+=(443)
OPEN_PORTS+=("$ADMIN_PORT")
OPEN_TXT=$(IFS=、; echo "${OPEN_PORTS[*]}")
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  for p in "${OPEN_PORTS[@]}"; do ufw allow "$p"/tcp >/dev/null; done
  [[ -z "$HTTPS_BUSY" ]] && ufw allow 443/udp >/dev/null
  c_ok "ufw 已放行 ${OPEN_TXT}"
else
  c_ok "未启用 ufw"
fi
c_warn "如果 VPS 服务商有网页防火墙/安全组，请同时放行 TCP ${OPEN_TXT}"

# ------------------------------------------------------------------ 8 ---
step "构建镜像（首次约 3–8 分钟）"
export APP_VERSION=${APP_VERSION:-current}
docker compose build
if [[ ! -s backend/requirements.lock ]]; then
  docker compose run --rm --no-deps --entrypoint pip web freeze > backend/requirements.lock.tmp \
    && mv backend/requirements.lock.tmp backend/requirements.lock && c_ok "已锁定依赖版本 backend/requirements.lock"
fi

# ------------------------------------------------------------------ 9 ---
bash deploy/install-updater.sh
c_ok "已安装一键更新程序（面板“系统设置 → 版本更新”）"

step "启动数据库并迁移"
docker compose up -d db
for i in $(seq 1 60); do docker compose exec -T db pg_isready -U asmr -d asmr >/dev/null 2>&1 && break; sleep 2; done
docker compose run --rm web migrate
c_ok "数据库已就绪"

step "启动网页与 HTTPS"
docker run --rm -e DOMAIN="$DOMAIN" -e ASMR_TLS="${ASMR_TLS:-}" -e ASMR_SITE_TLS="${ASMR_SITE_TLS:-}" \
  -v "${ASMR_CERT_DIR:-$ROOT/deploy}:/certs:ro" -v "$ROOT/deploy/Caddyfile:/etc/caddy/Caddyfile:ro" caddy:2 \
  caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null || die "Caddyfile 校验失败"
docker compose up -d web caddy
for i in $(seq 1 60); do
  [[ "$(docker inspect -f '{{.State.Health.Status}}' asmr-web-1 2>/dev/null)" == "healthy" ]] && break; sleep 2
done
[[ "$(docker inspect -f '{{.State.Health.Status}}' asmr-web-1)" == "healthy" ]] || die "网页服务未通过健康检查：docker compose logs web"
c_ok "网页服务健康"

if [[ -n "${ASMR_ADMIN_PASSWORD_FILE:-}" && -s "$ASMR_ADMIN_PASSWORD_FILE" ]]; then
  step "设置面板管理员"
  docker compose exec -T web python -m app.run set-admin "${ASMR_ADMIN_USER:-admin}" < "$ASMR_ADMIN_PASSWORD_FILE" \
    || die "设置管理员密码失败"
fi

step "启动后台服务（录制、调度、合成、发布、通知）"
docker compose --profile run up -d
c_ok "全部服务已启动"

# ------------------------------------------------------------------ 10 --
step "定时备份"
cat > /etc/cron.d/asmr-backup <<EOF
30 3 * * * root cd $ROOT && bash deploy/backup.sh >> $ROOT/backups/backup.log 2>&1
EOF
chmod 644 /etc/cron.d/asmr-backup
c_ok "已安装每日 03:30 数据库备份（保留 7 日 + 4 周）"

step "检查 HTTPS"
sleep 5
CHECK_URLS=("https://${DOMAIN}:${ADMIN_PORT}/api/v1/healthz")
[[ -z "$HTTPS_BUSY" ]] && CHECK_URLS=("https://${DOMAIN}/api/v1/healthz" "${CHECK_URLS[@]}")
CURL_K=(); [[ -n "${ASMR_TLS:-}" ]] && CURL_K=(-k)
for u in "${CHECK_URLS[@]}"; do
  code=$(curl -sS "${CURL_K[@]}" -m 30 -o /dev/null -w '%{http_code}' "$u" 2>/dev/null || echo 000)
  if [[ "$code" == "200" ]]; then c_ok "$u 可访问"; else c_warn "$u 暂不可访问（HTTP $code）。证书签发可能需要 1–2 分钟；查看：docker compose logs caddy"; fi
done

cat <<EOF

────────────────────────────────────────────────────────
 安装完成。请在浏览器打开：
   ${PUBLIC_BASE_URL}
   （或 ${ORIGIN} ）
 用管理员账号登录（未设置过时首次打开会要求创建），然后按“首次设置”清单完成配置。
 使用说明：${PUBLIC_BASE_URL}/static/docs/guide.html
 $(if [[ -n "${ASMR_TLS:-}" ]]; then echo "80 和 443 被其他程序占用，当前是自签名证书（浏览器提示不安全属正常）。"; elif [[ -n "${ASMR_CERT_DIR:-}" ]]; then echo "使用本机 certbot 的正式证书，由 certbot 自动续期，续期后自动重启 Caddy。"; else echo "HTTPS 证书由 Caddy 自动申请，并在到期前自动续期（无需手动操作）。"; fi)

 Google Cloud Console 中填写：
   已获授权的重定向 URI： ${OAUTH_REDIRECT_URI}
   已获授权的 JavaScript 来源： ${ORIGIN}

 常用命令（在 $ROOT 下执行）：
   docker compose --profile run ps          # 服务状态
   docker compose --profile run logs -f     # 实时日志
   bash deploy/backup.sh                    # 立即备份
   bash deploy/upgrade.sh                   # 用本目录代码升级（面板里也可以一键更新）
   docker compose exec worker python -m app.run diagnose --bench 600   # 基准测试
 主密钥：$ROOT/secrets/master_key  ← 请另行安全备份
────────────────────────────────────────────────────────
EOF
