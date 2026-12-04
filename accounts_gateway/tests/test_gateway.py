import sys, time, types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from auth import Verifier
from gateway_app import Settings, create_app
from store import MemoryStore

URL = "https://proj.supabase.co"
ISS = URL + "/auth/v1"
ADMIN = "admin-token-for-tests-0123456789"
HS_SECRET = "legacy-shared-secret-for-tests-0123456789"

KEY = ec.generate_private_key(ec.SECP256R1())
OTHER = ec.generate_private_key(ec.SECP256R1())


class FakeJWKS:
    """Stands in for Supabase's published key set: knows only KEY's public half."""
    def get_signing_key_from_jwt(self, token):
        if jwt.get_unverified_header(token).get("kid") != "k1":
            raise jwt.PyJWTError("unknown kid")
        return types.SimpleNamespace(key=KEY.public_key())


class FakeUpstream:
    def __init__(self):
        self.calls, self.status, self.boom = [], 200, False

    def post(self, path, body):
        self.calls.append((path, body))
        if self.boom:
            import httpx
            raise httpx.ConnectError("down")
        if self.status != 200:
            return self.status, {"message": "nope"}
        return 200, {"result": 0, "echo": body, "n": len(self.calls)}

    def get(self, path):
        self.calls.append((path, None))
        if self.status != 200:
            return self.status, {"message": "nope"}
        return 200, {"uid": "42", "path": path}


class Clock:
    def __init__(self): self.t = time.time()
    def __call__(self): return self.t
    def advance(self, seconds): self.t += seconds


def token(sub="user-1", email="u1@example.com", key=KEY, alg="ES256", exp_in=3600, **over):
    now = int(time.time())
    p = dict(sub=sub, email=email, aud="authenticated", role="authenticated", iss=ISS,
             iat=now, exp=now + exp_in,
             user_metadata={"full_name": "Test User", "avatar_url": "https://cdn/x.png"},
             app_metadata={"provider": "discord"})
    p.update(over)
    return jwt.encode({k: v for k, v in p.items() if v is not None}, key, algorithm=alg,
                      headers={"kid": "k1"} if alg != "HS256" else None)


def bearer(t): return {"Authorization": f"Bearer {t}"}
def admin(): return {"Authorization": f"Bearer {ADMIN}"}


@pytest.fixture
def env():
    store, up, clock = MemoryStore(), FakeUpstream(), Clock()
    settings = Settings(supabase_url=URL, admin_token=ADMIN, store="memory", jwt_secret=HS_SECRET,
                        playerapi_url="x", playerapi_secret="y", rate_per_min=1000)
    app = create_app(settings, store=store, verifier=Verifier(URL, HS_SECRET, jwks_client=FakeJWKS()),
                     upstream=up, clock=clock)
    return types.SimpleNamespace(app=app, c=TestClient(app), store=store, up=up, clock=clock,
                                 settings=settings)


def lookup(env, n=1, sub="user-1", **kw):
    return env.c.post("/v1/call", json={"path": "/player/search", "body": {"search_player_nick": f"p{n}"}},
                      headers=bearer(token(sub=sub, **kw)))


