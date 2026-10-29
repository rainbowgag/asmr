# CLAUDE.md

**接手本项目前，先完整阅读 `HANDOFF.md`**（项目目标、两台 VPS、部署方式、当前问题与待办都在里面）。

要点：
- 主系统部署在香港 VPS（2.yaml.uk，面板 :8443），AI 中转在美国 VPS（m.yaml.uk:18443）。
- 测试：`cd backend && pytest -q`（需要本地 PostgreSQL，见 HANDOFF §6.1）；前端：`node frontend/tests/ui_smoke.mjs`。
- 不要把密码、密钥、Token、Cookie、`.env`、`secrets/` 写进文件或提交到 git；不代用户输入任何凭据。
- 不可逆操作（删除、发布、公开视频）先征得用户同意。
