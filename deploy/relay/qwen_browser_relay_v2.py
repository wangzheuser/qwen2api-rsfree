#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qwen-browser-relay v2：Playwright + Chrome headless 的页面内 fetch 中继（qwen 上游兼容）。

给 rsfree/qwen2api（Go）当 upstream.base_url 用：
  - POST /api/v2/chats/new
  - POST /api/v2/chat/completions?chat_id=...
  - GET  /api/v2/models/
  - DELETE /api/v2/chats/{id}
  - GET  /healthz

原理：每个账号一个 Chrome BrowserContext（同一 Chrome 进程），页面打开 chat.qwen.ai；
请求转发成页面内 fetch（浏览器自动带 baxia 头），SSE 原样透传回 Go 侧。

环境变量：
  ACCOUNTS_FILE   账号清单（默认 /opt/docker_projects/qwen2api-v2/data/accounts.json）
  RELAY_ACCOUNTS  账号下标列表，逗号分隔（默认 "0,1"）
  RELAY_LISTEN    监听（默认 172.17.0.1:8790）
  GOST_YAML       代理认证（默认 /opt/gost/services/gost-7898.yaml）
  CHROME          Chrome 路径（默认 /usr/bin/google-chrome）
  RELAY_VERSION   请求头 version（默认 0.3.67）
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import json
import os
import queue
import re
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

ACCOUNTS_FILE = os.environ.get("ACCOUNTS_FILE", "/opt/docker_projects/qwen2api-v2/data/accounts.json")
IDXS = [int(x) for x in os.environ.get("RELAY_ACCOUNTS", "0,1").split(",") if x.strip() != ""]
LISTEN = os.environ.get("RELAY_LISTEN", "172.17.0.1:8790")
GOST_YAML = os.environ.get("GOST_YAML", "/opt/gost/services/gost-7898.yaml")
CHROME = os.environ.get("CHROME", "/usr/bin/google-chrome")
FRONT_VERSION = os.environ.get("RELAY_VERSION", "0.3.67")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36")

RAW_JS = r"""
(function(){
  if (window.__qwenRaw) return 'already';
  window.__qwenRaw = {
    events: {},
    push(id, kind, data){
      (this.events[id] = this.events[id] || []).push(Object.assign({kind: kind}, data || {}));
    },
    take(id){
      const a = this.events[id] || [];
      this.events[id] = [];
      return a;
    },
    async start(id, req){
      const self = this;
      const push = (k, d) => self.push(id, k, d);
      try {
        const tz = new Date().toString().replace(/[^\x20-\x7E]/g, '');
        const hdr = {
          'Content-Type': req.ctype || 'application/json',
          'Accept': req.accept || '*/*',
          'Accept-Language': 'zh-CN,zh;q=0.9',
          'X-Accel-Buffering': 'no',
          'X-Request-Id': crypto.randomUUID(),
          'Version': req.version || '0.3.67',
          'source': 'web',
          'Timezone': tz,
          'Authorization': 'Bearer ' + (req.token || ''),
        };
        const opts = {method: req.method || 'POST', credentials: 'include', headers: hdr};
        if (req.body !== undefined && req.body !== null && req.method !== 'GET' && req.method !== 'DELETE') {
          opts.body = req.body;
        }
        const resp = await fetch(req.url, opts);
        const ctype = resp.headers.get('content-type') || '';
        push('meta', {status: resp.status, ctype: ctype});
        if (ctype.includes('text/event-stream') && resp.body && resp.body.getReader) {
          const reader = resp.body.getReader();
          const dec = new TextDecoder();
          while (true) {
            const c = await reader.read();
            if (c.done) break;
            if (c.value) push('chunk', {text: dec.decode(c.value, {stream: true})});
          }
          push('done', {});
        } else {
          const text = await resp.text();
          push('body', {text: text});
          push('done', {});
        }
      } catch (e) {
        push('error', {message: String(e)});
      }
    },
  };
  return 'ok';
})()
"""


