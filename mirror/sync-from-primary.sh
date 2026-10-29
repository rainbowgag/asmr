#!/usr/bin/env bash
# 备用源跟随主源：按主源的 MANIFEST.sha256 下载有变化的文件（逐个校验），
# 最后才替换 latest.json，所以安装/更新程序永远不会读到“新版本号 + 旧安装包”。
set -euo pipefail
PRIMARY=${PRIMARY:-https://m.yaml.uk:18443/asmr}
DIR=${MIRROR_DIR:-/www/wwwroot/asmr-mirror}
TMP=$(mktemp -d /tmp/asmr-sync.XXXXXX)
trap 'rm -rf "$TMP"' EXIT
curl -fsSL -m 30 "$PRIMARY/MANIFEST.sha256" -o "$TMP/MANIFEST.sha256"
changed=0
while read -r sum name; do
  [[ "$sum" =~ ^[0-9a-f]{64}$ && -n "$name" && "$name" != */* && "$name" != .* ]] || continue
  [[ -f "$DIR/$name" && "$(sha256sum "$DIR/$name" | cut -d' ' -f1)" == "$sum" ]] && continue
  curl -fsSL -m 900 "$PRIMARY/$name" -o "$TMP/$name"
  [[ "$(sha256sum "$TMP/$name" | cut -d' ' -f1)" == "$sum" ]] || { echo "$(date '+%F %T') 校验失败：$name"; exit 1; }
  [[ "$name" == latest.json ]] || { install -m 644 "$TMP/$name" "$DIR/$name"; changed=$((changed+1)); }
done < "$TMP/MANIFEST.sha256"
if [[ -f "$TMP/latest.json" ]]; then install -m 644 "$TMP/latest.json" "$DIR/latest.json"; changed=$((changed+1)); fi
install -m 644 "$TMP/MANIFEST.sha256" "$DIR/MANIFEST.sha256"
chown -R www:www "$DIR" 2>/dev/null || true
(( changed )) && echo "$(date '+%F %T') 已同步 $changed 个文件" || true
