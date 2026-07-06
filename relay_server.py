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


CHAT_HTML = """<!doctype html>
<html lang=en>
<head>
<meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,maximum-scale=1">
<title>Relay chat</title>
<style>
  *{box-sizing:border-box;margin:0;padding:0}
  body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:#f5f5f4;color:#1c1c1a;height:100vh;display:flex;flex-direction:column}
  .hidden{display:none!important}
  /* login */
  #login{max-width:400px;margin:14vh auto;padding:0 20px;text-align:center}
  #login h1{font-weight:500;font-size:22px;margin-bottom:8px}
  #login p{color:#666;margin-bottom:16px;font-size:14px}
  input,button{font:inherit}
  #token{width:100%;padding:11px;border:1px solid #ccc;border-radius:10px;font-size:15px;margin-bottom:10px}
  .btn{padding:11px 16px;border:0;border-radius:10px;background:#111;color:#fff;font-size:15px;cursor:pointer}
  .btn.ghost{background:#eee;color:#111}
  /* app */
  header{display:flex;align-items:center;gap:8px;padding:10px 14px;background:#fff;border-bottom:1px solid #e5e5e2}
  header .me{font-weight:500;font-size:14px;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  header .icon{border:0;background:#f0f0ee;border-radius:8px;padding:7px 10px;font-size:13px;cursor:pointer;color:#333}
  .friends{display:flex;gap:8px;padding:10px 12px;overflow-x:auto;background:#fff;border-bottom:1px solid #e5e5e2}
  .chip{flex:0 0 auto;padding:7px 12px;border-radius:999px;background:#f0f0ee;border:1px solid transparent;font-size:13px;cursor:pointer;white-space:nowrap}
  .chip.active{background:#111;color:#fff}
  .chip .dot{display:inline-block;width:7px;height:7px;border-radius:50%;background:#e24b4a;margin-left:6px;vertical-align:1px}
  #thread{flex:1;overflow-y:auto;padding:14px;display:flex;flex-direction:column;gap:8px}
  .msg{max-width:78%;padding:8px 12px;border-radius:14px;font-size:15px;line-height:1.35;word-wrap:break-word}
  .msg.them{align-self:flex-start;background:#fff;border:1px solid #e5e5e2;border-bottom-left-radius:4px}
  .msg.me{align-self:flex-end;background:#111;color:#fff;border-bottom-right-radius:4px}
  .msg .t{display:block;font-size:11px;opacity:.55;margin-top:3px}
  .empty{color:#999;text-align:center;margin:auto;font-size:14px}
  .composer{display:flex;gap:8px;padding:10px 12px;background:#fff;border-top:1px solid #e5e5e2}
  .composer input{flex:1;padding:11px 14px;border:1px solid #ccc;border-radius:999px;font-size:15px}
  .composer button{border:0;background:#111;color:#fff;border-radius:999px;padding:0 18px;font-size:15px;cursor:pointer}
  .composer button:disabled{opacity:.4}
</style>
</head>
<body>
<div id=login>
  <h1>Relay chat</h1>
  <p>Paste your personal token to open your chats.</p>
  <input id=token type=text placeholder="usr_..." autocomplete=off>
  <button class=btn onclick=doLogin()>Open chat</button>
</div>

<div id=app class=hidden style="flex:1;display:flex;flex-direction:column;min-height:0">
  <header>
    <span class=me id=meLabel></span>
    <button class=icon onclick=doInvite()>+ Invite</button>
    <button class=icon onclick=logout()>Sign out</button>
  </header>
  <div class=friends id=friends></div>
  <div id=thread></div>
  <div class=composer>
    <input id=box placeholder="Message" onkeydown="if(event.key==='Enter')send()">
    <button id=sendBtn onclick=send()>Send</button>
  </div>
</div>

<script>
let TOKEN=null, ME=null, PEER=null, timer=null;
const $=id=>document.getElementById(id);
async function api(path,opts){
  opts=opts||{}; opts.headers=Object.assign({'Authorization':'Bearer '+TOKEN},opts.headers||{});
  const r=await fetch(path,opts); if(!r.ok) throw new Error(r.status); return r.json();
}
function esc(s){const d=document.createElement('div');d.textContent=s;return d.innerHTML;}
function time(ts){const d=new Date(ts*1000);return d.toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'});}

async function doLogin(){
  const tok=$('token').value.trim(); if(!tok)return;
  TOKEN=tok;
  try{ const me=await api('/me'); ME=me.email; }
  catch(e){ alert('That token was not recognized.'); TOKEN=null; return; }
  localStorage.setItem('relay_token',tok);
  $('login').classList.add('hidden'); $('app').classList.remove('hidden');
  $('meLabel').textContent=ME;
  await loadFriends(); if(PEER) await loadThread();
  timer=setInterval(tick,3000);
}
function logout(){ localStorage.removeItem('relay_token'); location.hash=''; location.reload(); }

async function loadFriends(){
  let friends=[], threads=[];
  try{ friends=(await api('/friends')).friends; }catch(e){}
  try{ threads=(await api('/threads')).threads; }catch(e){}
  const unread={}; threads.forEach(t=>unread[t.peer]=t.unread);
  const box=$('friends'); box.innerHTML='';
  if(!friends.length){ box.innerHTML='<span style="color:#999;font-size:13px">No connections yet — tap + Invite</span>'; return; }
  if(!PEER) PEER=friends[0];
  friends.forEach(f=>{
    const c=document.createElement('div');
    c.className='chip'+(f===PEER?' active':'');
    c.innerHTML=esc(f.split('@')[0])+(unread[f]?'<span class=dot></span>':'');
    c.onclick=()=>{PEER=f;loadFriends();loadThread();};
    box.appendChild(c);
  });
}
async function loadThread(){
  if(!PEER){$('thread').innerHTML='<div class=empty>Pick a conversation</div>';return;}
  let msgs=[]; try{ msgs=(await api('/conversation?with='+encodeURIComponent(PEER))).messages; }catch(e){}
  const t=$('thread');
  const atBottom=t.scrollHeight-t.scrollTop-t.clientHeight<60;
  t.innerHTML='';
  if(!msgs.length){ t.innerHTML='<div class=empty>No messages yet. Say hi.</div>'; return; }
  msgs.forEach(m=>{
    const d=document.createElement('div');
    d.className='msg '+(m.from===ME?'me':'them');
    d.innerHTML=esc(m.text)+'<span class=t>'+time(m.ts)+'</span>';
    t.appendChild(d);
  });
  if(atBottom) t.scrollTop=t.scrollHeight;
}
async function tick(){ await loadFriends(); await loadThread(); }

async function send(){
  const box=$('box'); const text=box.value.trim(); if(!text||!PEER)return;
  box.value=''; $('sendBtn').disabled=true;
  try{ await api('/send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({to:PEER,text:text})}); }
  catch(e){ alert('Could not send (are you connected to this person?)'); box.value=text; }
  $('sendBtn').disabled=false; await loadThread();
}
async function doInvite(){
  try{ const r=await api('/invite',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
    prompt('Send this one-time invite link to add someone:', r.link);
  }catch(e){ alert('Could not create invite.'); }
}

(function(){
  const h=new URLSearchParams(location.hash.slice(1));
  const tok=h.get('token')||localStorage.getItem('relay_token');
  if(tok){ $('token').value=tok; doLogin(); }
})();
</script>
</body></html>"""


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
        if u.path in ("/", "/app"):
            return self._html(200, CHAT_HTML)
        if u.path == "/health":
            return self._json(200, {"ok": True, "service": "claude-relay", "version": "0.5.0"})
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
        if u.path == "/conversation":
            peer = (parse_qs(u.query).get("with", [""])[0])
            return self._json(200, {"messages": core.get_conversation(me, peer)})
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
                "serverInfo": {"name": "claude-relay", "version": "0.5.0"}}})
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
        scheme = _scheme(host)
        chat_url = f"{scheme}://{host}/app#token={res['token']}"
        cmd = (f'claude mcp add --transport http relay {scheme}://{host}/mcp '
               f'--header "Authorization: Bearer {res["token"]}"')
        html = f"""<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<div style="font-family:system-ui;max-width:520px;margin:8vh auto;padding:0 20px">
<h2 style="font-weight:500">Connected to {res['connected_to']}</h2>
<p style="color:#555">Start chatting right now in your browser:</p>
<p><a href="{chat_url}" style="display:inline-block;background:#111;color:#fff;text-decoration:none;padding:11px 18px;border-radius:10px">Open web chat</a></p>
<p style="color:#555;margin-top:20px">Or use it inside Claude Code — run this once:</p>
<pre style="background:#f4f4f4;padding:12px;border-radius:8px;white-space:pre-wrap;word-break:break-all;font-size:13px">{cmd}</pre>
<p style="color:#888;font-size:13px">Keep your token private — it's your identity.</p>
</div>"""
        self._html(200, html)


if __name__ == "__main__":
    print(f"relay_server v0.5 on :{PORT}  (admin token {'set' if ADMIN_TOKEN else 'OFF'})")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
