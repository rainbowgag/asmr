# 交接文档 — ASMR 直播自动生产与发布系统

> 写于 2026-10-29（Asia/Shanghai）。接手前请完整读完本文件，再看 `README.md`（部署与运维总览，部分内容早于 v2.x，以本文件为准）。
> 本文件**不含任何密码、密钥、Token、Cookie 明文**，只写它们存放在哪里、做什么用。

---

## 0. 一句话现状

v2.2 已部署在香港 VPS 并在线运行（长视频与 Shorts 都已实际发布到 YouTube）。
**有一个已修复但尚未部署的问题**：任务 #15 素材映射失败（见 §7.1），修复在本仓库里，需要部署到香港 VPS 后重试任务 #15。

---

## 版本记录

- Git 仓库：本目录（`git init` 于 2026-10-29），分支 `main`。
- 基线提交 `244d18b`："ASMR autopub v2.2 + seam-hole mapping fix + handoff docs"。后续提交见 `git log`。
- 线上香港 VPS 跑的是 v2.2（= 基线提交去掉 §7.1 的 `plan_parts` 修复）；美国 VPS 的面板 = `relay/panel/`。
- **GitHub（公开）：https://github.com/rainbowgag/asmr**（2026-12-14 起，本地远程名 `github`；旧远程 `origin` = `rainbowgag/asmr-autopub`，只到 v2.12.0，不再使用）。本地仓库在用户电脑 `C:\Users\yuanmo\Desktop\claude\douyinfabu\asmr-autopub`；用户电脑没有系统 git，用的是 PortableGit `C:\Users\yuanmo\Tools\PortableGit\cmd\git.exe`（GitHub 登录由 Git Credential Manager 完成）。

## 1. 项目目标

把抖音 / 哔哩哔哩 / 虎牙 ASMR 直播自动做成 YouTube 视频并发布，全程无人值守：

1. 匿名监测/录制直播间（分段录制）；
2. Silero VAD 检测讲话，优先挑选最长的"无人讲话"片段，凑成约 60 分钟的长视频；
3. 按模板（背景、贴纸、视频框、裁剪、背景音乐、片尾）用 FFmpeg 合成；
4. 质检（时长、编码、音画同步、抽检是否仍有人声）；
5. AI 生成标题（日文为主）与封面（只保留 "ASMR" 文字）；
6. 断点续传上传到 YouTube，按频道策略私享 / 定时 / 公开；
7. 每天另外自动截两个 ≤20 秒的竖屏片段发布为 YouTube Shorts（带片尾）；
8. 异常进入网页"异常中心"并发 SMTP 邮件；全部操作通过中文网页面板完成。

## 2. 用户的功能要求（累计，按提出顺序归纳）

- 中文管理面板；仪表盘可设置**单场录制时长上限**（`record_max_minutes`）和**每日录制上限**（`record_daily_max_minutes`，默认 3 小时）。
- 两种录制模式可切换：
  - `always`：每分钟检查，开播即录；
  - `window`：每天只设**开始时间**（`record_window_start`），该时间后到当天 24:00 之间开播才录；无结束时间（由时长上限控制）；正在录的不会被截断。
- 直播源可**删除**（软删除）；模板可**删除**（被直播源引用时拒绝）。
- 远程浏览器（linuxserver/chromium）已在 v2.12.0 移除；YouTube 频道在用户自己的浏览器里授权（频道页“+ 授权 YouTube 频道”）。
- 模板编辑器：允许**放大画面并裁剪**（裁剪越界不报错，自动夹紧；视频框可大于画布）。
- **背景音乐**上传：音乐不够长自动循环，多出部分剪掉；有片尾时音乐在片尾前结束。
- **换 AI API 的简单方法**：AI 设置页"切换 API"，先测试再保存；预设：中转链接 / 普通 API / 旧 OpenAI 中转。
- 美国 VPS 上的 **API 中转面板**：粘贴 API 地址和密钥 → 生成中转链接，复制到 ASMR 面板。ASMR 面板同时支持普通 API。
- **YouTube Shorts**：每天 2 条，每条 ≤20 秒，竖屏模板（1080×1920），片尾上传入口，自动加片尾后发布。
- 发布后**自动公开**（受 YouTube API 审核限制，见 §7.3）；封面**只要 "ASMR" 一个文字**。
- 每天每频道**最多上传 1 条长视频**（防止一晚上发两条）；Shorts 按每日条数上限。
- 素材不够 60 分钟时，**做出多长就发多长**（`shortfall_policy=short_after_end`，最短 `short_min_seconds`=300 秒）。
- 用户的安全约束（必须继续遵守）：Claude **不代输**任何密码 / API 密钥 / OAuth / SMTP 凭据，SSH 与 Google 登录由用户本人完成；不把凭据写进文件；不可逆操作或发布前先问。

## 3. 技术栈

| 层 | 技术 |
| --- | --- |
| 后端 | Python 3.12、FastAPI、SQLAlchemy 2、Alembic（迁移 0001–0005）、PostgreSQL 16 |
| 任务队列 | 数据库租约队列（planner / render / publish 角色），数据库是唯一权威，任何服务重启后从库恢复 |
| 媒体 | FFmpeg（分段渲染 mkv+PCM → concat → 可选 BGM 混音 → 片尾）、Silero VAD（onnx，`backend/app/models/`） |
| 前端 | Preact + htm，**无构建步骤**，依赖已内置在 `frontend/vendor` |
| 部署 | Docker Compose（`compose.yaml`，profile `run`）、Caddy 2（HTTPS） |
| AI | OpenAI 兼容接口（文字 + 图片 `gpt-image-2`），经美国 VPS 中转 |
| 上传 | YouTube Data API v3（OAuth，断点续传） |
| 美国中转 | Caddy（docker, host 网络）+ 纯标准库 Python 中转面板 `relay/panel/relay_panel.py` |

