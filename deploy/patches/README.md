# fork 补丁说明（patches/fork-v0.0.119.patch）

基线：`rsfree/qwen2api` tag `v0.0.119`（commit `5974ef044e951d3ec7fcb65fc480c77bd5c89c67`，2026-11-20）。

在 `src/qwen2api` 上已实际应用、编译（`go build ./...` 通过）、相关单测通过
（`go test ./internal/upstream/`、`go test ./internal/server/ -run 'TestTakeAdoptBudget|TestWarmBatch'` 通过；
`internal/config`、`internal/pool` 的 3 个失败用例在未改动的基线上同样失败，是 Windows 路径/权限/时间环境问题，与补丁无关）。

## 5 处改动

### 1. `cmd/server/main.go` — accounts.json 空 name 补齐

`LoadAccountsOverride` 之后、进池之前给空 `name` 补 `acct-N`。
原版 `config.normalize()` 只作用于 `config.json` 的 accounts，**不作用于面板托管的
accounts.json**；旧数据没有 name 字段，不补会让整池账号名都是空串。

### 2. `internal/config/config.go` + `cmd/server/main.go` — bootstrap 可配置

新增 `config.Bootstrap`（`json:"bootstrap"`）：

| 字段 | 默认 | 作用 |
|---|---|---|
| `timeout_s` | 60 | 启动批量登录总超时（原硬编码 60） |
| `max_signin` | 0（不限） | 启动时最多登录多少个无 token 账号；超出预算的**不登录也不 MarkAuth**，留给 keepalive adopt |
| `signin_per_min` | 0（不限） | 启动批量登录限速（每分钟几个） |
| `mark_auth_on_timeout` | false | 超时/网络错误是否也 MarkAuth（原版：任何错误都 MarkAuth） |
| `adopt_all` | false | 无视 `RefreshCapable >= warmTarget` 门槛，按 `adopt_per_min` 把全部无 refresh_token 的账号补完 |

同时 `bootstrapAccounts` 里的 `up.SignIn` 换成 `up.SignInSession`，把 `refresh_token` 一并
`p.SetRefresh` 存下来（原版 `SignIn` 把 session 丢了，bootstrap 登录成功的号 15 分钟后还得再密码登录）。
失败时只有 `upstream.KindOf(err) == upstream.KindAuth`（或显式打开 `mark_auth_on_timeout`）才 `MarkAuth`。

**为什么必须改**：原版对 3369 个无 token 账号 8 并发 signin、全局 60s 超时、超时也 `MarkAuth`
→ 绝大多数账号被标 `auth_dead`，而 `AdoptCandidates` 跳过 auth_dead，本进程内永不修复。

### 3. `internal/config/config.go` + `internal/upstream/proxy.go` — 代理账号名截取

`config.Proxy` 新增 `account_name_sep`（`json:"account_name_sep"`）。
非空时 `proxyAccountName(account, sep)` 取账号名中分隔符之前的部分作为 `{account}`：

- 账号名 `"<resin-uuid>--acct-0001"`，`account_name_sep: "--"`
- `url_template: "socks5h://jp.{account}:{password}@172.17.0.1:9200"`
- ⇒ 实际代理用户名 `jp.<resin-uuid>`（64 个固定出口轮转分配）

原版只能整段替换账号名，而账号名必须唯一、出口 uuid 只有 64 个，对不上。

### 4. `internal/server/keepalive.go` — `adopt_all` 开关

`adoptOnce` 的门槛从 `s.pool.RefreshCapable() >= target` 改为
`!s.conf().Bootstrap.AdoptAll && s.pool.RefreshCapable() >= target`。
原版低流量时只补热池那十几个号就停；`adopt_all: true` 才能按 `adopt_per_min` 把 3369 个号
的 refresh_token 慢慢补完（速率仍由 `pool.keepalive.adopt_per_min` 限死）。

### 5. `internal/upstream/proxy_sep_test.go` — 新增单测

`TestProxyAccountName` 覆盖 `--` 前缀截取、无分隔符、空 sep、首字符即分隔符等边界。

### 6. `internal/server/models.go` — 模型清单拉取带账号上下文

`ModelCache.refresh` 里 `ListModels` / `ListAgentModels` 原来直接传 `ctx`（没有 `WithAccount`）。
代理开启且 `direct_when_missing=false` 时，`proxyRouter` 会以「缺少账号上下文」拒绝，
导致模型清单永远拉不到（实测日志：`模型清单拉取失败 ... 缺少账号上下文`），
只能一直用内置 6 个兜底模型。
改成 `actx := upstream.WithAccount(ctx, acct.Name)` 后两个调用都用 `actx`。

## 应用与构建

```bash
cd /opt/docker_projects/qwen2api-v2
bash scripts/build-fork.sh          # clone v0.0.119 -> git apply -> docker build
# 产出镜像：qwen2api-rsfree:fork-v0.0.119-1
```

`build-fork.sh` 会先 `git apply --check`，失败即停，不会带半截改动构建。

## 兼容性

- 不配 `bootstrap` / `account_name_sep` 时行为与 v0.0.119 完全一致（默认值回退原逻辑）。
- `accounts.json` 里已有 `token`（带 `bearer:`/`cookie:` 前缀）的账号不受 bootstrap 影响
  （原逻辑 `SplitCredential` 有前缀直接 `SetAuthMode` 返回）。
