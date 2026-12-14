#!/usr/bin/env bash
# 一键更新的服务器端执行程序（install.sh / upgrade.sh 安装为 root cron，每分钟运行一次）。
# 面板“系统设置 → 版本更新”写入 run/update-request.json；这里从更新源下载最新版本、
# 校验 SHA-256、覆盖代码并执行 deploy/upgrade.sh（备份 → 构建 → 迁移 → 重启）。
# 进度写到 run/update-status.json 和 run/update.log，面板读取后显示。
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
RUN="$ROOT/run"
REQ="$RUN/update-request.json"
LOG="$RUN/update.log"
mkdir -p "$RUN"
touch "$RUN/updater.heartbeat"
[[ -f "$REQ" ]] || exit 0
exec 9>"$RUN/.update.lock"
flock -n 9 || exit 0

DEFAULT_MIRRORS="https://1.ylove.cc/asmr,https://github.com/rainbowgag/asmr/releases/latest/download"
MIRRORS=$(grep -E '^UPDATE_MIRRORS=' "$ROOT/.env" 2>/dev/null | cut -d= -f2- | tr -d '"' || true)
MIRRORS=${MIRRORS:-$DEFAULT_MIRRORS}
FROM=$(sed -nE 's/^__version__ = "([^"]+)".*/\1/p' "$ROOT/backend/app/version.py" 2>/dev/null)
TO=""

json_str() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | tr -d '\n\r'; }
status() {   # state message
  printf '{"state": "%s", "from": "%s", "to": "%s", "at": "%s", "message": "%s"}\n' \
    "$1" "$(json_str "$FROM")" "$(json_str "$TO")" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(json_str "$2")" \
    > "$RUN/update-status.json.tmp" && mv "$RUN/update-status.json.tmp" "$RUN/update-status.json"
  chmod 644 "$RUN/update-status.json"
}
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; }
fail() { log "失败：$*"; status failed "$*"; exit 1; }
json_get() { sed -nE "s/.*\"$1\"[[:space:]]*:[[:space:]]*\"?([^\",}]*)\"?.*/\1/p" "$2" | head -1; }

rm -f "$REQ"                       # one attempt per click, never a retry loop
: > "$LOG"; chmod 644 "$LOG"
status running "正在下载新版本"
log "开始更新（当前 v$FROM）"

TMP=$(mktemp -d /tmp/asmr-update.XXXXXX)
trap 'rm -rf "$TMP"' EXIT
got=""
IFS=',' read -ra LIST <<< "$MIRRORS"
for m in "${LIST[@]}"; do
  m=${m%/}
  log "尝试更新源 $m"
  if ! curl -fsSL -m 30 --retry 2 "$m/latest.json" -o "$TMP/latest.json" 2>>"$LOG"; then log "  无法获取 latest.json"; continue; fi
  TO=$(json_get version "$TMP/latest.json"); file=$(json_get file "$TMP/latest.json"); sum=$(json_get sha256 "$TMP/latest.json")
  if [[ -z "$TO" || -z "$file" || ! "$sum" =~ ^[0-9a-f]{64}$ || "$file" == */* ]]; then log "  latest.json 内容无效"; continue; fi
  if ! curl -fsSL -m 900 --retry 2 "$m/$file" -o "$TMP/pkg.tar.gz" 2>>"$LOG"; then log "  下载 $file 失败"; continue; fi
  if [[ "$(sha256sum "$TMP/pkg.tar.gz" | cut -d' ' -f1)" != "$sum" ]]; then log "  SHA-256 校验不符，丢弃"; continue; fi
  got="$m"; break
done
[[ -n "$got" ]] || fail "所有更新源都不可用：$MIRRORS"
log "已从 $got 下载 v$TO 并通过 SHA-256 校验"

status running "正在安装 v$TO"
mkdir -p "$TMP/x"
tar -xzf "$TMP/pkg.tar.gz" -C "$TMP/x" || fail "解压失败"
[[ -f "$TMP/x/asmr-autopub/deploy/upgrade.sh" ]] || fail "安装包结构不正确"
# keep local state: .env, secrets/, backups/, run/ and any user plugins are not in the package
tar -C "$TMP/x/asmr-autopub" -cf - . | tar -C "$ROOT" -xf - || fail "覆盖代码失败"
log "代码已更新，开始构建与重启（约 2–10 分钟）"

status running "正在构建并重启服务（面板会中断几分钟）"
if (cd "$ROOT" && bash deploy/upgrade.sh) >> "$LOG" 2>&1; then
  log "更新完成：v$FROM → v$TO"
  status done "已更新到 v$TO"
else
  fail "升级脚本出错（数据库已在升级前备份，可执行 bash deploy/rollback.sh 回滚），详见日志"
fi
