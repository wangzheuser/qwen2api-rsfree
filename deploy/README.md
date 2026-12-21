# deploy/ — qwen2api-v2 部署资产（us 服务器）

本目录是 us 上 `qwen2api-v2` 部署的**完整可复现资产**（代码之外的配置、脚本、relay、文档）。
服务器路径：`/opt/docker_projects/qwen2api-v2/`（下称 `$V2`）。

## 目录

| 路径 | 服务器位置 | 说明 |
|---|---|---|
| `docker-compose.yml` | `$V2/docker-compose.yml` | qwen2api-v2 容器（image `qwen2api-rsfree:fork-v0.0.119-N`，`172.17.0.1:17865->8400`） |
| `.env.compose.example` | `$V2/compose/.env.compose.example` | env 模板（`QWEN2API_PROXY_PASSWORD`，真实值不进仓库） |
| `config/config.example.json` | `$V2/config/config.example.json` | config 模板（api_keys / panel.key 为占位符） |
| `router/docker-compose.router.yml` | `$V2/router/docker-compose.router.yml` | 公网入口 nginx（项目名 `qwen2api_router`，17861→17865） |
| `router/qwen2api-router.conf` | `$V2/router/qwen2api-router.conf` | router 的 nginx 配置（`proxy_pass host.docker.internal:17865`） |
| `scripts/` | `$V2/scripts/` | 构建/部署/切换/账号转换脚本 |
| `relay/` | `/opt/qwen-browser-relay/` + systemd | Playwright 浏览器中继（WAF 绕过；见 `relay/README.md`） |
| `patches/fork-v0.0.119.patch` | `$V2/patches/` | fork 补丁（相对上游 v0.0.119，`build-fork.sh` 用） |
| `DEPLOYMENT.md` | `$V2/DEPLOYMENT.md` | 部署与变更记录（含每次修复/验证） |
| `PLAN.md` | `$V2/PLAN.md` | 迁移方案与设计 |

## 链路

```
公网 qwen2api.codeai.de5.net -> nginx-proxy -> 17861 (qwen2api-router)
  -> 17865 (qwen2api-v2, rsfree fork)
    -> 172.17.0.1:8790 (qwen-browser-relay, systemd)
      -> Chrome headless（2 个 context，aimili 7898 代理）-> 页面内 fetch -> chat.qwen.ai
```

## 重建镜像

```bash
cd /opt/docker_projects/qwen2api-v2
bash scripts/build-fork.sh qwen2api-rsfree:fork-v0.0.119-N
# 改 docker-compose.yml 的 image tag -> bash scripts/deploy.sh up -d
```

`build-fork.sh` 会 `git clone --depth 1 --branch v0.0.119` 上游 + `git apply patches/fork-v0.0.119.patch`。
patch 由 fork 仓库 `wqp-dev` 分支相对 v0.0.119（5974ef0）的 diff 生成：
`git diff 5974ef0 --output=deploy/patches/fork-v0.0.119.patch`。

## relay（browser relay）

见 `relay/README.md`。服务器：`/opt/qwen-browser-relay/qwen_browser_relay_v2.py`，
systemd unit：`relay/qwen-browser-relay.service`。

## 不进仓库的敏感数据

- `$V2/.env.compose`（真实代理密码）
- `$V2/data/config.json`（api_keys / panel.key）
- `$V2/data/accounts.json`、`apikeys.json`、`state.json`、`videos.json`（账号与运行数据）
- `$V2/backups/`（归档）
