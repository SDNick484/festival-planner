"""`/mcp` behind Cloudflare Access Managed OAuth (issue #59).

With `CF_MCP_AUD` set, `/mcp/*` also accepts the Access JWT that a separate, path-scoped `/mcp`
Access application forwards: an organizer (email claim, scope from `mcp_scope`) or a service
token (`common_name`, mapped by `MCP_SERVICE_TOKENS`). The static tokens keep working. The
unset case is covered by the existing tests in test_auth.py and test_mcp_core.py, which run
without `CF_MCP_AUD`.
"""

from __future__ import annotations

import logging
from contextlib import closing
from datetime import UTC, date, datetime

import jwt
import pytest
from access_keys import (
    ALIAS_A,
    AUD,
    ORGANIZER_A,
    ORGANIZER_B,
    READ_SECRET,
    WRITE_SECRET,
    AccessKeys,
    make_config,
)
from cryptography.hazmat.primitives.asymmetric import rsa

from festival_planner import auth, clock, db
from festival_planner.config import Organizer, ServiceToken
from festival_planner.mcp import server
from festival_planner.web import create_app

NOW = datetime(2099, 10, 1, 12, 0, tzinfo=UTC)
MCP_AUD = "test-mcp-audience-tag"
ORGANIZER_C = "organizer-c@example.com"  # an organizer with no MCP scope
STRANGER = "someone-else@example.org"
ROBOT_ID = "robot-client-id.access"
DUET_ID = "duet-client-id.access"
UNMAPPED_ID = "unmapped-client-id.access"
JWT_HEADER = "Cf-Access-Jwt-Assertion"
OAUTH_GARBAGE = {"Authorization": "Bearer oauth:not-a-static-token"}
UNAUTHORIZED = {"error": "unauthorized"}
FORBIDDEN = {"error": "forbidden"}


@pytest.fixture
def keys(monkeypatch):
    return AccessKeys(monkeypatch)


@pytest.fixture
def cfg(tmp_path):
    return make_config(
        tmp_path,
        event_date=date(2099, 10, 10),
        cf_mcp_aud=MCP_AUD,
        organizers=(
            Organizer(ORGANIZER_A, "Organizer A", (ALIAS_A,), "write"),
            Organizer(ORGANIZER_B, "Organizer B", (), "read"),
            Organizer(ORGANIZER_C, "Organizer C", ()),
        ),
        mcp_service_tokens=(
            ServiceToken("robot", "write", ROBOT_ID),
            ServiceToken("duet", "read", DUET_ID),
        ),
    )


@pytest.fixture
def app(cfg, keys, monkeypatch):
    monkeypatch.setattr(clock, "now", lambda: NOW)
    app = create_app(cfg)
    app.config.update(TESTING=True)
    return app


@pytest.fixture
def client(app):
    return app.test_client()


def mcp_jwt(keys, email=None, *, common_name=None, aud=MCP_AUD, **kw):
    extra = {"common_name": common_name} if common_name is not None else None
    return {JWT_HEADER: keys.sign(email, aud=aud, extra=extra, **kw)}


def rpc(client, method, params=None, *, headers, path="/mcp"):
    msg = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        msg["params"] = params
    return client.post(path, json=msg, headers=headers)


def tool_names(client, headers):
    r = rpc(client, "tools/list", headers=headers)
    assert r.status_code == 200, r.json
    return {t["name"] for t in r.json["result"]["tools"]}


def read_tools():
    return {name for name, t in server.TOOLS.items() if t.scope == "read"}


def all_tools():
    return set(server.TOOLS)  # loaded by create_app


def make_workstream(client, headers):
    r = client.post("/mcp/api/workstreams", json={"name": "Vendors"}, headers=headers)
    assert r.status_code == 201, r.json
    return r.json["id"]


def create_task(client, headers, ws):
    args = {"workstream_id": ws, "title": "Book the tent"}
    return rpc(client, "tools/call", {"name": "create_task", "arguments": args}, headers=headers)


# --- organizers through OAuth --------------------------------------------------------------