def load_accounts():
    accs = json.load(open(ACCOUNTS_FILE, encoding="utf-8"))
    out = []
    for i in IDXS:
        if i < len(accs):
            a = accs[i]
            out.append({"idx": i, "name": a.get("name", f"acct-{i}"),
                        "email": a["email"], "password": a["password"]})
    return out


def load_proxy():
    y = open(GOST_YAML, encoding="utf-8").read()
    u = re.search(r'username:\s*"([^"]+)"', y).group(1)
    p = re.search(r'password:\s*"([^"]+)"', y).group(1)
    return u, p


def signin(acc, pu, pp):
    tz = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime(
        "%a %b %d %Y %H:%M:%S GMT+0800")
    bx = f"defaultFY2_load_failed with timeout@@https://chat.qwen.ai@@{int(time.time() * 1000)}"
    body = json.dumps({"email": acc["email"],
                       "password": hashlib.sha256(acc["password"].encode()).hexdigest()})
    hs = {
        "Accept": "application/json, text/plain, */*", "Content-Type": "application/json",
        "Accept-Language": "zh-CN,zh;q=0.9", "User-Agent": UA,
        "Origin": "https://chat.qwen.ai", "Referer": "https://chat.qwen.ai/",
        "source": "web", "version": FRONT_VERSION, "Timezone": tz,
        "X-Request-Id": str(uuid.uuid4()), "X-Accel-Buffering": "no", "bx-v": "2.5.37",
        "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-site",
        "x-request-origin": "https://chat.qwen.ai",
        "sec-ch-ua": '"Not:A-Brand";v="8", "Chromium";v="156", "Google Chrome";v="156"',
        "sec-ch-ua-mobile": "?0", "sec-ch-ua-platform": '"macOS"',
        "bx-ua": bx, "bx-umidtoken": bx,
    }
    cmd = ["curl", "-sS", "-m", "30", "--proxy", f"socks5h://{pu}:{pp}@127.0.0.1:7898", "-X", "POST"]
    for k, v in hs.items():
        cmd += ["-H", f"{k}: {v}"]
    cmd += ["--data-binary", body, "https://auth.qwen.ai/api/v2/auths/signin"]
    out = subprocess.run(cmd, capture_output=True, text=True).stdout
    return json.loads(out)["data"]["access_token"]


def jwt_exp(token: str) -> int:
    try:
        p = token.split(".")[1]
        p += "=" * (-len(p) % 4)
        return int(json.loads(base64.urlsafe_b64decode(p)).get("exp") or 0)
    except Exception:
        return 0


