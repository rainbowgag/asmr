#!/usr/bin/env bash
# 重置 API 中转面板的管理密码（忘记密码时用）。在美国 VPS 上以 root 运行：
#   bash /root/relay-panel/reset-password.sh
# 新密码只在这里输入两次，不显示、不写进命令历史；中转链接和其他设置都不受影响。
set -euo pipefail
DATA=${RELAY_DATA:-/root/relay-panel/data}
[[ -f "$DATA/config.json" ]] || { echo "找不到 $DATA/config.json"; exit 1; }
if [[ -t 0 ]]; then
  read -r -s -p "新密码（至少 10 位）：" P1; echo
  read -r -s -p "再输入一次：" P2; echo
  [[ "$P1" == "$P2" ]] || { echo "两次输入不一致"; exit 1; }
else
  IFS= read -r P1                     # non-interactive use: password on stdin
fi
(( ${#P1} >= 10 )) || { echo "密码至少 10 位"; exit 1; }
cp -p "$DATA/config.json" "$DATA/config.json.bak.$(date +%s)"
# same PBKDF2 scheme as relay_panel.py; runs in a throwaway python container (nothing to install on the host)
printf '%s' "$P1" | docker run --rm -i -v "$DATA:/data" python:3.12-slim python3 -c '
import hashlib, json, os, secrets, sys
pw = sys.stdin.read()
p = "/data/config.json"
cfg = json.load(open(p, encoding="utf-8"))
salt = secrets.token_hex(16)
cfg["admin"] = {"salt": salt, "hash": hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200_000).hex()}
tmp = p + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    f.write(json.dumps(cfg, ensure_ascii=False, indent=1))
os.chmod(tmp, 0o600)
os.replace(tmp, p)
'
unset P1 P2
rm -f "$DATA/initial_password.txt"
if [[ -z "${NO_RESTART:-}" ]]; then
  docker restart relay-panel >/dev/null      # drops old login sessions
fi
echo "已重置。用新密码登录：https://m.yaml.uk:18443/panel/"
