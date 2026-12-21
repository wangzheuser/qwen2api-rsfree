# qwen2api-v2 部署记录（草案，部署时复制到 /opt/docker_projects/qwen2api-v2/DEPLOYMENT.md）

- 项目目录：`/opt/docker_projects/qwen2api-v2/`
- Compose 项目名：`qwen2api-v2`；Compose 文件 `docker-compose.yml`；env 文件 `.env.compose`
- 镜像：`qwen2api-rsfree:fork-v0.0.119-1`（自建：rsfree/qwen2api `v0.0.119` + `patches/fork-v0.0.119.patch`）
  - 上游 commit：`5974ef044e951d3ec7fcb65fc480c77bd5c89c67`
  - 构建入口：`bash scripts/build-fork.sh`（clone → `git apply --check` → apply → `docker build`）
- 监听：容器内 `:8400`；宿主机绑定 `172.17.0.1:17865`（回环以外的 docker 网桥，不进公网）
- 共享入口：nginx-proxy → `host.docker.internal:17861`（qwen2api-router）→ `host.docker.internal:17865`
- 数据：`/opt/docker_projects/qwen2api-v2/data`（属主 `10001:10001`，权限 700）挂到 `/app/data`
  - `config.json`（0600）：api_keys / model_aliases / panel.key / upstream.proxy / bootstrap
  - `accounts.json`（0600）：面板托管账号清单，存在即完全接管 config 的 accounts
  - `state.json`、`apikeys.json`：运行时生成
  - `.env.compose`（0600）：`QWEN2API_PROXY_PASSWORD`（resin 代理密码）

## 四类入口

| 类型 | 命令 |
|---|---|
| 配置检查 | `bash scripts/deploy.sh config -q`；`python3 -c "import json;json.load(open('data/config.json'))"` |
| 状态查询 | `bash scripts/deploy.sh ps`；`docker logs --tail 100 qwen2api-v2`；`curl -s http://172.17.0.1:17865/healthz`；`curl -s http://172.17.0.1:17865/readyz`；`curl -s -H "Authorization: Bearer <key>" http://172.17.0.1:17865/stats` |
| 版本发布 | `bash scripts/build-fork.sh <new-tag>` → 改 `docker-compose.yml` 的 image → `bash scripts/deploy.sh up -d` |
| 回滚 | 旧 `qwen2api-green` 已于 2026-12-21 清理；回滚改为镜像版本回退：改 `docker-compose.yml` 的 image → `bash scripts/deploy.sh up -d` |

## 已知例外 / 待办

- 镜像为本地自建（非 registry 固定 digest）：发布时记录 `docker image inspect` 的 Id；后续如需可推到私有 registry 固定 digest。
- `bootstrap` 限速为迁移期配置（`max_signin: 200`、`signin_per_min: 12`、`adopt_all: true`）；
  全池 refresh_token 补完后可把 `adopt_all` 改回 `false`（或保持，观察上游压力）。
- 面板 `/panel/` 当前经 nginx `location /` 可达公网；已配独立 `panel.key`，是否在 nginx 屏蔽待定。
- 旧 `qwen2api` 项目（蓝绿/路由脚本、DEPLOYMENT.md）保留，标注「已由 qwen2api-v2 替代」。

## 2026-12-21 试点记录（未切换，已停）

- 已完成：fork 镜像构建（`qwen2api-rsfree:fork-v0.0.119-1`，image id `sha256:bc60fb6914dec410c6264ddf5dbe9cdf9cc2e8cd9df937f1e8d4a0da1090a1a4`）；
  `data/config.json`、`.env.compose` 生成；3369 账号转换到 `data/accounts.full.json`；5 账号试点（`data/accounts.pilot.json`）。
- 试点结果：
  - 5 个账号 signin 成功（auth 域）；`/healthz`、`/readyz` 200；
  - `/v1/models` 200（线上 10 个文本模型 + `qwen-image-3.0` + `happyhorse11`）；
  - `/v1/chat/completions` 全部 429：`上游返回 WAF 挑战页（凭据/出口问题）`（账号随即软冷却 → 503）。
