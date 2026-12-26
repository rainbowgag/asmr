#!/usr/bin/env bash
# 升级：备份 → 构建新镜像（保留旧镜像用于回滚）→ 迁移 → 重启。
# 用法：把新版本代码覆盖到本目录后执行  sudo bash deploy/upgrade.sh
# （面板“版本更新”的一键更新由 deploy/updater.sh 调用本脚本）
set -euo pipefail
cd "$(dirname "$0")/.."
# v2.13.3: the update source is 1.ylove.cc; drop a pinned list that still names a retired mirror
if grep -qE '^UPDATE_MIRRORS=.*((m|sui)\.yaml\.uk|auti\.win)' .env; then
  sed -i -E '/^UPDATE_MIRRORS=/d' .env && echo "更新源已改为 https://1.ylove.cc/asmr"
fi
# v2.14.4: GitHub releases are the second source; a list pinned to the old single default
# would hide it, so drop it and use the built-in list (1.ylove.cc first, then GitHub)
if grep -qxE 'UPDATE_MIRRORS="?https://1\.ylove\.cc/asmr/?"?' .env; then
  sed -i -E '/^UPDATE_MIRRORS=/d' .env && echo "更新源：https://1.ylove.cc/asmr，备用 GitHub"
fi
set -a; . ./.env; set +a
bash deploy/install-updater.sh
bash deploy/backup.sh
if docker image inspect asmr-autopub:current >/dev/null 2>&1; then
  docker tag asmr-autopub:current asmr-autopub:previous
  echo "已保留旧镜像 asmr-autopub:previous（回滚用）"
fi
docker compose build
docker compose run --rm --no-deps --entrypoint pip web freeze > backend/requirements.lock.tmp \
  && mv backend/requirements.lock.tmp backend/requirements.lock
docker compose run --rm web migrate
docker compose up -d web caddy
docker compose --profile run up -d
# v2.12 removed the remote browser (Chromium desktop): drop its container, its 4–5 GB image
# and the Google sign-in it kept, so nothing of it is left running or on disk
if docker ps -a --format '{{.Names}}' | grep -qx asmr-browser-1; then
  docker rm -f asmr-browser-1 >/dev/null && echo "已移除远程浏览器容器"
fi
docker volume rm asmr_browser_config >/dev/null 2>&1 && echo "已删除远程浏览器的登录数据" || true
docker image rm lscr.io/linuxserver/chromium:latest >/dev/null 2>&1 && echo "已删除远程浏览器镜像" || true
# the Caddyfile is a bind-mounted single file: after the new version replaced it,
# only a container restart picks up the new file (reload would read the old inode)
docker compose restart caddy
# every upgrade leaves the image before "previous" untagged (up to 2 GB each); remove those.  Only
# this panel's own images: other programs on the server may have untagged images too.  Without
# --force docker refuses to remove an image that a container still uses.
removed=0
for img in $(docker images -q --no-trunc -f dangling=true | sort -u); do
  sig=$(docker image inspect -f '{{json .Config.Entrypoint}}|{{.Config.WorkingDir}}' "$img" 2>/dev/null || true)
  if [[ "$sig" == '["/usr/bin/tini","--","python","-m","app.run"]|/app/backend' ]]; then
    docker image rm "$img" >/dev/null 2>&1 && removed=$((removed+1)) || true
  fi
done
(( removed == 0 )) || echo "已清理 $removed 个旧版本镜像"
echo "升级完成。若有问题：sudo bash deploy/rollback.sh"