## 4. 代码目录

```
asmr-autopub/
├── HANDOFF.md            ← 本文件
├── CLAUDE.md             ← 给 Claude 的入口说明
├── README.md             ← 部署/运维总览（部分早于 v2.x）
├── compose.yaml          ← 香港 VPS 的全部服务
├── Dockerfile            ← 一个镜像，不同启动命令（python -m app.run <role>）
├── .env.example          ← .env 模板（真实 .env 只在服务器上）
├── deploy/               ← install / upgrade / backup / restore / rollback 脚本 + Caddyfile（香港）
├── backend/
│   ├── app/
│   │   ├── run.py              入口：web|scheduler|recorder|worker|publisher|notifier|migrate|init-key|diagnose
│   │   ├── main.py             FastAPI 应用
│   │   ├── api/                REST 接口（/api/v1/...）：auth jobs sources templates channels settings system douyin files
│   │   ├── services/           后台服务：scheduler recorder worker publisher notifier base(心跳线程)
│   │   ├── jobs/               handlers.py(各阶段) material.py(素材/候选) queue.py states.py cleanup.py
│   │   ├── media/              render.py(plan_parts/渲染/BGM/片尾) ffmpeg.py qc.py vad.py frames.py
│   │   ├── core/               geometry.py(布局) selection.py(选段) intervals.py titles.py template_schema.py
│   │   ├── ai/                 providers.py thumbnail.py
│   │   ├── youtube/  recorder/  notify/
│   │   ├── settings_store.py   所有可调设置的默认值（DEFAULTS）
│   │   ├── models.py  db.py  security.py(加密/脱敏)  config.py
│   ├── migrations/versions/    0001…0005
│   └── tests/                  pytest（70 个）
├── frontend/
│   ├── index.html  js/app.js  js/lib.js  js/geometry.js
│   ├── js/pages/               dashboard sources templates channels ai alerts system 等页面
│   └── tests/ui_smoke.mjs      Node 无浏览器冒烟测试
├── relay/                ← 美国 VPS
│   ├── panel/relay_panel.py    API 中转面板（当前在用）
│   ├── panel/Caddyfile         美国 VPS 当前在用的 Caddy 配置（18443 端口）
│   ├── panel/install-panel.sh  安装/升级面板
│   └── compose.yaml install-relay.sh Caddyfile*   旧版中转（80/443），美国机 80/443 已被其他服务占用，现在不用
└── plugins/              ← 外部直播解析脚本（备用适配器）
```

## 5. 两台 VPS

### 5.1 香港 VPS — 主系统

| 项 | 内容 |
| --- | --- |
| IP / 域名 | 154.12.17.159 / `2.yaml.uk` |
| 用途 | 全部业务：录制、VAD、合成、质检、AI 调用、上传 YouTube、邮件、网页面板 |
| 代码路径 | `/opt/asmr-autopub`（首次部署时解压到 `/opt` 并执行 install.sh；之后都在这里覆盖升级）。如有疑问，在服务器上 `ls /opt/asmr-autopub/deploy/upgrade.sh` 确认 |
| 服务（docker compose，project 名 `asmr`） | `db`(postgres16) `web`(FastAPI :8000，容器内) `caddy` + profile `run`：`scheduler` `recorder` `worker` `publisher` `notifier` |
| 对外端口 | 80、443（含 443/udp）、**8443**（管理面板主入口），均由 caddy 暴露；web/db 不对外 |
| 网址 | 面板 `https://2.yaml.uk:8443`；OAuth 回调 `https://2.yaml.uk/api/v1/oauth/youtube/callback` |
| 数据 | docker 卷 `pgdata`（数据库）、`appdata`（/data：录像、成片、素材）、`caddy_data` |
| 定时任务 | 每天 03:30 `deploy/backup.sh`（install.sh 安装） |

### 5.2 美国 VPS — AI 中转

| 项 | 内容 |
| --- | --- |
| IP / 域名 | 38.58.59.103 / `m.yaml.uk` |
| 用途 | 香港 IP 无法直连 OpenAI，所有 AI 请求经这里转发 |
| 代码路径 | 面板 `/root/relay-panel/relay_panel.py`，数据 `/root/relay-panel/data/`；Caddy 配置 `/root/relay/Caddyfile.us`（源文件 = 本仓库 `relay/panel/Caddyfile`）；TLS 证书 `/root/.acme.sh/m.yaml.uk_ecc/`（acme.sh 签发与自动续期） |
| 服务 | docker 容器 `relay-caddy`（host 网络，监听 **18443**）、`relay-panel`（host 网络，**127.0.0.1:18090**，仅本机） |
| 端口 | 对外只用 18443；80/443 被该机上的其他服务占用，**不要动** |
| 网址 | 面板 `https://m.yaml.uk:18443/panel/`；中转链接 `https://m.yaml.uk:18443/r/<链接ID>/...`；旧直通 `https://m.yaml.uk:18443/v1/*`（只放行香港 IP） |
| 定时任务 | root crontab：`17 4 * * 1 docker restart relay-caddy`（每周一重启以加载续期后的证书） |
| 注意 | 该机还装有 Komari 监控 agent（带远程控制能力），不是本项目的，已提醒过用户 |

### 5.3 两台之间如何通信

- 只有一个方向：**香港 → 美国**，HTTPS 18443 端口。
- 香港的 publisher/web 调 AI 时，用"AI 设置"里保存的 Base URL（例如中转面板生成的 `https://m.yaml.uk:18443/r/<id>/v1`）。
- 美国端按每条中转链接的来源 IP 白名单（默认 `154.12.17.159`）放行，再把请求转给真实 API 服务商；API 密钥既可以保存在中转链接里（存美国机），也可以由香港端带上。
- 两台之间没有 SSH 互信、数据库或文件共享。

