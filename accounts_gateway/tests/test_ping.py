import hashlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from gateway_app import Settings, create_app
from store import MemoryStore
from auth import Verifier

ADMIN = "a" * 40
ID = hashlib.sha256(b"some game id").hexdigest()


def make():
    store = MemoryStore()
    s = Settings(supabase_url="https://p.supabase.co", store="memory", jwt_secret="x" * 40, admin_token=ADMIN)
    app = create_app(s, store=store, verifier=Verifier("https://p.supabase.co", "x" * 40))
    return TestClient(app), store


def ping(c, i=ID, v="2.1.0", ip="1.1.1.1"):
    return c.post("/v1/ping", json={"id": i, "v": v}, headers={"x-forwarded-for": ip})


def test_ping_records_scrambled_id_and_counts_once_per_install():
    c, store = make()
    assert ping(c).status_code == 200 and ping(c, ip="2.2.2.2").status_code == 200
    ping(c, hashlib.sha256(b"another").hexdigest(), "2.0.2")
    assert len(store.installs) == 2
    assert ID not in store.installs                       # raw id is never what is stored
    assert all(len(k) == 40 for k in store.installs)
    r = c.get("/admin/api/stats", headers={"Authorization": f"Bearer {ADMIN}"}).json()["installs"]
    assert r["total"] == 2 and r["active_24h"] == 2 and r["new_7d"] == 2
    assert r["versions"] == {"2.1.0": 1, "2.0.2": 1}


def test_bad_pings_are_rejected_and_store_nothing_else():
    c, store = make()
    for body in ({}, {"id": "short", "v": "2.1.0"}, {"id": ID, "v": "<x>"}, {"id": ID.upper() + "zz", "v": "1.0"}):
        assert c.post("/v1/ping", json=body).status_code == 400
    assert store.installs == {}
    row = None
    ping(c)
    row = next(iter(store.installs.values()))
    assert set(row) == {"id", "first_seen", "last_seen", "version", "active_days"}   # no names/addresses


def test_rate_limit_per_address():
    c, _ = make()
    codes = [ping(c, hashlib.sha256(str(n).encode()).hexdigest(), ip="9.9.9.9").status_code for n in range(32)]
    assert codes[:30] == [200] * 30 and codes[30] == 429
    assert ping(c, ip="8.8.8.8").status_code == 200


def test_switch_off(monkeypatch):
    monkeypatch.setenv("PING_ENABLED", "0")
    c, store = make()
    assert ping(c).status_code == 200 and store.installs == {}


def test_store_failure_never_breaks_the_app():
    c, store = make()
    store.record_install = lambda *a: (_ for _ in ()).throw(RuntimeError("table missing"))
    assert ping(c).status_code == 200
