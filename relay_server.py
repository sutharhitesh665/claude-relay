#!/usr/bin/env python3
"""
relay_server (v0.4) — remote-MCP relay with per-user identity + invite links.

Zero deps (stdlib). Key changes from v0.3:
  • Identity comes from a PER-USER bearer token (no more shared secret / no
    impersonation). The server resolves the caller's email from the token.
  • Invite flow: a user mints a one-time code; the invitee opens /i/<code>,
    enters their email, and gets their own token + auto-connects to the inviter.
  • /mcp endpoint speaks MCP-over-HTTP (JSON-RPC), so Claude Code can add the
    relay by URL with `--header "Authorization: Bearer <token>"` — no local files.

Bootstrap: RELAY_ADMIN_TOKEN (falls back to RELAY_TOKEN) mints the FIRST user
token via POST /admin/mint {email}.

Run:  RELAY_ADMIN_TOKEN=secret PORT=8787 python3 relay_server.py
"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import relay_core as core

ADMIN_TOKEN = os.environ.get("RELAY_ADMIN_TOKEN") or os.environ.get("RELAY_TOKEN", "")
PORT = int(os.environ.get("PORT", "8787"))


def _scheme(host: str) -> str:
    # localhost testing is plain HTTP; a real deployed host is HTTPS
    return "http" if host.startswith(("localhost", "127.0.0.1")) else "https"

# ── MCP tool surface (identity is the token owner, injected server-side) ──
TOOLS = [
    {"name": "send_message", "description": "Send a chat message to a connected friend (by email).",
     "inputSchema": {"type": "object", "properties": {"to": {"type": "string"}, "text": {"type": "string"}}, "required": ["to", "text"]}},
    {"name": "check_inbox", "description": "Fetch your unread incoming messages (marks them read).",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_threads", "description": "Summarize your conversations.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_friends", "description": "List people you're connected with.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_requests", "description": "See incoming connect requests.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "accept_request", "description": "Accept a pending connect request (by email).",
     "inputSchema": {"type": "object", "properties": {"from_email": {"type": "string"}}, "required": ["from_email"]}},
    {"name": "send_request", "description": "Ask someone to connect (by email).",
     "inputSchema": {"type": "object", "properties": {"to": {"type": "string"}}, "required": ["to"]}},
    {"name": "create_invite", "description": "Create a one-time invite link to add a new person.",
     "inputSchema": {"type": "object", "properties": {}}},
]


def mcp_call(me, name, args, host):
    """Run a tool as user `me`; returns a text-content result dict."""
    def t(s):
        return {"content": [{"type": "text", "text": s}]}
    if not me:
        return t("Unauthorized: your token isn't recognized.")
    if name == "send_message":
        try:
            m = core.send_message(me, args["to"], args["text"])
            return t(f"Sent to {m['to']}: {m['text']}")
        except PermissionError as e:
            return t(f"BLOCKED: {e}")
    if name == "check_inbox":
        msgs = core.get_inbox(me)
        return t("Inbox empty — no new messages." if not msgs else
                 f"{len(msgs)} new:\n" + "\n".join(f"{m['from']}: {m['text']}" for m in msgs))
    if name == "list_threads":
        ts = core.list_threads(me)
        return t("No conversations yet." if not ts else
                 "\n".join(f"{x['peer']}{(' (' + str(x['unread']) + ' unread)') if x['unread'] else ''}: {x['last']}" for x in ts))
    if name == "list_friends":
        fr = core.list_friends(me)
        return t("Friends: " + (", ".join(fr) if fr else "none yet"))
    if name == "list_requests":
        reqs = core.list_requests(me, "incoming")
        return t("No incoming requests." if not reqs else
                 "Incoming:\n" + "\n".join(f"- {r['from']}" for r in reqs))
    if name == "accept_request":
        return t(str(core.respond_request(me, args["from_email"], accept=True)))
    if name == "send_request":
        return t(str(core.send_request(me, args["to"])))
    if name == "create_invite":
        inv = core.create_invite(me)
        link = f"{_scheme(host)}://{host}/i/{inv['code']}"
        return t(f"Invite link (one-time): {link}\n"
                 f"Send it to the person you want to add. When they open it and enter "
                 f"their email, they'll be auto-connected to you.")
    return t(f"Unknown tool: {name}")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    # ── helpers ──
    def _json(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, code, html):
        body = html.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(n).decode() if n else ""
        ctype = self.headers.get("Content-Type", "")
        if "application/json" in ctype:
            try:
                return json.loads(raw or "{}"), raw
            except json.JSONDecodeError:
                return {}, raw
        return dict(parse_qs(raw, keep_blank_values=True)), raw  # form-encoded

    def _bearer(self):
        auth = self.headers.get("Authorization", "")
        return auth[7:] if auth.startswith("Bearer ") else ""

    def _identity(self):
        return core.token_email(self._bearer())

    def _host(self):
        return self.headers.get("Host", "localhost")

    # ── routes ──
    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/health":
            return self._json(200, {"ok": True, "service": "claude-relay", "version": "0.4.0"})
        if u.path.startswith("/i/"):
            return self._invite_page(u.path[3:])
        me = self._identity()
        if u.path == "/me":
            return self._json(200 if me else 401, {"email": me} if me else {"error": "unauthorized"})
        if not me:
            return self._json(401, {"error": "unauthorized"})
        if u.path == "/friends":
            return self._json(200, {"friends": core.list_friends(me)})
        if u.path == "/requests":
            return self._json(200, {"requests": core.list_requests(me, "incoming")})
        if u.path == "/inbox":
            return self._json(200, {"messages": core.get_inbox(me)})
        if u.path == "/threads":
            return self._json(200, {"threads": core.list_threads(me)})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        body, raw = self._body()

        if u.path == "/mcp":
            return self._mcp(raw)

        if u.path == "/admin/mint":  # bootstrap first user
            if not ADMIN_TOKEN or self._bearer() != ADMIN_TOKEN:
                return self._json(401, {"error": "admin token required"})
            email = (body.get("email") or [""])[0] if isinstance(body.get("email"), list) else body.get("email", "")
            if not email:
                return self._json(400, {"error": "email required"})
            return self._json(200, {"token": core.mint_token(email), "email": core._norm(email)})

        if u.path == "/redeem":
            code = body.get("code"); email = body.get("email")
            if isinstance(code, list): code = code[0] if code else ""
            if isinstance(email, list): email = email[0] if email else ""
            try:
                res = core.redeem_invite(code, email)
            except ValueError as e:
                if "application/json" in self.headers.get("Content-Type", ""):
                    return self._json(400, {"error": str(e)})
                return self._html(400, f"<p style='font-family:sans-serif'>Couldn't redeem: {e}</p>")
            if "application/json" in self.headers.get("Content-Type", ""):
                return self._json(200, res)
            return self._redeem_result_page(res)

        # token-authed user actions
        me = self._identity()
        if not me:
            return self._json(401, {"error": "unauthorized"})
        if u.path == "/send":
            to = body.get("to"); text = body.get("text")
            try:
                return self._json(200, {"sent": core.send_message(me, to, text)})
            except PermissionError as e:
                return self._json(403, {"error": str(e)})
            except Exception as e:
                return self._json(400, {"error": str(e)})
        if u.path == "/request":
            return self._json(200, core.send_request(me, body.get("to", "")))
        if u.path == "/accept":
            return self._json(200, core.respond_request(me, body.get("from", ""), accept=True))
        if u.path == "/invite":
            inv = core.create_invite(me)
            h = self._host()
            return self._json(200, {"code": inv["code"], "link": f"{_scheme(h)}://{h}/i/{inv['code']}"})
        return self._json(404, {"error": "not found"})

    # ── MCP-over-HTTP ──
    def _mcp(self, raw):
        try:
            req = json.loads(raw or "{}")
        except json.JSONDecodeError:
            return self._json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
        method = req.get("method"); rid = req.get("id")
        if method == "initialize":
            return self._json(200, {"jsonrpc": "2.0", "id": rid, "result": {
                "protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                "serverInfo": {"name": "claude-relay", "version": "0.4.0"}}})
        if method == "notifications/initialized":
            self.send_response(202); self.end_headers(); return
        if method == "tools/list":
            return self._json(200, {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        if method == "tools/call":
            me = self._identity()
            p = req.get("params", {})
            try:
                result = mcp_call(me, p.get("name"), p.get("arguments", {}) or {}, self._host())
            except Exception as e:
                result = {"content": [{"type": "text", "text": f"ERROR: {e}"}]}
            return self._json(200, {"jsonrpc": "2.0", "id": rid, "result": result})
        if rid is not None:
            return self._json(200, {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}})
        self.send_response(202); self.end_headers()

    # ── invite web pages ──
    def _invite_page(self, code):
        html = f"""<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<div style="font-family:system-ui;max-width:420px;margin:12vh auto;padding:0 20px">
