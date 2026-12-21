#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把旧 qwen2api 的 accounts.json 转成 rsfree/qwen2api 的账号清单。

只读旧文件，写新文件（默认 0600）；不会修改旧目录里的任何东西。

旧格式（/opt/docker_projects/qwen2api/data/accounts.json）：
  [{"email": ..., "<密码字段>": ..., "token": "<会话 JWT>", "cookies": ...,
    "status_code": "valid", ...}, ...]

新格式（rsfree/qwen2api 的 data/accounts.json，与 state_file 同目录，存在即完全接管）：
  [{"name": "<uuid>--acct-0001", "email": ..., "<密码字段>": ..., "note": "old:valid"}, ...]

要点：
  - 旧 token 是 20 天寿命的会话 JWT（实测 exp 2026-09-26，已过期），rsfree 不认，
    不迁移；旧 cookies（acw_* / token=）同样不迁移。凭据靠 email+密码 重新 signin。
  - name 必须唯一：rsfree 的账号池按 name 查找、state.json 也按 name 落盘。
    默认把 resin 出口 uuid 放在 name 前缀（"<uuid>--acct-NNNN"），配合
    config.upstream.proxy.account_name_sep="--" 让代理模板的 {account} 取 uuid。
  - 旧 status_code 写进 note（old:valid / old:auth_error），便于对账。

用法（在 us 服务器上跑）：
  python3 convert_accounts.py --dry-run
  python3 convert_accounts.py
  python3 convert_accounts.py --limit 5 --out /tmp/qwen2api-v2-accounts-5.json   # 试点
"""

import argparse
import collections
import json
import os
import sys

# 旧数据里的密码字段名（rsfree 的 config.Account 也用同一个 json tag）
FIELD_PASSWORD = "password"


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def main():
    ap = argparse.ArgumentParser(description="旧 qwen2api accounts.json -> rsfree accounts.json")
    ap.add_argument("--old-accounts", default="/opt/docker_projects/qwen2api/data/accounts.json")
    ap.add_argument("--uuids", default="/opt/docker_projects/qwen2api/secrets/upstream_proxy_uuids")
    ap.add_argument("--out", default="/opt/docker_projects/qwen2api-v2/data/accounts.json")
    ap.add_argument("--mode", choices=["uuid", "plain"], default="uuid",
                    help="uuid: name='<uuid>--acct-NNNN'（配合 account_name_sep）；plain: name='acct-NNNN'")
    ap.add_argument("--limit", type=int, default=0, help="只转换前 N 个有效账号（试点用，0=全部）")
    ap.add_argument("--dry-run", action="store_true", help="只打印统计，不写文件")
    args = ap.parse_args()

    old = load_json(args.old_accounts)
    if not isinstance(old, list):
        print("ERROR: 旧 accounts.json 不是数组，拒绝继续", file=sys.stderr)
        return 2

    uuids = []
    if args.mode == "uuid":
        with open(args.uuids, "r", encoding="utf-8") as f:
            uuids = [x.strip() for x in f.read().split() if x.strip()]
        if not uuids:
            print("ERROR: uuids 文件为空", file=sys.stderr)
            return 2

    out = []
    seen_emails = set()
    skipped = collections.Counter()
    notes = collections.Counter()

    for i, a in enumerate(old, start=1):
        if not isinstance(a, dict):
            skipped["not-object"] += 1
            continue
        email = str(a.get("email") or "").strip()
        pw = str(a.get(FIELD_PASSWORD) or "")
        if not email or "@" not in email:
            skipped["bad-email"] += 1
            continue
        if not pw:
            skipped["empty-password"] += 1
            continue
        key = email.lower()
        if key in seen_emails:
            skipped["duplicate-email"] += 1
            continue
        seen_emails.add(key)

        status = str(a.get("status_code") or "unknown")
        notes[status] += 1
        if args.mode == "uuid":
            name = "%s--acct-%04d" % (uuids[len(out) % len(uuids)], len(out) + 1)
        else:
            name = "acct-%04d" % (len(out) + 1)

        out.append({
            "name": name,
            "email": email,
            FIELD_PASSWORD: pw,
            "note": "old:" + status,
        })
        if args.limit and len(out) >= args.limit:
            break

    print("旧账号总数: %d" % len(old))
    print("转换写出:   %d" % len(out))
    print("跳过:       %s" % (dict(skipped) if skipped else "无"))
    print("旧状态分布: %s" % dict(notes))
    if out:
        print("name 样例:  %s ..." % out[0]["name"])
        if args.mode == "uuid":
            print("出口 uuid 数: %d（按顺序轮转分配）" % len(uuids))

    if args.dry_run:
        print("dry-run：未写文件")
        return 0

    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    tmp = args.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, args.out)
    print("已写出: %s（0600）" % args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