- 排查结论：
  - 上游前端版本 0.3.26 → **0.3.67**（`config.upstream.version` 已改 0.3.67，仍被挑战）；
  - 64 个 resin 出口首页探测：仅 9 个返回真首页（255073B），其余 55 个返回 WAF 挑战页（8233B）；
  - 5 个账号改到干净出口（name 前缀换 uuid）后仍被挑战；
  - 手工复现：`signin` OK（281B token）→ `chats/new` OK → `chat/completions` 返回 `aliyun_waf_aa` 滑块页（`aliyunCaptcha-sliding-slider`）；
  - 预热首页 cookie（acw_tc 等）后同样被挑战；
  - 结论：上游对 `/api/v2/chat/completions` 加了**端点级人机验证（滑块）**（与 rsfree `docs/UPSTREAM.md` §6.1 的 getstsToken 同款），机房出口 + 纯 HTTP 客户端过不去。
  - 2026-12-21 追加：换 **aimili 动态池代理**（gost 7898 → 127.0.0.1:17928，socks5h）复测：首页 255073（干净）、signin OK、chats/new OK，
    `chat/completions` **仍返回 aliyun_waf 滑块页** → 不是出口 IP 问题，换代理无法绕过。
- 当前状态：**新容器已 stop（Exited 0），router 仍指向 17864（未切换）**，旧服务与入口未受影响。
- 待办：需要住宅 IP 出口或浏览器过滑块方案才能继续；否则此方案不可行。

## 2026-12-21 浏览器中继接入 + 切换公网入口

- 结论：纯 HTTP 过不了 WAF，改用 **Playwright + Chrome headless 页面内 fetch** 中继（思路来自 webai2api / rsfree browserbridge）。
- 新链路：
  ```
  qwen2api.codeai.de5.net -> nginx-proxy -> 17861 (qwen2api-router) -> 17865 (qwen2api-v2)
    -> 172.17.0.1:8790 (qwen-browser-relay, systemd qwen-browser-relay.service)
    -> Chrome headless（2 个 context：账号 0/1，aimili 7898 代理）-> 页面内 fetch -> chat.qwen.ai
  ```
- relay：`/opt/qwen-browser-relay/qwen_browser_relay_v2.py`（qwen 上游兼容端点：`/api/v2/chats/new`、`/api/v2/chat/completions`、`/api/v2/models/`、`DELETE /api/v2/chats/{id}`；会话粘性 chat_id→ctx；多 context 轮询）。
  - systemd：`qwen-browser-relay.service`（`RELAY_ACCOUNTS=0,1`，`RELAY_LISTEN=172.17.0.1:8790`），已 enable。
- rsfree fork 新改动（`wqp-dev` 分支，已进 patch）：
  - `upstream.origin`（base_url 指本地 relay 时，Origin/Referer 仍用 `https://chat.qwen.ai`）
  - `upstream.proxy.direct_private_hosts`（内网目标永远直连；默认 false 保持原行为）
- config：`upstream.base_url=http://172.17.0.1:8790`、`origin=https://chat.qwen.ai`、`proxy.direct_private_hosts=true`；`accounts.json` 目前 5 个 pilot 账号（3369 全量在 `accounts.full.json`）。
- 切换：`scripts/switch-router.sh` 把 17864 改成 17865；**注意** `sed -i` 会换 inode，单文件 bind mount 的 router 容器看不到新配置，需重建：
  `cd /opt/docker_projects/qwen2api && docker compose -p qwen2api_router -f docker-compose.router.yml up -d --force-recreate`
- 验证：公网 `/v1/models` 200（新格式：qwen3.7-plus 等）、`/v1/chat/completions` 200（`gpt-4o` 别名 → `pong`，含 reasoning_content/usage）；`17865` 直连流式/非流式均 200。
- 回滚：旧 `qwen2api-green` 已于 2026-12-21 清理，切回 17864 的路径失效；现在回滚 = 镜像版本回退（改 compose image → up -d）；`systemctl stop qwen-browser-relay` 可停中继。
- 容量：relay 2 个 context（~1.5GB Chrome），4GB 机器上限 2~3 个。



## 2026-12-21 旧服务清理

- 删除容器 `qwen2api-green`、`qwen2api-blue`；镜像 `qwen2api:fix-video-cdn-referrer-20260827-1`、`qwen2api:fix-image-cdn-referrer-20260827-1`、`qwen2api-rsfree:fork-v0.0.119-1/2/3`；
  网络 `qwen2api-blue_default`、`qwen2api_blue_default`、`qwen2api_green_default`。