def test_write_organizer_can_call_a_write_tool(client, keys):
    headers = mcp_jwt(keys, ORGANIZER_A)
    assert read_tools() < all_tools()  # the registry has write tools to hide
    assert tool_names(client, headers) == all_tools()
    ws = make_workstream(client, headers)
    r = create_task(client, headers, ws)
    assert r.status_code == 200
    assert "error" not in r.json and not r.json["result"].get("isError"), r.json
    assert r.json["result"]["structuredContent"]["task"]["title"] == "Book the tent"


def test_oauth_write_is_logged_with_source_mcp_and_email(app, client, keys):
    headers = mcp_jwt(keys, ORGANIZER_A.upper())  # the canonical address is what gets logged
    ws = make_workstream(client, headers)
    assert create_task(client, headers, ws).status_code == 200
    with closing(db.connect(app.config["DATABASE"])) as con:
        rows = con.execute(
            "SELECT source, actor, entity_type FROM activity WHERE source != 'system'"
        ).fetchall()
    assert rows and {(r[0], r[1]) for r in rows} == {("mcp", ORGANIZER_A)}
    assert {r[2] for r in rows} >= {"workstream", "task"}


def test_read_organizer_sees_only_read_tools_and_cannot_write(client, keys):
    headers = mcp_jwt(keys, ORGANIZER_B)
    assert tool_names(client, headers) == read_tools()
    r = rpc(client, "tools/call", {"name": "get_digest", "arguments": {}}, headers=headers)
    assert r.status_code == 200 and "result" in r.json
    ws = make_workstream(client, mcp_jwt(keys, ORGANIZER_A))
    r = create_task(client, headers, ws)
    assert r.json["error"]["code"] == server.FORBIDDEN
    r = client.post("/mcp/api/workstreams", json={"name": "Food"}, headers=headers)
    assert r.status_code == 403 and r.json == FORBIDDEN
    assert client.get("/mcp/api/digest", headers=headers).status_code == 200


@pytest.mark.parametrize(
    "email", [ORGANIZER_C, STRANGER, ALIAS_A], ids=["scope-none", "non-organizer", "alias"]
)
def test_organizer_without_scope_or_stranger_is_forbidden(client, keys, email):
    headers = mcp_jwt(keys, email)
    for r in (
        rpc(client, "ping", headers=headers),
        client.get("/mcp/api/digest", headers=headers),
    ):
        assert r.status_code == 403
        assert r.json == FORBIDDEN
        assert email.encode() not in r.data


# --- service tokens ------------------------------------------------------------------------


def test_mapped_service_token_works_with_its_scope(client, keys):
    robot = mcp_jwt(keys, common_name=ROBOT_ID)
    assert tool_names(client, robot) == all_tools()
    ws = make_workstream(client, robot)
    r = client.get(f"/mcp/api/activity?entity_type=workstream&entity_id={ws}", headers=robot)
    assert {(a["source"], a["actor"]) for a in r.json} == {("robot", "robot")}

    duet = mcp_jwt(keys, common_name=DUET_ID)
    assert tool_names(client, duet) == read_tools()
    assert client.post("/mcp/api/workstreams", json={"name": "F"}, headers=duet).status_code == 403
    assert client.get("/mcp/api/digest", headers=duet).status_code == 200


def test_unmapped_service_token_is_forbidden(client, keys):
    for headers in (
        mcp_jwt(keys, common_name=UNMAPPED_ID),
        mcp_jwt(keys, common_name=ROBOT_ID.upper()),  # client IDs match exactly
        mcp_jwt(keys, common_name=""),
        mcp_jwt(keys),  # neither email nor common_name
    ):
        r = rpc(client, "ping", headers=headers)
        assert r.status_code == 403
        assert r.json == FORBIDDEN


def test_email_claim_wins_over_common_name(client, keys):
    # A JWT with an email is an organizer's, whatever else it carries.
    headers = mcp_jwt(keys, STRANGER, common_name=ROBOT_ID)
    assert rpc(client, "ping", headers=headers).status_code == 403
    headers = mcp_jwt(keys, ORGANIZER_B, common_name=ROBOT_ID)
    assert tool_names(client, headers) == read_tools()


# --- audiences: the web and /mcp applications stay apart ----------------------------------


