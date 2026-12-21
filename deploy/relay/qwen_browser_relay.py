#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qwen-browser-relay：用 Playwright + Chrome headless 的“页面内 fetch”调 chat.qwen.ai。

背景：上游对 /api/v2/chat/completions 有端点级 WAF（纯 HTTP 客户端全被滑块挡）。
webai2api 的做法是每账号一个隐藏 WebView2 窗口，页面里 fetch（浏览器自动带 baxia 头）。
本脚本用 headless Chrome 复刻这条链路，先做 1 个账号的最小可用版：
  - 单 Chrome + 单 context/page
  - 启动时 signin 拿 access_token，注入页面 localStorage
  - 请求走页面内 fetch（chats/new -> chat/completions），SSE 逐帧回传
  - 对外暴露 OpenAI 兼容 /v1/chat/completions + /v1/models + /healthz

用法：
  /opt/qwen-browser-test/.venv/bin/python qwen_browser_relay.py
环境变量：
  ACCOUNTS_FILE  账号清单（默认 /opt/docker_projects/qwen2api-v2/data/accounts.json）
  GOST_YAML      代理认证（默认 /opt/gost/services/gost-7898.yaml）
  RELAY_LISTEN   监听地址（默认 127.0.0.1:8790）
  RELAY_ACCOUNT  账号下标（默认 0）
  RELAY_MODEL    默认模型（默认 qwen3.7-plus）