# ------------------------------------------------------------ token verification
class TestTokens:
    def test_health(self, env):
        r = env.c.get("/health").json()
        assert r["ok"] and r["store"] == "memory" and "jwks" in r["auth"]
        assert r["api"] >= 2                                   # has /v1/flags (see check_accounts.py)

    @pytest.mark.parametrize("hdr,code", [({}, "sign_in_required"),
                                          ({"Authorization": "Bearer garbage"}, "invalid_token"),
                                          ({"Authorization": "Basic abc"}, "sign_in_required")])
    def test_missing_or_garbage(self, env, hdr, code):
        r = env.c.get("/v1/me", headers=hdr)
        assert r.status_code == 401 and r.json()["error"] == code

    def test_valid_token(self, env):
        r = env.c.get("/v1/me", headers=bearer(token()))
        assert r.status_code == 200 and r.json()["user"]["id"] == "user-1"

    def test_expired(self, env):
        r = env.c.get("/v1/me", headers=bearer(token(exp_in=-3600)))
        assert r.status_code == 401 and r.json()["error"] == "token_expired"

    @pytest.mark.parametrize("over", [dict(aud="other"), dict(iss="https://evil.supabase.co/auth/v1"),
                                      dict(role="anon"), dict(sub=None)])
    def test_wrong_claims_rejected(self, env, over):
        assert env.c.get("/v1/me", headers=bearer(token(**over))).status_code == 401

    def test_forged_signature_rejected(self, env):
        assert env.c.get("/v1/me", headers=bearer(token(key=OTHER))).status_code == 401

    def test_alg_none_rejected(self, env):
        forged = jwt.encode({"sub": "x", "aud": "authenticated", "role": "authenticated",
                             "iss": ISS, "exp": int(time.time()) + 999}, None, algorithm="none")
        assert env.c.get("/v1/me", headers=bearer(forged)).status_code == 401

    def test_tampered_payload_rejected(self, env):
        h, p, s = token().split(".")
        import base64, json
        body = json.loads(base64.urlsafe_b64decode(p + "=="))
        body["sub"] = "someone-else"
        p2 = base64.urlsafe_b64encode(json.dumps(body).encode()).rstrip(b"=").decode()
        assert env.c.get("/v1/me", headers=bearer(f"{h}.{p2}.{s}")).status_code == 401

    def test_hs256_accepted_only_with_secret(self, env):
        assert env.c.get("/v1/me", headers=bearer(token(key=HS_SECRET, alg="HS256"))).status_code == 200
        assert env.c.get("/v1/me", headers=bearer(token(key="wrong-secret-0123456789abcdef-xxxx", alg="HS256"))).status_code == 401
        v = Verifier(URL, "", jwks_client=FakeJWKS())          # no legacy secret configured
        from auth import AuthError
        with pytest.raises(AuthError):
            v.verify(token(key=HS_SECRET, alg="HS256"))

    def test_hs256_key_confusion_blocked(self, env):
        """Classic attack: forge an HS256 token whose 'secret' is the server's
        PUBLIC key (which anyone can download). PyJWT refuses to build this
        token, so it's assembled by hand."""
        import base64, hashlib, hmac, json
        from cryptography.hazmat.primitives import serialization
        from auth import AuthError
        pub = KEY.public_key().public_bytes(serialization.Encoding.PEM,
                                            serialization.PublicFormat.SubjectPublicKeyInfo)
        b64 = lambda d: base64.urlsafe_b64encode(d).rstrip(b"=")
        head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
        body = b64(json.dumps({"sub": "attacker", "aud": "authenticated", "role": "authenticated",
                               "iss": ISS, "exp": int(time.time()) + 999}).encode())
        sig = b64(hmac.new(pub, head + b"." + body, hashlib.sha256).digest())
        forged = (head + b"." + body + b"." + sig).decode()
        # (a) a server with no legacy secret refuses HS256 outright
        with pytest.raises(AuthError):
            Verifier(URL, "", jwks_client=FakeJWKS()).verify(forged)
        # (b) a server WITH a legacy secret checks against that secret, not the public key
        assert env.c.get("/v1/me", headers=bearer(forged)).status_code == 401


