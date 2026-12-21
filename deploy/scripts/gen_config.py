#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 rsfree/qwen2api（fork）的 config.json 与 .env.compose（只写新目录，不动旧服务）。

输入（只读）：
  - 旧 data/api_keys.json                 -> config.api_keys（客户端无感）
  - 旧 /v1/models 输出（可选）或内置 26 条 -> config.model_aliases（旧名 -> 新上游模型）
  - 旧 secrets/upstream_proxy_template     -> 代理密码（写 .env.compose）+ socks5h 模板
  - 旧 secrets/upstream_proxy_uuids        -> 只用于提示（uuid 在 accounts.json 的 name 前缀里）

用法（在 us 服务器上跑）：
  python3 gen_config.py --dry-run
  python3 gen_config.py
"""

import argparse
import json
import os
import re
import secrets
import sys

FIELD_PASSWORD = "password"

# 旧 /v1/models 的 26 个模型 -> base_model（qwen3.6-plus / qwen3.5-flash）
DEFAULT_MODELS = {
    "gpt-3.5-turbo": "qwen3.5-flash",
    "o1-mini": "qwen3.5-flash",
    "claude-opus-4-6": "qwen3.6-plus",
    "claude-3-sonnet": "qwen3.6-plus",
    "claude-3-haiku": "qwen3.5-flash",
    "gemini-2.5-flash": "qwen3.5-flash",
    "qwen-plus": "qwen3.6-plus",
    "gpt-4-turbo": "qwen3.6-plus",
    "o1": "qwen3.6-plus",
    "claude-3-opus": "qwen3.6-plus",
    "gemini-2.5-pro": "qwen3.6-plus",
    "gpt-4o": "qwen3.6-plus",
    "gpt-4o-mini": "qwen3.5-flash",
    "gpt-4": "qwen3.6-plus",
    "gpt-5": "qwen3.6-plus",
    "claude-sonnet-4-5": "qwen3.6-plus",
    "claude-3.5-sonnet": "qwen3.6-plus",
    "qwen": "qwen3.6-plus",
    "qwen-max": "qwen3.6-plus",
    "gpt-4.1": "qwen3.6-plus",
    "gpt-4.1-mini": "qwen3.5-flash",
    "o3": "qwen3.6-plus",
    "o3-mini": "qwen3.5-flash",
    "qwen-turbo": "qwen3.5-flash",
    "deepseek-chat": "qwen3.6-plus",
    "deepseek-reasoner": "qwen3.6-plus",
}

# 代理密码在 url_template 里的占位符：rsfree 的 expandProxyURL 里就是字面量 "{password}"
# （单花括号、小写；写错不会报错，只会在解析 URL 时报 invalid userinfo）
PROXY_PASSWORD_PLACEHOLDER = "{password}"


def load_models(path):
    """返回 {模型名: base_model}。读不到就用内置表。"""
    if path and os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
            out = {}
            for m in d.get("data", []):
                mid = m.get("id")
                base = m.get("base_model")
                if mid and base:
                    out[mid] = base
            if out:
                return out
        except Exception as e:  # noqa: BLE001
            print("读取 %s 失败，改用内置模型表: %s" % (path, e), file=sys.stderr)
    return dict(DEFAULT_MODELS)


def load_api_keys(path):
    with open(path, "r", encoding="utf-8") as f:
        d = json.load(f)
    keys = d.get("keys") if isinstance(d, dict) else d
    if not isinstance(keys, list):
        raise SystemExit("api_keys.json 结构不认识（期望 {keys:[...]}）")
    return [str(k).strip() for k in keys if str(k).strip()]


def parse_proxy_template(path):
    """旧模板形如 http://jp.{uuid}:<pw>@172.17.0.1:9200 -> (user_tmpl, pw, host:port)。"""
    with open(path, "r", encoding="utf-8") as f:
        tpl = f.read().strip()
    m = re.match(r"^[a-z0-9]+://([^:]+):([^@]+)@(.+)$", tpl)
    if not m:
        raise SystemExit("旧代理模板格式不认识: %r" % tpl)
    return m.group(1), m.group(2), m.group(3)