- router 配置迁到 `qwen2api-v2/router/`（`qwen2api-router.conf` + `docker-compose.router.yml`），重建 `qwen2api_router` 容器；
  `switch-router.sh` / `rollback-router.sh` 的 CONF 路径已更新；`rollback-router.sh` 改为提示（旧 17864 已不存在）。
- 归档 `qwen2api-v2/backups/old-qwen2api-20261221.tar.gz`（1.5MB，权限 600：旧 accounts.json、secrets、api_keys、config、.env.compose、router conf）。
- 删除 `/opt/docker_projects/qwen2api`、`/tmp/qwen*` 旧文件。
- 验证：公网 `/v1/models` 200、17861 200、17865 readyz 200、8790 200；17864 不再监听；docker 只剩 `qwen2api-v2` + `qwen2api-router`（镜像 fork-v0.0.119-4，网络 2 个）；磁盘可用 12G→16G。
- 注意：`gen_config.py` / `convert_accounts.py` 的 `--old-*` 默认路径已失效（历史脚本，仅参照）。

## 2026-12-21 面板密钥更换

- `panel.key` 已更换（新值 13 位）；备份 `data/config.json.bak-<时间戳>`；重启 qwen2api-v2 生效。
- 验证：新 key `POST /panel/api/login` 200，旧 key 401，`/panel/api/session` 200，公网 `/v1/models` 200。
- 注意：session secret 由 panel.key 派生 → 旧登录会话失效，需用新密钥重新登录。

## 2026-12-21 magpie 视频模型兼容（kind + /v1/videos）

- `/v1/models`：图片/视频条目加 `kind`（`qwen-image-3.0` → `image`，`happyhorse11` → `video`；文本模型不带）。
  magpie 按 `kind` 识别生成模型（原来只读 `media`，所以 happyhorse11 落到"其他"分组、视频生成里选不到）。
- 新增 OpenAI 兼容的 `/v1/videos` 适配层（`internal/server/openai_videos.go`）：
  `POST /v1/videos`（model/prompt/seconds/size/input_reference/last_frame/reference_images）→ 映射到方舟任务；
  `GET /v1/videos/{id}`（状态映射 queued/in_progress/completed/failed）、`GET /v1/videos/{id}/content`、`DELETE /v1/videos/{id}`。
  `/v1/videos/generations` 等旧路径仍 410。
- 镜像：`qwen2api-rsfree:fork-v0.0.119-5`（sha256:4b9fdc9247fcb163556aa8810223b7f382fb093e2a7bb05548b01ebe8fc43561）。
- 验证：公网 `/v1/models` 里 `qwen-image-3.0 kind=image`、`happyhorse11 kind=video`；`GET /v1/videos/<未知>` 404；`POST /v1/videos` 生效；旧 `/v1/videos/generations` 410。
- fork 提交：`361082f`（wqp-dev），已 push 到 `wangzheuser/qwen2api-rsfree`。

## 2026-12-21 修复 bfc03ada 出口失败 + signin 回落误报

- 根因：bfc03ada 出口到 auth.qwen.ai 的 TLS 握手失败（SSL_ERROR_SYSCALL）→ `SignInSession` 回落 chat 域（= relay，Chrome 页面 fetch）→ 200 但 Set-Cookie 在浏览器里 → 报"登录成功但响应里没有 token cookie"假错误（KindUnknown，退避 5 分钟循环）。
- 修复（fork 提交 `d1df705`，镜像 `fork-v0.0.119-6`，sha256:371d7387bda754fe3f405017c24b214a07414c63d07ce60abb0595bdb2694274）：
  - `signin.go`：配了 `auth_base_url` 时不再回落 chat 域；"无 token cookie"错误附响应摘要（160 字符）。
- 换出口：`accounts.json` 里 bfc03ada 前缀的 374 个账号 name 前缀改到其他 8 个出口轮转（每出口 420-422 个）；备份 `accounts.before-reexport.<ts>.json`。
- 验证：启动后 0 失败；原 bfc03ada 的 acct-0104/0113/0122/0131 等陆续成功；has_refresh 146→154+，token_fresh 59。

## 2026-12-21 修复视频生成失败（relay 不转发 task/status）

