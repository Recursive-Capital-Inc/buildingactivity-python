"""Client identity on the API requests a tool makes (docs/mcp.md, "Keys").

The MCP server names its client to the API: `X-BA-Client: mcp` on every request, plus the
`clientInfo` name and version from that session's `initialize` when it gave them. The
fixture session records the headers of every GET, so these read exactly what went out. The
plain `Api` (the SDK path) must send none of them.
"""
import pytest

from buildingactivity.mcp import tools as T

pytest.importorskip("mcp")
pytest.importorskip("httpx")
from starlette.testclient import TestClient

from buildingactivity.mcp import server
from test_mcp_tools import KEY, FixtureServer

HDR = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
       "MCP-Protocol-Version": "2025-06-18"}
KEYED = {**HDR, "X-API-Key": KEY}
SENTINEL = "SENTINEL-CTR Zyxwv Roofing"


def init(name="claude-ai", version="0.1", rid=1, client_info=True):
    params = {"protocolVersion": "2025-06-18", "capabilities": {}}
    if client_info:
        params["clientInfo"] = {k: v for k, v in (("name", name), ("version", version))
                                if v is not None}
    return {"jsonrpc": "2.0", "id": rid, "method": "initialize", "params": params}


def call(tool="my_usage", arguments=None, rid=2):
    return {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments or {}}}


def client(srv):
    return TestClient(server.http_app(T.Api("http://fixture", None, srv)),
                      base_url="http://127.0.0.1:8765")


def test_initialize_then_tool_call_sends_the_client_identity():
    srv = FixtureServer()
    with client(srv) as c:
        assert c.post("/mcp", json=init(), headers=KEYED).status_code == 200
        r = c.post("/mcp", json=call(), headers=KEYED)
        assert r.status_code == 200, r.text
    (path, _, headers), = srv.calls  # initialize makes no API request
    assert path == "/v1/usage"
    assert headers == {"X-API-Key": KEY, "Accept": "application/json",
                       "X-BA-Client": "mcp", "X-BA-Client-Name": "claude-ai",
                       "X-BA-Client-Version": "0.1"}


def test_without_an_initialize_only_the_kind_is_sent():
    srv = FixtureServer()
    with client(srv) as c:
        assert c.post("/mcp", json=call(), headers=KEYED).status_code == 200
    (_, _, headers), = srv.calls
    assert headers["X-BA-Client"] == "mcp"
    assert "X-BA-Client-Name" not in headers and "X-BA-Client-Version" not in headers


def test_an_initialize_without_client_info_sends_only_the_kind():
    srv = FixtureServer()
    with client(srv) as c:
        assert c.post("/mcp", json=init(client_info=False), headers=KEYED).status_code == 200
        assert c.post("/mcp", json=call(), headers=KEYED).status_code == 200
    (_, _, headers), = srv.calls
    assert headers == {"X-API-Key": KEY, "Accept": "application/json", "X-BA-Client": "mcp"}


def test_only_the_name_known_sends_only_the_name():
    srv = FixtureServer()
    with client(srv) as c:
        c.post("/mcp", json=init("claude-ai", None), headers=KEYED)
        c.post("/mcp", json=call(), headers=KEYED)
    (_, _, headers), = srv.calls
    assert (headers["X-BA-Client-Name"], "X-BA-Client-Version" in headers) == ("claude-ai",
                                                                               False)


def test_client_values_are_printable_ascii_and_capped_at_100_characters():
    srv = FixtureServer()
    name = "evil\x1b[31m\n" + "n" * 120 + " \u2603"
    with client(srv) as c:
        c.post("/mcp", json=init(name, "1\x00.2"), headers=KEYED)
        c.post("/mcp", json=call(), headers=KEYED)
    (_, _, headers), = srv.calls
    assert headers["X-BA-Client-Name"] == ("evil[31m" + "n" * 120)[:100]
    assert headers["X-BA-Client-Version"] == "1.2"


def test_a_blank_name_is_omitted():
    srv = FixtureServer()
    with client(srv) as c:
        c.post("/mcp", json=init("\x00\x1f", ""), headers=KEYED)
        c.post("/mcp", json=call(), headers=KEYED)
    (_, _, headers), = srv.calls
    assert headers == {"X-API-Key": KEY, "Accept": "application/json", "X-BA-Client": "mcp"}


@pytest.mark.parametrize("other", [
    {"X-API-Key": KEY, "User-Agent": "someone-else/2"},   # same key, other user agent
    {"X-API-Key": "k-another-key"},                        # other key, same user agent
])
def test_identity_does_not_cross_keys_or_user_agents(other):
    srv = FixtureServer()
    with client(srv) as c:
        c.post("/mcp", json=init(), headers=KEYED)
        c.post("/mcp", json=call(), headers={**HDR, **other})
    (_, _, headers), = srv.calls
    assert headers["X-BA-Client"] == "mcp"
    assert "X-BA-Client-Name" not in headers and "X-BA-Client-Version" not in headers


def test_the_key_and_argument_values_never_reach_the_client_headers():
    srv = FixtureServer()
    with client(srv) as c:
        assert c.post("/mcp", json=init(), headers=KEYED).status_code == 200
        r = c.post("/mcp", json=call("search_permits", {"contractor": SENTINEL, "limit": 5}),
                   headers=KEYED)
        assert r.status_code == 200, r.text
    (path, params, headers), = srv.calls
    assert path == "/v1/permits/search" and params["contractor"] == SENTINEL
    sent = {k.lower(): v for k, v in headers.items()}
    assert {k: v for k, v in sent.items() if k.startswith("x-ba-client")} == {
        "x-ba-client": "mcp", "x-ba-client-name": "claude-ai", "x-ba-client-version": "0.1"}
    assert sent["x-api-key"] == KEY
    for value in (v for k, v in sent.items() if k != "x-api-key"):
        assert SENTINEL not in value and KEY not in value


def test_every_tool_call_sends_the_identity():
    srv = FixtureServer()
    with client(srv) as c:
        c.post("/mcp", json=init(), headers=KEYED)
        c.post("/mcp", json=call("geo_lookup", {"q": "Marin"}), headers=KEYED)
        c.post("/mcp", json=call("my_usage"), headers=KEYED)
    assert len(srv.calls) == 2
    for _, _, headers in srv.calls:
        assert headers["X-BA-Client"] == "mcp"
        assert headers["X-BA-Client-Name"] == "claude-ai"


def test_the_plain_sdk_sends_no_client_headers():
    srv = FixtureServer()
    plain = T.Api("http://fixture", KEY, srv)
    plain.get("/v1/usage")
    plain.with_key(KEY).get("/v1/usage")
    assert [h for _, _, h in srv.calls] == [
        {"X-API-Key": KEY, "Accept": "application/json"}] * 2
    assert T.client_headers() == {"X-BA-Client": "mcp"}


def test_a_bare_server_api_still_names_the_kind():
    """The stdio server never sees an initialize, but its requests say they came via MCP."""
    srv = FixtureServer()
    api = T.Api("http://fixture", KEY, srv).with_client(None, None)
    T.call_tool("my_usage", {}, api)
    (_, _, headers), = srv.calls
    assert headers["X-BA-Client"] == "mcp"
    assert "X-BA-Client-Name" not in headers
