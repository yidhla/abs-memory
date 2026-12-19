# abs-memory

面向 AI Agent 的本地长期记忆服务：**Markdown + git 存真相**，SQLite（FTS5 + jieba）做检索，可选向量召回兜底，通过 MCP 暴露读写与整理工具。

它不是聊天记录堆，而是一套可人工阅读、可用 git 审计、可随时重建索引的个人知识/记忆仓库。

## 特性

- **一记忆一文件**：每条记忆是一个带 YAML frontmatter 的 `.md`，正文即内容，git 即版本历史。
- **三层记忆**：`profile`（画像/常驻）、`knowledge`（可复用知识）、`history`（事件/过程）。
- **检索**：SQLite FTS5 + jieba 中文切词；可选向量检索（`config.json` 的 `embed` 段配置 OpenAI 兼容 `/v1/embeddings` 服务）。
- **对话溯源**：写入时可带一段当前对话，服务端原样归档并记录 `source_chat`（chat_id / msg_index / 哈希）；`knowledge` 可用 `source_events` 指回支撑事件。
- **MCP 工具面**：`abs-memory` 一套只做记忆的工具，包含检索、读取、编辑、作废/归档、资源挂载、维护、整理报告等。
- **HTTP 写入面（8772）**：`/write` 一次完成对话归档 + 写记忆；`/intake` 收佐证材料；`/assets/upload` 内容寻址收附件。
- **只读 MCP（8773）**：复用同一实现，自动裁掉写工具（edit/asset/admin）。
- **资源库（assets）**：二进制附件按 sha256 内容寻址落盘，通过同名 `.assets.json` 侧车挂到记忆上，md 原文不改。
- **梦境整理（dream.py）**：定时或手动读库、产出改动建议报告（只读，不直接改记忆）；人工审批后再 `apply`。
- **全量可迁移**：数据目录就是 git 仓库，索引从 md 全量重建。

## 架构

```text
        客户端 / Agent
             │  MCP (streamable-http)
             ▼
       :8771  run.py → memface.py
         (FastMCP：search / get / edit / boot / grep / rules /
                   admin / asset / archive_search / dream)
             │
             ▼
        server.py  ← 读配置 / 索引 / 检索 / git 提交
             │
      ┌──────┴────────┐
      ▼               ▼
  data/           index/index.sqlite
  ├─ profile/     (可由 data/ 全量重建)
  ├─ knowledge/
  ├─ history/
  ├─ conversations/
  ├─ assets/
  ├─ ext/
  ├─ _dream/
  ├─ _作废/  _归档/  _未分类/
  └─ .git/
      ▲
      │
   :8772 write_api.py
   POST /write  /intake  /assets/upload  /assets/register

   :8773 run_ro.py   只读 MCP（自动移除 edit/asset/admin）

   dream.py（定时/手动）→ data/_dream/dream-*.md 报告
   人工审批后通过 abs_memory_dream(apply) 写回
```

## 目录结构

```text
.
├── Dockerfile
├── docker-compose.yml
├── entrypoint.sh
├── supervisord.conf
└── memapp/
    ├── server.py        # 数据层：解析 md、SQLite 索引、检索、git、工具核心
    ├── memface.py       # MCP 工具面 + 对话归档写入核心
    ├── write_api.py     # HTTP 写入面（Starlette）
    ├── vec.py           # 可选向量检索（检索与 dream 共用）
    ├── dream.py         # 梦境整理（两层：history / knowledge）
    ├── run.py           # MCP 主入口（8771）
    ├── run_ro.py        # 只读 MCP（8773）
    ├── notelog.py       # 可选记录簿客户端（NOTE_URL；不设则静默关闭）
    ├── config.json      # 默认路径配置（容器内 /data、/index）
    ├── requirements.txt
    └── userdict.txt     # jieba 自定义词（可选，缺失也能运行）
```

## 快速开始

### 1. 准备数据目录和写入令牌

```bash
mkdir -p data index inbox secrets
printf '%s' "$(openssl rand -hex 24)" > secrets/intake_token
chmod 600 secrets/intake_token

git -C data init -b main
git -C data config user.name  "abs-memory"
git -C data config user.email "abs-memory@localhost"
printf '# abs-memory data\n' > data/README.md
git -C data add README.md
git -C data commit -m "init memory data"
```

如要同步到远端，预先在 `data` 里配好 `origin`，并按需在 `config.json` 的 `git_ssh_command` 填 SSH 命令。

### 2. 启动

```bash
docker compose up -d --build
docker logs -f abs-memory
```

