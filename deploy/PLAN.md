# 用 rsfree/qwen2api 彻底替换当前 qwen2api 服务 — 完整实施方案（草案，未执行）

- 日期：2026-12-20
- 目标主机：us（104.168.255.5，`/opt/docker_projects/qwen2api` 为旧项目）
- 目标项目：`https://github.com/rsfree/qwen2api`（基线 `v0.0.119`，commit `5974ef0`）
- 本目录是**可审阅草案**：脚本、配置、补丁、步骤都在这里，**尚未在服务器上执行任何一步**。

---

## 1. 目标与范围

| 项 | 内容 |
|---|---|
| 要做的 | 用 rsfree/qwen2api 替换当前 `qwen2api-green`（旧版定制 qwen2api，契约 2026-08，已失效） |
| 必须保留 | `data/accounts.json` 里的 **3369 个账号**（email + 明文密码） |
| 不动 | nginx-proxy 入口 `qwen2api.codeai.de5.net`（17861 不变）；旧目录、旧容器、旧镜像全部保留作回滚 |
| 切换点 | `qwen2api-router.conf` 的 upstream：`host.docker.internal:17864` → `:17865` |
| 不做 | 不迁移旧状态（`token_refresh_state.json` 等）、不迁移 `video_tasks.json`/`context_files/`、不改共享 nginx（除非要屏蔽 `/panel`） |

---

## 2. 交付物（本目录）

| 路径 | 用途 |
|---|---|
| `PLAN.md` | 本文件（实施方案） |
| `patches/fork-v0.0.119.patch` | fork 补丁（5 处改动，已编译+单测通过） |
| `patches/README.md` | 补丁逐条说明 |
| `scripts/convert_accounts.py` | 旧 accounts.json → rsfree accounts.json（3369 条，带 name） |
| `scripts/gen_config.py` | 生成 `config.json` + `.env.compose`（api_keys、model_aliases、proxy、bootstrap） |
| `scripts/build-fork.sh` | clone v0.0.119 → apply patch → `docker build` |
| `scripts/deploy.sh` | 规范操作入口（`docker compose -p qwen2api-v2 -f docker-compose.yml --env-file .env.compose`） |
| `scripts/switch-router.sh` / `rollback-router.sh` | 切 17865 / 切回 17864（带备份 + `nginx -t` + 失败回滚） |
| `compose/docker-compose.yml` | 新容器（端口 `172.17.0.1:17865:8400`，挂 `data/`） |
| `compose/.env.compose.example` | 代理密码环境变量样例 |
| `config/config.example.json` | config.json 样例（脱敏，26 条 model_aliases） |
| `src/qwen2api/` | 已打补丁的 v0.0.119 源码（本地验证用，不部署） |

---

## 3. 目标架构

```
公网 qwen2api.codeai.de5.net
        │ nginx-proxy（不改）
        ▼
  host.docker.internal:17861  →  qwen2api-router（nginx:alpine，不改）
        │ proxy_pass  host.docker.internal:17864 → 17865（只改这一行）
        ▼
  qwen2api-v2 容器（rsfree/qwen2api v0.0.119 + fork patch，监听 :8400）
        │ 挂 /opt/docker_projects/qwen2api-v2/data → /app/data
        │   ├ config.json（api_keys=旧 2 把、model_aliases 26 条、panel.key）
        │   ├ accounts.json（3369 个：name=<uuid>--acct-NNNN, email, 密码, note）
        │   ├ state.json / apikeys.json（新生成）
        ▼
  resin socks5h 172.17.0.1:9200（用户名 jp.<uuid>，64 个出口轮转，密码走 QWEN2API_PROXY_PASSWORD；url_template 占位符是 {password}）
        ▼
  chat.qwen.ai / auth.qwen.ai / sg-entitlement.qwen.com
```

---

## 4. 四个坑与对应解法