def test_web_jwt_is_refused_on_mcp(client, keys):
    web = {JWT_HEADER: keys.sign(ORGANIZER_A, aud=AUD)}
    for r in (rpc(client, "ping", headers=web), client.get("/mcp/api/digest", headers=web)):
        assert r.status_code == 401
        assert r.json == UNAUTHORIZED
        assert r.headers["WWW-Authenticate"] == "Bearer"


def test_mcp_jwt_is_refused_on_api(client, keys):
    headers = mcp_jwt(keys, ORGANIZER_A)
    assert client.get("/api/digest", headers=headers).status_code == 403
    r = client.post(
        "/api/workstreams",
        json={"name": "Food"},
        headers={**headers, "Origin": "http://localhost"},
    )
    assert r.status_code == 403
    # The web JWT still works on /api with CF_MCP_AUD set.
    assert (
        client.get("/api/digest", headers={JWT_HEADER: keys.sign(ORGANIZER_A)}).status_code == 200
    )


def test_jwt_for_both_applications_is_refused_everywhere(client, keys):
    both = {JWT_HEADER: keys.sign(ORGANIZER_A, aud=[AUD, MCP_AUD])}
    assert rpc(client, "ping", headers=both).status_code == 401
    assert client.get("/mcp/api/digest", headers=both).status_code == 401
    assert client.get("/api/digest", headers=both).status_code == 403


@pytest.mark.parametrize(
    "kwargs",
    [
        {"aud": "another-application"},
        {"exp_delta": -60},
        {"iss": "https://other-team.example.com"},
        {"omit": ("iat",)},
        {"kid": "unknown-kid"},
    ],
    ids=["wrong-aud", "expired", "wrong-iss", "no-iat", "unknown-kid"],
)
def test_bad_mcp_jwt_is_401(client, keys, kwargs):
    headers = mcp_jwt(keys, ORGANIZER_A, **kwargs)
    r = rpc(client, "ping", headers=headers)
    assert r.status_code == 401
    assert r.json == UNAUTHORIZED
    assert r.headers["WWW-Authenticate"] == "Bearer"


def test_jwt_signed_by_another_key_is_401(client, keys):
    claims = jwt.decode(keys.sign(ORGANIZER_A, aud=MCP_AUD), options={"verify_signature": False})
    forger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    token = jwt.encode(claims, forger, algorithm="RS256", headers={"kid": keys.kid})
    assert rpc(client, "ping", headers={JWT_HEADER: token}).status_code == 401


# --- the JWT decides alone -----------------------------------------------------------------


def test_valid_jwt_with_oauth_authorization_header_is_accepted(client, keys):
    headers = {**mcp_jwt(keys, ORGANIZER_A), **OAUTH_GARBAGE}
    r = rpc(client, "ping", headers=headers)
    assert r.status_code == 200 and r.json["result"] == {}
    assert tool_names(client, headers) == all_tools()
    # A junk path token is ignored too.
    r = client.get(f"/mcp/{'z' * 32}/api/digest", headers=mcp_jwt(keys, ORGANIZER_A))
    assert r.status_code == 200


def test_valid_jwt_does_not_borrow_a_static_tokens_scope(client, keys):
    headers = {**mcp_jwt(keys, ORGANIZER_B), "Authorization": f"Bearer {WRITE_SECRET}"}
    assert tool_names(client, headers) == read_tools()
    r = client.post("/mcp/api/workstreams", json={"name": "Food"}, headers=headers)
    assert r.status_code == 403
    # And a scope-none organizer is not rescued by a valid static token.
    headers = {**mcp_jwt(keys, ORGANIZER_C), "Authorization": f"Bearer {WRITE_SECRET}"}
    assert rpc(client, "ping", headers=headers).status_code == 403


