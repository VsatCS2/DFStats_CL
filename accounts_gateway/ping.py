"""Anonymous install ping (POST /v1/ping).

The app sends this at most once a day while someone is signed in to the game, unless
they switch it off in Settings. It lets the admin page count people who use the app
without a DF Tracker (Discord) account.

What is received: a 64-character scrambled id and the app version. The app builds the id
as a one-way hash of the game account id; this server hashes it AGAIN with a secret
(PING_PEPPER) before saving, so the stored value cannot be matched back to a game account
by anyone who only has the database. What is stored: that value, the version, first and
last seen, and a count of active days. Not stored: names, nicknames, emails, addresses.

Env vars:  PING_ENABLED ("0" = off), PING_PEPPER (set this to a long random string;
if unset a built-in value is used, which is weaker).
"""
import hashlib
import hmac
import logging
import os
import re
import time
from collections import defaultdict, deque

from fastapi import Body, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("ping")
ID_RE = re.compile(r"^[0-9a-f]{64}$")
VERSION_RE = re.compile(r"^[0-9][0-9A-Za-z.\-]{0,19}$")
PER_IP_PER_HOUR = 30


def register_ping(app, settings, store, client_ip, clock=time.time):
    enabled = os.environ.get("PING_ENABLED", "1") not in ("0", "false", "no")
    pepper = (os.environ.get("PING_PEPPER") or "dftracker-ping-v1").encode()
    seen = defaultdict(deque)                    # hashed ip -> recent request times

    @app.post("/v1/ping")
    def ping(request: Request, data: dict = Body(...)):
        # Always answer 204-style quickly and never break the app over a ping.
        if not enabled:
            return JSONResponse({"ok": True}, 200)
        ip = hashlib.sha256(client_ip(request).encode()).hexdigest()[:16]
        now = clock()
        q = seen[ip]
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= PER_IP_PER_HOUR:
            return JSONResponse({"ok": False, "error": "slow_down"}, 429)
        q.append(now)
        if len(seen) > 5000:
            for k in [k for k, v in seen.items() if not v or now - v[-1] > 3600]:
                seen.pop(k, None)
        pid, ver = str(data.get("id") or "").lower(), str(data.get("v") or "")
        if not ID_RE.match(pid) or not VERSION_RE.match(ver):
            return JSONResponse({"ok": False, "error": "bad_request"}, 400)
        sid = hmac.new(pepper, pid.encode(), hashlib.sha256).hexdigest()[:40]
        try:
            store.record_install(sid, ver)
        except Exception as exc:                  # table missing, DB hiccup: don't tell the app
            log.error("ping: could not record install (%s: %s)", type(exc).__name__, str(exc)[:200])
        return JSONResponse({"ok": True}, 200)