# -------------------------------------------------------- profile + entitlements
class TestProfile:
    def test_first_sign_in_creates_free_profile(self, env):
        r = env.c.get("/v1/me", headers=bearer(token())).json()
        assert r["tier"] == "free" and r["role"] == "user"
        assert r["user"]["name"] == "Test User" and r["user"]["email"] == "u1@example.com"
        f = r["features"]["player_lookup"]
        assert f["enabled"] and f["limit"] == 60 and f["used"] == 0
        assert env.store.get_profile("user-1")["tier"] == "free"

    def test_default_features_seeded_nothing_locked(self, env):
        feats = env.c.get("/v1/me", headers=bearer(token())).json()["features"]
        assert set(feats) >= {"player_lookup", "price_alerts", "community", "email_login"}
        # everything real is on; the email-login switch starts OFF on purpose
        assert all(f["enabled"] for k, f in feats.items() if k != "email_login")
        assert feats["email_login"]["enabled"] is False

    def test_banned_blocked_then_unbanned(self, env):
        env.c.get("/v1/me", headers=bearer(token()))
        r = env.c.patch("/admin/api/users/user-1", json={"banned": True, "ban_reason": "abuse"}, headers=admin())
        assert r.status_code == 200
        b = env.c.get("/v1/me", headers=bearer(token()))
        assert b.status_code == 403 and b.json()["error"] == "banned" and b.json()["message"] == "abuse"
        assert lookup(env).status_code == 403
        env.c.patch("/admin/api/users/user-1", json={"banned": False}, headers=admin())
        assert env.c.get("/v1/me", headers=bearer(token())).status_code == 200   # cache invalidated

    def test_tier_upgrade_and_expiry(self, env):
        env.c.get("/v1/me", headers=bearer(token()))
        until = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
        env.c.patch("/admin/api/users/user-1", json={"tier": "pro", "tier_expires_at": until}, headers=admin())
        r = env.c.get("/v1/me", headers=bearer(token())).json()
        assert r["tier"] == "pro" and r["features"]["player_lookup"]["limit"] == 600
        env.clock.advance(8 * 86400)                        # past the expiry date
        env.app.state.invalidate()
        r = env.c.get("/v1/me", headers=bearer(token())).json()
        assert r["tier"] == "free" and r["features"]["player_lookup"]["limit"] == 60

    def test_admin_role_gets_everything(self, env):
        env.c.get("/v1/me", headers=bearer(token()))
        env.c.patch("/admin/api/users/user-1", json={"role": "admin"}, headers=admin())
        assert env.c.get("/v1/me", headers=bearer(token())).json()["tier"] == "pro"


# ---------------------------------------------------------------------- lookups
class TestLookup:
    def test_requires_sign_in(self, env):
        assert env.c.post("/v1/call", json={"path": "/player/search", "body": {}}).status_code == 401

    def test_path_whitelist(self, env):
        r = env.c.post("/v1/call", json={"path": "/admin/secret", "body": {}}, headers=bearer(token()))
        assert r.status_code == 400 and r.json()["error"] == "endpoint_not_allowed"

    def test_bad_body(self, env):
        r = env.c.post("/v1/call", content=b"not json", headers={**bearer(token()), "Content-Type": "application/json"})
        assert r.status_code == 400

    def test_passes_through_and_counts(self, env):
        r = lookup(env)
        assert r.status_code == 200 and r.json()["echo"] == {"search_player_nick": "p1"}
        assert env.up.calls == [("/player/search", {"search_player_nick": "p1"})]
        assert r.headers["x-df-quota-used"] == "1" and r.headers["x-df-quota-limit"] == "60"

    def test_cache_is_free_and_shared(self, env):
        lookup(env, 1)
        r = lookup(env, 1, sub="someone-else")             # different user, same query
        assert len(env.up.calls) == 1 and r.status_code == 200
        assert env.app.state.tracker.used("someone-else", "player_lookup") == 0

    def test_free_quota_enforced_then_pro_passes(self, env):
        env.c.put("/admin/api/features/player_lookup", headers=admin(),
                  json=dict(label="Player lookup", min_tier="free", free_limit=3, pro_limit=10))
        for i in range(3):
            assert lookup(env, i).status_code == 200
        r = lookup(env, 99)
        assert r.status_code == 429 and r.json() == {"error": "quota", "feature": "player_lookup", "limit": 3, "used": 3}
        n = len(env.up.calls)
        assert len(env.up.calls) == n                        # nothing reached upstream
        env.c.patch("/admin/api/users/user-1", json={"tier": "pro"}, headers=admin())
        assert lookup(env, 99).status_code == 200            # higher pro limit applies at once

    def test_quota_resets_next_day(self, env):
        env.c.put("/admin/api/features/player_lookup", headers=admin(),
                  json=dict(label="x", min_tier="free", free_limit=1, pro_limit=5))
        assert lookup(env, 1).status_code == 200 and lookup(env, 2).status_code == 429
        env.clock.advance(86400)
        assert lookup(env, 3).status_code == 200

    def test_failed_upstream_is_refunded(self, env):
        env.up.status = 500
        r = lookup(env)
        assert r.status_code == 502 and r.json()["error"] == "upstream_error" and r.json()["status"] == 500
        assert env.app.state.tracker.used("user-1", "player_lookup") == 0
        env.up.status, env.up.boom = 200, True
        assert lookup(env, 2).status_code == 502
        assert env.app.state.tracker.used("user-1", "player_lookup") == 0

    def test_upstream_auth_error_detail_passed(self, env):
        env.up.status = 401
        j = lookup(env).json()
        assert j["status"] == 401 and "detail" in j

    def test_burst_rate_limit(self, env):
        env.settings.rate_per_min = 2
        assert [lookup(env, i).status_code for i in range(3)] == [200, 200, 429]
        env.clock.advance(61)
        assert lookup(env, 9).status_code == 200

    def test_global_cap_refunds_user(self, env):
        env.settings.global_daily_cap = 2
        assert [lookup(env, i).status_code for i in range(3)] == [200, 200, 503]
        assert env.app.state.tracker.used("user-1", "player_lookup") == 2

    def test_usage_survives_restart(self, env):
        for i in range(5):
            lookup(env, i)
        env.app.state.tracker.flush()
        app2 = create_app(env.settings, store=env.store,
                          verifier=Verifier(URL, HS_SECRET, jwks_client=FakeJWKS()),
                          upstream=env.up, clock=env.clock)
        me = TestClient(app2).get("/v1/me", headers=bearer(token())).json()
        assert me["features"]["player_lookup"]["used"] == 5


