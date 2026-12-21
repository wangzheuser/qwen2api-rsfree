# qwen-browser-relay v2（Playwright 版 qwen 浏览器中继）

背景：`chat.qwen.ai` 对 `POST /api/v2/chat/completions` 有端点级 WAF（纯 HTTP 全被滑块挡，换出口/version/cookie 无效）。
本服务用 **Playwright + headless Chrome 页面内 fetch** 复刻这条链路。

## 文件

- `qwen_browser_relay_v2.py` — 当前线上版（多 Chrome context、qwen 上游兼容端点、会话/任务粘性）
- `qwen_browser_relay.py` — v1（单账号、OpenAI 兼容 `/v1/chat/completions`），历史保留
- `qwen-browser-relay.service` — systemd unit（us：`/etc/systemd/system/qwen-browser-relay.service`）

## 部署（us）

- 代码：`/opt/qwen-browser-relay/qwen_browser_relay_v2.py`
- venv：`/opt/qwen-browser-test/.venv`（playwright 1.66.1）+ 系统 `/usr/bin/google-chrome`（Chrome 156）
- systemd：
  ```bash
  cp qwen-browser-relay.service /etc/systemd/system/
  systemctl daemon-reload && systemctl enable --now qwen-browser-relay
  ```
- env（unit 内）：`RELAY_ACCOUNTS=0,1`（accounts.json 下标）、`RELAY_LISTEN=172.17.0.1:8790`
- 账号：读 `/opt/docker_projects/qwen2api-v2/data/accounts.json`（idx 0/1 的 email / password）
- 代理：Chrome 走 aimili gost `http://127.0.0.1:7898`（认证在 `/opt/gost/services/gost-7898.yaml`）

## 端点

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | ready + contexts |
| GET | `/api/v2/models/` | 模型清单（透传） |
| POST | `/api/v2/chats/new` | 建会话（chat_id → ctx 粘性） |
| POST | `/api/v2/chat/completions?chat_id=` | SSE 透传（chat_id 粘性） |
| DELETE | `/api/v2/chats/{id}` | 删会话 |
| GET | `/api/v2/task/status/{id}` | 视频任务状态（task_id → ctx 粘性） |

## 关键修复（2026-12-21）

- `do_GET`：转发所有 `/api/v2/`（原来只 `/api/v2/models` → `GET /api/v2/task/status/{id}` 404 → 视频任务状态永远 queued）
- `task_ctx`：提交响应里的 task_id（`data.task_id` / `data.messages[].extra.wanx.task_id`）绑定到处理它的 ctx
  （task/status 没有 chat_id，不绑定会轮询到别的账号 → 上游 `Not_Found`）
- `chat_ctx`：chats/new 建出的 chat_id 绑定 ctx（会话粘性）
- 多 context 轮询（2 个 Chrome context = 2 个账号）

## 已知限制

- 每 ctx 1 账号；单 ctx 同一时刻 1 个请求
- 内存：2 个 Chrome ctx 约 1.5GB；3.9GB 机器最多 2~3 个
- `task_ctx` / `chat_ctx` 在内存里，重启丢失（未完成任务查询退化为 ctx 轮询，多试几次可命中）
- 每 ctx 的 access_token 过期前会自动重新 signin
