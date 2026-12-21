#!/usr/bin/env bash
# 旧服务（qwen2api-green，17864）已于 2026-12-21 清理，切回 17864 的回滚路径失效。
# 现在的回滚方式：把 qwen2api-v2 的镜像换回上一版 tag 并重建（见 DEPLOYMENT.md）。
set -euo pipefail
echo "qwen2api-green 已清理（2026-12-21），无法切回 17864。" >&2
echo "回滚请用镜像版本回退：改 /opt/docker_projects/qwen2api-v2/docker-compose.yml 的 image，再 docker compose up -d" >&2
exit 1