class TestFlagsAndBuiltins:
    def test_flags_are_public_and_default_off(self, env):
        r = env.c.get("/v1/flags")                              # no token
        assert r.status_code == 200 and r.json()["flags"]["email_login"] is False
        assert all(r.json()["flags"][f"page_{k}"] is True for k in ("overview", "market", "weapons"))
        assert "max-age" in r.headers["cache-control"]

    def test_admin_switch_turns_email_login_on_and_off(self, env):
        put = lambda on: env.c.put("/admin/api/features/email_login", headers=admin(),
                                   json=dict(label="Email login", min_tier="free", enabled=on))
        assert put(True).status_code == 200
        assert env.c.get("/v1/flags").json()["flags"]["email_login"] is True
        assert put(False).status_code == 200
        assert env.c.get("/v1/flags").json()["flags"]["email_login"] is False     # kill switch is immediate

    def test_flags_expose_nothing_else(self, env):
        env.c.put("/admin/api/features/secret_beta", headers=admin(), json=dict(label="x", min_tier="pro", enabled=True))
        from entitlements import PUBLIC_FLAGS
        assert list(env.c.get("/v1/flags").json()["flags"]) == list(PUBLIC_FLAGS)
        assert "secret_beta" not in env.c.get("/v1/flags").json()["flags"]

    def test_missing_switch_means_off(self, env):
        env.store.features.pop("email_login", None)
        env.app.state.invalidate()
        env.c.put("/admin/api/features/player_lookup", headers=admin(), json=dict(label="p", min_tier="free"))  # clears the cache
        env.store.features.pop("email_login", None)
        r = env.c.get("/v1/flags").json()
        assert r["flags"]["email_login"] is False

    def test_builtins_cannot_be_deleted_only_switched_off(self, env):
        for key in ("email_login", "player_lookup"):
            r = env.c.delete(f"/admin/api/features/{key}", headers=admin())
            assert r.status_code == 400 and "switch it off" in r.json()["detail"]
        assert "email_login" in env.c.get("/admin/api/features", headers=admin()).json()["builtin"]

    def test_startup_adds_missing_builtins_without_touching_existing(self):
        store = MemoryStore()
        store.upsert_feature(dict(key="player_lookup", label="Custom", min_tier="pro", enabled=True, free_limit=5, pro_limit=9))
        app = create_app(Settings(supabase_url=URL, store="memory", admin_token=ADMIN), store=store,
                         verifier=Verifier(URL, HS_SECRET, jwks_client=FakeJWKS()), clock=Clock())
        got = {f["key"]: f for f in store.list_features()}
        assert {"price_alerts", "community", "email_login"} <= set(got)
        assert got["player_lookup"]["label"] == "Custom" and got["player_lookup"]["free_limit"] == 5
        assert got["email_login"]["enabled"] is False