### 5.4 在哪台改、部署什么

| 改动 | 在哪改 | 部署到 |
| --- | --- | --- |
| `backend/` `frontend/` `deploy/` `compose.yaml` `Dockerfile` | 本仓库 | 香港 VPS（`bash deploy/upgrade.sh`） |
| `relay/panel/relay_panel.py`、`relay/panel/Caddyfile` | 本仓库 | 美国 VPS（`bash relay/panel/install-panel.sh`） |
| `relay/compose.yaml`、`install-relay.sh` | 旧方案，不再部署 | — |

## 6. 开发与运维方法

### 6.1 开发环境（Claude 云端工作区）

当前代码在云端工作区 `/home/claude/asmr-autopub`；虚拟环境 `/home/claude/devenv`；测试用 PostgreSQL 数据目录 `/home/claude/pgdata`（端口 55432，socket `/tmp`）。
**注意**：新会话的云端工作区不一定保留这些；如果没有，需要按 `backend/requirements.txt` 重新装依赖，并起一个本地 PostgreSQL（见 `backend/tests/conftest.py` 里的 `TEST_DB_ADMIN_URL`/`TEST_DATABASE_URL`）。云端工作区的 pypi 访问有时被代理拒绝。

```bash
# 启动测试数据库
/usr/lib/postgresql/16/bin/pg_ctl -D /home/claude/pgdata -o '-p 55432 -k /tmp' -l /tmp/pg.log start
# （若以 root 运行失败，用 su postgres -c "…同上…"）

# 后端测试（约 2 分钟，当前 70 passed）
cd backend && /home/claude/devenv/bin/python -m pytest -q
# 单个文件
cd backend && /home/claude/devenv/bin/python -m pytest -q tests/test_media.py

# 前端冒烟测试（Node，无需浏览器）
node frontend/tests/ui_smoke.mjs
```

### 6.2 香港 VPS 运维（在项目目录下执行，root）

```bash
docker compose --profile run ps                       # 状态
docker compose --profile run up -d                    # 启动全部
docker compose --profile run stop                     # 停止全部（不删数据）
docker compose --profile run restart worker           # 重启某个服务
docker compose restart caddy                          # 改了 deploy/Caddyfile 后必须 restart（单文件 bind mount，reload 读不到新文件）
docker compose --profile run logs -f --tail=200 worker   # 日志：web scheduler recorder worker publisher notifier caddy db
docker compose build                                  # 构建镜像 asmr-autopub:current
docker compose run --rm web migrate                   # 数据库迁移
bash deploy/upgrade.sh                                # 标准升级：备份 → 构建 → 迁移 → 重启（旧镜像保留为 :previous）
bash deploy/rollback.sh [备份文件]                     # 回滚
bash deploy/backup.sh                                 # 立即备份
docker compose exec worker python -m app.run diagnose --bench 600   # 资源诊断
```

**部署流程（目前的实际做法）**：Claude 在云端打包 tar.gz → 发给用户（存到用户电脑的 WorkBuddy 文件夹）→ 用户用 FinalShell 上传到香港 VPS → 解压覆盖项目目录（保留 `.env`、`secrets/`、`backups/`）→ `bash deploy/upgrade.sh`。
小改动也可以生成"base64 补丁一行命令"让用户粘贴执行（§7.1 就是这样）。Claude 不能直接 SSH（云端到 22 端口不通，且不代输密码）。

### 6.3 美国 VPS 运维

```bash
docker ps | grep relay                               # relay-caddy、relay-panel
docker logs --tail=200 relay-panel
docker logs --tail=200 relay-caddy
docker restart relay-panel relay-caddy
cd <上传的 relay/panel 目录> && bash install-panel.sh  # 安装/升级面板（会校验 Caddyfile，失败自动还原）
crontab -l                                           # 每周一 04:17 重启 relay-caddy
```

### 6.4 配置文件位置

| 配置 | 位置 |
| --- | --- |
| 香港环境变量（域名、端口、时区、数据库密码） | 服务器项目目录 `.env`（模板 `.env.example`，**不进 git**） |
| 主加密密钥（加密库里的 Cookie / API 密钥 / OAuth 令牌） | 服务器项目目录 `secrets/master_key`（**不进 git，需单独备份**） |
| 业务设置（录制、选段、Shorts、封面、AI、邮件等） | 数据库 `settings` 表，网页上修改；默认值见 `backend/app/settings_store.py` 的 `DEFAULTS` |
| 敏感值（AI 密钥、SMTP 密码、OAuth 客户端/令牌、抖音 Cookie） | 数据库内加密存储，网页上填写，接口只返回"已设置" |
| 香港 Caddy | `deploy/Caddyfile` |
| 美国 Caddy | `/root/relay/Caddyfile.us`（源 `relay/panel/Caddyfile`） |
| 美国面板数据（链接、可选的上游密钥、管理密码） | `/root/relay-panel/data/`；初始管理密码文件 `/root/relay-panel/data/initial_password.txt`（只让用户自己 `cat`，Claude 不读不转述） |
| 美国 TLS 证书 | `/root/.acme.sh/m.yaml.uk_ecc/` |

## 7. 当前问题与复现

### 7.1 【已修复，未部署】任务 #15 素材映射失败（2026-10-29 02:11 报错邮件）

