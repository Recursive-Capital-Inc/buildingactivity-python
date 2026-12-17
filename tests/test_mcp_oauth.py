"""OAuth resource side of the MCP host (oauth.py, server.http_app).

The host is an RFC 9728 protected resource: both well-known paths carry the document,
a request with no credential answers 401 with `WWW-Authenticate: Bearer
resource_metadata="..."`, an access token is forwarded to the API exactly like a key,
and an expired token's 401 reaches the client with the same header so it refreshes.
Key callers see the responses they always did, including the `/mcp/<key>` URL form.
Browser clients named in config get CORS on the metadata, the endpoint and their
preflight.

The transport tests need the optional `mcp` SDK and httpx (skipped without them); the
config tests run everywhere.
"""
import json

import pytest

from buildingactivity.mcp import oauth
from buildingactivity.mcp import tools as T

RESOURCE = "https://mcp.example.test/mcp"
AUTH_SERVER = "https://app.example.test"
CHALLENGE = f'Bearer resource_metadata="{RESOURCE.rsplit("/mcp", 1)[0]}/.well-known/' \
            'oauth-protected-resource/mcp"'
KEY = "k-mcp-secret-123"
TOKEN = "at_access_token_456"
HDR = {"Accept": "application/json, text/event-stream",
       "Content-Type": "application/json", "MCP-Protocol-Version": "2025-06-18"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "t", "version": "1"}}}
CALL = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "geo_lookup", "arguments": {"q": "Marin"}}}
GEO_BODY = {"data": [{"id": "cty_06041", "level": "county", "name": "Marin County"}]}


class Resp:
    def __init__(self, status, body, headers=None):
        self.status_code, self._body = status, body
        self.headers = headers or {}

    def json(self):
        return self._body


class ApiStub:
    """records every GET and answers 200 (or the configured error) for it."""

    def __init__(self, status=200, body=None):
        self.status, self.body, self.calls = status, body, []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params or {}),
                           "headers": dict(headers or {})})
        if self.status != 200:
            return Resp(self.status, self.body,
                        {"X-Request-Id": "req_" + "b" * 32, "X-Records-Request": "0"})
        return Resp(200, self.body or GEO_BODY,
                    {"X-Records-Request": "1", "X-Request-Id": "req_" + "a" * 32})


def config(**kw):
    kw.setdefault("resource", RESOURCE)
    kw.setdefault("authorization_server", AUTH_SERVER)
    return oauth.Config(**kw)


@pytest.fixture
def stub():
    return ApiStub()


def make_app(stub, *, use_env_key=False, **cfg):
    pytest.importorskip("mcp")
    pytest.importorskip("httpx")
    from buildingactivity.mcp import server

    return server.http_app(T.Api("http://fixture", "env-key-not-used", stub),
                           use_env_key=use_env_key, config=config(**cfg))


def test_config_comes_from_the_environment_with_production_defaults(monkeypatch):
    for name in (oauth.ENV_RESOURCE, oauth.ENV_AUTHORIZATION_SERVER, oauth.ENV_ALLOWED_ORIGINS):
        monkeypatch.delenv(name, raising=False)
    c = oauth.Config()
    assert c.resource == "https://mcp.buildingactivity.com/mcp"
    assert c.authorization_server == "https://app.buildingactivity.com"
    assert set(c.origins) == {"https://claude.ai", "https://chatgpt.com",
                              "https://gemini.google.com"}
    assert c.metadata_paths == ("/.well-known/oauth-protected-resource",
                                "/.well-known/oauth-protected-resource/mcp")

    monkeypatch.setenv(oauth.ENV_RESOURCE, "https://mcp.staging.example.test/mcp/")
    monkeypatch.setenv(oauth.ENV_AUTHORIZATION_SERVER, "https://app.staging.example.test/")
    monkeypatch.setenv(oauth.ENV_ALLOWED_ORIGINS, "https://one.example, https://two.example")
    c = oauth.Config()
    assert c.resource == "https://mcp.staging.example.test/mcp"
    assert c.authorization_server == "https://app.staging.example.test"
    assert set(c.origins) == {"https://one.example", "https://two.example"}
    assert c.metadata_url == ("https://mcp.staging.example.test/.well-known/"
                              "oauth-protected-resource/mcp")


def test_metadata_document_names_the_resource_its_authorization_server_and_scope():
    doc = config().metadata()
    assert doc == {"resource": RESOURCE, "authorization_servers": [AUTH_SERVER],
                   "scopes_supported": ["read"], "bearer_methods_supported": ["header"]}
    assert config().challenge() == CHALLENGE


