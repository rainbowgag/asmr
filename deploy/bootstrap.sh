#!/usr/bin/env bash
# ASMR 自动生产与发布面板 —— 一键安装（交互式）
#   bash <(curl -fsSL https://1.ylove.cc/asmr/install.sh)
#   bash <(curl -fsSL https://github.com/rainbowgag/asmr/releases/latest/download/install.sh)   # 备用（GitHub）
# 询问绑定的域名、面板用户名、联系邮箱和密码，然后自动下载、校验并安装到 /opt/asmr-autopub。
# 重复运行是安全的：保留已有的 .env、密钥和数据，可用于修复安装、换域名或重置管理员密码。
set -Eeuo pipefail

MIRRORS=(${ASMR_MIRRORS:-https://1.ylove.cc/asmr https://github.com/rainbowgag/asmr/releases/latest/download})
DIR=${ASMR_DIR:-/opt/asmr-autopub}

c_ok()   { printf '\033[32m✓\033[0m %s\n' "$*"; }
c_warn() { printf '\033[33m!\033[0m %s\n' "$*"; }
c_err()  { printf '\033[31m✗\033[0m %s\n' "$*"; }
die()    { c_err "$*"; exit 1; }
ask()    { local a; read -r -p "$1" a </dev/tty; printf '%s' "$a"; }

[[ $EUID -eq 0 ]] || die "请用 root 运行（先执行 sudo -i）"
[[ -r /dev/tty ]] || die "需要在交互式终端里运行"
printf '\n\033[1m== ASMR 自动生产与发布面板 · 一键安装 ==\033[0m\n'
echo "安装目录：$DIR"

for c in curl tar sha256sum; do
  command -v $c >/dev/null || { apt-get -o DPkg::Lock::Timeout=900 update -y >/dev/null && apt-get -o DPkg::Lock::Timeout=900 install -y curl tar coreutils >/dev/null; break; }
done

# ---------------------------------------------------------------- 域名 ---
cur=""
[[ -f "$DIR/.env" ]] && cur=$(grep -E '^DOMAIN=' "$DIR/.env" | cut -d= -f2)
MY4=$(curl -4 -sS -m 8 https://api.ipify.org 2>/dev/null || true)
while :; do
  DOMAIN=$(ask "请输入绑定的域名${cur:+（回车保留 $cur）}：")
  DOMAIN=${DOMAIN:-$cur}
  DOMAIN=$(printf '%s' "$DOMAIN" | tr 'A-Z' 'a-z' | sed -E 's#^https?://##; s#[/:].*$##')
  if [[ ! "$DOMAIN" =~ ^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$ ]]; then c_err "域名格式不正确，例如 asmr.example.com"; continue; fi
  A=$(getent ahostsv4 "$DOMAIN" | awk '{print $1}' | sort -u | tr '\n' ' ')
  if [[ -n "$MY4" && " $A " == *" $MY4 "* ]]; then c_ok "$DOMAIN 已解析到本机 $MY4"; break; fi
  c_warn "$DOMAIN 当前解析到：${A:-无}，本机 IP：${MY4:-未知}"
  c_warn "域名必须解析到本机（且不能开 Cloudflare 代理），否则 HTTPS 证书无法签发"
  [[ "$(ask "仍然继续？[y/N] ")" =~ ^[Yy] ]] && break
done

# -------------------------------------------------------------- 用户名 ---
# also the panel's name in every alert e-mail ("[用户名@域名] ..."), so several
# servers can share one mailbox and you still know which one has the problem
cur_user=""
[[ -f "$DIR/.env" ]] && cur_user=$(grep -E '^PANEL_NAME=' "$DIR/.env" | cut -d= -f2)
cur_user=${cur_user:-${ASMR_ADMIN_USER:-admin}}
while :; do
  ADMIN_USER=$(ask "请设置面板用户名（登录用，也会显示在通知邮件里，回车使用 $cur_user）：")
  ADMIN_USER=${ADMIN_USER:-$cur_user}
  [[ "$ADMIN_USER" =~ ^[A-Za-z0-9_.-]{3,64}$ ]] && break
  c_err "用户名只能包含字母、数字和 _ . -，长度 3–64"
done

# ------------------------------------------------------------ 联系邮箱 ---
# shown on the public /privacy and /terms pages (Google brand verification needs a contact)
cur_mail=""
[[ -f "$DIR/.env" ]] && cur_mail=$(grep -E '^BRAND_CONTACT_EMAIL=' "$DIR/.env" | cut -d= -f2)
while :; do
  CONTACT=$(ask "联系邮箱（显示在隐私政策页，Google 品牌验证要用；可回车跳过${cur_mail:+，保留 $cur_mail}）：")
  CONTACT=${CONTACT:-$cur_mail}
  [[ -z "$CONTACT" || "$CONTACT" =~ ^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$ ]] && break
  c_err "邮箱格式不正确"
done

# ---------------------------------------------------------------- 密码 ---
strong() {
  local p=$1 n=0
  (( ${#p} >= 12 )) || return 1
  [[ $p =~ [a-z] ]] && n=$((n+1)); [[ $p =~ [A-Z] ]] && n=$((n+1))
  [[ $p =~ [0-9] ]] && n=$((n+1)); [[ $p =~ [^A-Za-z0-9] ]] && n=$((n+1))
  (( n >= 3 ))
}
while :; do
  read -r -s -p "请设置面板密码（用户 $ADMIN_USER）：" P1 </dev/tty; echo
  if ! strong "$P1"; then c_err "密码至少 12 位，并包含大写、小写、数字、符号中的三类"; continue; fi
  read -r -s -p "请再输入一次：" P2 </dev/tty; echo
  [[ "$P1" == "$P2" ]] && break
  c_err "两次输入不一致"
done
PWFILE=$(mktemp /root/.asmr-admin.XXXXXX)
chmod 600 "$PWFILE"
printf '%s\n' "$P1" > "$PWFILE"
unset P1 P2
TMP=$(mktemp -d /tmp/asmr-install.XXXXXX)
trap 'rm -f "$PWFILE"; rm -rf "$TMP"' EXIT

# ------------------------------------------------------------ 下载源码 ---
json_get() { sed -nE "s/.*\"$1\"[[:space:]]*:[[:space:]]*\"?([^\",}]*)\"?.*/\1/p" "$2" | head -1; }
got=""
for m in "${MIRRORS[@]}"; do
  m=${m%/}
  echo "从 $m 获取最新版本…"
  curl -fsSL -m 30 --retry 2 "$m/latest.json" -o "$TMP/latest.json" || { c_warn "无法访问 $m"; continue; }
  VER=$(json_get version "$TMP/latest.json"); FILE=$(json_get file "$TMP/latest.json"); SUM=$(json_get sha256 "$TMP/latest.json")
  [[ -n "$VER" && -n "$FILE" && "$SUM" =~ ^[0-9a-f]{64}$ && "$FILE" != */* ]] || { c_warn "$m 的版本信息无效"; continue; }
  curl -fL -m 900 --retry 2 --progress-bar "$m/$FILE" -o "$TMP/pkg.tar.gz" </dev/null || { c_warn "下载失败"; continue; }
  [[ "$(sha256sum "$TMP/pkg.tar.gz" | cut -d' ' -f1)" == "$SUM" ]] || { c_warn "SHA-256 校验不符，换下一个源"; continue; }
  got=$m; break
done
[[ -n "$got" ]] || die "所有安装源都不可用：${MIRRORS[*]}"
c_ok "已下载 v$VER（$got），SHA-256 校验通过"

mkdir -p "$TMP/x" "$DIR"
tar -xzf "$TMP/pkg.tar.gz" -C "$TMP/x"
[[ -f "$TMP/x/asmr-autopub/deploy/install.sh" ]] || die "安装包结构不正确"
# .env / secrets / backups / run 不在安装包里，已有的会保留
tar -C "$TMP/x/asmr-autopub" -cf - . | tar -C "$DIR" -xf -
c_ok "源码已放到 $DIR"

# ---------------------------------------------------------------- 安装 ---
cd "$DIR"
ASMR_ADMIN_PASSWORD_FILE="$PWFILE" ASMR_ADMIN_USER="$ADMIN_USER" ASMR_CONTACT_EMAIL="$CONTACT" bash deploy/install.sh --domain "$DOMAIN" --yes

PORT=$(grep -E '^ADMIN_PORT=' .env | cut -d= -f2); PORT=${PORT:-8443}
# the public origin follows the OAuth redirect URI (it carries the panel port when 443 is taken)
CB=$(grep -E '^OAUTH_REDIRECT_URI=' .env | cut -d= -f2-)
CB=${CB:-https://$DOMAIN/api/v1/oauth/youtube/callback}
ORIGIN=${CB%/api/v1/oauth/youtube/callback}
cat <<EOF

════════════════════════════════════════════════════════
 安装完成 v$VER
   面板地址：https://$DOMAIN:$PORT
   用户名：  $ADMIN_USER
   密码：    刚才设置的密码
   使用说明：https://$DOMAIN:$PORT/static/docs/guide.html
 以后更新：面板 → 系统设置 → 版本更新 → 一键更新

 Google Cloud → Google Auth Platform → 品牌塑造（应用网域）填写：
   应用首页：        $ORIGIN/home
   隐私权政策链接：  $ORIGIN/privacy
   服务条款链接：    $ORIGIN/terms
   已获授权的网域：  $(echo "$DOMAIN" | awk -F. '{print $(NF-1)"."$NF}')
 客户端（Web 应用）填写：
   JavaScript 来源： $ORIGIN
   重定向 URI：      $CB
 详细教程：https://$DOMAIN:$PORT/static/docs/youtube-oauth.html?origin=$ORIGIN&redirect=$CB
════════════════════════════════════════════════════════
EOF