- **现象**：邮件"[ASMR系统][错误] 任务失败 - 任务 #15: 素材映射连续失败 3 次：piece 1 not fully covered by recordings (135428000 of 135517556 us)"；任务 #15 停在 PLANNED / BLOCKED；异常中心 `job_failed` 告警未解决，每 6 小时提醒一次。
- **原因**：录像每 15 分钟一个文件，相邻文件之间有约 0.1 秒空隙。选段（`jobs/material.py::_run_coverage`）把 ≤0.3 秒的空隙视为连续；但 `media/render.py::plan_parts` 的校验只在"跨多个文件"时才放宽。piece 1 恰好结束在空隙里，只覆盖一个文件，差 0.09 秒就被拒绝。
- **修复**：`plan_parts` 改为逐个检查每个空隙（中间或两端），每个空隙 ≤0.4 秒即放行，真正缺几秒仍拒绝。新增测试 `tests/test_media.py::test_plan_parts_piece_ending_inside_seam_hole`。全部 70 个测试通过。
- **复现（单元级）**：两个文件 `[0, 900.6s]`、`[900.7s, 1801.0s]`，piece `[765.172s, 900.689556s]` → 旧代码抛 FFmpegError，新代码映射到文件 1。
- **待办**：
  1. 部署到香港 VPS（用户可粘贴一行补丁命令，或整包升级）；
  2. 面板里重试任务 #15（`POST /api/v1/jobs/15/retry`，会清零 `map_failures`）；
  3. 确认它进入 RENDERING 后，在异常中心标记该告警已解决。

### 7.2 任务 #12（不是故障）

长视频 #12 停在 UPLOADING，`next_run_at` 为 2026-10-29T16:05Z（北京时间 10-30 00:05）。原因是"每频道每天 1 条长视频"上限（当天已发布 #11），属于预期行为。

### 7.3 YouTube API 未审核

Google Cloud 项目未通过 YouTube API 合规审核，API 上传的视频会被 YouTube 锁定为私享。"自动公开"的代码已经写好，但要等审核通过才能真正公开。需要用户提交 https://support.google.com/youtube/contact/yt_api_form。#8–#10 状态 READY_PRIVATE 即与此有关。

v2.13.5 起，`handle_processing` 不再只读一次就判断视频被锁成私享：设为公开后如果还读不到 public，就在 `remote_status.public_requested` 里计数，每 60 s 再核对一次，共 `PUBLIC_CONFIRM_CHECKS=4` 次，之后才走 `_lock_private`。起因是 1.ylove.cc 任务 #1：刚设为公开时 videos.list 还返回 private，被误标成 READY_PRIVATE，其实已经公开。

### 7.3.1 视频在 YouTube 上被删除（v2.13.5）

PROCESSING 阶段查不到视频时的处理：
- **之前读到过**（`remote_status.status` 有值）：再看一次，仍查不到就以 `Blocked("video_deleted")` 停下。计数存在 `remote_status.missing`。
- **从未读到过**：照旧按 `video_not_found` 重试 5 次。
- **`uploadStatus=deleted`**：也算 `video_deleted`。

`POST /api/v1/jobs/{id}/reupload`（任务页“重新上传”按钮）的规则：
- 只接受 stage=PROCESSING、hold 为 BLOCKED/FAILED/RETRY_WAIT、error_code 为 `video_deleted`/`video_not_found` 的任务。
- 先调 videos.list 核对，YouTube 还能查到就返回 409 `still_exists`。
- 确认查不到后，清空 publication 的 video_id 和上传会话，把旧 ID 记进 `remote_status.previous_deleted_video_id`，任务回到 UPLOADING，用原 `final.mp4` 重传。

**长视频上传资格预检（v2.13.6）**：两次线上事故（1.ylove.cc、4.flysub.org）都是同一原因——频道未手机验证，60 分钟长视频上传成功（uploadStatus=uploaded），约 90 秒后被 YouTube 移除，同时封面报“权限不足”。现在 `handle_uploading` 每次新建上传会话前调用 `_check_long_uploads`：
- `qc.duration_us` 超过 15 分钟时，读 `channels.list part=status` 的 `longUploadsStatus`（消耗 1 配额）。
- 值为 `eligible`/`disallowed` → `Blocked("long_uploads_disallowed")`。
- 值为 `allowed`、未知或读取出错（auth 错误除外）→ 照常上传。

video_deleted 时，任务页隐藏“立即重试”，只保留“重新上传”。从 v2.13.7 起，后端 `POST /jobs/{id}/retry` 不带 from_stage 时，如果 stage 是 PROCESSING、error_code 是 video_deleted，会直接走 `reupload()`；YouTube 返回 `still_exists` 时回落到普通重试。改动原因：4.flysub.org 的用户更新后还开着旧页面，一直点“立即重试”，但旧逻辑只会重新核对，永远不会成功。

**分辨率中途变化（v2.13.8）**：4.flysub.org 任务 #3 的同一个直播源，前几场录像是 1088×1920，后一场是 544×960。以前 `_load_render_inputs` 只按 `parts[0]` 算一个 layout，判断分辨率变化的分支只有一个 `pass`，所以裁剪框超出画面，ffmpeg 报 crop “Invalid too big”。现在：
- 按 `(src_w, src_h)` 分别 `resolve_layout`（`migrate_crop` 会把模板的裁剪等比例缩放到对应尺寸），每个 part 用自己尺寸的 layout。
- 封面截帧时，`collect_frames` 的 `crop` 参数可以传函数，按 part 取对应的裁剪。
- 测试：`test_media.py::test_render_part_after_resolution_switch`。

**直播画面比例变化（v2.14.3）**：5.ylove.cc 的 Shorts 任务 #27–29，模板按 1920×1088 制作，主播推流改成 1440×1088，`migrate_crop` 因比例不同抛 LayoutError，任务 BLOCKED（layout）。
- `migrate_crop(..., adapt=True)`：保持裁剪框的宽高比；缩放系数取 `min(src_h/tpl_h, src_w/crop.w, src_h/crop.h)`；中心点按比例映射后夹回画面内。
- `resolve_layout` 改为先按视频框在画布内的可见部分裁剪（模板坐标），再迁移到新尺寸。比例相同时与以前完全一致（线性运算可交换）；比例不同时只需要让真正显示的部分放进新画面，放大型 Shorts 模板（整幅 1920×1088、视频框宽于画布）在 1440×1088 上得到与原来相同的 1090×1088 方块。
- 只有直播录像用 `adapt`（`_load_render_inputs` 中 `job.kind != "upload"`，且直播源不是本地素材库）。素材库视频、模板编辑器和发布前检查仍然严格，前端 `geometry.js` 未改。
- 测试：`test_core.py::test_migrate_crop_aspect_change_adapts_for_live`、`test_core.py::test_zoomed_shorts_template_on_narrower_live_picture`。