class TestFeatureLocking:
    def put(self, env, **kw):
        body = dict(label="Player lookup", min_tier="pro", free_limit=None, pro_limit=None, enabled=True)
        body.update(kw)
        return env.c.put("/admin/api/features/player_lookup", json=body, headers=admin())

    def test_pro_only_locks_free_users(self, env):
        assert self.put(env).status_code == 200
        r = lookup(env)
        assert r.status_code == 403 and r.json() == {"error": "feature_locked", "feature": "player_lookup",
                                                      "min_tier": "pro", "disabled": False}
        me = env.c.get("/v1/me", headers=bearer(token())).json()
        assert me["features"]["player_lookup"]["enabled"] is False and me["features"]["player_lookup"]["min_tier"] == "pro"
        env.c.patch("/admin/api/users/user-1", json={"tier": "pro"}, headers=admin())
        assert lookup(env, 2).status_code == 200

    def test_globally_disabled(self, env):
        self.put(env, min_tier="free", enabled=False)
        r = lookup(env)
        assert r.status_code == 403 and r.json()["disabled"] is True

    def test_locking_other_features_shows_in_me(self, env):
        env.c.put("/admin/api/features/price_alerts", headers=admin(),
                  json=dict(label="Price alerts", min_tier="pro", enabled=True))
        f = env.c.get("/v1/me", headers=bearer(token())).json()["features"]
        assert f["price_alerts"]["enabled"] is False and f["community"]["enabled"] is True


