"""
relay_core — a tiny file-backed relay with identity + friends + messaging.

Dependency-free (Python 3.9+, stdlib only). The JSON file IS the relay; later it
gets swapped for a hosted store when the bridge goes cross-device. Identity is an
email; friendship is a mutual, request/accept handshake; you can only message a
confirmed friend.
"""
import json
import os
import secrets
import time
import uuid
from typing import List, Dict, Optional

STORE = os.environ.get(
    "RELAY_STORE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "store.json"),
)


def _norm(email: str) -> str:
    return (email or "").strip().lower()


def _load() -> Dict:
    if not os.path.exists(STORE):
        data = {}
    else:
        with open(STORE, "r") as f:
            try:
                data = json.load(f)
            except json.JSONDecodeError:
                data = {}
    data.setdefault("messages", [])
    data.setdefault("requests", [])
    data.setdefault("friends", {})
    data.setdefault("tokens", {})    # token -> email (per-user identity)
    data.setdefault("invites", {})   # code  -> {inviter, used, ts}
    return data


def _save(data: Dict) -> None:
    tmp = STORE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, STORE)  # atomic write


# ── friends / identity ────────────────────────────────────────────────────

def are_friends(data: Dict, a: str, b: str) -> bool:
    return _norm(b) in data["friends"].get(_norm(a), [])


def send_request(sender: str, to: str) -> Dict:
    """Ask `to` to connect. Returns a status dict."""
    sender, to = _norm(sender), _norm(to)
    if not sender or not to:
        raise ValueError("both your identity and the recipient email are required")
    if sender == to:
        raise ValueError("you can't friend yourself")
    data = _load()
    if are_friends(data, sender, to):
        return {"status": "already_friends", "peer": to}
    for r in data["requests"]:
        if r["from"] == sender and r["to"] == to and r["status"] == "pending":
            return {"status": "already_pending", "peer": to}
        # if THEY already requested YOU, accepting is the right move
        if r["from"] == to and r["to"] == sender and r["status"] == "pending":
            return {"status": "they_already_requested_you", "peer": to}
    data["requests"].append({
        "id": uuid.uuid4().hex[:8],
        "from": sender, "to": to, "ts": int(time.time()), "status": "pending",
    })
    _save(data)
    return {"status": "request_sent", "peer": to}


def list_requests(user: str, direction: str = "incoming") -> List[Dict]:
    user = _norm(user)
    data = _load()
    out = []
    for r in data["requests"]:
        if r["status"] != "pending":
            continue
        if direction == "incoming" and r["to"] == user:
            out.append(dict(r))
        elif direction == "outgoing" and r["from"] == user:
            out.append(dict(r))
    return out


def respond_request(user: str, from_email: str, accept: bool = True) -> Dict:
    """Accept or decline a pending incoming request from `from_email`."""
    user, from_email = _norm(user), _norm(from_email)
    data = _load()
    found = None
    for r in data["requests"]:
        if r["from"] == from_email and r["to"] == user and r["status"] == "pending":
            found = r
            break
    if not found:
        return {"status": "no_such_request", "peer": from_email}
    found["status"] = "accepted" if accept else "declined"
    if accept:
        data["friends"].setdefault(user, [])
        data["friends"].setdefault(from_email, [])
        if from_email not in data["friends"][user]:
            data["friends"][user].append(from_email)
        if user not in data["friends"][from_email]:
            data["friends"][from_email].append(user)
    _save(data)
    return {"status": "accepted" if accept else "declined", "peer": from_email}


def list_friends(user: str) -> List[str]:
    return list(_load()["friends"].get(_norm(user), []))


# ── identity: per-user tokens + invite links ──────────────────────────────

def _add_friend(data: Dict, a: str, b: str) -> None:
    data["friends"].setdefault(a, [])
    data["friends"].setdefault(b, [])
    if b not in data["friends"][a]:
        data["friends"][a].append(b)
    if a not in data["friends"][b]:
        data["friends"][b].append(a)


def token_email(token: str) -> Optional[str]:
    """Resolve a bearer token to its owner's email (identity), or None."""
    if not token:
        return None
    return _load()["tokens"].get(token)