**FFmpeg 内部重连导致录像丢失（v2.15.1）**：4.flysub.org 2026-12-31（北京时间）会话 37 录了约 97 分钟只得到 36 分钟录像，`ffmpeg.log` 有 29 万行 `invalid dropping`；会话 36 被切成 1066 个文件（1036 个不足 30 秒）。会话 37 中每次错乱都紧跟在 `Will reconnect at` 之后：`-reconnect` 让新连接的 FLV 接到同一个解复用器里，时间戳基准变了（大于 30 小时被丢弃，小于则每个关键帧切一段）。
- `RecordingProcess.build_args`：`.flv` 不再加 `-reconnect`，断开即退出，由 recorder 开新 run（`gap_before`）；HLS 仍保留重连。
- `Recorder.tick`：已录到内容后断线（`DROPPED`），跑满 30 秒的 5 秒后重开并清空 `fail_times`，不足 30 秒的退避上限 20 秒。
- 告警：`worker.analyze_one` 单个文件检测失败只隔离；同一直播源最近 3 个都失败才 `job_failed:source`，之后任一文件成功即解除（以前没有任何地方解除它）。
- 测试：`test_recorder.py::test_flv_connection_loss_ends_the_run`、`test_dropped_connection_is_resumed_quickly`、`test_vad_alert.py`。

**哔哩哔哩 / 虎牙直播源（v2.15.0）**：`live_sources.platform` 取 douyin / bilibili / huya（没有新迁移），适配器 `bilibili_web`、`huya_web` 在 `backend/app/recorder/`，公共 HTTP 函数在 `web.py`。接口用法移植自 streamget（MIT，版权声明在 `huya.py` 文件头，不要删），没有增加依赖包。
- 平台识别：`base.detect_platform(链接)`，`/sources/resolve` 按链接自动换适配器并返回 `platform`、`adapter`；纯数字房间号按所选平台解析。直播源建好后不能换平台。新增短链域名要同时改 `base.PLATFORM_HOSTS` 和适配器的 `HOSTS`（v2.15.2 加了虎牙的 `hy.fan`）；不认识的链接会落到默认的抖音适配器，返回 `adapter_not_found`。
- Cookie：`cookies.candidates` 对非抖音平台只返回“专用 Cookie → 匿名（空字符串）”，抖音登录和 ttwid 绝不发给别的平台。
- 虎牙：`mp.huya.com/cache.php?m=Live&do=profileRoom` 返回的拉流地址直接用会 403，必须用 `huya.sign` 重新签名；保留原 `wsTime`（约 1 天有效），FFmpeg 断线可以重连。单条线路偶尔 403，`_pick` 先探测再选线路，探测和录制各用一份新签名。
- B 站：`getRoomPlayInfo` 只取 H.264，顺序 FLV → fmp4(HLS) → ts。部分节点的 FLV 只有声音（文件头第 5 字节最低位为 0，实测 6 个房间中 2 个），`_pick` 录制前检查文件头，没有画面就换 HLS；匿名最高 qn=250（1280×720）。带 Cookie 却拿不到更高画质时查 `nav`，确认未登录就按 auth 失败处理，自动回退匿名。`live_status=2` 是轮播，按未开播处理。-352/-412 是风控，按网络错误退避。
- 测试：`test_platforms.py`。

**拉流节点连不上（v2.14.7）**：8.ylove.cc 2026-12-29 新直播源前 6 次录制都是 `Connection to tcp://pull-x4-q5.douyincdn.com:80 failed: Connection timed out`；同一域名轮换解析到 118.26.59.228/229/234（时通时不通）和 154.94.104.4（正常），三个公共 DNS 结果相同，不是 DNS 问题。`_record_failure` 对这类失败把退避上限从 300 秒降到 60 秒（`CONNECT_RETRY_MAX_S`）；录制跑满 120 秒即解除 `record_failing`（`Active.confirmed`），不再等录制结束。测试：`test_recorder.py::test_unreachable_stream_node_is_retried_soon`。

**已解除绑定的频道不再显示（v2.14.7）**：`DELETE /channels/{id}` 对有任务的频道只清空令牌并停用（任务外键需要它）。`GET /channels` 和 `/uploads` 概览现在只列出 `tokens_enc` 不为空的频道（视频上传里已选定的频道例外）；授权失效（AUTH_REQUIRED）的频道仍有令牌，照常显示。OAuth 回调遇到令牌为空的旧频道时会重新启用。测试：`test_public.py::test_unbound_channel_is_hidden_until_bound_again`。

**换频道后不再制作长视频、磁盘占满（v2.14.6）**：2.yaml.uk 2026-12-17 起没有新的长视频任务，12-26 磁盘只剩 9.8 GB。
- 长视频：`scheduler.create_jobs` 按直播源统计未完成任务，旧频道（停用/未授权）上的 #90、#102 和 #133、#138 各占满 `max_pending_jobs=2`。现在只统计 `channel_id == src.channel_id` 的任务；WAITING_MATERIAL 的长视频任务改到直播源当前的频道（1.ylove.cc #44 就是停在旧频道还用掉了新素材）。已做好的任务不自动换频道，避免内容发错地方。
- 磁盘：`upgrade.sh` 每次都留下一个无标签镜像，2.yaml.uk 积累了 37 个。现在升级成功后按 Entrypoint + WorkingDir 识别并删除本面板的无标签镜像，保留 current / previous。
- 清理：`cleanup.run` 用 `final.mp4` 的修改时间判断 `intermediate_hours`，不再用 `job.updated_at`（等待上传的任务每 10 分钟更新一次，永远不会过期）。
- 测试：`test_scheduler_channels.py`。

