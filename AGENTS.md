# AGENTS.md · douyinLiveSense / ValuSense

本机多房间抖音直播录音（RoomGuard+Monitor协调，默认上限10，`DLS_MAX_ROOMS`）+ 可选本地普通话转写。界面名 ValuSense，包名/命令为 `douyin-live-sense`。README 是入口页，详细行为在 `docs/`；改行为时同步更新对应文档。

## 入口与工具链

- CLI 入口 `cli.py:main`；Web 入口 `app.py:create_app`，lifespan 里恢复守卫与未完成任务；`static/` 是原生 HTML/CSS/JS，无前端构建步骤，JS 只做 `node --check`。
- Python 3.11（`.python-version`），依赖锁在 `uv.lock`。跑测试/ lint 的最小环境是 `uv sync --locked --group dev`；分析扩展很重，只有需要时才加 `--extra analysis`（macOS ARM64 / Linux x86_64；Linux ARM64 只能录音）。
- FFmpeg 是系统级依赖，不在 pip 里。`monitor.start()` 先检查 `shutil.which(settings.ffmpeg)`，缺失时抛 `NeedsAttention`，接口返回 400。

## 常用命令

```sh
./scripts/setup.sh                     # 装依赖 + 生成 .env + init-auth（初始密码只打印一次）
./scripts/setup.sh --record-only       # 不装分析扩展
./scripts/setup.sh --check             # 只显示平台/安装模式
./scripts/run.sh                       # uv run --no-sync --env-file .env douyin-live-sense
./scripts/run.sh prepare-models [--asr-only]
uv run --no-sync pytest -q tests/test_monitor.py::test_start_idempotence_conflict_and_concurrency
uv run --locked --extra analysis pytest -q   # 完整本地验证（需系统 FFmpeg）
uv run --no-sync ruff check src tests tools
node --check src/douyin_live_sense/static/app.js
bash -n scripts/setup.sh && bash -n scripts/run.sh
```

## 运行配置与数据

- `.env` 被 Git 忽略，由 `uv run --env-file .env` 加载；进程已有的环境变量优先，可用 `DLS_DATA_DIR` / `DLS_PORT` 起隔离实例（截图、验收都这么做）。
- `DLS_MCP` 默认 `false`；设为 `true` 时挂载 `/mcp`（Bearer 为管理员登录密码，须为不含空格的 ASCII）并注册 `/api/download/<token>`，需配合 `DLS_PUBLIC_URL` 生成 6 小时签名下载链接。
- 启动需要 `data/auth.json`（`init-auth` 生成）；同一 `DLS_DATA_DIR` 只能一个实例（InstanceLock）。忘记密码用 `reset-password`，它会重建会话密钥、让旧登录失效。
- 识别方式与切片时长存在 `data/preferences.json`，不是 `.env`；任务运行中修改会被拒绝。
- HF Token 由网页存到 `data/models/hf_token`；模型不随启动下载，revision/SHA256 固定在 `data/models/manifest.json`。
- `data/analysis/**/transcript.*` 由 SQLite 原子重建，不要手改；SQLite 为 WAL，迁移数据前先停服务。

## 测试要点

- `tests/conftest.py` 的 `settings` fixture 用 0.002 秒切片、`min_free_bytes=0`、极短重试；`build_app` 注入 `FakeSource` / `FakeCapture`，不联网。辅助函数：`login()`、`ws_headers()`（WS URL 不带 cookie jar）、`eventually()`（轮询，无事件接口）。
- 只有 `tests/test_integration.py` 用真实 FFmpeg；其余都是模拟。
- `tests/test_mcp.py` 覆盖 `/mcp` Bearer 鉴权与限流、四项 MCP 工具、禁用态路由关闭及签名链接免 Cookie 下载。
- `pytest` 配置为 `asyncio_mode=auto`、function 级事件循环。

## 已知红灯（改文档时不要误判为自己引入）

- CI（`.github/workflows/tests.yml`）不装 FFmpeg，且 Linux 上 `ProcessWorker.execute()` 的 `send()` 未捕获 `ConnectionResetError`：当前 22 failed / 183 passed。这是既有问题，不要靠改测试掩盖。
- `ruff format --check` 目前有 4 个历史未格式化文件：`app.py`、`monitor.py`、`preferences.py`、`tests/test_static.py`。避免顺手全量格式化造成大 diff。
- Starlette/httpx 弃用警告无害。

## 容易踩的实现约束

- 直播解析固定 `streamget==4.0.10`，经 `source.py` 适配（优先 FLV，HLS 兜底）；升级依赖前先核对接口。
- 反代域名的 Host 必须包含端口：Nginx 用 `$http_host`（`$host` 会丢端口导致 403）；HTTPS 反代还要 `DLS_TRUST_PROXY=true` 转发 `X-Forwarded-Proto`，否则登录循环。应用只提供 HTTP，不要直接暴露 8787。
- 本机录音走 `WS /api/local/audio`，与直播间守卫互斥；关闭浏览器标签页即停止，不随服务重启恢复。
