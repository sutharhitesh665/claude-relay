#!/usr/bin/env python3
"""
relay_server — HTTP front door for the relay (the shared "meeting point").

Zero dependencies (stdlib http.server), so it runs on the Mac, a free host, or
behind a tunnel unchanged. It simply HTTP-wraps relay_core, which stores to a
JSON file on the host. A shared bearer token gates all writes so the public URL
isn't open to the world.

Run:  RELAY_TOKEN=some-secret PORT=8787 python3 relay_server.py

Endpoints (JSON):
  POST /request   {me, to}
  POST /accept    {me, from}
  GET  /requests?me=
  GET  /friends?me=
  POST /send      {me, to, text}
  GET  /inbox?me=
  GET  /threads?me=
  GET  /health
"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import relay_core as core

TOKEN = os.environ.get("RELAY_TOKEN", "")
PORT = int(os.environ.get("PORT", "8787"))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # keep stdout clean
        pass

    def _send(self, code, payload):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        if not TOKEN:
            return True  # no token configured => open (local dev only)
        auth = self.headers.get("Authorization", "")
        return auth == f"Bearer {TOKEN}"

    def _body(self):
        n = int(self.headers.get("Content-Length", "0") or "0")
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode() or "{}")
        except json.JSONDecodeError:
            return {}

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/health":
            return self._send(200, {"ok": True, "service": "claude-relay", "version": "0.3.0"})
        if not self._authed():
            return self._send(401, {"error": "unauthorized"})
        q = parse_qs(u.query)
        me = (q.get("me", [""])[0])
        try:
            if u.path == "/requests":
                return self._send(200, {"requests": core.list_requests(me, "incoming")})
            if u.path == "/friends":
                return self._send(200, {"friends": core.list_friends(me)})
            if u.path == "/inbox":
                return self._send(200, {"messages": core.get_inbox(me)})
            if u.path == "/threads":
                return self._send(200, {"threads": core.list_threads(me)})
        except Exception as e:
            return self._send(400, {"error": str(e)})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._authed():
            return self._send(401, {"error": "unauthorized"})
        u = urlparse(self.path)
        b = self._body()
        me = b.get("me", "")
        try:
            if u.path == "/request":
                return self._send(200, core.send_request(me, b.get("to", "")))
            if u.path == "/accept":
                return self._send(200, core.respond_request(me, b.get("from", ""), accept=True))
            if u.path == "/send":
                m = core.send_message(me, b.get("to", ""), b.get("text", ""))
                return self._send(200, {"sent": m})
        except PermissionError as e:
            return self._send(403, {"error": str(e)})
        except Exception as e:
            return self._send(400, {"error": str(e)})
        return self._send(404, {"error": "not found"})


if __name__ == "__main__":
    print(f"relay_server listening on :{PORT}  (token {'set' if TOKEN else 'OFF — dev mode'})")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