**下播时误报“录制持续失败”（v2.14.5）**：6.ylove.cc 2026-12-21 02:04（北京时间）一场 4 小时的直播结束后，抖音约 7 分钟内仍返回在播和一个已失效的拉流地址（ffmpeg：Server returned 404 Not Found），连续启动失败触发 `record_failing`；之后直播源变成 OFFLINE，不再启动录制，而告警只在“一次录制跑满 120 秒”时才解除，所以一直挂着、每 6 小时提醒。
- `Recorder.ended_at`：一次 ≥120 秒的录制自己结束（不是我们要求停止）时记下时间；`END_GRACE_S`（900 秒）内的启动失败只退避重试，不告警。
- `Recorder.alerted` + `_resolve_offline_alerts`：本进程发过告警的直播源，变成 OFFLINE 或停用后自动 `resolve_alert`（会发“已恢复”邮件）；`start()` 发现直播间未开播时也会解除。
- 测试：`test_recorder.py::test_broadcast_end_404s_raise_no_lasting_alert`（不需要数据库）。

**讲话检测卡死（v2.14.2）**：3.flysub.org 的 worker-media 线程在 `vad.analyze_file` 里卡了 3 天 17 小时（ffmpeg 解码 `src_3/sess_61/.../seg_00026.ts`），其后 87 个录像一直是 `closed`，所有任务停在 WAITING_MATERIAL。心跳在别的地方更新，所以服务看起来正常。
- 原因：ffmpeg 的 stderr 用的是 PIPE，只在结束后才读。损坏文件让 ffmpeg 持续输出解码错误，管道缓冲区（约 64 KB）写满后 ffmpeg 阻塞，Python 这边阻塞在读 stdout，形成死锁。
- 现在：stderr 写到 `tempfile.TemporaryFile()`，最多读回 256 KB；另开一个看门狗线程，`STALL_S`（600 秒）内 stdout 没有新数据就 `killpg` 杀掉整个进程组（ffmpeg 用 `start_new_session=True` 启动），抛出 “decode stalled”。按原有逻辑重试 3 次后，该文件标为 `vad_status=failed` 隔离。
- 测试：`test_media.py::test_vad_survives_flood_of_decode_errors`、`test_media.py::test_vad_stops_a_stalled_decoder`（用假 ffmpeg 脚本模拟）。
- `run_ffmpeg` 本来就用线程排空 stderr，不受影响；录制进程的 stderr 写到文件，也不受影响。

**同一个录像文件内分辨率变化（v2.14.1）**：2.yaml.uk 任务 #102 片段 5，`seg_00007.ts` 探测为 1088×1920，播到一半推流降到 720×1270。v2.13.8 只处理了“不同文件分辨率不同”的情况；文件内变化时 ffmpeg 会用新尺寸重建滤镜，按探测尺寸算的 crop 就超出画面，同样报 “Invalid too big”。
- 现在 `build_part_args` 在 crop 前先 `scale={src_w}:{src_h}`，把每一帧拉回探测尺寸。尺寸不变时 scale 直接透传，不增加开销；变化的部分按比例缩放（宽高比相同的降码率切换基本看不出差别）。
- 测试：`test_media.py::test_render_part_with_resolution_switch_inside_file`（把两段不同尺寸的 TS 首尾拼接来模拟）。

**模板编辑器预览帧（v2.13.6）**：
- `/sources/{id}/latest-frame` 和 `/uploads/{id}/frame` 接受 `?at_s=`，位置由 `files.pick_frame_at` 计算并限制在文件内。
- 响应头新增 `X-Duration-S` 和 `X-At-S`。
- 编辑器滑块选中的秒数同时作为 preview-frame / preview-clip 的 `at_s`。preview-frame 只需 1 秒，可以选到接近结尾的帧。

**AI 封面重试（v2.13.9）**，代码在 `handlers._gen_thumbnail`：
- 截帧数取 `max(thumbnail.frames, 2 × ai_image.frame_attempts)`（多截一些备用，因为解码失败或全黑的帧会被丢弃），用 `frames.rank_frames` 排序：先按是否通过亮度/清晰度检查，再按清晰度从高到低。
- 主提示词依次在第 1…N 帧上各试一次，N = `frame_attempts`，默认 5，取值 1–10。
- 都失败时，用 `ai_image.fallback_prompt` 在最佳帧上最多试 `max_retries` 次，输入同样是截图加参考图。提示词为空时跳过这一步，最后都不行才用 `fallback_cover`。
- AIError 的 kind 为 auth/quota/config，或当天预算用完（`_StopAI`）时，立即停止，不再换帧。
- 生成结果写进 `thumbnail.json`：`method` 取 ai / ai_fallback_prompt / fallback，`ai_tries` 记录每次尝试的提示词类别、帧时间和错误。
- `fallback_prompt` 和 `prompt` 用同一套变量白名单校验。
- 测试：`test_pipeline.py::test_cover_retries_new_frames_then_fallback_prompt`。

