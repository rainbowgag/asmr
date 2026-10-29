#!/usr/bin/env bash
# 生成发布目录（安装源的全部内容），默认输出到仓库上一级的 release/：
#   install.sh                一键安装脚本（deploy/bootstrap.sh）
#   asmr-autopub-<版本>.tar.gz 源码包（git archive，只含已提交的内容）
#   latest.json               版本号、文件名、SHA-256、更新说明（面板一键更新和安装脚本读取）
#   index.html guide.html youtube-oauth.html doc.css doc.js   说明文档
#   MANIFEST.sha256           全部文件的校验和（备用源按它同步）
# 用法：bash tools/make_release.sh [输出目录]
# 版本号取自 backend/app/version.py；更新说明取自 CHANGELOG.md 中对应版本的段落。
set -euo pipefail
cd "$(dirname "$0")/.."
OUT=${1:-../release}
VER=$(sed -nE 's/^__version__ = "([^"]+)".*/\1/p' backend/app/version.py)
[[ -n "$VER" ]] || { echo "读不到版本号"; exit 1; }
if [[ -n "$(git status --porcelain)" ]]; then
  echo "工作区有未提交的修改，请先提交（源码包只打包已提交的内容）："; git status --short; exit 1
fi
grep -q "^## v$VER" CHANGELOG.md || { echo "CHANGELOG.md 里没有 ## v$VER 段落"; exit 1; }
mkdir -p "$OUT"
PKG="asmr-autopub-$VER.tar.gz"
git archive --format=tar.gz --prefix=asmr-autopub/ -o "$OUT/$PKG" HEAD
cp deploy/bootstrap.sh "$OUT/install.sh"
cp frontend/docs/guide.html frontend/docs/youtube-oauth.html frontend/docs/doc.css frontend/docs/doc.js "$OUT/"
cp frontend/docs/guide.html "$OUT/index.html"
# keep the two previous packages for manual rollbacks, drop older ones
ls -1t "$OUT"/asmr-autopub-*.tar.gz | tail -n +4 | xargs -r rm -f

notes=$(awk -v v="## v$VER" '$0 ~ "^"v {on=1; next} /^## / && on {exit} on' CHANGELOG.md \
        | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | awk 'NF || n {printf "%s%s", (n++ ? "\\n" : ""), $0}' | sed -E 's/(\\n)+$//')
sum=$(sha256sum "$OUT/$PKG" | cut -d' ' -f1)
size=$(wc -c < "$OUT/$PKG" | tr -d ' ')
cat > "$OUT/latest.json" <<EOF
{
  "version": "$VER",
  "date": "$(date +%Y-%m-%d)",
  "file": "$PKG",
  "sha256": "$sum",
  "size": $size,
  "commit": "$(git rev-parse --short HEAD)",
  "notes": "$notes"
}
EOF
(cd "$OUT" && sha256sum install.sh "$PKG" latest.json index.html guide.html youtube-oauth.html doc.css doc.js \
   | sed 's/ \*/  /' > MANIFEST.sha256)
echo "已生成 v$VER 到 $(cd "$OUT" && pwd)"
cat "$OUT/MANIFEST.sha256"
