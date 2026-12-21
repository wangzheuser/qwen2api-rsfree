#!/usr/bin/env bash
# qwen2api-v2 规范操作入口（草案）
# 工作目录 / 项目名 / compose 文件 / env 文件全部显式固定。
set -euo pipefail
cd /opt/docker_projects/qwen2api-v2
exec docker compose -p qwen2api-v2 -f docker-compose.yml --env-file .env.compose "$@"