| 坑 | 解法 |
|---|---|
| 旧 accounts.json 无 `name`，而 accounts.json 不经过 `normalize` | `convert_accounts.py` 生成唯一 name；fork 在 `LoadAccountsOverride` 后补空 name（防御） |
| 旧 token 是已过期的会话 JWT，3369 个账号都要重新 signin；原版 bootstrap 60s 全局超时 + 超时也 MarkAuth → 大面积 `auth_dead` | fork 加 `bootstrap` 配置：`timeout_s/max_signin/signin_per_min/mark_auth_on_timeout`，并把 `SignIn` 换成 `SignInSession` 保存 `refresh_token`；`adopt_all` 让 keepalive 按 `adopt_per_min` 把剩余账号补完 |
| 旧代理 `http://jp.{uuid}`，rsfree 只支持 socks5，且 `{account}` 只能替换账号名（唯一）而 uuid 只有 64 个 | 实测 resin 9200 支持 socks5h；fork 加 `account_name_sep: "--"`，name=`<uuid>--acct-NNNN` → `{account}` 取 uuid → `socks5h://jp.<uuid>:pw@172.17.0.1:9200` |
| `/panel/` 经 nginx `location /` 暴露公网 | config 配独立 `panel.key`（≠ api_keys）；可选在 nginx-proxy 加 `location ^~ /panel/ { return 404; }`（走共享 nginx 发布流程） |

---

## 5. 账号数据迁移（3369 条）

旧 `data/accounts.json` 实测：3369 条，email 无重复、密码全非空，`token` 全是 209B 会话 JWT（exp 2026-09-26），
`status_code`：3363 valid + 6 auth_error，无 `name`、无 `refresh_token`。

转换规则（`scripts/convert_accounts.py`）：

| 旧 | 新 | 说明 |
|---|---|---|
| `email` | `email` | 原样 |
| `<密码字段>` | `<密码字段>` | 原样（rsfree 用 sha256(密码) 打 auth 域 signin） |
| `token` / `cookies` | 丢弃 | 过期会话票，rsfree 不认；靠密码重登 |
| — | `name` | 默认 `<uuid>--acct-0001`（uuid 从旧 `secrets/upstream_proxy_uuids` 按序轮转，64 个） |
| `status_code` | `note` | `old:valid` / `old:auth_error` |

输出 `data/accounts.json`（0600），格式 `[{name, email, <密码字段>, note}]`。

---

## 6. 实施步骤（在 us 上，逐阶段确认后再继续）