def main():
    ap = argparse.ArgumentParser(description="生成 rsfree/qwen2api config.json + .env.compose")
    ap.add_argument("--old-api-keys", default="/opt/docker_projects/qwen2api/data/api_keys.json")
    ap.add_argument("--models-json", default="/tmp/qwen_models.json")
    ap.add_argument("--proxy-template", default="/opt/docker_projects/qwen2api/secrets/upstream_proxy_template")
    ap.add_argument("--out-config", default="/opt/docker_projects/qwen2api-v2/data/config.json")
    ap.add_argument("--out-env", default="/opt/docker_projects/qwen2api-v2/.env.compose")
    ap.add_argument("--listen", default=":8400")
    ap.add_argument("--plus-target", default="qwen3.7-plus",
                    help="旧 qwen3.6-plus 系模型映射到的新上游模型")
    ap.add_argument("--flash-target", default="qwen3.8-omni-flash",
                    help="旧 qwen3.5-flash 系模型映射到的新上游模型")
    ap.add_argument("--panel-key", default="", help="面板密钥；空 = 随机生成")
    ap.add_argument("--bootstrap-timeout", type=int, default=900)
    ap.add_argument("--bootstrap-max-signin", type=int, default=200)
    ap.add_argument("--signin-per-min", type=int, default=12)
    ap.add_argument("--adopt-per-min", type=int, default=12)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    api_keys = load_api_keys(args.old_api_keys)
    models = load_models(args.models_json)
    user_tmpl, proxy_pw, hostport = parse_proxy_template(args.proxy_template)

    aliases = {}
    for mid, base in models.items():
        if base == "qwen3.6-plus":
            aliases[mid] = args.plus_target
        elif base == "qwen3.5-flash":
            aliases[mid] = args.flash_target
        else:
            aliases[mid] = args.plus_target  # 未知底座保守映射到主力模型

    new_user = user_tmpl.replace("{uuid}", "{account}")
    url_template = "socks5h://%s:%s@%s" % (new_user, PROXY_PASSWORD_PLACEHOLDER, hostport)

    panel_key = args.panel_key.strip() or ("sk-" + secrets.token_hex(16))

    cfg = {
        "listen": args.listen,
        "api_keys": api_keys,
        "default_model": args.plus_target,
        "default_thinking": "auto",
        "model_aliases": aliases,
        "expose_reasoning": True,
        "new_chat_per_request": True,
        "state_file": "/app/data/state.json",
        "image_model": "qwen-image-3.0",
        "image_timeout_s": 300,
        "blob_base_url": "https://qwen2api.codeai.de5.net",
        "panel": {
            "key": panel_key,
            "session_hours": 720,
        },
        "upstream": {
            "base_url": "https://chat.qwen.ai",
            "auth_base_url": "https://auth.qwen.ai",
            "entitlement_base_url": "https://sg-entitlement.qwen.com",
            "version": "0.3.26",
            "timeout_s": 180,
            "connect_timeout_s": 20,
            "proxy": {
                "enabled": True,
                "url_template": url_template,
                "direct_when_missing": False,
                "account_name_sep": "--",
            },
        },
        "pool": {
            "max_rotate": 3,
            "cooldown_soft_s": 600,
            "cooldown_auth_s": 1800,
            "max_inflight_per_account": 2,
            "max_image_per_day": 6,
            "max_video_per_day": 1,
            "keepalive": {
                "adopt_per_min": args.adopt_per_min,
            },
        },
        "bootstrap": {
            "timeout_s": args.bootstrap_timeout,
            "max_signin": args.bootstrap_max_signin,
            "signin_per_min": args.signin_per_min,
            "mark_auth_on_timeout": False,
            "adopt_all": True,
        },
        "accounts": [],
    }

    env_body = "QWEN2API_PROXY_PASSWORD=%s\n" % proxy_pw

    print("api_keys: %d 把（沿用旧 data/api_keys.json）" % len(api_keys))
    print("model_aliases: %d 条（plus->%s, flash->%s）" % (len(aliases), args.plus_target, args.flash_target))
    print("proxy url_template: %s" % url_template)
    print("proxy password: %d 字节（写 %s，0600，不进 config.json）" % (len(proxy_pw), args.out_env))
    print("panel.key: 已生成（%d 字节，写在 config.json 的 panel.key）" % len(panel_key))
    print("bootstrap: timeout=%ss max_signin=%d signin_per_min=%d adopt_all=true"
          % (args.bootstrap_timeout, args.bootstrap_max_signin, args.signin_per_min))
    print("keepalive.adopt_per_min: %d" % args.adopt_per_min)

    if args.dry_run:
        print("dry-run：未写文件")
        return 0

    for path, body in ((args.out_config, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"),
                       (args.out_env, env_body)):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        print("已写出: %s（0600）" % path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
