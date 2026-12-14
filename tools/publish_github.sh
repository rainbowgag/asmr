#!/usr/bin/env bash
# 把 make_release.sh 生成的发布目录上传为 GitHub Release（第二个更新源）：
#   https://github.com/rainbowgag/asmr/releases/latest/download/<文件>
# 面板、updater.sh 和 install.sh 都按 "<源>/latest.json"、"<源>/<安装包>" 下载，
# GitHub 的 releases/latest/download 会跳转到最新一个 Release 的同名附件，所以格式与 1.ylove.cc 相同。
# 需要已登录的 gh（gh auth login）。用法：bash tools/publish_github.sh [发布目录]
# 先发布 1.ylove.cc，再执行本脚本。
set -euo pipefail
cd "$(dirname "$0")/.."
OUT=${1:-../release}
REPO=${GITHUB_REPO:-rainbowgag/asmr}
VER=$(sed -nE 's/^__version__ = "([^"]+)".*/\1/p' backend/app/version.py)
grep -q "\"version\": \"$VER\"" "$OUT/latest.json" || { echo "$OUT/latest.json 不是 v$VER，请先运行 make_release.sh"; exit 1; }
PKG="asmr-autopub-$VER.tar.gz"
(cd "$OUT" && grep -E " ($PKG|latest.json|install.sh)\$" MANIFEST.sha256 | sha256sum -c -)
commit=$(sed -nE 's/.*"commit": "([0-9a-f]+)".*/\1/p' "$OUT/latest.json")
git rev-parse -q --verify "refs/tags/v$VER" >/dev/null || git tag -a "v$VER" -m "v$VER" "$commit"
git push "https://github.com/$REPO.git" "v$VER"
notes=$(awk -v v="## v$VER" '$0 ~ "^"v {on=1; next} /^## / && on {exit} on' CHANGELOG.md)
gh release create "v$VER" --repo "$REPO" --title "v$VER" --notes "$notes" --latest --verify-tag \
  "$OUT/$PKG" "$OUT/latest.json" "$OUT/install.sh" "$OUT/MANIFEST.sha256" \
  "$OUT/guide.html" "$OUT/youtube-oauth.html" "$OUT/doc.css" "$OUT/doc.js"
echo "已发布：https://github.com/$REPO/releases/tag/v$VER"