容器内由 supervisord 拉起三个进程：

- `run.py` → `:8771` MCP（streamable-http）
- `write_api.py` → `:8772` HTTP 写入面
- `run_ro.py` → `:8773` 只读 MCP（只监听容器内 127.0.0.1）

### 3. 写入一条记忆（示例）

`POST /write` 需要 `chat_id`，以及本次对话的 `messages`（可带 `quote` 指定轮次；不带则锚定最新一轮）。同时传入要写的 `title` / `content`：

```bash
curl -s http://127.0.0.1:8772/write \
  -H 'content-type: application/json' \
  -H "x-intake-token: $(cat secrets/intake_token)" \
  -d '{
    "chat_id": "demo-2026-01-01",
    "chat_title": "demo",
    "messages": [
      {"role": "user", "content": "记一下：偏好用中文回答"},
      {"role": "assistant", "content": "好的"}
    ],
    "title": "偏好：用中文回答",
    "content": "用户偏好用中文回答。",
    "layer": "profile",
    "tags": "偏好,交流"
  }'
```

写入成功返回 `{ok, status, id, path, git, conv, messages, round, doc_sha, raw}`；`title` 重复时返回 409 并提示用 `abs_memory_edit(action=update)` 更新。

### 4. 查询（MCP）

MCP 地址：`http://127.0.0.1:8771/mcp`（streamable-http）。工具名以 `abs_memory_` 开头，最常用：

| 工具 | 作用 |
|---|---|
| `abs_memory_search` | 检索（`mode=auto` 默认，`keyword` / `scene` / `hybrid`） |
| `abs_memory_get` | 按 id 或标题取全文 / 双链 / 溯源 |
| `abs_memory_boot` | 开场上下文：profile 全文 + 最近 10 条历史类记忆 |
| `abs_memory_edit` | 更新 / 校准 tag/type/folder / 改标题（`new_title`）/ 作废 / 归档 / 删除 |
| `abs_memory_grep` | 正则兜底 |
| `abs_memory_admin` | stats / facets / lint / reindex / sync / inbox / 对话归档查询 |
| `abs_memory_asset` | 资源挂载、查看、取路径、校验、回收 |
| `abs_memory_dream` | 梦境报告/台账/进度/审批 apply |
| `abs_memory_archive_search` | 检索 `_archives` 历史档案 |
| `abs_memory_rules` | 读 `data` 内架构判据（如《架构绝对真实》文档） |

## 配置

`memapp/config.json`（可用 `ABS_MEM_CONFIG` 指向其他路径）：

```json
{"data_dir": "/data", "index_path": "/index/index.sqlite", "git_ssh_command": "", "host": "0.0.0.0", "port": 8771,
 "embed": {"url": "http://10.10.10.130:52625/v1/embeddings", "model": "embed-gemma:300m"}}

`embed` 段是向量嵌入配置：`url` 填 OpenAI 兼容的 `/v1/embeddings` 完整地址、`model` 填模型名；不设或为空则关闭向量。梦境（`dream.py` 的 `call_ai`）与 pi 共用同一份模型配置：`/opt/pi-home/.pi/agent/models.json` 的 `providers.gw`（`baseUrl` + `models[0].id`）。
```

环境变量：

| 变量 | 作用 | 默认 |
|---|---|---|
| `ABS_MEM_CONFIG` | 配置文件路径 | `/app/config.json` |
| `ABS_MEM_DATA` | 数据目录（覆盖配置） | 取配置 `data_dir` |
| `ABS_MEM_INDEX` | 索引文件路径（覆盖配置） | 取配置 `index_path` |
| `ABS_MEM_INBOX` | `/intake` 收件目录 | `/opt/mem-mcp/inbox` |
| `ABS_MEM_TOKEN_FILE` | 写入面令牌文件 | `/opt/mem-mcp/intake_token` |
| `ABS_MEM_WRITE_PORT` | 写入面端口 | `8772` |
| `ABS_MEM_RO_PORT` | 只读 MCP 端口 | `8773` |
| `ABS_MEM_VEC` | `0` 强制关闭向量 | `1` |
| `ABS_MEM_VEC_TIMEOUT` | 向量调用超时（秒） | `3` |
| `MEM_ASSET_SRC_TARGET` | 资源 `path` 返回里的目标主机标记 | `local` |
| `MEM_ASSET_SRC_PREFIX` | 资源 `path` 返回的前缀 | 数据目录 |
| `MEM_ASSET_UPLOAD_URL` | 资源上传地址提示 | `http://127.0.0.1:8772/assets/upload` |
| `MEM_ASSET_TOKEN_FILE` | 资源上传令牌文件提示 | `/opt/mem-mcp/intake_token` |
| `AI_API_KEY` | 模型网关密钥（cron 跑梦境时由 `docker exec -e` 注入） | 空 |
| `PI_HOME` / `PI_SCRIPT` | 可选的 pi 代理运行目录 / 脚本 | `/opt/pi-home` / `$PI_HOME/dream.sh` |
| `NOTE_URL` / `NOTE_TOKEN` / `NOTE_SOCK` | 可选记录簿；`NOTE_URL` 为空则记录静默关闭 | 空 / - / `/run/logs-note.sock` |