class Relay:
    def __init__(self):
        self.jobs: "queue.Queue[dict]" = queue.Queue()
        self.ready = threading.Event()
        self.error = ""
        self.accounts = load_accounts()
        self.pu, self.pp = load_proxy()
        self.ctxs = []
        # 会话粘性：chat_id -> ctx（chats/new 在哪台 ctx 建的，completions/delete 就必须走同一台）
        self.chat_ctx = {}
        # 视频任务粘性：task_id -> ctx（task/status 查询没有 chat_id，不绑定会轮询到别的账号 → Not_Found）
        self.task_ctx = {}
        self.rr = 0

    def _pick_ctx(self, job: dict):
        url = job["req"].get("url") or ""
        chat_id = ""
        if "chat_id=" in url:
            chat_id = url.split("chat_id=", 1)[1].split("&", 1)[0]
        elif url.startswith("/api/v2/chats/"):
            chat_id = url[len("/api/v2/chats/"):].split("?", 1)[0]
        elif url.startswith("/api/v2/task/status/"):
            tid = url[len("/api/v2/task/status/"):].split("?", 1)[0]
            c = self.task_ctx.get(tid)
            if c is not None:
                return None if c["busy"] else c
        if chat_id and chat_id in self.chat_ctx:
            c = self.chat_ctx[chat_id]
            return None if c["busy"] else c
        n = len(self.ctxs)
        for k in range(n):
            c = self.ctxs[(self.rr + k) % n]
            if not c["busy"]:
                self.rr = (self.rr + k + 1) % n
                return c
        return None

    def run_worker(self):
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    executable_path=CHROME, headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
                    proxy={"server": "http://127.0.0.1:7898", "username": self.pu, "password": self.pp},
                )
                for acc in self.accounts:
                    ctx = browser.new_context(locale="zh-CN", user_agent=UA)
                    page = ctx.new_page()
                    page.goto("https://chat.qwen.ai/", wait_until="domcontentloaded", timeout=90000)
                    time.sleep(2)
                    page.add_script_tag(content=RAW_JS)
                    tok = signin(acc, self.pu, self.pp)
                    page.evaluate("tok => localStorage.setItem('qwen_access_token_state', JSON.stringify({state:{token: tok}}))", tok)
                    self.ctxs.append({"acc": acc, "page": page, "token": tok,
                                      "exp": jwt_exp(tok), "busy": False})
                    print(f"[relay] ctx ready idx={acc['idx']} name={acc['name'][:24]} token_len={len(tok)}", flush=True)
                self.ready.set()
                active = []
                while True:
                    # 1) 有新 job 且有空闲 ctx 就派发（会话粘性：chat_id 绑定的 ctx 必须空闲）
                    while True:
                        try:
                            job = self.jobs.get_nowait()
                        except queue.Empty:
                            break
                        c = self._pick_ctx(job)
                        if c is None:
                            self.jobs.put(job)
                            break
                        c["busy"] = True
                        job["ctx"] = c
                        try:
                            if c["exp"] < time.time() + 60:
                                c["token"] = signin(c["acc"], self.pu, self.pp)
                                c["exp"] = jwt_exp(c["token"])
                                c["page"].evaluate(
                                    "tok => localStorage.setItem('qwen_access_token_state', JSON.stringify({state:{token: tok}}))",
                                    c["token"])
                            req = dict(job["req"])
                            req["token"] = c["token"]
                            c["page"].evaluate(
                                "([id, req]) => { window.__qwenRaw.start(id, req); }", [job["id"], req])
                            active.append((job, c))
                        except Exception as exc:  # noqa: BLE001
                            c["busy"] = False
                            job["out"].put({"kind": "error", "message": f"dispatch: {exc}"})
                            job["out"].put({"kind": "__end__"})
                    # 2) 轮询活跃 job
                    for item in list(active):
                        job, c = item
                        try:
                            evs = c["page"].evaluate("(id) => window.__qwenRaw.take(id)", job["id"])
                        except Exception as exc:  # noqa: BLE001
                            evs = [{"kind": "error", "message": f"take: {exc}"}]
                        for ev in evs or []:
                            job["out"].put(ev)
                            if ev.get("kind") in ("done", "error"):
                                c["busy"] = False
                                active.remove(item)
                                break
                    time.sleep(0.03)
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc)
            self.ready.set()
            print(f"[relay] worker fatal: {exc}", flush=True)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    relay: Relay = None

    def log_message(self, *args):
        pass

    def _json(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        p = urlparse(self.path)
        if p.path.startswith("/healthz"):
            self._json({"ok": self.relay.ready.is_set() and not self.relay.error,
                        "error": self.relay.error,
                        "contexts": [c["acc"]["name"][:24] for c in self.relay.ctxs]})
            return
        if p.path.startswith("/api/v2/"):
            self._proxy("GET", p, b"")
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        p = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n > 0 else b""
        if p.path.startswith("/api/v2/"):
            self._proxy("POST", p, body)
            return
        self._json({"error": "not found"}, 404)

    def do_DELETE(self):
        p = urlparse(self.path)
        if p.path.startswith("/api/v2/chats/"):
            self._proxy("DELETE", p, b"")
            return
        self._json({"error": "not found"}, 404)

    def _proxy(self, method, p, body: bytes):
        req = {
            "method": method,
            "url": p.path + (("?" + p.query) if p.query else ""),
            "ctype": self.headers.get("Content-Type") or "application/json",
            "accept": self.headers.get("Accept") or "*/*",
            "version": FRONT_VERSION,
            "body": body.decode("utf-8", "replace") if body else None,
        }
        job = {"id": uuid.uuid4().hex, "req": req, "out": queue.Queue()}
        self.relay.jobs.put(job)
        out: queue.Queue = job["out"]
        # 等第一个事件（meta / error）
        try:
            first = out.get(timeout=120)
        except queue.Empty:
            self._json({"error": "relay timeout"}, 504)
            return
        if first.get("kind") == "error":
            self._json({"error": first.get("message", "relay error")}, 502)
            return
        status = int(first.get("status") or 200)
        ctype = str(first.get("ctype") or "")
        if ctype.startswith("text/event-stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            while True:
                try:
                    ev = out.get(timeout=180)
                except queue.Empty:
                    break
                k = ev.get("kind")
                if k == "chunk":
                    try:
                        self.wfile.write(ev.get("text", "").encode("utf-8"))
                        self.wfile.flush()
                    except Exception:
                        pass
                elif k == "error":
                    try:
                        self.wfile.write(
                            ("data: " + json.dumps({"error": {"message": ev.get("message", "error")}}) + "\n\n").encode())
                        self.wfile.flush()
                    except Exception:
                        pass
                    break
                elif k == "done":
                    break
            try:
                self.wfile.flush()
            except Exception:
                pass
            return
        # JSON 响应：等 body + done
        body_text = ""
        err = None
        while True:
            try:
                ev = out.get(timeout=120)
            except queue.Empty:
                err = "relay timeout"
                break
            k = ev.get("kind")
            if k == "body":
                body_text += ev.get("text", "")
            elif k == "error":
                err = ev.get("message", "error")
            elif k == "done":
                break
        if err:
            self._json({"error": err}, 502)
            return
        # 会话粘性：chats/new 建出来的 chat_id 绑定到处理它的 ctx
        if p.path.startswith("/api/v2/chats/new") and body_text:
            try:
                cid = json.loads(body_text).get("data", {}).get("id")
                if cid and job.get("ctx") is not None:
                    self.relay.chat_ctx[cid] = job["ctx"]
            except Exception:
                pass
        if method == "DELETE" and p.path.startswith("/api/v2/chats/"):
            self.relay.chat_ctx.pop(p.path[len("/api/v2/chats/"):], None)
        # 视频任务粘性：提交响应里的 task_id 绑定到处理它的 ctx
        # （/api/v2/task/status/{id} 查询没有 chat_id，不绑定会轮询到别的账号 → Not_Found）
        if method == "POST" and p.path.startswith("/api/v2/chat/completions") and body_text:
            try:
                o = json.loads(body_text)
                d = o.get("data") or {}
                tid = d.get("task_id") or ""
                if not tid:
                    for m in (d.get("messages") or []):
                        w = ((m.get("extra") or {}).get("wanx") or {})
                        if w.get("task_id"):
                            tid = w["task_id"]
                            break
                if tid and job.get("ctx") is not None:
                    self.relay.task_ctx[tid] = job["ctx"]
            except Exception:
                pass
        raw = body_text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype or "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def main():
    host, _, port = LISTEN.partition(":")
    relay = Relay()
    Handler.relay = relay
    threading.Thread(target=relay.run_worker, daemon=True).start()
    relay.ready.wait(timeout=180)
    if relay.error:
        print(f"[relay] 启动失败: {relay.error}", flush=True)
    srv = ThreadingHTTPServer((host or "127.0.0.1", int(port or 8790)), Handler)
    print(f"[relay] listening http://{host}:{port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