def mint_token(email: str) -> str:
    """Return this email's personal token, creating one if needed (idempotent)."""
    email = _norm(email)
    data = _load()
    for tok, owner in data["tokens"].items():
        if owner == email:
            return tok
    tok = "usr_" + secrets.token_urlsafe(24)
    data["tokens"][tok] = email
    _save(data)
    return tok


def create_invite(inviter_email: str) -> Dict:
    """Inviter (already a user) mints a one-time invite code."""
    inviter_email = _norm(inviter_email)
    data = _load()
    code = secrets.token_urlsafe(9)
    data["invites"][code] = {"inviter": inviter_email, "used": False, "ts": int(time.time())}
    _save(data)
    return {"code": code, "inviter": inviter_email}


def redeem_invite(code: str, email: str) -> Dict:
    """Invitee redeems a code with their email: get a personal token, auto-friend inviter."""
    email = _norm(email)
    if not email:
        raise ValueError("your email is required to redeem")
    data = _load()
    inv = data["invites"].get(code)
    if not inv:
        raise ValueError("invalid invite code")
    if inv["used"]:
        raise ValueError("this invite has already been used")
    inviter = inv["inviter"]
    if email == inviter:
        raise ValueError("you can't redeem your own invite")
    # mint token for the invitee (reuse if they already have one)
    tok = None
    for t, owner in data["tokens"].items():
        if owner == email:
            tok = t
    if tok is None:
        tok = "usr_" + secrets.token_urlsafe(24)
        data["tokens"][tok] = email
    inv["used"] = True
    inv["redeemed_by"] = email
    _add_friend(data, email, inviter)  # invite implies mutual consent → auto-connect
    _save(data)
    return {"token": tok, "email": email, "connected_to": inviter}


# ── messaging (friends only) ──────────────────────────────────────────────

def send_message(sender: str, to: str, text: str) -> Dict:
    sender, to = _norm(sender), _norm(to)
    if not sender or not to or not text:
        raise ValueError("sender, to, and text are all required")
    data = _load()
    if not are_friends(data, sender, to):
        raise PermissionError(f"you and {to} are not connected yet — send a request first")
    msg = {
        "id": uuid.uuid4().hex[:8],
        "from": sender, "to": to, "text": text,
        "ts": int(time.time()), "read": False,
    }
    data["messages"].append(msg)
    _save(data)
    return msg


def get_inbox(user: str, unread_only: bool = True, mark_read: bool = True) -> List[Dict]:
    user = _norm(user)
    data = _load()
    out = []
    for m in data["messages"]:
        if m["to"] != user:
            continue
        if unread_only and m["read"]:
            continue
        out.append(dict(m))
        if mark_read:
            m["read"] = True
    if mark_read:
        _save(data)
    out.sort(key=lambda m: m["ts"])
    return out


def get_conversation(user: str, peer: str, mark_read: bool = True) -> List[Dict]:
    """Full message history between `user` and `peer`, oldest first. Marks incoming read."""
    user, peer = _norm(user), _norm(peer)
    data = _load()
    out, changed = [], False
    for m in data["messages"]:
        if {m["from"], m["to"]} == {user, peer}:
            out.append(dict(m))
            if mark_read and m["to"] == user and not m["read"]:
                m["read"] = True
                changed = True
    if changed:
        _save(data)
    out.sort(key=lambda m: m["ts"])
    return out


def list_threads(user: str) -> List[Dict]:
    user = _norm(user)
    data = _load()
    threads: Dict[str, Dict] = {}
    for m in data["messages"]:
        if user not in (m["from"], m["to"]):
            continue
        peer = m["to"] if m["from"] == user else m["from"]
        t = threads.setdefault(peer, {"peer": peer, "unread": 0, "last": None, "last_ts": 0})
        if m["to"] == user and not m["read"]:
            t["unread"] += 1
        if m["ts"] >= t["last_ts"]:
            t["last_ts"] = m["ts"]
            t["last"] = m["text"]
    return sorted(threads.values(), key=lambda t: t["last_ts"], reverse=True)