@pytest.mark.parametrize(
    "bad_jwt",
    [
        lambda keys: keys.sign(ORGANIZER_A, aud=MCP_AUD, exp_delta=-60),
        lambda keys: keys.sign(ORGANIZER_A, aud=AUD),
        lambda keys: "not-a-jwt",
        lambda keys: "",
    ],
    ids=["expired", "web-aud", "garbage", "empty"],
)
def test_invalid_jwt_with_valid_static_token_is_refused(client, keys, bad_jwt):
    token = bad_jwt(keys)
    r = rpc(client, "ping", headers={JWT_HEADER: token, "Authorization": f"Bearer {WRITE_SECRET}"})
    assert r.status_code == 401
    assert r.json == UNAUTHORIZED
    assert r.headers["WWW-Authenticate"] == "Bearer"
    # Nor does the path token rescue it.
    r = client.get(f"/mcp/{READ_SECRET}/api/digest", headers={JWT_HEADER: token})
    assert r.status_code == 401


def test_static_tokens_still_work_with_cf_mcp_aud_set(client):
    r = rpc(client, "ping", headers={"Authorization": f"Bearer {WRITE_SECRET}"})
    assert r.status_code == 200
    assert client.get(f"/mcp/{READ_SECRET}/api/digest").status_code == 200
    assert client.get(f"/mcp/{'z' * 32}/api/digest").status_code == 404
    r = rpc(client, "ping", headers={})
    assert r.status_code == 401 and r.headers["WWW-Authenticate"] == "Bearer"


def test_mcp_jwt_without_cf_mcp_aud_is_401(tmp_path, keys):
    cfg = make_config(tmp_path, organizers=(Organizer(ORGANIZER_A, "Organizer A", (), "write"),))
    client = create_app(cfg).test_client()
    for aud in (MCP_AUD, AUD):
        headers = {JWT_HEADER: keys.sign(ORGANIZER_A, aud=aud)}
        assert rpc(client, "ping", headers=headers).status_code == 401
        assert client.get("/mcp/api/digest", headers=headers).status_code == 401
    assert keys.fetches == []  # refused before any key lookup


# --- cross-origin requests -----------------------------------------------------------------


def test_cross_origin_request_with_jwt_is_forbidden(client, keys):
    headers = mcp_jwt(keys, ORGANIZER_A)
    for origin in ("https://evil.example.net", "null", "http://localhost.example.net"):
        r = rpc(client, "ping", headers={**headers, "Origin": origin})
        assert r.status_code == 403, origin
        assert r.json == FORBIDDEN
    assert rpc(client, "ping", headers={**headers, "Origin": "http://localhost"}).status_code == 200
    assert rpc(client, "ping", headers=headers).status_code == 200


# --- the shared verifier and logging -------------------------------------------------------


def test_web_and_mcp_share_one_jwks_cache(client, keys):
    assert (
        client.get("/api/digest", headers={JWT_HEADER: keys.sign(ORGANIZER_A)}).status_code == 200
    )
    assert rpc(client, "ping", headers=mcp_jwt(keys, ORGANIZER_A)).status_code == 200
    assert keys.fetches == ["https://team.example.com/cdn-cgi/access/certs"]


def test_verify_mcp_jwt_returns_claims(cfg, keys):
    claims = auth.verify_mcp_jwt(keys.sign(None, aud=MCP_AUD, extra={"common_name": ROBOT_ID}), cfg)
    assert claims["common_name"] == ROBOT_ID
    with pytest.raises(auth.AuthError):
        auth.verify_mcp_jwt(keys.sign(ORGANIZER_A, aud=AUD), cfg)
    with pytest.raises(auth.AuthError):
        auth.verify_access_jwt(keys.sign(ORGANIZER_A, aud=MCP_AUD), cfg)


def test_jwts_are_never_logged(client, keys, caplog):
    caplog.set_level(logging.DEBUG)
    tokens = [
        keys.sign(ORGANIZER_A, aud=MCP_AUD),
        keys.sign(ORGANIZER_C, aud=MCP_AUD),
        keys.sign(ORGANIZER_A, aud=AUD),
        keys.sign(ORGANIZER_A, aud=MCP_AUD, exp_delta=-60),
    ]
    for token in tokens:
        rpc(client, "ping", headers={JWT_HEADER: token, **OAUTH_GARBAGE})
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "auth:" in logged  # the refusals were logged, with their reasons
    for token in tokens:
        assert token not in logged
        assert token.split(".")[2] not in logged
    assert "oauth:not-a-static-token" not in logged
