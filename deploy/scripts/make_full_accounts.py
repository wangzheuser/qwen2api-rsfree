#!/usr/bin/env python3
"""生成全量 3369 账号的 accounts.json（name 前缀用 9 个干净 resin uuid 轮转）。

- 以 accounts.full.json 为基准（3369 条，email 唯一）；
- 当前 accounts.json 里已拿到 token/refresh_token 的账号按 email 合并进来；
- name 统一为 "<clean_uuid>--acct-NNNN"（acct 编号沿用 full 的，唯一）；
- 输出 accounts.full.clean.json（不直接覆盖 accounts.json，人工确认后再切）。
"""
import json
import time
from collections import Counter

D = "/opt/docker_projects/qwen2api-v2/data"
CLEAN = [
    "f218af8d", "34f4ce6e", "7576afe3", "046f3ed3", "bfc03ada",
    "510e69c2", "0edcebaa", "88375417", "1cfe6ccb",
]

full = json.load(open(f"{D}/accounts.full.json"))
cur = json.load(open(f"{D}/accounts.json"))

# 9 个干净 uuid 的完整值（从 full 的 name 前缀里取）
umap = {}
for a in full:
    p = a["name"].split("--")[0]
    k = p[:8]
    if k in CLEAN and k not in umap:
        umap[k] = p
assert len(umap) == 9, umap
uuids = [umap[k] for k in CLEAN]

by_email = {}
for a in cur:
    if a.get("token") or a.get("refresh_token"):
        by_email[a["email"].lower()] = a

out = []
merged = 0
for i, a in enumerate(full):
    suffix = a["name"].split("--", 1)[1]
    item = {
        "name": f"{uuids[i % 9]}--{suffix}",
        "email": a["email"],
        "password": a["password"],
        "note": a.get("note", ""),
    }
    src = by_email.get(a["email"].lower())
    if src:
        if src.get("token"):
            item["token"] = src["token"]
        if src.get("refresh_token"):
            item["refresh_token"] = src["refresh_token"]
        merged += 1
    out.append(item)

names = Counter(x["name"] for x in out)
emails = Counter(x["email"].lower() for x in out)
assert max(names.values()) == 1, "name 不唯一"
assert max(emails.values()) == 1, "email 不唯一"
assert len(out) == 3369

# relay 读 accounts.json 的 idx 0/1 取 email：把当前前两条的 email 排到最前，
# 切换全量后 relay 不换号（否则重启 relay 会换账号、当前会话失效）。
front_emails = [a["email"].lower() for a in cur[:2]]
front, rest = [], []
for a in out:
    e = a["email"].lower()
    if e in front_emails and e not in [x["email"].lower() for x in front]:
        front.append(a)
    else:
        rest.append(a)
front.sort(key=lambda a: front_emails.index(a["email"].lower()))
out = front + rest
print("front emails matched:", len(front))

dst = f"{D}/accounts.full.clean.json"
json.dump(out, open(dst, "w"), ensure_ascii=False, indent=2)
c = Counter(x["name"].split("--")[0][:8] for x in out)
print("wrote", dst, "n=", len(out), "merged_tokens=", merged,
      "with_token=", sum(1 for x in out if x.get("token")),
      "per_uuid_max=", max(c.values()), "at", time.strftime("%Y-%m-%d %H:%M:%S"))