def test_both_well_known_paths_serve_the_document_with_cors(stub):
    app = make_app(stub)
    from starlette.testclient import TestClient

    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        for path in ("/.well-known/oauth-protected-resource",
                     "/.well-known/oauth-protected-resource/mcp"):
            r = c.get(path, headers={"Origin": "https://claude.ai"})
            assert r.status_code == 200, r.text
            assert r.json() == config().metadata()
            assert r.headers["content-type"].startswith("application/json")
            assert "max-age=" in r.headers["cache-control"]
            assert r.headers["access-control-allow-origin"] == "https://claude.ai"
        # Public metadata is readable from an origin that is not a configured client.
        r = c.get("/.well-known/oauth-protected-resource/mcp",
                  headers={"Origin": "https://elsewhere.example"})
        assert r.headers["access-control-allow-origin"] == "*"
        # No credential is needed for the document itself.
        assert c.get("/.well-known/oauth-protected-resource/mcp").status_code == 200
    assert not stub.calls


def test_a_request_without_a_credential_gets_401_and_the_oauth_challenge(stub):
    app = make_app(stub)
    from starlette.testclient import TestClient

    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        r = c.post("/mcp", json=INIT, headers={**HDR, "Origin": "https://claude.ai"})
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == CHALLENGE
    assert r.headers["access-control-allow-origin"] == "https://claude.ai"
    body = r.json()
    assert body["error"]["type"] == "auth_error" and body["error"]["param"] is None
    assert "X-API-Key" in body["error"]["message"] and "OAuth" in body["error"]["message"]
    assert not stub.calls  # refused before the API is touched