## 数据格式

每条记忆是一个 md 文件：

```markdown
---
id: h-xxxxxxxxxx
layer: history            # profile / knowledge / history
type: 事件                 # 事件/事实/记录/实体/纪律/决策/踩坑/方法/项目/偏好
title: 事件：示例
tags: [示例, 记忆]
folder: "事件"             # 一级白名单 + 二级自由
source: local
agent: your-agent
status: active            # active / superseded / archived / deleted
observed_at: '2026-01-01'
updated_at: 2026-01-01 12:00
dream_times: 0
source_chat:
  id: demo-2026-01-01
  msg_index: 0
  doc_sha256: xxxxxxxxxxxxxxxx
  messages_sha256: xxxxxxxxxxxxxxxx
  raw: conversations/2026-01/demo-2026-01-01.json
---

正文。
```

- 非 active 状态由 `_relocate` 自动移到 `_作废/` 或 `_归档/`。
- knowledge 条带 `source_events` 指向支撑它的事件 id；检索结果会标出典。
- 写入默认落 `history`；要写 `knowledge` 需带 `source_events`，或属于世界状态（`type=实体` 或 `folder∈{设备,环境事实}`）。
- 对话归档原文一对话两份文件（`<chat_id>.md` 渲染 + `<chat_id>.json` 原件），位于 `conversations/<YYYY-MM>/`。

## HTTP 写入面

所有端点都要求请求头 `x-intake-token` 与 `ABS_MEM_TOKEN_FILE` 内容一致。

- `POST /write`：见上。也支持 `assets`（本轮附件列表）写入 `.assets.json` 侧车。
- `POST /intake`：上传 `multipart/form-data`（字段可 `file`/`probe`/`data`）或裸 body + `x-filename: <id>.md`，存入 `ABS_MEM_INBOX`（`admin inbox` 入库对话归档）。
- `POST /assets/upload`：`multipart/form-data`，多文件；按 sha256 存到 `assets/<sha前2>/<sha>.<ext>`，返回每个文件 sha / path。
- `POST /assets/register`：`{memory_id, assets:[{sha, name, note}]}`，把已入库资源挂到记忆上。

## 梦境整理（可选）

`dream.py` 只读扫描记忆，生成 `data/_dream/dream-history-*.md` / `dream-knowledge-*.md` 报告；写回由 `abs_memory_dream(action="apply", ...)` 经人工审批后执行。

```bash
docker exec abs-memory python /app/dream.py --budget-minutes 10 --limit 12
```

需要 `AI_API_KEY`（cron/调用方注入），模型与网关来自 `/opt/pi-home/.pi/agent/models.json` 的 `providers.gw`；若启用 pi 代理审稿，则同时准备 `PI_HOME/dream.sh`。定时调度（cron 或容器外计划任务）由部署方自行添加，本仓库不内置自动调度。

## 开发与升级

- 代码为纯 Python（Python 3.11），依赖见 `memapp/requirements.txt`。
- 改动先在本地/独立测试容器验证，再更新生产容器。
- 升级流程：拉代码 → 校验语法/回归 → `docker compose build` → 滚动重启 → 调 `abs_memory_admin(action="reindex")` 确认索引与数据一致。
- 不要直接改容器里的 `.py` 文件：容器重建即丢失；改源码后重建镜像。

## 安全与注意

- `data/` 是你的私人记忆与对话归档，**不要**提交到公开仓库；本仓库的 `.gitignore` 已忽略 `data/`、`index/`、`secrets/`。
- 写入面令牌是唯一门禁：请使用随机长串，别放进代码或聊天记录。
- 服务默认对外监听 `8771/8772`，请放在可信内网/网关之后，不要直接暴露公网。
- 本仓库不内置任何云服务密钥；`AI_API_KEY` 由部署方在调用时注入。

## License

MIT
