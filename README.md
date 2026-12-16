# Kaigong Agent

可独立部署的通用 Agent 服务。平台管理 Agent、项目和密钥，通过版本化 API 执行任务。任务、事件、Agent 版本快照和审核记录存入 PostgreSQL。模型与工具按 Agent 配置，目录发现只是其中一种任务。

## 部署

准备 Python 3.11+ 和 PostgreSQL，为服务创建独立库和角色。在发布前初始化数据库，已有第一版数据的库也可执行同一个脚本。

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install .
psql "$KAIGONG_DATABASE_URL" -v ON_ERROR_STOP=1 -f init.sql
```

API 和 worker 分进程运行，使用同一个 PostgreSQL 库。首次登录 `/admin/` 使用管理密钥。

| 进程 | 配置 |
| --- | --- |
| API | `KAIGONG_DATABASE_URL`、`KAIGONG_ADMIN_TOKEN`（至少 32 字符，用 `openssl rand -hex 32` 生成） |
| Worker | `KAIGONG_DATABASE_URL`、`KAIGONG_MODEL`、`KAIGONG_MODEL_KEY` |
| 自定义模型接口 | `KAIGONG_MODEL_API` 设为 `responses` 或 `chat_completions`，`KAIGONG_MODEL_BASE_URL` 为对应端点。默认使用 OpenAI Responses |
| 推理摘要 | 对支持摘要的 Responses 模型设置 `KAIGONG_REASONING_SUMMARY=1`。思考状态、工具进度和正文使用独立事件 |
| 执行时间 | `KAIGONG_RUN_TIMEOUT` 默认 120 秒，范围 5–1800 秒 |

[deploy/nginx.conf](deploy/nginx.conf) 包含 HTTP 跳转 HTTPS、管理登录限速以及 SSE 禁缓冲。替换示例域名并准备 TLS 证书，通过 `nginx -t` 后启用配置。复制 [上游代理片段](deploy/kaigong-upstream.conf) 到 Nginx 配置引用的位置。API 绑定 `127.0.0.1:8090`，只信任来自回环代理的转发头。生产环境使用默认的 Secure Cookie。本地纯 HTTP 开发可显式配置 `KAIGONG_INSECURE_LOCAL_COOKIE=1`。

通过既有 HTTPS 域名的子路径部署时，给 API 配置 `KAIGONG_PUBLIC_PREFIX`，例如 `/agent`。反代应去掉该前缀再转发给 API，并保留流式响应。

[API](deploy/kaigong-api.service) 和 [worker](deploy/kaigong-worker.service) 提供 systemd 运行模板。将各自环境变量写到模板对应的环境文件，限制文件权限。官方 PostgreSQL 数据备份工具可对该独立库备份。

## 管理台

1. 新建 Agent，设置稳定的 ID、提示词、模型、工具和输出格式。任务创建时保存当前版本，编辑 Agent 不影响已排队任务。
2. 创建项目，为它授权可用的 Agent，配置 24 小时任务上限，再创建项目密钥。可同时发多把密钥用于平滑轮换。完整密钥只展示一次。
3. 在管理台手动运行或按 API 提交任务。管理台可以查看最近任务、结果、使用量和管理操作。外部密钥只能访问本项目任务和对应授权的 Agent。

### 管理台模型与任务诊断

API 进程可配置以下非敏感环境变量。Worker 仍独立持有模型密钥。

- `KAIGONG_MODEL` 用于展示默认模型 ID，设成与 Worker 一致的值。
- `KAIGONG_ADMIN_MODELS` 是模型下拉菜单的候选 ID，以英文逗号分隔。管理员也可填写自定义模型 ID。选项没有实时额度信息，额度与停用策略由供应商控制。
- `KAIGONG_QUOTA_URL` 可填百炼免费额度页面的 HTTPS 地址。使用其他服务商时留空。

管理台按北京时间展示任务。模型请求失败时只保留状态码和经过筛选的原因，不记录原始响应。目录输出须为最多 12 项的 JSON 数组，并满足来源读取和目录查重条件。逐条核验后，合格项按原规则去重进入待审队列，驳回原因显示在任务详情。返回空数组且成功读取过来源时为零候选，非空数组全部被驳回时任务失败。

在安装项目依赖后运行 `python -m unittest discover -s tests -v`。

## 对外 API 和 SSE

部署后的 `/docs` 提供 OpenAPI。API 密钥用 Bearer 请求头，调用方服务端保管。URL 路径中的 `agent_id` 决定这次运行使用哪个 Agent，凭证决定调用者可以访问哪些 Agent。

```bash
curl -fsS "$KAIGONG_URL/api/v1/agents/aigc-discovery/runs" \
  -H "Authorization: Bearer $KAIGONG_PROJECT_KEY" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: aigc-run-001' \
  -d '{"input":"核实最近 7 天发布的创作工具，生成待审候选"}'
```

创建返回 `202`、`id`、`agent_id`、版本、`status_url` 和 `events_url`。同项目用相同的幂等键提交相同任务会返回同一 ID，改用另一输入或 Agent 返回 `409`。未授权的 Agent 和其他项目的任务返回 `404`，项目任务超过配额返回 `429`。

```bash
curl -fsSN "$KAIGONG_URL/api/v1/runs/$RUN_ID/events" \
  -H "Authorization: Bearer $KAIGONG_PROJECT_KEY" \
  -H 'Last-Event-ID: 0'
```

事件有 `status`、`progress`、`tool_started`、`tool_finished`、`text_delta`、可选的 `reasoning_summary_delta` 和目录任务的 `findings`。重连传最后成功收到的事件 ID。收到 `completed` 或 `failed` 后关闭连接，结果可单独查询。浏览器通过调用方应用的同源接口订阅。worker 意外停机的任务会在租约到期后标记失败，重试新的任务可用新的幂等键。

## 开物录 AIGC 发现

- 在管理台创建 `aigc-discovery`，提示词可用 [discovery-instructions.md](discovery-instructions.md)，工具选择 `list_launch_sources`、`read_official_page`、`search_launches`、`lookup_catalog`，输出选择「目录候选 JSON」。建议回合上限从 18 开始。
- Worker 配置 `KAIGONG_DISCOVERY_CONFIG` 指向 [discovery.example.toml](discovery.example.toml) 的本地副本，维护分类和允许读取的官网域名。设置 `KAIGONG_CATALOG_ORIGIN=https://kaiwulu.com` 接公开搜索做查重。配置 `KAIGONG_BRAVE_SEARCH_KEY` 后可搜索更广的发布线索，已配置的官方来源也可独立使用。产品入口和证据页都需实际读到。候选按项目、产品、发布类型和日期去重。
- 开物录 Go 服务配置 `KAIGONG_ORIGIN`、`KAIGONG_PROJECT_KEY`、`KAIGONG_AGENT_ID=aigc-discovery`，后台「Agent 发现」支持手动提交、SSE 状态、查看官方出处和审核发布。旧条目的更新会校验管理员看到的旧介绍版本。发布中断可按同一份审批内容恢复。
- 定时运行用 [discovery timer](deploy/kaigong-discovery.timer) 和 [对应 service](deploy/kaigong-discovery.service)，默认北京时间每天 09:00。对应环境文件需要 `KAIGONG_URL`、`KAIGONG_PROJECT_KEY`、`KAIGONG_SCHEDULE_AGENT_ID=aigc-discovery`、`KAIGONG_SCHEDULE_INPUT_FILE`（指向 [任务示例](deploy/discovery-task.txt) 的绝对路径）。定时任务走同一个项目 API，同一天的重复触发复用任务 ID。