> 约定：下面命令都在 us 上执行（`ssh_execute(server="us")`）。
> **上传清单**（本地 `E:\temp_agent_dir\qwen2api-v2-plan\` → us `/opt/docker_projects/qwen2api-v2/`）：
> - `scripts/*` → `scripts/`（上传后 `chmod +x scripts/*.sh`）
> - `patches/fork-v0.0.119.patch`、`patches/README.md` → `patches/`
> - `compose/docker-compose.yml` → `docker-compose.yml`（项目根）
> - `config/config.example.json` → `config/`（只作参考，实际 config 由 `gen_config.py` 生成）
> - `DEPLOYMENT.md` → 项目根（部署后按实际填写）

### Phase 0 — 备份与目录

```bash
mkdir -p /opt/docker_projects/qwen2api-v2/{data,scripts,patches,src,backups,compose,config}
TS=$(date +%Y%m%d%H%M%S)
cp -a /opt/docker_projects/qwen2api/data        /opt/docker_projects/qwen2api-v2/backups/old-data-$TS
cp -a /opt/docker_projects/qwen2api/secrets     /opt/docker_projects/qwen2api-v2/backups/secrets-$TS
cp -a /opt/docker_projects/qwen2api/qwen2api-router.conf /opt/docker_projects/qwen2api-v2/backups/
docker image inspect qwen2api:fix-video-cdn-referrer-20260827-1 --format '{{.Id}}'
```
（旧镜像留在本地 docker 即可；旧目录、旧容器都不动。）

### Phase 1 — 构建 fork 镜像

```bash
cd /opt/docker_projects/qwen2api-v2
bash scripts/build-fork.sh                 # clone v0.0.119 -> git apply -> docker build
# 产出 qwen2api-rsfree:fork-v0.0.119-1；脚本打印 image id
```
- 若服务器无法访问 GitHub/Docker Hub：本地（Windows，Docker Desktop）构建后
  `docker save | ssh us docker load`，tag 保持一致。

### Phase 2 — 生成配置与账号文件

```bash
cd /opt/docker_projects/qwen2api-v2
chmod +x scripts/*.sh
python3 scripts/convert_accounts.py --dry-run
python3 scripts/convert_accounts.py --limit 5 --out data/accounts.pilot.json   # 试点 5 个
python3 scripts/convert_accounts.py                                            # 全量 -> data/accounts.json
mv data/accounts.json data/accounts.full.json
cp data/accounts.pilot.json data/accounts.json                                 # 试点阶段只加载 5 个

python3 scripts/gen_config.py --dry-run
python3 scripts/gen_config.py            # -> data/config.json + .env.compose（0600）

chown -R 10001:10001 data               # 镜像内 uid 10001（app）
chmod 700 data
```

### Phase 3 — 试点（5 个账号）

```bash
bash scripts/deploy.sh up -d
docker logs --tail 120 qwen2api-v2        # 看：配置来源、账号清单、登录成功/失败
curl -s -o /dev/null -w 'healthz %{http_code}\n' http://172.17.0.1:17865/healthz
curl -s -o /dev/null -w 'readyz  %{http_code}\n' http://172.17.0.1:17865/readyz
KEY=<旧 data/api_keys.json 里的一把>
curl -s -H "Authorization: Bearer $KEY" http://172.17.0.1:17865/v1/models | python3 -m json.tool | head -40
curl -s -N -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"model":"qwen3.7-plus","messages":[{"role":"user","content":"Reply: pong"}],"max_tokens":8,"stream":true}' \
  http://172.17.0.1:17865/v1/chat/completions
curl -s -N -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"model":"gpt-4o","messages":[{"role":"user","content":"Reply: pong"}],"max_tokens":8,"stream":true}' \
  http://172.17.0.1:17865/v1/chat/completions          # 旧别名
curl -s -H "Authorization: Bearer $KEY" http://172.17.0.1:17865/stats | python3 -m json.tool | head -80
```

**试点通过标准**（任一不满足就停，回到分析）：
- 日志出现「账号 xxx 登录成功」，`/readyz` 200；
- `qwen3.7-plus` 与旧别名 `gpt-4o` 都能返回内容；
- `/stats` 里账号有 `egress_ip`（代理生效，出口不是服务器本机 IP）；
- 无 `aliyun_waf` / `RGV587` 风控报错。

### Phase 4 — 批量登录 3369 个账号

```bash
cp data/accounts.full.json data/accounts.json
bash scripts/deploy.sh restart
docker logs -f qwen2api-v2 | grep -E '登录成功|登录失败|后台重登|adopt|热池'
```

预期（config 默认：`bootstrap.max_signin=200, signin_per_min=12, adopt_all=true, adopt_per_min=12`）：
1. 启动 bootstrap 只登录前 200 个无 token 账号（12/min ≈ 17 分钟），其余不登录也不 MarkAuth；
2. 之后 keepalive 的 `adoptOnce` 按 `adopt_per_min=12` 继续补剩余 3169 个（≈ 4.4 小时）；
3. 每 2 分钟 `saveAccounts` 把带 `token`/`refresh_token` 的账号写回 `data/accounts.json`。

观察命令：

```bash
# 已拿到 refresh_token 的账号数（每 2 分钟增长）
python3 - <<'PY'
import json
d=json.load(open('/opt/docker_projects/qwen2api-v2/data/accounts.json'))
print('total', len(d), 'has_refresh', sum(1 for a in d if a.get('refresh_token')), 'has_token', sum(1 for a in d if a.get('token')))
PY
# 登录失败 / 风控关键字
docker logs --since 30m qwen2api-v2 2>&1 | grep -cE '登录失败|aliyun_waf|RGV587'
```

调参（写 config 后 `deploy.sh restart`）：
- 失败率升高/出现风控 → `bootstrap.signin_per_min` 降到 4~6、`pool.keepalive.adopt_per_min` 降到 4~6；
- `adopt_per_min` 是热更字段，可在面板「配置」页直接改，不用重启。

### Phase 5 — 切入口

```bash
bash scripts/switch-router.sh
# 公网回归
curl -s -o /dev/null -w '%{http_code}\n' -H "Authorization: Bearer $KEY" https://qwen2api.codeai.de5.net/v1/models
curl -s -N -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"model":"gpt-4o","messages":[{"role":"user","content":"Reply: pong"}],"max_tokens":8}' \
  https://qwen2api.codeai.de5.net/v1/chat/completions
```

### Phase 6 — 收尾

- 观察 24h：`/stats`、日志里的 401/429/503 比例、`auth_dead` 数。
- 停旧容器（可选，保留可回滚）：`docker stop qwen2api-green`。
- 更新 `/opt/docker_projects/qwen2api-v2/DEPLOYMENT.md`（见 `DEPLOYMENT.md` 草案）、
  在旧项目 DEPLOYMENT.md 标注「已由 qwen2api-v2 替代」。
- 可选：nginx-proxy 加 `location ^~ /panel/ { return 404; }`（共享 nginx 发布流程，单独走）。

---

## 7. 验证清单

| 对象 | 命令/检查 | 期望 |
|---|---|---|
| 存活 | `curl -s http://172.17.0.1:17865/healthz` | 200 |
| 就绪 | `curl -s http://172.17.0.1:17865/readyz` | 200（有可用账号） |
| 鉴权 | 无 key 请求 `/v1/models` | 401 |
| 模型 | 带旧 key `/v1/models` | 上游模型列表（qwen3.7-plus 等） |
| 推理 | `qwen3.7-plus` 最小请求 | 200 + 内容 |
| 别名 | `gpt-4o` 最小请求 | 200 + 内容，响应 model 回显 `gpt-4o` |
| 账号池 | `/stats` | total=3369，ready>0，egress_ip 有值 |
| 登录回写 | `accounts.json` | 出现 token/refresh_token |
| 入口 | `https://qwen2api.codeai.de5.net/v1/models` | 200 |
| 回滚 | `rollback-router.sh` 后旧服务 | `/healthz` 200，旧 chat 仍 503（旧服务本身不可用，属基线） |

---

## 8. 回滚

```bash
bash scripts/rollback-router.sh     # router 改回 17864 + nginx -t + reload
bash scripts/deploy.sh down         # 停新容器（旧数据目录未动）
docker start qwen2api-green         # 如已停
```
旧目录、旧镜像、旧容器、旧数据备份都在；回滚只改一行 router 配置。

---

## 9. 风险与应对

| 风险 | 应对 |
|---|---|
| 3369 次 signin 触发上游风控（README 实测 36 次/分钟打死 66 个号） | 限速 12/min（每号固定出口），先 5 账号试点；失败率升高立即降速/停 |
| 上游契约（2026-10-28）到 12-20 又变了 | 试点先验证；不行就停，旧服务原样保留 |
| 3369 个密码是否都有效 | 试点抽样；6 个旧 auth_error 大概率失败；失败账号 `note` 可追溯 |
| 面板公网暴露 | 独立 `panel.key`；可选 nginx 屏蔽 `/panel/` |
| data 目录权限（容器 uid 10001） | `chown -R 10001:10001 data && chmod 700 data` |
| 模型列表不再含旧名 | `model_aliases` 保证调用可用；`/v1/models` 只列上游真实模型，客户端若依赖列表校验需注意 |
| 磁盘 | 当前 /opt 剩 13G；备份 + 镜像（~100MB）足够 |

---

## 10. 时间估算

| 阶段 | 预计 |
|---|---|
| Phase 0-2（备份、构建、转换） | 0.5~1 小时 |
| Phase 3 试点 | 1 小时 |
| Phase 4 批量登录（200 bootstrap + 3169 adopt @12/min） | ≈ 5 小时（可并行做其他事，观察即可） |
| Phase 5-6 切换与观察 | 1 小时 + 24h 观察 |

---

## 11. 待确认（执行前）

1. 是否按默认限速（12/min）执行，还是先 6/min 更保守；
2. 试点通过后是否立即全量，还是分批（先 500、再 3369）；
3. 切入口后是否停掉 `qwen2api-green`（建议先保留，观察 24h 再停）；
4. 是否要屏蔽公网 `/panel/`（需要动共享 nginx）。
