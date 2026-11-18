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
ADMIN_PORT=8443
[[ -f .env ]] && ADMIN_PORT=$(grep -E '^ADMIN_PORT=' .env | cut -d= -f2 || echo 8443)
for p in 80 443 "$ADMIN_PORT"; do
  if ss -ltnH "sport = :$p" | grep -q .; then
    owner=$(ss -ltnpH "sport = :$p" | sed -E 's/.*users:\(\("([^"]+)".*/\1/' | head -1)
    if [[ "$owner" == "docker-proxy" ]] && docker ps --format '{{.Names}}' 2>/dev/null | grep -q '^asmr-caddy'; then
      c_ok "端口 $p 已由本系统使用"
    else
      die "端口 $p 已被 ${owner:-其他程序} 占用。为避免影响已有服务，安装中止。请释放该端口或修改 .env 中的 ADMIN_PORT。"
    fi
  else
    c_ok "端口 $p 空闲"
  fi
done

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
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  for p in 80 443 "$ADMIN_PORT"; do ufw allow "$p"/tcp >/dev/null; done
  ufw allow 443/udp >/dev/null
  c_ok "ufw 已放行 80/443/${ADMIN_PORT}"
else
  c_ok "未启用 ufw"
fi
c_warn "如果 VPS 服务商有网页防火墙/安全组，请同时放行 TCP 80、443、${ADMIN_PORT}"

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
docker run --rm -e DOMAIN="$DOMAIN" -v "$ROOT/deploy/Caddyfile:/etc/caddy/Caddyfile:ro" caddy:2 \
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
for u in "https://${DOMAIN}/api/v1/healthz" "https://${DOMAIN}:${ADMIN_PORT}/api/v1/healthz"; do
  code=$(curl -sS -m 30 -o /dev/null -w '%{http_code}' "$u" 2>/dev/null || echo 000)
  if [[ "$code" == "200" ]]; then c_ok "$u 可访问"; else c_warn "$u 暂不可访问（HTTP $code）。证书签发可能需要 1–2 分钟；查看：docker compose logs caddy"; fi
done

cat <<EOF

────────────────────────────────────────────────────────
 安装完成。请在浏览器打开：
   ${PUBLIC_BASE_URL}
   （或 https://${DOMAIN} ）
 用管理员账号登录（未设置过时首次打开会要求创建），然后按“首次设置”清单完成配置。
 使用说明：${PUBLIC_BASE_URL}/static/docs/guide.html
 HTTPS 证书由 Caddy 自动申请，并在到期前自动续期（无需手动操作）。

 Google Cloud Console 中填写：
   已获授权的重定向 URI： ${OAUTH_REDIRECT_URI}
   已获授权的 JavaScript 来源： https://${DOMAIN}

 常用命令（在 $ROOT 下执行）：
   docker compose --profile run ps          # 服务状态
   docker compose --profile run logs -f     # 实时日志
   bash deploy/backup.sh                    # 立即备份
   bash deploy/upgrade.sh                   # 用本目录代码升级（面板里也可以一键更新）
   docker compose exec worker python -m app.run diagnose --bench 600   # 基准测试
 主密钥：$ROOT/secrets/master_key  ← 请另行安全备份
────────────────────────────────────────────────────────
EOF
