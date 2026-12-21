#!/usr/bin/env bash
# 构建 fork 镜像：rsfree/qwen2api v0.0.119 + patches/fork-v0.0.119.patch
# 用法：build-fork.sh [tag]（默认 qwen2api-rsfree:fork-v0.0.119-1）
set -euo pipefail

ROOT=/opt/docker_projects/qwen2api-v2
SRC=$ROOT/src/qwen2api
PATCH=$ROOT/patches/fork-v0.0.119.patch
TAG=${1:-qwen2api-rsfree:fork-v0.0.119-1}

if [ ! -d "$SRC/.git" ]; then
  mkdir -p "$(dirname "$SRC")"
  git clone --depth 1 --branch v0.0.119 https://github.com/rsfree/qwen2api.git "$SRC"
fi

cd "$SRC"
git checkout -- .
git clean -fd
git apply --check "$PATCH"
git apply "$PATCH"

docker build -t "$TAG" .
docker image inspect "$TAG" --format 'image={{.Id}} size={{.Size}}'
echo "built: $TAG"