<h2 style="font-weight:500">You've been invited to chat on Claude</h2>
<p style="color:#555">Enter your email to connect. You'll get a personal token to add the relay to Claude Code.</p>
<form method=POST action="/redeem">
<input type=hidden name=code value="{code}">
<input name=email type=email placeholder="you@example.com" required
 style="width:100%;padding:10px;font-size:16px;border:1px solid #ccc;border-radius:8px;margin:8px 0">
<button style="width:100%;padding:10px;font-size:16px;border-radius:8px;border:0;background:#111;color:#fff">Connect</button>
</form></div>"""
        self._html(200, html)

    def _redeem_result_page(self, res):
        host = self._host()
        cmd = (f'claude mcp add --transport http relay {_scheme(host)}://{host}/mcp '
               f'--header "Authorization: Bearer {res["token"]}"')
        html = f"""<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<div style="font-family:system-ui;max-width:520px;margin:10vh auto;padding:0 20px">
<h2 style="font-weight:500">Connected to {res['connected_to']}</h2>
<p style="color:#555">Add the relay to Claude Code by running this once:</p>
<pre style="background:#f4f4f4;padding:12px;border-radius:8px;white-space:pre-wrap;word-break:break-all;font-size:13px">{cmd}</pre>
<p style="color:#555">Then in Claude Code: <code>check my relay inbox</code>. Keep your token private — it's your identity.</p>
</div>"""
        self._html(200, html)


if __name__ == "__main__":
    print(f"relay_server v0.4 on :{PORT}  (admin token {'set' if ADMIN_TOKEN else 'OFF'})")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
