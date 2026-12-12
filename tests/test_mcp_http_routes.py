"""The hosted HTTP surface: route table, OAuth discovery, and build identity.

Claude.ai and ChatGPT custom connectors that cannot send a request header reach the server
at `/mcp/<key>`. A plain `/mcp` without a key is a 401 with a bearer challenge, and every
path outside `/mcp` is a 404: `/.well-known/oauth-*` says there is no OAuth instead of
letting the connector run discovery it can never finish (audit MCP-3, MCP-12). `/healthz`
and `serverInfo.version` name the installed package version, not a hardcoded string.
"""
import importlib.metadata

import pytest

pytest.importorskip("mcp")
pytest.importorskip("httpx")

from starlette.testclient import TestClient

from buildingactivity.mcp import server
from buildingactivity.mcp import tools as T

KEY = "k-mcp-secret-123"
CONNECT = "https://mcp.buildingactivity.com/mcp/<key>"
OAUTH_404 = {"error": f"oauth not supported; use {CONNECT}"}
HDR = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
       "MCP-Protocol-Version": "2025-06-18"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "route-test", "version": "1"}}}


def _client():
    app = server.http_app(T.Api("http://fixture", None, None))
    return TestClient(app, base_url="http://127.0.0.1:8765")


@pytest.mark.parametrize("path", [
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-authorization-server/mcp",
])
def test_oauth_discovery_paths_are_plain_404_without_a_key(path):
    with _client() as c:
        r = c.get(path)
    assert r.status_code == 404
    assert r.json() == OAUTH_404
    assert "www-authenticate" not in r.headers
    assert "authorization_server" not in r.text and "token_endpoint" not in r.text


def test_unknown_paths_are_404_not_401():
    with _client() as c:
        for path in ("/", "/v1/health", "/mcp/a/b", "/mcp-typo", "/openapi.json"):
            r = c.get(path)
            assert r.status_code == 404, (path, r.status_code)
            assert "www-authenticate" not in r.headers, path
        # A write to an unknown route is also a 404, not an auth challenge.
        assert c.post("/mcp/a/b", json=INIT, headers=HDR).status_code == 404


def test_mcp_without_a_key_still_401_with_bearer_challenge():
    with _client() as c:
        r = c.post("/mcp", json=INIT, headers=HDR)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert r.json()["error"]["type"] == "auth_error"


def test_key_in_the_path_and_bearer_header_still_connect():
    with _client() as c:
        path_form = c.post(f"/mcp/{KEY}", json=INIT, headers=HDR)
        bearer = c.post("/mcp", json=INIT,
                        headers={**HDR, "Authorization": f"Bearer {KEY}"})
        header = c.post("/mcp", json=INIT, headers={**HDR, "X-API-Key": KEY})
    for r in (path_form, bearer, header):
        assert r.status_code == 200, r.text
        assert r.json()["result"]["serverInfo"]["name"] == "buildingactivity"


def test_healthz_reports_the_installed_package_version():
    installed = importlib.metadata.version("buildingactivity")
    with _client() as c:
        r = c.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "version": installed}


def test_server_info_reports_the_installed_package_version():
    installed = importlib.metadata.version("buildingactivity")
    with _client() as c:
        r = c.post("/mcp", json=INIT, headers={**HDR, "X-API-Key": KEY})
    assert r.status_code == 200, r.text
    assert r.json()["result"]["serverInfo"] == {"name": "buildingactivity",
                                                "version": installed}


def test_version_is_unknown_without_distribution_metadata(monkeypatch):
    """A source tree that is not installed must not claim a version (no hardcoded 0.1.0)."""
    def missing(name):
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", missing)
    assert server._version() == "unknown"