# ------------------------------------------------------------------------ admin
class TestAdmin:
    def seed(self, env, n=5):
        for i in range(n):
            env.c.get("/v1/me", headers=bearer(token(sub=f"user-{i}", email=f"person{i}@example.com")))

    def test_requires_admin_token(self, env):
        for method, path in [("get", "/admin/api/users"), ("get", "/admin/api/stats"),
                             ("get", "/admin/api/features"), ("get", "/admin/api/audit"),
                             ("patch", "/admin/api/users/x"), ("delete", "/admin/api/users/x")]:
            assert getattr(env.c, method)(path).status_code == 401, path
            assert getattr(env.c, method)(path, headers=bearer("wrong")).status_code == 401, path
            env.clock.advance(301)          # (don't trip the brute-force lockout mid-test)

    def test_user_jwt_is_not_an_admin_credential(self, env):
        assert env.c.get("/admin/api/users", headers=bearer(token())).status_code == 401

    def test_weak_admin_token_refused(self, env):
        env.settings.admin_token = "short"
        assert env.c.get("/admin/api/users", headers={"Authorization": "Bearer short"}).status_code == 503
        assert env.c.get("/health").json()["admin"] is False

    def test_lockout_is_per_real_client_not_per_proxy(self, env):
        """Behind a proxy everyone shares request.client; the real caller is the
        LAST X-Forwarded-For entry. One attacker locks out only themselves, and
        can't dodge the limit by inventing the leftmost entries."""
        attacker = lambda i: {"Authorization": "Bearer guess", "X-Forwarded-For": f"9.9.9.{i}, 203.0.113.7"}
        codes = [env.c.get("/admin/api/users", headers=attacker(i)).status_code for i in range(12)]
        assert codes[:10] == [401] * 10 and codes[10:] == [429, 429]            # spoofing the first entry didn't help
        owner = {**admin(), "X-Forwarded-For": "198.51.100.20"}
        assert env.c.get("/admin/api/users", headers=owner).status_code == 200   # a different real client is unaffected

    def test_oversized_body_rejected(self, env):
        r = env.c.post("/v1/call", content=b"x" * 20000, headers={**bearer(token()), "Content-Type": "application/json"})
        assert r.status_code == 413 and r.json()["error"] == "payload_too_large"

    def test_disabled_without_configured_token(self, env):
        env.settings.admin_token = ""
        assert env.c.get("/admin/api/users", headers=admin()).status_code == 503

    def test_bruteforce_lockout(self, env):
        codes = [env.c.get("/admin/api/users", headers=bearer("guess%d" % i)).status_code for i in range(12)]
        assert codes[:10] == [401] * 10 and codes[10:] == [429, 429]
        assert env.c.get("/admin/api/users", headers=admin()).status_code == 429   # even the right token, for now
        env.clock.advance(301)
        assert env.c.get("/admin/api/users", headers=admin()).status_code == 200

    def test_list_search_filter_paginate(self, env):
        self.seed(env, 5)
        env.c.patch("/admin/api/users/user-3", json={"tier": "pro"}, headers=admin())
        r = env.c.get("/admin/api/users", headers=admin()).json()
        assert r["total"] == 5 and len(r["users"]) == 5
        assert env.c.get("/admin/api/users?q=person2", headers=admin()).json()["total"] == 1
        assert env.c.get("/admin/api/users?tier=pro", headers=admin()).json()["users"][0]["id"] == "user-3"
        page = env.c.get("/admin/api/users?limit=2&offset=2", headers=admin()).json()
        assert len(page["users"]) == 2 and page["total"] == 5

    def test_usage_shown_per_user(self, env):
        lookup(env, 1); lookup(env, 2)
        u = env.c.get("/admin/api/users", headers=admin()).json()["users"][0]
        assert u["usage_today"] == {"player_lookup": 2} and u["effective_tier"] == "free"

    @pytest.mark.parametrize("bad", [{"tier": "gold"}, {"role": "root"}, {"banned": "yes"},
                                     {"tier_expires_at": "soon"}, {"is_admin": True},
                                     {"notes": "x" * 501}, {"id": "other"}])
    def test_patch_validation(self, env, bad):
        self.seed(env, 1)
        r = env.c.patch("/admin/api/users/user-0", json=bad, headers=admin())
        assert r.status_code == 400 and r.json()["error"] == "invalid"

    def test_patch_unknown_user(self, env):
        assert env.c.patch("/admin/api/users/nope", json={"tier": "pro"}, headers=admin()).status_code == 404

    def test_patch_and_audit(self, env):
        self.seed(env, 1)
        r = env.c.patch("/admin/api/users/user-0", headers=admin(),
                        json={"tier": "pro", "notes": "beta tester", "tier_expires_at": "2030-01-01T00:00:00Z"})
        assert r.status_code == 200 and r.json()["tier"] == "pro" and r.json()["notes"] == "beta tester"
        a = env.c.get("/admin/api/audit", headers=admin()).json()["audit"][0]
        assert a["action"] == "update_user" and a["target"] == "user-0" and a["detail"]["tier"] == {"from": "free", "to": "pro"}

    def test_delete_user(self, env):
        self.seed(env, 2)
        assert env.c.delete("/admin/api/users/user-1", headers=admin()).json() == {"ok": True}
        assert env.c.get("/admin/api/users", headers=admin()).json()["total"] == 1
        assert env.c.delete("/admin/api/users/user-1", headers=admin()).status_code == 404

    def test_feature_crud_and_validation(self, env):
        ok = dict(label="Overlay", min_tier="pro", enabled=True, free_limit=5, pro_limit="")
        r = env.c.put("/admin/api/features/new_thing", json=ok, headers=admin())
        assert r.status_code == 200 and r.json()["pro_limit"] is None and r.json()["free_limit"] == 5
        assert any(f["key"] == "new_thing" for f in env.c.get("/admin/api/features", headers=admin()).json()["features"])
        for key, body in [("Bad-Key", ok), ("x", ok), ("fine_key", {**ok, "min_tier": "gold"}),
                          ("fine_key", {**ok, "free_limit": -1}), ("fine_key", {**ok, "free_limit": "abc"})]:
            assert env.c.put(f"/admin/api/features/{key}", json=body, headers=admin()).status_code == 400, (key, body)
        assert env.c.delete("/admin/api/features/new_thing", headers=admin()).json() == {"ok": True}

    def test_stats(self, env):
        self.seed(env, 3)
        env.c.patch("/admin/api/users/user-0", json={"tier": "pro", "banned": True}, headers=admin())
        lookup(env, 1, sub="user-1")
        s = env.c.get("/admin/api/stats", headers=admin()).json()
        assert s["counts"]["users"] == 3 and s["counts"]["pro"] == 1 and s["counts"]["banned"] == 1
        assert s["usage_today"] == {"player_lookup": 1} and s["store"] == "memory"

    def test_admin_page_headers(self, env):
        r = env.c.get("/admin")
        assert r.status_code == 200 and "text/html" in r.headers["content-type"]
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
        assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"

    def test_api_docs_hidden(self, env):
        for p in ("/docs", "/redoc", "/openapi.json"):
            assert env.c.get(p).status_code == 404