- 现象：面板视频调试提交 happyhorse11 后 12 分钟轮询超时；videos.json 里任务一直 `queued`。
- 根因（relay 两个缺口）：
  1. relay `do_GET` 只转发 `/api/v2/models`，**`GET /api/v2/task/status/{id}` 返回 404** → rsfree 的 `TaskStatus` 永远失败 → 状态永远 queued。
  2. relay 有 2 个 Chrome ctx（账号不同），`/api/v2/task/status/{id}` 没有 chat_id → `_pick_ctx` 轮询可能落到**另一个账号** → 上游 `Not_Found: Task not found`。
- 修复（`/opt/qwen-browser-relay/qwen_browser_relay_v2.py`，备份 `.bak-<ts>`）：
  - `do_GET`：`/api/v2/models` → `/api/v2/`（所有 /api/v2/ 的 GET 都转发）。
  - 新增 `task_ctx`：提交响应里的 `task_id`（`data.task_id` 或 `data.messages[].extra.wanx.task_id`）绑定到处理它的 ctx；`_pick_ctx` 对 `/api/v2/task/status/{id}` 优先用该 ctx。
- 验证：旧任务 `cgt-20261221201049-3ca346e0` 强制 refresh → `succeeded`，`/v1/videos/{id}` → `completed`，`/content` 下载 200（1.79MB mp4）。
- 注意：relay 重启会丢 `task_ctx`（内存）；未完成任务的查询会退化为 ctx 轮询（多试几次即可命中，rsfree 2s 节流会重试）。

## 2026-12-21 删除旧镜像

- 删除未使用的历史镜像：`qwen2api-rsfree:fork-v0.0.119-4`（sha256:41987fcecb4d…）、`qwen2api-rsfree:fork-v0.0.119-5`（sha256:4b9fdc9247fc…），各 203MB。
- 保留当前运行镜像：`qwen2api-rsfree:fork-v0.0.119-6`（sha256:371d7387bda7…）。
- 验证：`qwen2api-v2` healthy，`/readyz` 200，公网 `/v1/models`（带 key）200（11 个模型），relay `/healthz` 200，`qwen-browser-relay` active。

## 2026-12-21 支持 Responses 内置 web_search（magpie 代搜）

- 现象：magpie 把 qwen2api 配成代搜供应商（provider `searches: true`）后，搜索请求报 400 `tools[0].name="" 非法（只允许字母/数字/下划线/连字符，1~64 字符）`。
- 根因：magpie 代搜把 Anthropic 的 `web_search_20250305` 转成 Responses 的 `{"type":"web_search"}`；qwen2api 把 `tools` 全当客户端 function 工具，`{"type":"web_search"}` 没有 name → `toolcall.Validate` 400。qwen2api 原本只支持 function 工具（prompt 模拟），不支持内置检索。
- 修复（fork 提交 `wqp-dev`，镜像 `qwen2api-rsfree:fork-v0.0.119-7`，sha256:c0e764f89ca309e38f58091b593bcfd3eb6d73770a90a4a9fd576dfabecf595b）：
  - `internal/toolcall/toolcall.go`：`Tool` 增加 `Type` 字段 + `IsBuiltin()` / `IsWebSearch()`。
  - `internal/server/responses.go`：识别内置工具（`web_search` / `web_search_preview`）不进 Validate/函数模拟；补 system 提示要求联网搜索并给 URL；非流式 output 前置 `web_search_call`（`action.query` + 从回答提取的 `action.sources` URL）；流式发 `response.output_item.added` + `response.output_item.done`（带 sources）；`web_search_call` / `reasoning` 回放项忽略。
  - `README.md` 更新说明；新增 `internal/server/responses_websearch_test.go`。
- 验证：`go test ./internal/server/ -run 'TestResponses|TestSearchQueryOf|TestExtractSourceURLs'` 通过（全量仅基线 `TestPoolEgressIPExpires` 失败）；us 上 `POST /v1/responses` 带 `{"type":"web_search"}` 返回 200，output 含 `web_search_call` + `message`（sources 5 条）；流式同样含 `web_search_call` 与 sources；magpie 代搜一次成功（usage: status=200, kind=web_search, 41s），搜索结果显示来源链接。
- 注意：搜索由上游 `feature_config.auto_search` 执行（三档默认 true），没有外部搜索引擎；是否触发由模型决定；sources 从回答正文的 URL 提取（无 URL 则为空）。