**每日录制上限与素材保留（v2.14.0）**
- `pipeline.record_daily_max_minutes`：每个直播源每天（`TIMEZONE` 的自然日）最多录多少分钟，默认 180，0 表示不限，取值 0–1440。仪表盘“录制设置”可改。
- 计算方法：`recorder.recorded_today_us` 汇总当天 `closed_at` 的直播录制分段（`is_upload` 会话不算），加上正在录的这一段里还没登记的部分（`run_us - last_end_us`）。
- 录满后停止录制，直播源回到 LIVE，会话保持 active（不标 capped），所以次日同一场直播继续录。每个 tick 都重新判断，调高上限立即生效。
- 和 `record_max_minutes`（单场上限）互相独立，先到哪个就按哪个停。
- 保留策略新增 `retention.published_source_days`，默认 3：素材所属任务已上传到 YouTube（stage 为 PROCESSING / SCHEDULED / PUBLISHED / READY_PRIVATE），且分段录制结束已超过这么多天，就删除原片，不管任务是否还在等公开或处于 hold。还没上传的任务用到的素材照旧保留。
- 默认值调整：`unconsumed_days` 7→3，`final_days` 7→3。已在系统设置里保存过保留策略的面板保持原值，需要手动改。
- 测试：`test_douyin.py::test_daily_record_limit`、`test_douyin.py::test_published_sources_kept_at_most_three_days`。

### 7.4 其他已知限制

- 抖音、哔哩哔哩、虎牙的网页接口可能变化，备用方案是 `plugins/` 外部解析脚本。
- VAD 无法 100% 区分耳语和口腔音，阈值需要按直播源校准。
- `README.md` 部分内容早于 v2.x：测试数写"43 个"，中转写的是旧的 80/443 方案。以本文件为准。

## 8. 已完成功能与验证状态

图例：✅ 线上实际跑通（有任务或现象为证）　🧪 自动化测试通过，但线上未专门核对　⚠️ 已写好、已部署，未验证

| 功能 | 状态 | 依据 |
| --- | --- | --- |
| 匿名录制、分段、VAD、选段、合成、质检 | ✅ | 长视频 #10、#11 已生成并上传 |
| 长视频上传 YouTube（断点续传） | ✅ | #11 PUBLISHED |
| Shorts 每日自动截取、竖屏合成、上传、按时段定时 | ✅ | #13、#14 于 10-29 PUBLISHED |
| 素材不足按实际长度发布（short_after_end） | ✅ | #11 以约 37 分钟成片发布 |
| 每频道每日长视频上限 | ✅ | #12 正在等次日 00:05 |
| 错误邮件 / 异常中心 / 6 小时提醒 | ✅ | 收到 #15 的报错和提醒邮件 |
| 服务心跳线程（长渲染不再误报"服务停止"） | ✅ | 修复后未再误报 |
| 远程浏览器 `/browser/` | 已移除（v2.12.0） | 授权改在用户自己的浏览器里完成 |
| 美国中转面板 + 中转链接 + 证书 + 每周重启 cron | ✅ | 面板可访问，香港端 AI 调用经中转 |
| AI 标题（无内容标签时跳过 AI，用本地模板） | ✅ | 按设计 |
| 封面只保留 "ASMR"（text_mode=fixed） | 🧪 | 设置已改；建议核对最新一期封面 |
| 发布后自动公开 | ⚠️ | 受 §7.3 限制，审核前无法真正公开 |
| 录制模式 window / always、录制时长上限 | 🧪 | test_recorder；时长上限曾线上触发过（修过 AttributeError） |
| 直播源软删除 / 模板删除 | 🧪 | test_api |
| 背景音乐循环与裁剪、片尾 | 🧪 | test_media（mix_bgm、片尾）；建议核对 Shorts 成片末尾是否带片尾 |
| 竖屏模板编辑器、裁剪放大（ZoomCrop）、越界夹紧 | 🧪 | test_frontend_geometry、ui_smoke；用户已在编辑器中使用 |
| AI 切换 API（先测后存，三种预设） | 🧪 | test_api |
| 素材映射空隙容差（§7.1） | 🧪 | 新测试通过，**未部署** |

## 9. 未完成 / 待办

1. **部署 §7.1 修复，重试任务 #15，解决告警。**（最优先）
2. 用户提交 YouTube API 审核表（Claude 可以帮忙起草表单内容）。
3. 核对最新一期封面只有 "ASMR"，Shorts 末尾带片尾。
4. 更新 `README.md` 中过时的部分（测试数量、美国中转方案）。
5. 可选：给 Claude 配一个 SSH 密钥登录方式（用户自己把公钥加进 `authorized_keys`），减少用户手动粘贴部署命令。

## 10. 建议接手后先做

1. 读本文件 → 看 `backend/app/jobs/handlers.py` 和 `backend/app/media/render.py`，了解流水线。
2. 跑一遍测试（§6.1），确认环境可用。
3. 协助用户部署 §7.1 补丁（或整包升级），然后在面板重试任务 #15、观察到 RENDERING / QC，再解决告警。
4. 访问线上面板时用浏览器面板打开 `https://2.yaml.uk:8443`（用户已登录的会话），用 `fetch('/api/v1/...')` 读取任务、告警、通知等状态。

## 11. 敏感信息清单（只写位置与用途）

| 内容 | 位置 | 用途 |
| --- | --- | --- |
| 面板管理员密码 | 数据库（哈希） | 登录 `2.yaml.uk:8443` |
| 数据库密码 | 香港 `.env` 的 `POSTGRES_PASSWORD` | compose 内部连接 |
| 主加密密钥 | 香港 `secrets/master_key` | 解密库里的所有敏感值 |
| AI 文字/图片 API 密钥 | 香港数据库（加密），可选存一份在美国中转链接里 | 调用 AI |
| YouTube OAuth 客户端与刷新令牌 | 香港数据库（加密） | 上传与发布 |
| SMTP 账号密码 | 香港数据库（加密） | 发邮件 |
| 抖音 Cookie（当前不用，匿名录制） | 香港数据库（加密） | 可选登录录制 |
| 中转面板管理密码 | 美国 `/root/relay-panel/data/` | 登录中转面板 |
| 两台 VPS 的 SSH 密码 | 用户自己保管（FinalShell 已保存会话） | 运维登录，由用户本人登录 |

## 12. v2.3.0 新增（2026-10-29）

