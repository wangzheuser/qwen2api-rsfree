#!/usr/bin/env bash
# 把共享入口（qwen2api-router -> host.docker.internal:17864）切到新服务 17865。
# 前置：新服务已在 172.17.0.1:17865 运行且 /readyz 通过。
set -euo pipefail

CONF=/opt/docker_projects/qwen2api-v2/router/qwen2api-router.conf
NEW_PORT=17865
OLD_PORT=17864

echo "== 1) 新服务 readyz =="
curl -fsS -m 10 "http://172.17.0.1:${NEW_PORT}/readyz" >/dev/null

echo "== 2) 备份 router 配置 =="
BAK="${CONF}.bak-$(date +%Y%m%d%H%M%S)"
cp -a "$CONF" "$BAK"
echo "backup=$BAK"

echo "== 3) 切换上游 =="
sed -i "s#host.docker.internal:${OLD_PORT}#host.docker.internal:${NEW_PORT}#g" "$CONF"

echo "== 4) nginx -t =="
if ! docker exec qwen2api-router nginx -t; then
  echo "nginx -t 失败，恢复备份"
  cp -a "$BAK" "$CONF"
  exit 1
fi

echo "== 5) reload =="
docker exec qwen2api-router nginx -s reload

echo "== 6) 验证（17861 入口） =="
sleep 1
curl -fsS -m 10 -o /dev/null -w 'healthz HTTP %{http_code}\n' "http://172.17.0.1:17861/healthz"
echo "switched to ${NEW_PORT} (backup: $BAK)"
