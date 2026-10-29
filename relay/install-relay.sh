#!/usr/bin/env bash
# 在美国 VPS 上安装 OpenAI 中转：  sudo bash install-relay.sh --domain m.yaml.uk --allow 154.12.17.159
# 运行时会提示输入 OpenAI API 密钥（不回显，只保存在本机 .env，权限 600）。
# 直通模式（推荐）：sudo bash install-relay.sh --passthrough
#   只按来源 IP 放行，原样转发 ASMR 系统里已保存的 OpenAI 密钥；本机不保存任何密钥。
set -Eeuo pipefail
cd "$(dirname "$0")"
DOMAIN=m.yaml.uk; ALLOW=154.12.17.159; KEY="${OPENAI_API_KEY:-}"; PASS=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --domain) DOMAIN="$2"; shift 2;; --allow) ALLOW="$2"; shift 2;; --key) KEY="$2"; shift 2;; --passthrough) PASS=1; shift;;
    *) echo "未知参数 $1"; exit 2;;
  esac
done
[[ $EUID -eq 0 ]] || { echo "请用 root 运行"; exit 1; }
for p in 80 443; do
  if ss -ltnH "sport = :$p" | grep -q . && ! docker ps --format '{{.Names}}' 2>/dev/null | grep -q '^relay-caddy'; then
    echo "端口 $p 已被占用：$(ss -ltnpH "sport = :$p" | head -1)"; echo "为避免影响已有服务，安装中止。"; exit 1
  fi
done
if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
  apt-get update -y && (apt-get install -y docker.io docker-compose-v2 || curl -fsSL https://get.docker.com | sh)
  systemctl enable --now docker
fi
if [[ $PASS -eq 1 ]]; then
  cp Caddyfile.passthrough Caddyfile
  umask 077
  printf 'RELAY_DOMAIN=%s\nALLOWED_IPS=%s\n' "$DOMAIN" "$ALLOW" > .env
elif [[ ! -f .env ]]; then
  if [[ -z "$KEY" ]]; then read -r -s -p "OpenAI API 密钥: " KEY; echo; fi
  [[ "$KEY" == sk-* ]] || { echo "密钥格式不正确"; exit 1; }
  TOKEN=$(openssl rand -hex 32)
  umask 077
  printf 'RELAY_DOMAIN=%s\nALLOWED_IPS=%s\nRELAY_TOKEN=%s\nOPENAI_API_KEY=%s\n' "$DOMAIN" "$ALLOW" "$TOKEN" "$KEY" > .env
fi
chmod 600 .env
docker run --rm --env-file .env -v "$(pwd)/Caddyfile:/etc/caddy/Caddyfile:ro" caddy:2 \
  caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null || { echo "Caddyfile 校验失败"; exit 1; }
docker compose up -d --force-recreate
. ./.env
echo "等待证书签发…"; sleep 15
code=$(curl -sS -m 20 -o /dev/null -w '%{http_code}' "https://$RELAY_DOMAIN/v1/models" || echo 000)
echo "本机直接访问（应为 403，表示非白名单被拒绝）：HTTP $code"
if [[ $PASS -eq 1 ]]; then
cat <<EOM

中转已启动（直通模式）。请在 ASMR 系统的「AI 设置」中把文字与图片两处的
  Base URL 改为 : https://$RELAY_DOMAIN/v1
API 密钥保持原来的 OpenAI 密钥不变。
EOM
exit 0
fi
cat <<EOM

中转已启动。请在 ASMR 系统的「AI 设置」中填写（文字与图片两处都要填）：
  Base URL : https://$RELAY_DOMAIN/v1
  API 密钥 : $RELAY_TOKEN
（这是中转令牌，不是 OpenAI 密钥；OpenAI 密钥只保存在本机 $(pwd)/.env）
EOM