"""

from __future__ import annotations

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
GOST_YAML = os.environ.get("GOST_YAML", "/opt/gost/services/gost-7898.yaml")
LISTEN = os.environ.get("RELAY_LISTEN", "127.0.0.1:8790")
ACCOUNT_IDX = int(os.environ.get("RELAY_ACCOUNT", "0"))
DEFAULT_MODEL = os.environ.get("RELAY_MODEL", "qwen3.7-plus")
CHROME = os.environ.get("CHROME", "/usr/bin/google-chrome")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36")
FRONT_VERSION = os.environ.get("RELAY_VERSION", "0.3.67")
RELAY_TOKEN = os.environ.get("RELAY_TOKEN", "")  # 空 = 不鉴权（只绑 127.0.0.1）

# ── 页面内 JS：fetch + SSE 解析，事件放 window.__qwenRelay.events[reqId] ──
RELAY_JS = r"""
(function(){
  if (window.__qwenRelay) return 'already';
  window.__qwenRelay = {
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
        const token = req.token || '';
        if (!token) { push('error', {message: 'missing token'}); return; }
        const base = (req.base_url || 'https://chat.qwen.ai').replace(/\/+$/, '');
        const tz = new Date().toString().replace(/[^\x20-\x7E]/g, '');
        const hdr = {
          'Content-Type': 'application/json',
          'Accept': 'application/json',
          'X-Accel-Buffering': 'no',
          'X-Request-Id': crypto.randomUUID(),
          'Version': req.version || '0.3.67',
          'source': 'web',
          'Timezone': tz,
          'Authorization': 'Bearer ' + token,
        };
        const model = req.model || 'qwen3.7-plus';

        // 1) 建会话（如未给 chat_id）
        let chatId = req.chat_id || '';
        if (!chatId) {
          const r = await fetch(base + '/api/v2/chats/new', {
            method: 'POST', credentials: 'include',
            headers: Object.assign({}, hdr, {'Accept': 'application/json, text/plain, */*'}),
            body: JSON.stringify({
              chatId: '', models: [model], project_id: '',
              timestamp: Date.now(), chat_type: 't2t', chat_mode: 'normal',
            }),
          });
          const txt = await r.text();
          let j = null; try { j = JSON.parse(txt); } catch (e) {}
          if (!j || !j.data || !j.data.id) {
            push('error', {message: 'chats/new 失败', status: r.status, body: txt.slice(0, 300)});
            return;
          }
          chatId = j.data.id;
        }
        push('meta', {chat_id: chatId});

        // 2) 提交消息
        const now = Math.floor(Date.now() / 1000);
        const feature = {
          thinking_enabled: !!req.thinking_enabled,
          output_schema: 'phase', research_mode: 'normal',
          auto_thinking: !!req.auto_thinking,
          thinking_mode: req.thinking_mode || (req.auto_thinking ? 'Auto' : (req.thinking_enabled ? 'Thinking' : 'Fast')),
          thinking_format: 'summary',
          auto_search: !!req.auto_search,
        };
        const msg = {
          id: null, fid: crypto.randomUUID(), parentId: null,
          childrenIds: [crypto.randomUUID()], role: 'user',
          content: req.prompt || '', user_action: 'chat', files: [],
          timestamp: now, models: [model], model: '', chat_type: 't2t',
          sub_chat_type: 't2t', feature_config: feature,
          extra: {meta: {subChatType: 't2t'}}, parent_id: null,
        };
        const body = {
          stream: true, version: '2.1', incremental_output: true,
          chatId: chatId, parentId: '', chat_id: chatId, chat_mode: 'normal',
          model: model, parent_id: null, messages: [msg], timestamp: now,
        };
        const resp = await fetch(base + '/api/v2/chat/completions?chat_id=' + encodeURIComponent(chatId), {
          method: 'POST', credentials: 'include', headers: hdr, body: JSON.stringify(body),
        });
        const ctype = resp.headers.get('content-type') || '';
        if (!ctype.includes('text/event-stream')) {
          const txt = await resp.text();
          push('error', {message: '非 SSE 响应（可能 WAF 挑战）', status: resp.status, body: txt.slice(0, 500)});
          return;
        }
        if (!resp.body || !resp.body.getReader) {
          push('error', {message: '浏览器不支持流式读取'});
          return;
        }
        const reader = resp.body.getReader();
        const dec = new TextDecoder();
        let buf = '';
        let sawDone = false;
        let answerChars = 0;
        while (!sawDone) {
          const chunk = await reader.read();
          if (chunk.value) buf += dec.decode(chunk.value, {stream: true});
          let idx;
          while ((idx = buf.indexOf('\n')) >= 0) {
            let line = buf.slice(0, idx); buf = buf.slice(idx + 1);
            line = line.replace(/\r$/, '').trim();
            if (!line.startsWith('data:')) continue;
            const raw = line.slice(5).trim();
            if (!raw || raw === '[DONE]') continue;
            let ev; try { ev = JSON.parse(raw); } catch (e) { continue; }
            if (ev.error || ev.success === false) {
              const d = (ev && ev.data) || {};
              push('error', {message: String(d.details || d.code || d.message || ev.message || raw).slice(0, 500)});
              return;
            }
            if (ev['response.created']) {
              const c = ev['response.created'];
              push('meta', {chat_id: c.chat_id || chatId, response_id: c.response_id || ''});
              continue;
            }
            const choices = ev.choices || [];
            for (const ch of choices) {
              const d = ch.delta || {};
              const phase = d.phase || '';
              if (phase === 'thinking_summary') {
                const extra = d.extra || {};
                const thought = (extra.summary_thought && extra.summary_thought.content) || [];
                const title = (extra.summary_title && extra.summary_title.content) || [];
                for (const t of title.concat(thought)) push('reasoning', {content: String(t)});
              } else if (phase === 'answer' || phase === '' || !phase) {
                let piece = '';
                if (typeof d.content === 'string') piece = d.content;
                else if (Array.isArray(d.content)) piece = d.content.map(x => typeof x === 'string' ? x : (x && x.text) || '').join('');
                else if (d.content && typeof d.content.text === 'string') piece = d.content.text;
                if (piece) { answerChars += piece.length; push('delta', {content: piece}); }
              }
              if (typeof d.reasoning_content === 'string' && d.reasoning_content) {
                push('reasoning', {content: d.reasoning_content});
              }
              if (ch.finish_reason) {
                if (answerChars > 0) sawDone = true;
              }
            }
          }
          if (chunk.done) sawDone = true;
        }
        push('done', {chat_id: chatId});
      } catch (e) {
        push('error', {message: String(e)});
      }
    },
  };
  return 'ok';
})()
"""


def load_account(idx: int) -> dict:
    accs = json.load(open(ACCOUNTS_FILE, encoding="utf-8"))
    if idx >= len(accs):
        raise SystemExit(f"账号下标 {idx} 越界（共 {len(accs)}）")
    a = accs[idx]
    return {"email": a["email"], "password": a["password"], "name": a.get("name", "")}


def load_proxy():
    y = open(GOST_YAML, encoding="utf-8").read()
    u = re.search(r'username:\s*"([^"]+)"', y).group(1)
    p = re.search(r'password:\s*"([^"]+)"', y).group(1)
    return u, p


def signin(acc: dict, pu: str, pp: str) -> str:
    tz = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime(
        "%a %b %d %Y %H:%M:%S GMT+0800")
    bx = f"defaultFY2_load_failed with timeout@@https://chat.qwen.ai@@{int(time.time() * 1000)}"
    body = json.dumps({"email": acc["email"], "password": hashlib.sha256(acc["password"].encode()).hexdigest()})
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
    j = json.loads(out)
    return j["data"]["access_token"]


def jwt_exp(token: str) -> int:
    try:
        import base64
        p = token.split(".")[1]
        p += "=" * (-len(p) % 4)
        return int(json.loads(base64.urlsafe_b64decode(p)).get("exp") or 0)
    except Exception:
        return 0


class Relay:
    def __init__(self) -> None:
        self.jobs: "queue.Queue[dict]" = queue.Queue()
        self.ready = threading.Event()
        self.error = ""
        self.account = load_account(ACCOUNT_IDX)
        self.pu, self.pp = load_proxy()
        self.token = ""
        self.token_at = 0.0

    def refresh_token(self, force: bool = False) -> str:
        now = time.time()
        if not force and self.token and jwt_exp(self.token) > now + 90:
            return self.token
        self.token = signin(self.account, self.pu, self.pp)
        self.token_at = now
        return self.token

    # ── worker：主线程（Playwright sync API 只能在创建它的线程用）──
    def run_worker(self) -> None:
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    executable_path=CHROME, headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
                    proxy={"server": "http://127.0.0.1:7898", "username": self.pu, "password": self.pp},
                )
                ctx = browser.new_context(locale="zh-CN", user_agent=UA)
                page = ctx.new_page()
                page.goto("https://chat.qwen.ai/", wait_until="domcontentloaded", timeout=90000)
                time.sleep(3)
                page.add_script_tag(content=RELAY_JS)
                self.token = self.refresh_token(force=True)
                page.evaluate("tok => localStorage.setItem('qwen_access_token_state', JSON.stringify({state:{token: tok}}))", self.token)
                self.ready.set()
                print(f"[relay] ready account={self.account['name'][:24]} token_len={len(self.token)}", flush=True)

                while True:
                    job = self.jobs.get()
                    try:
                        self._handle_job(page, job)
                    except Exception as exc:  # noqa: BLE001
                        job["out"].put({"kind": "error", "message": f"worker: {exc}"})
                        job["out"].put({"kind": "__end__"})
        except Exception as exc:  # noqa: BLE001
            self.error = str(exc)
            self.ready.set()
            print(f"[relay] worker fatal: {exc}", flush=True)

    def _handle_job(self, page, job: dict) -> None:
        out: queue.Queue = job["out"]
        req = dict(job["req"])
        try:
            req["token"] = self.refresh_token()
        except Exception as exc:  # noqa: BLE001
            out.put({"kind": "error", "message": f"signin: {exc}"})
            out.put({"kind": "__end__"})
            return
        req_id = job["id"]
        page.evaluate("([id, req]) => { window.__qwenRelay.start(id, req); }", [req_id, req])
        deadline = time.time() + 180
        while time.time() < deadline:
            evs = page.evaluate("(id) => window.__qwenRelay.take(id)", req_id)
            for ev in evs or []:
                out.put(ev)
                if ev.get("kind") in ("done", "error"):
                    out.put({"kind": "__end__"})
                    return
            time.sleep(0.05)
        out.put({"kind": "error", "message": "relay timeout 180s"})
        out.put({"kind": "__end__"})


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    relay: Relay = None  # set in main

    def log_message(self, *args):
        pass

    def _auth_ok(self) -> bool:
        if not RELAY_TOKEN:
            return True
        return (self.headers.get("Authorization") or "") == f"Bearer {RELAY_TOKEN}"

    def _json(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.startswith("/healthz"):
            self._json({"ok": self.relay.ready.is_set() and not self.relay.error,
                        "error": self.relay.error, "account": self.relay.account["name"][:24]})
            return
        if self.path.startswith("/v1/models"):
            self._json({"object": "list", "data": [
                {"id": m, "object": "model", "owned_by": "qwen-browser-relay"}
                for m in ("qwen3.7-plus", "qwen3.8-max", "qwen3.8-omni-flash")
            ]})
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self.path.startswith("/v1/chat/completions"):
            self._json({"error": "not found"}, 404)
            return
        if not self._auth_ok():
            self._json({"error": "unauthorized"}, 401)
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception as exc:  # noqa: BLE001
            self._json({"error": f"bad json: {exc}"}, 400)
            return
        model = body.get("model") or DEFAULT_MODEL
        msgs = body.get("messages") or []
        stream = bool(body.get("stream"))
        sys_text = "\n".join(self._text(m) for m in msgs if m.get("role") == "system")
        user_msgs = [self._text(m) for m in msgs if m.get("role") == "user"]
        prompt = user_msgs[-1] if user_msgs else ""
        if sys_text:
            prompt = sys_text + "\n\n" + prompt
        req = {
            "model": model,
            "prompt": prompt,
            "base_url": "https://chat.qwen.ai",
            "version": FRONT_VERSION,
            "thinking_enabled": False,
            "auto_thinking": True,
            "auto_search": False,
        }
        job = {"id": uuid.uuid4().hex, "req": req, "out": queue.Queue()}
        self.relay.jobs.put(job)
        cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        created = int(time.time())
        if stream:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self._sse({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                       "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]})
            text = ""
            while True:
                ev = job["out"].get()
                kind = ev.get("kind")
                if kind == "delta":
                    text += ev.get("content", "")
                    self._sse({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                               "choices": [{"index": 0, "delta": {"content": ev.get("content", "")}, "finish_reason": None}]})
                elif kind == "reasoning":
                    self._sse({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                               "choices": [{"index": 0, "delta": {"reasoning_content": ev.get("content", "")}, "finish_reason": None}]})
                elif kind == "error":
                    self._sse({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                               "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                               "error": {"message": ev.get("message", "error")}})
                    self._raw(b"data: [DONE]\n\n")
                    break
                elif kind == "__end__":
                    self._sse({"id": cid, "object": "chat.completion.chunk", "created": created, "model": model,
                               "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                    self._raw(b"data: [DONE]\n\n")
                    break
        else:
            text = ""
            reasoning = ""
            err = None
            while True:
                ev = job["out"].get()
                kind = ev.get("kind")
                if kind == "delta":
                    text += ev.get("content", "")
                elif kind == "reasoning":
                    reasoning += ev.get("content", "")
                elif kind == "error":
                    err = ev.get("message", "error")
                elif kind == "__end__":
                    break
            if err:
                self._json({"error": {"message": err}}, 502)
                return
            msg = {"role": "assistant", "content": text}
            if reasoning:
                msg["reasoning_content"] = reasoning
            self._json({"id": cid, "object": "chat.completion", "created": created, "model": model,
                        "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}})

    @staticmethod
    def _text(m: dict) -> str:
        c = m.get("content")
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            return "".join(x.get("text", "") for x in c if isinstance(x, dict))
        return ""

    def _sse(self, obj: dict):
        self._raw(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8"))

    def _raw(self, data: bytes):
        try:
            self.wfile.write(data)
            self.wfile.flush()
        except Exception:
            pass


def main():
    host, _, port = LISTEN.partition(":")
    relay = Relay()
    Handler.relay = relay
    threading.Thread(target=relay.run_worker, daemon=True).start()
    relay.ready.wait(timeout=120)
    if relay.error:
        print(f"[relay] 启动失败: {relay.error}", flush=True)
    srv = ThreadingHTTPServer((host or "127.0.0.1", int(port or 8790)), Handler)
    print(f"[relay] listening http://{host}:{port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