def test_an_oauth_access_token_is_forwarded_exactly_like_a_key(stub):
    app = make_app(stub)
    from starlette.testclient import TestClient

    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        assert c.post("/mcp", json=INIT, headers={**HDR,
                                                  "Authorization": f"Bearer {TOKEN}"}
                      ).status_code == 200
        r = c.post("/mcp", json=CALL, headers={**HDR,
                                               "Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200, r.text
    assert not r.json()["result"].get("isError")
    assert stub.calls[-1]["headers"]["X-API-Key"] == TOKEN  # the token, unchanged
    assert r.headers.get("www-authenticate") is None


def test_an_expired_token_401_reaches_the_client_with_the_challenge():
    stub = ApiStub(status=401, body={"error": {
        "type": "auth_error", "param": None,
        "message": "access token expired"}, "request_id": "req_" + "c" * 32})
    app = make_app(stub)
    from starlette.testclient import TestClient

    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        r = c.post("/mcp", json=CALL, headers={**HDR, "Origin": "https://claude.ai",
                                               "Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == CHALLENGE
    assert r.headers["access-control-allow-origin"] == "https://claude.ai"
    assert r.json()["error"]["type"] == "auth_error"
    assert "access token expired" in r.json()["error"]["message"]


def test_key_callers_get_the_responses_they_always_did(stub):
    app = make_app(stub)
    from starlette.testclient import TestClient

    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        by_header = c.post("/mcp", json=CALL, headers={**HDR, "X-API-Key": KEY})
        by_bearer = c.post("/mcp", json=CALL, headers={**HDR,
                                                       "Authorization": f"Bearer {KEY}"})
    assert by_header.status_code == by_bearer.status_code == 200
    assert by_header.content == by_bearer.content  # one response, either spelling
    assert by_header.headers.get("www-authenticate") is None
    result = json.loads(by_header.content)["result"]
    assert not result.get("isError") and "cty_06041" in result["content"][0]["text"]
    assert [call["headers"]["X-API-Key"] for call in stub.calls] == [KEY, KEY]


def test_the_key_in_the_url_path_still_reaches_the_tool_layer(stub):
    """The URL form (clients with no header support) survives the OAuth wrapper: the key
    moves into X-API-Key, the tool runs, and the browser client gets CORS back."""
    app = make_app(stub)
    from starlette.testclient import TestClient

    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        r = c.post(f"/mcp/{KEY}", json=CALL,
                   headers={**HDR, "Origin": "https://chatgpt.com"})
    assert r.status_code == 200, r.text
    assert not r.json()["result"].get("isError")
    assert stub.calls[-1]["headers"]["X-API-Key"] == KEY
    assert r.headers["access-control-allow-origin"] == "https://chatgpt.com"
    assert r.headers.get("www-authenticate") is None


def test_a_path_key_request_is_byte_identical_to_a_header_key_request(stub):
    app = make_app(stub)
    from starlette.testclient import TestClient

    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        in_path = c.post(f"/mcp/{KEY}", json=CALL, headers=HDR)
        in_header = c.post("/mcp", json=CALL, headers={**HDR, "X-API-Key": KEY})
    assert in_path.status_code == in_header.status_code == 200
    assert in_path.content == in_header.content


def test_a_rejected_key_answers_401_with_the_same_shape_and_challenge():
    stub = ApiStub(status=401, body={"error": {
        "type": "auth_error", "param": None, "message": "unknown key"},
        "request_id": "req_" + "d" * 32})
    app = make_app(stub)
    from starlette.testclient import TestClient

    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        r = c.post("/mcp", json=CALL, headers={**HDR, "X-API-Key": "revoked"})
        path_form = c.post("/mcp/revoked", json=CALL, headers=HDR)
    for rejected in (r, path_form):
        assert rejected.status_code == 401
        assert rejected.headers["www-authenticate"] == CHALLENGE
        assert rejected.json()["error"] == {"type": "auth_error", "message": "unknown key",
                                            "param": None}


@pytest.mark.parametrize("origin", ["https://claude.ai", "https://chatgpt.com",
                                    "https://gemini.google.com"])
def test_preflight_from_each_browser_client_is_allowed(origin, stub):
    app = make_app(stub)
    from starlette.testclient import TestClient

    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        r = c.options("/mcp", headers={"Origin": origin,
                                       "Access-Control-Request-Method": "POST",
                                       "Access-Control-Request-Headers": "authorization, "
                                                                         "content-type"})
    assert r.status_code == 204
    assert r.headers["access-control-allow-origin"] == origin
    assert "POST" in r.headers["access-control-allow-methods"]
    assert "authorization" in r.headers["access-control-allow-headers"]
    assert int(r.headers["access-control-max-age"]) >= 600


def test_preflight_on_the_metadata_path_is_allowed(stub):
    app = make_app(stub)
    from starlette.testclient import TestClient

    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        r = c.options("/.well-known/oauth-protected-resource/mcp",
                      headers={"Origin": "https://claude.ai",
                               "Access-Control-Request-Method": "GET"})
    assert r.status_code == 204
    assert r.headers["access-control-allow-origin"] == "https://claude.ai"


def test_preflight_from_an_unlisted_origin_is_refused_and_bare_options_is_not(stub):
    app = make_app(stub)
    from starlette.testclient import TestClient

    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        r = c.options("/mcp", headers={"Origin": "https://elsewhere.example",
                                       "Access-Control-Request-Method": "POST"})
        assert r.status_code == 403
        assert "not an allowed MCP client" in r.json()["error"]["message"]
        assert c.options("/mcp").status_code == 204


def test_cors_reaches_the_mcp_endpoint_but_not_an_unlisted_origin(stub):
    app = make_app(stub)
    from starlette.testclient import TestClient

    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        listed = c.post("/mcp", json=CALL, headers={**HDR, "X-API-Key": KEY,
                                                   "Origin": "https://chatgpt.com"})
        unlisted = c.post("/mcp", json=CALL, headers={**HDR, "X-API-Key": KEY,
                                                     "Origin": "https://elsewhere.example"})
    assert listed.headers["access-control-allow-origin"] == "https://chatgpt.com"
    assert "mcp-session-id" in listed.headers["access-control-expose-headers"].lower()
    assert "access-control-allow-origin" not in unlisted.headers


def test_use_env_key_serves_metadata_and_does_not_challenge(stub):
    app = make_app(stub, use_env_key=True)
    from starlette.testclient import TestClient

    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        assert c.get("/.well-known/oauth-protected-resource/mcp").status_code == 200
        r = c.post("/mcp", json=CALL, headers=HDR)
    assert r.status_code == 200 and not r.json()["result"].get("isError")
    assert stub.calls[-1]["headers"]["X-API-Key"] == "env-key-not-used"


def test_a_public_host_bind_admits_the_host_and_the_browser_clients():
    pytest.importorskip("mcp")
    from buildingactivity.mcp import server

    settings = server._security("127.0.0.1", ["mcp.buildingactivity.com"],
                                config().origins)
    assert settings is not None and settings.enable_dns_rebinding_protection
    assert "mcp.buildingactivity.com" in settings.allowed_hosts
    assert "https://claude.ai" in settings.allowed_origins
    assert "https://chatgpt.com" in settings.allowed_origins
    assert "https://gemini.google.com" in settings.allowed_origins
    assert server._security("0.0.0.0", []) is None
    loopback = server._security("127.0.0.1", [], config().origins)
    assert loopback is not None and "127.0.0.1:*" in loopback.allowed_hosts
    assert "https://claude.ai" in loopback.allowed_origins


def test_request_key_reads_a_key_or_a_bearer_token_and_ignores_other_schemes():
    assert oauth.request_key({"x-api-key": " k1 "}) == "k1"
    assert oauth.request_key({"authorization": "Bearer at_1"}) == "at_1"
    assert oauth.request_key({"authorization": "Basic zzz"}) is None
    assert oauth.request_key({}) is None and oauth.request_key(None) is None