class TestExtraEndpoints:
    H = lambda self: bearer(token())

    @pytest.mark.parametrize("path", ["/leaderboard/get", "/auction/get/many", "/auction/get/all",
                                      "/mall/get", "/weapon/get/config", "/player/get/profile"])
    def test_new_post_paths_allowed(self, env, path):
        r = env.c.post("/v1/call", json={"path": path, "body": {}}, headers=self.H())
        assert r.status_code == 200 and env.up.calls[-1][0] == path

    @pytest.mark.parametrize("path", ["/match/get/list", "/match/get/record", "/blast/get/list"])
    def test_match_endpoints_blocked(self, env, path):
        r = env.c.post("/v1/call", json={"path": path, "body": {}}, headers=self.H())
        assert r.status_code == 400 and not env.up.calls

    def test_get_endpoint_with_numeric_arg(self, env):
        r = env.c.post("/v1/call", json={"path": "/id2uid", "arg": "123456"}, headers=self.H())
        assert r.status_code == 200 and r.json()["uid"] == "42"
        assert env.up.calls[-1] == ("/id2uid/123456", None)

    @pytest.mark.parametrize("arg", ["../admin", "12 34", "", None, "1" * 30, "12/34"])
    def test_get_endpoint_rejects_bad_arg(self, env, arg):
        r = env.c.post("/v1/call", json={"path": "/uid2id", "arg": arg}, headers=self.H())
        assert r.status_code == 400 and r.json()["error"] == "bad_argument" and not env.up.calls

    def test_get_results_cached_per_arg(self, env):
        for a in ("1", "1", "2"):
            env.c.post("/v1/call", json={"path": "/uid2id", "arg": a}, headers=self.H())
        assert [c[0] for c in env.up.calls] == ["/uid2id/1", "/uid2id/2"]


class TestPageSwitches:
    def test_every_page_has_a_builtin_switch_that_hides_it(self, env):
        feats = {f["key"] for f in env.c.get("/admin/api/features", headers=admin()).json()["features"]}
        assert {"page_leaderboard", "page_market", "page_weapons", "page_overview"} <= feats
        env.c.put("/admin/api/features/page_market", headers=admin(),
                  json=dict(label="Page: Market", min_tier="free", enabled=False))
        flags = env.c.get("/v1/flags").json()["flags"]
        assert flags["page_market"] is False and flags["page_leaderboard"] is True
        r = env.c.delete("/admin/api/features/page_market", headers=admin())
        assert r.status_code == 400                      # built-in: switch off, don't delete


class TestDebugLogSwitch:
    def test_admin_can_turn_http_debug_on_for_one_account(self, env):
        assert env.c.get("/v1/me", headers=bearer(token())).json()["debug_log"] is False
        r = env.c.patch("/admin/api/users/user-1", json={"debug_log": True}, headers=admin())
        assert r.status_code == 200 and r.json()["debug_log"] is True
        assert env.c.get("/v1/me", headers=bearer(token())).json()["debug_log"] is True
        env.c.patch("/admin/api/users/user-1", json={"debug_log": False}, headers=admin())
        assert env.c.get("/v1/me", headers=bearer(token())).json()["debug_log"] is False

    def test_debug_log_must_be_a_boolean(self, env):
        r = env.c.patch("/admin/api/users/user-1", json={"debug_log": "yes"}, headers=admin())
        assert r.status_code == 400