**状态**：v2.3.0 已提交（本地仓库 `D:\claude\douyinfabusmr-autopub`，分支 `main`）并发布到两个安装源；**香港 VPS 仍是 v2.2**（+ 黑屏修复 2b3118e），升级见下。

### 12.1 更新源（v2.14.4 起两个，按顺序尝试）
| 地址 | 服务器 | 目录 | 说明 |
| --- | --- | --- | --- |
| `https://1.ylove.cc/asmr/`（主） | 64.83.19.162（Ubuntu 24.04，nginx，SSH 端口 2222） | `/var/www/asmr-mirror` | `mirror/setup-mirror.sh` 配置：独立 nginx 站点 `/etc/nginx/sites-available/asmr-mirror`（只响应 1.ylove.cc）；证书 `/etc/letsencrypt/live/1.ylove.cc`（certbot webroot，certbot.timer 自动续期，续期后重载 nginx） |
| `https://github.com/rainbowgag/asmr/releases/latest/download`（备用） | GitHub Releases | 每个版本一个 Release（tag `v<版本>`），附件与 1.ylove.cc 相同 | `releases/latest/download/<文件>` 跳转到最新 Release 的同名附件，所以 `<源>/latest.json`、`<源>/<安装包>` 的格式不变。`tools/publish_github.sh` 发布 |

- 默认列表写在三处，改动时要一起改：`backend/app/config.py` 的 `DEFAULT_MIRRORS`、`deploy/updater.sh`、`deploy/bootstrap.sh`。`.env` 的 `UPDATE_MIRRORS`（逗号分隔）可覆盖；`deploy/upgrade.sh` 会删掉只写了 `https://1.ylove.cc/asmr` 的旧覆盖值，让面板用上 GitHub。

- 同一台机器上的 auti.win 站点（ops-manual-site）不是本系统的。v2.13.2 曾短暂用 `https://auti.win/asmr/` 作更新源，但 auti.win 还有一条指向 154.9.240.96 的 A 记录，约一半请求 404，所以 v2.13.3 改用 1.ylove.cc。auti.win 站点里的 `location ^~ /asmr/`（指向同一目录）**保留**，让已升到 2.13.2 的面板仍能更新到 2.13.3（运气不好时重试一次即可）。

- 一键安装、一键更新（`deploy/updater.sh`、`backend/app/config.py` 的 `DEFAULT_MIRRORS`）先用 1.ylove.cc，失败再用 GitHub。`deploy/upgrade.sh` 会删掉 `.env` 里仍指向旧源的 `UPDATE_MIRRORS`。
- **旧源已停用**：`https://m.yaml.uk:18443/asmr/`（美国 VPS `/root/asmr-mirror`）和 `https://sui.yaml.uk:18443/asmr/`（sui VPS，每 10 分钟从主源同步）。最后发布到旧源的版本是 v2.13.3，作为过渡：已安装的面板从旧源升级到 2.13.3 后改用 1.ylove.cc。旧源停在 2.13.3，以后不再往旧源发布。`mirror/setup-us.sh`、`setup-backup.sh`、`sync-from-primary.sh` 仅作历史参考。

一键安装命令（交互：域名、面板用户名、密码）：
```
bash <(curl -fsSL https://1.ylove.cc/asmr/install.sh)
```

### 12.2 发布新版本
1. 改代码 → 提交 → 改 `backend/app/version.py` 和 `CHANGELOG.md`（`## v<版本>` 段落是更新说明）→ 提交。
2. `bash tools/make_release.sh ../release` → 生成 `D:\claude\douyinfabu
elease\`（本地留存一份）。
3. 把 release 目录内容上传到 64.83.19.162 的暂存目录，`sha256sum -c` 校验后装进 `/var/www/asmr-mirror`（先放包，最后替换 `latest.json` 和 `MANIFEST.sha256`）。
3b. `git push github main`，再 `bash tools/publish_github.sh ../release`（打 tag `v<版本>`、推 tag、用 `gh` 建 Release 并上传附件）。gh 在用户电脑上：`C:\Users\yuanmo\Tools\gh\bin\gh.exe`。
4. 同步更新说明文档：`frontend/docs/guide.html`（使用说明，随版本发布到面板和更新源）、`youtube-oauth.html`，以及本文件、README 中受影响的段落。
5. 各面板“系统设置 → 版本更新”即可看到新版本。

### 12.3 一键更新机制
- 面板 `POST /api/v1/system/update` 写 `run/update-request.json`（项目目录 `run/` 挂载到容器 `/run/asmr`，属主 10001）。
- 宿主机 root cron `/etc/cron.d/asmr-updater` 每分钟运行 `deploy/updater.sh`：从 `UPDATE_MIRRORS`（.env，默认 `https://1.ylove.cc/asmr`，再 GitHub）下载 → SHA-256 校验 → 覆盖代码（保留 .env、secrets、backups、run）→ `deploy/upgrade.sh`。状态与日志：`run/update-status.json`、`run/update.log`。
- `deploy/install-updater.sh` 由 install.sh / upgrade.sh 调用（创建 run/、安装 cron）。

### 12.4 其他
- 本地上传：`backend/app/jobs/uploads.py`、`api/uploads.py`、`frontend/js/pages/uploads.js`；任务 `kind="upload"`，挂在隐藏直播源（platform=upload，不启用、不在列表显示）；整个文件一直被该任务预留，保留策略不会提前删除。
- 通知邮件/Webhook 标题前加 `[PANEL_NAME@域名]`（`.env` 的 `PANEL_NAME` 由安装程序写入用户名；香港机没有设置，显示 `2.yaml.uk`）。
- `python -m app.run set-admin <用户名>`：从 stdin 读密码，创建或重置管理员。
- 测试：76 个（远程容器里跑，`test_douyin.py::test_remote_browser_login_flow` 因测试容器没有浏览器而失败，与改动无关）。
