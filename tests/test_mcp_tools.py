"""MCP server: tool schemas, every tool against a fixture server, the token budget, error
passthrough, key handling and the transports.

The fixture server answers with recorded /v1 200 bodies (tests/fixtures/responses.json:
real API responses with build-only fields removed), so the tools are checked against the
API's actual shapes. Transport tests need the optional `mcp` SDK (skipped without it).
"""
import copy
import json
import pathlib
import re

import pytest
import requests

from buildingactivity.cli import main as cli
from buildingactivity.mcp import tools as T

KEY = "k-mcp-secret-123"
FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "responses.json"
EXAMPLES = json.loads(FIXTURES.read_text())
# The decision detail and ID routes are not in the recorded set; both return the same
# decision objects the recorded search does, so they are derived from it, not invented.
_DECISIONS = EXAMPLES["GET /v1/decisions/search"]["body"]["items"]
EXAMPLES.setdefault("GET /v1/decisions/{decision_id}",
                    {"status": 200, "body": _DECISIONS[0]})
EXAMPLES.setdefault("GET /v1/decisions",
                    {"status": 200, "body": {"items": _DECISIONS[:2], "meta": {}}})
RECORD_TOOLS = {"search_permits", "get_permit", "search_projects", "get_project",
                "search_decisions", "get_decision", "search_signals", "get_signal"}


class Resp:
    def __init__(self, status, body, headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {}

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


def _routes():
    out = []
    for key in EXAMPLES:
        method, path = key.split(" ", 1)
        if method != "GET":
            continue
        rx = "^" + re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(path)) + "$"
        out.append((path.count("{"), rx, key))
    return sorted(out)


ROUTES = _routes()


class FixtureServer:
    """requests-style session answering GETs with the recorded example for the route."""

    def __init__(self, pad_to=None, status=None, body=None):
        self.calls, self.pad_to, self.status, self.body = [], pad_to, status, body

    def get(self, url, params=None, headers=None, timeout=None):
        path = url.split("://", 1)[-1].split("/", 1)[-1]
        path = "/" + path
        self.calls.append((path, dict(params or {}), dict(headers or {})))
        if self.status:
            return Resp(self.status, self.body, {"X-Request-Id": "req_" + "b" * 32,
                                                 "X-Records-Request": "0"})
        if headers.get("X-API-Key") != KEY:
            return Resp(401, {"error": {"type": "auth_error", "message": "bad key",
                                        "param": None}, "request_id": "req_" + "c" * 32})
        key = next(k for _, rx, k in ROUTES if re.match(rx, path))
        body = copy.deepcopy(EXAMPLES[key]["body"])
        rows = body.get("items") if "items" in body else body.get("data")
        if self.pad_to and isinstance(rows, list) and rows:
            rows[:] = [_long(copy.deepcopy(rows[i % len(rows)])) for i in range(self.pad_to)]
        n = len(rows) if isinstance(rows, list) else 1
        return Resp(200, body, {"X-Records-Request": str(n), "X-Request-Id": "req_" + "a" * 32})


def _long(row):
    """Worst-case text: every string field 400 characters long."""
    for k, v in row.items():
        if isinstance(v, str) and k not in ("id", "source_url"):
            row[k] = (v + " ") * (400 // (len(v) + 1) + 1)
    return row


def api(session=None, key=KEY):
    return T.Api("http://fixture", key, session or FixtureServer())


# One call per tool, with the arguments an agent would send.
CALLS = {
    "resolve_address": {"address": "50 Barbaree Way, Tiburon, CA"},
    "get_property": {"id": "prp_vuoc6a72qoqzzmubcrva"},
    "search_permits": {"address_id": ["adr_vuoc6a72qoqzzmubcrva"]},
    "get_permit": {"id": "pmt_dzptshzmc6mlibuavdrq"},
    "permit_history": {"id": "pmt_eb6tcugeh4nd4wbpaf2a"},
    "search_contractors": {"geo_id": "cty_06041", "tags": ["plumbing"]},
    "get_contractor": {"id": "ctr_73devkcy7vpjbrgu77vq"},
    "geo_lookup": {"q": "Marin", "state": "CA"},
    "metrics": {"geo_id": "cty_06041", "from": "2026-07", "to": "2026-09"},
    "coverage": {"geo_id": "cty_06041"},
    "search_projects": {"geo_id": "msa_31080", "min_value": 50000000},
    "get_project": {"id": "prj_drxydx7ulmdev7qg2ona"},
    "search_decisions": {"geo_id": "cty_48113", "category": ["rezoning"]},
    "get_decision": {"id": "dec_nj6ldlibjised5x3v4kq"},
    "search_signals": {"geo_id": "cty_06037", "category": ["ceqa_nod"]},
    "get_signal": {"id": "sig_lwzmzsozu2zgi2tbki6q"},
    "recent_changes": {"geo_id": "cty_04013", "tags": ["solar"], "types": ["created"]},
    "list_tags": {},
    "my_usage": {},
}
PATHS = {
    "resolve_address": "/v1/addresses/search", "get_property": "/v1/properties/prp_",
    "search_permits": "/v1/permits/search", "get_permit": "/v1/permits/pmt_",
    "permit_history": "/v1/permits/pmt_eb6tcugeh4nd4wbpaf2a/history",
    "search_contractors": "/v1/contractors/search", "get_contractor": "/v1/contractors/ctr_",
    "geo_lookup": "/v1/geo/search", "metrics": "/v1/metrics", "coverage": "/v1/meta/coverage",
    "search_projects": "/v1/projects", "get_project": "/v1/projects/prj_",
    "search_decisions": "/v1/decisions/search", "get_decision": "/v1/decisions/dec_",
    "search_signals": "/v1/signals",
    "get_signal": "/v1/signals/sig_", "recent_changes": "/v1/changes",
    "list_tags": "/v1/lists/tags", "my_usage": "/v1/usage",
}


# ---- schemas ---------------------------------------------------------------------------

PER_TOOL_MAX = 8500  # chars of one tool's JSON: search_permits carries 47 route filters
LIST_MAX = 36000  # the whole list, about 7,600 tokens


def test_nineteen_tools_with_closed_schemas():
    tools = T.list_tools()
    assert len(tools) == 19 and set(CALLS) == {t["name"] for t in tools}
    for t in tools:
        s = t["inputSchema"]
        assert s["type"] == "object" and s["additionalProperties"] is False
        assert set(s.get("required", ())) <= set(s["properties"])
        assert len(t["description"]) <= 200, t["name"]
        assert len(json.dumps(t)) < PER_TOOL_MAX, t["name"]
        for name, p in s["properties"].items():
            assert p.get("type") in ("string", "integer", "number", "boolean", "array"), name
    assert len(json.dumps(tools)) < LIST_MAX


def test_schemas_are_valid_json_schema_and_accept_the_example_calls():
    jsonschema = pytest.importorskip("jsonschema")
    for t in T.list_tools():
        jsonschema.Draft202012Validator.check_schema(t["inputSchema"])
        jsonschema.validate(CALLS[t["name"]], t["inputSchema"])


def test_argument_checks_follow_the_schema():
    a = api()
    for args, param in [({"address": "1 Main", "bogus": 1}, "bogus"), ({}, "address"),
                        ({"address": "1 Main", "limit": 0}, "limit"),
                        ({"address": "1 Main", "limit": "5"}, "limit"),
                        ({"address": "1 Main", "limit": True}, "limit")]:
        out, err = T.call_tool("resolve_address", args, a)
        assert err and out["error"]["type"] == "validation_error"
        assert out["error"]["param"] == param and out["records_charged"] == 0
    out, err = T.call_tool("search_permits", {"status": ["nope"]}, a)
    assert err and out["error"]["param"] == "status"
    out, err = T.call_tool("nope", {}, a)
    assert err and out["error"]["type"] == "not_found"


def _param(path, name):
    for p in cli.load_spec()["paths"][path]["get"].get("parameters", []):
        if p["name"] == name:
            return p
    raise AssertionError(f"{path} has no parameter {name}")


def _enum(path, name):
    s = cli._value_schema(_param(path, name)["schema"])
    return set((cli._value_schema(s["items"]) if s.get("type") == "array" else s)["enum"])


def test_every_route_parameter_is_exposed_and_every_property_is_one():
    """The schemas are built from the spec, so this checks both directions at once: no
    route filter is hidden and no tool argument is one the API would ignore."""
    assert T.drift() == []


def test_limits_are_the_routes_own():
    for name, path in [("search_permits", "/v1/permits/search"),
                       ("search_signals", "/v1/signals"),
                       ("search_projects", "/v1/projects"),
                       ("search_decisions", "/v1/decisions/search"),
                       ("search_contractors", "/v1/contractors/search"),
                       ("recent_changes", "/v1/changes"),
                       ("permit_history", "/v1/permits/{permit_id}/history")]:
        route = _param(path, "limit")["schema"]
        p = T.TOOLS[name].schema["properties"]["limit"]
        assert p["maximum"] == route["maximum"], name
        assert p["default"] == min(route.get("default", 10), 10), name  # metered rows
    assert T.TOOLS["search_permits"].schema["properties"]["limit"]["maximum"] == 200
    assert T.TOOLS["recent_changes"].schema["properties"]["limit"]["maximum"] == 500
    assert T.TOOLS["permit_history"].schema["properties"]["limit"]["maximum"] == 1000


def test_enums_come_from_the_spec():
    assert set(T.PERMIT_SORTS) == _enum("/v1/permits/search", "sort")
    assert set(T.PERMIT_STATUSES) == _enum("/v1/permits/search", "status")
    assert set(T.PROJECT_TYPES) == _enum("/v1/projects", "type")
    assert set(T.SIGNAL_KINDS) == _enum("/v1/signals", "kind")
    assert set(T.GEO_LEVELS) == _enum("/v1/geo/search", "level")
    # the spec's category enum omits unclassified although its text accepts it; the tool
    # adds it (MCP-20) and must not invent anything else
    assert set(T.PERMIT_CLASSES) - {"unclassified"} == _enum("/v1/permits/search", "category")
    assert "unclassified" in _param("/v1/permits/search", "category")["description"]


def test_description_only_vocabs_still_match_the_spec_text():
    """Four vocabs have no enum in the spec, only a description naming the values."""
    for path, name, values in [("/v1/contractors/search", "sort", T.CONTRACTOR_SORTS),
                               ("/v1/changes", "types", T.CHANGE_TYPES),
                               ("/v1/changes", "fields", T.CHANGE_FIELDS),
                               ("/v1/metrics", "group_by", T.METRIC_DIMS)]:
        text = _param(path, name)["description"]
        for v in values:
            assert re.search(rf"\b{re.escape(v)}\b", text), (path, name, v)


def test_the_audit_filters_are_exposed():
    """The filters MCP-4..MCP-10 named, by tool, in one place (drift() covers the rest)."""
    wanted = {
        "search_permits": {"zip", "agency", "city", "county", "contractor_license", "type",
                           "project_key", "max_value", "has_value", "has_contractor",
                           "include_suspect", "construction_only", "finaled_from",
                           "finaled_to", "permit_from", "permit_to", "updated_from",
                           "updated_to", "first_seen_from", "first_seen_to",
                           "min_approval_days", "min_construction_days", "bbox", "lat",
                           "lon", "radius_km", "state"},
        "search_signals": {"include", "event_type", "stage", "stage_from", "state"},
        "search_decisions": {"source", "subcategory", "has_address", "project_id",
                             "include_count"},
        "search_contractors": {"classification", "license_status", "min_permits",
                               "min_value", "include_tallies", "kind"},
        "recent_changes": {"contractor_id", "backfill"},
        "search_projects": {"changed_since", "party", "party_role", "apn", "address",
                            "address_id", "stage_changed_since", "state"},
    }
    for name, params in wanted.items():
        props = T.TOOLS[name].schema["properties"]
        assert not params - set(props), (name, sorted(params - set(props)))


def test_the_excluded_parameters_are_few_and_documented():
    gated = {"owner", "applicant"}  # the API has these filters, the tool does not
    for name in ("search_permits", "recent_changes"):
        assert set(T.TOOLS[name].params.exclude) - gated == {"within"}
        assert gated.isdisjoint(T.TOOLS[name].schema["properties"])
        assert T.TOOLS[name].params.exclude["within"].strip()
        assert "within" not in T.TOOLS[name].schema["properties"]
    assert set(T.TOOLS["get_contractor"].params.exclude) == {"include_tallies"}


def test_a_new_route_parameter_appears_with_no_code_change():
    """The contract for the spec growing: a new query parameter (permit_number on the
    permit search, a licence number on the contractor search) is exposed and sent without
    a code change, because the schema and the wire map are built from the spec."""
    spec = copy.deepcopy(cli.load_spec())

    def add(path, name, desc):
        spec["paths"][path]["get"]["parameters"].append({
            "name": name, "in": "query", "required": False, "description": desc,
            "schema": {"anyOf": [{"type": "string"}, {"type": "null"}],
                       "title": name.replace("_", " ").title()}})

    add("/v1/permits/search", "permit_number", "The issuer's permit number, exactly.")
    add("/v1/contractors/search", "license_number", "A contractor licence number.")
    tools = {t["name"]: t for t in T.list_tools(spec)}
    assert tools["search_permits"]["inputSchema"]["properties"]["permit_number"]["type"] \
        == "string"
    assert "license_number" in tools["search_contractors"]["inputSchema"]["properties"]
    # the handler sends any argument its route declares
    assert T.TOOLS["search_permits"].params.wire({"permit_number": "B35933"}, spec_=spec) \
        == {"permit_number": "B35933"}
    assert T.TOOLS["search_contractors"].params.wire(
        {"license_number": "888104"}, route="/v1/contractors/search", spec_=spec) \
        == {"license_number": "888104"}
    assert T.drift(spec) == []


# ---- every tool against the fixture server ---------------------------------------------

@pytest.mark.parametrize("name", sorted(CALLS))
def test_each_tool_against_the_fixture_server(name):
    srv = FixtureServer()
    out, err = T.call_tool(name, CALLS[name], api(srv))
    assert not err, out
    assert len(srv.calls) == 1  # one HTTP call per tool
    path, _params, headers = srv.calls[0]
    assert path.startswith(PATHS[name]) and headers["X-API-Key"] == KEY
    assert isinstance(out["records_charged"], int)
    rows = out["items"] if "items" in out else [out["item"]]
    assert rows and all(isinstance(r, dict) and r for r in rows)
    if "items" in out:
        assert "next_cursor" in out
    if name in RECORD_TOOLS:
        assert all("source_url" in r for r in rows)
        assert any(r["source_url"] for r in rows)
    if name == "get_project":
        assert all("source_url" in i for i in out["item"]["items"])


def test_search_permits_sends_the_filters_and_returns_compact_rows():
    srv = FixtureServer()
    out, _ = T.call_tool("search_permits", {"address_id": "adr_x", "tags": ["solar", "-pool"],
                                            "status": ["issued", "finaled"],
                                            "include_count": True, "cursor": "abc"}, api(srv))
    params = srv.calls[0][1]
    assert params == {"address_id": "adr_x", "tags": "solar,-pool", "status": "issued,finaled",
                      "include_count": "true", "cursor": "abc", "sort": "issued_desc",
                      "limit": 10}
    row = out["items"][0]
    assert row["id"].startswith("pmt_") and row["source_url"].startswith("https://")
    assert "provenance" not in row and "first_seen" not in row
    assert out["next_cursor"] == EXAMPLES["GET /v1/permits/search"]["body"]["next_cursor"]
    assert out["records_charged"] == len(out["items"])
    assert out["total_count"] == {"value": 8, "relation": "eq"}


def test_get_property_ways_in():
    srv = FixtureServer()
    a = api(srv)
    out, err = T.call_tool("get_property", {"apn": "05506128", "county_fips": "06041"}, a)
    assert not err and srv.calls[-1][0] == "/v1/properties/lookup" and out["items"]
    out, err = T.call_tool("get_property", {"lat": 37.89, "lon": -122.5}, a)
    assert not err and srv.calls[-1][0] == "/v1/properties/near"
    out, err = T.call_tool("get_property", {"id": "prp_a", "address": "x"}, a)
    assert err and out["error"]["type"] == "validation_error"
    out, err = T.call_tool("get_property", {"lat": 1.0}, a)
    assert err and out["error"]["param"] == "lon"


def test_contractor_license_goes_to_lookup():
    srv = FixtureServer()
    out, err = T.call_tool("search_contractors", {"license": "215233", "state": "CA"}, api(srv))
    assert not err and srv.calls[0][0] == "/v1/contractors/lookup"
    assert srv.calls[0][1] == {"license": "215233", "state": "CA"}
    assert out["items"][0]["license"] == "215233"
    # a license lookup cannot honour search filters, so it refuses them instead of dropping them
    srv = FixtureServer()
    out, err = T.call_tool("search_contractors", {"license": "215233", "geo_id": "cty_06041"},
                           api(srv))
    assert err and out["error"]["type"] == "validation_error"
    assert out["error"]["param"] == "geo_id" and not srv.calls


# ---- token budget ----------------------------------------------------------------------

@pytest.mark.parametrize("name", sorted(CALLS))
def test_a_ten_row_page_stays_under_the_token_budget(name):
    """The default page is ten rows (MCP_DEFAULT_ROWS): the API meters distinct records a
    month, so a bigger default burns quota as well as context. Ten rows of every text field
    at its worst case stay under the budget; the caller widens the page with limit."""
    srv = FixtureServer(pad_to=50)
    out, err = T.call_tool(name, CALLS[name], api(srv))
    assert not err, out
    limit = srv.calls[0][1].get("limit")
    if "items" in out and limit:
        assert len(out["items"]) <= 50  # the fixture ignores limit; the API does not
    page = {**out, "items": out["items"][:10]} if "items" in out else out
    assert T.estimate_tokens(T.to_text(page)) < T.TOKEN_BUDGET, (name,
                                                                 T.estimate_tokens(T.to_text(page)))


def test_text_is_clipped():
    srv = FixtureServer(pad_to=10)
    out, _ = T.call_tool("search_permits", {}, api(srv))
    assert all(len(r.get("description") or "") <= T.TEXT_MAX for r in out["items"])


# ---- errors and the key -----------------------------------------------------------------

def test_api_errors_pass_the_apis_body_through_intact():
    """MCP-11: doc_url, details and a 402 gate's areas_needed/upgrade_url are the parts a
    caller can act on, so none of the API's error body is rebuilt away."""
    body = {"error": {"type": "area_not_entitled", "message": "outside your feed",
                      "param": None, "doc_url": "https://buildingactivity.com/api/errors#x",
                      "details": [{"loc": ["query", "geo_id"], "msg": "no state 'US'"}],
                      "areas_needed": ["cty_06041"],
                      "upgrade_url": "https://buildingactivity.com/pricing"},
            "areas_needed": ["cty_06041"],
            "request_id": "req_" + "b" * 32}
    out, err = T.call_tool("get_permit", {"id": "pmt_x"}, api(FixtureServer(status=402, body=body)))
    assert err and out["status"] == 402 and out["records_charged"] == 0
    assert out["error"]["type"] == "area_not_entitled"
    assert out["error"]["doc_url"] == "https://buildingactivity.com/api/errors#x"
    assert out["error"]["details"] == [{"loc": ["query", "geo_id"], "msg": "no state 'US'"}]
    assert out["error"]["areas_needed"] == ["cty_06041"]
    assert out["error"]["upgrade_url"] == "https://buildingactivity.com/pricing"
    assert out["areas_needed"] == ["cty_06041"]  # a top-level sibling survives too
    assert out["request_id"] == "req_" + "b" * 32
    out, err = T.call_tool("get_permit", {"id": "pmt_x"}, api(FixtureServer(status=502)))
    assert err and out["error"]["type"] == "server_error" and out["status"] == 502


def test_a_429_carries_retry_after_and_rate_limit_remaining():
    class Limited:
        def get(self, url, params=None, headers=None, timeout=None):
            return Resp(429, {"error": {"type": "rate_limited", "message": "slow down",
                                        "param": None}},
                        {"Retry-After": "7", "X-RateLimit-Remaining": "0",
                         "X-Request-Id": "req_" + "d" * 32})

    out, err = T.call_tool("geo_lookup", {"q": "Marin"}, T.Api("http://fixture", KEY, Limited()))
    assert err and out["status"] == 429
    assert out["retry_after"] == 7 and out["rate_limit_remaining"] == 0
    assert out["error"]["type"] == "rate_limited"


def test_wrong_key_is_auth_error_and_missing_key_never_calls(monkeypatch):
    out, err = T.call_tool("get_permit", {"id": "pmt_x"}, api(key="wrong"))
    assert err and out["error"]["type"] == "auth_error" and out["status"] == 401
    srv = FixtureServer()
    monkeypatch.delenv(T.ENV_KEY, raising=False)
    out, err = T.call_tool("get_permit", {"id": "pmt_x"}, T.Api("http://fixture", None, srv))
    assert err and out["error"]["type"] == "auth_error" and not srv.calls


def test_unreachable_api_is_unavailable():
    class Down:
        def get(self, *a, **k):
            raise requests.ConnectionError("refused " + KEY)

    out, err = T.call_tool("geo_lookup", {"q": "Marin"}, api(Down()))
    assert err and out["error"]["type"] == "unavailable"
    assert KEY not in T.to_text(out)


def test_key_never_appears_in_answers_or_repr(monkeypatch):
    monkeypatch.setenv(T.ENV_KEY, KEY)
    monkeypatch.setenv(T.ENV_URL, "http://fixture/")
    a = T.Api(session=FixtureServer())
    assert a.base_url == "http://fixture" and KEY not in repr(a) and "set" in repr(a)
    for name, args in CALLS.items():
        out, _ = T.call_tool(name, args, a)
        assert KEY not in T.to_text(out)


def test_ids_are_quoted_into_the_path():
    srv = FixtureServer(status=404, body={"error": {"type": "not_found", "message": "no", "param": None}})
    T.call_tool("get_permit", {"id": "../usage?x=1"}, api(srv))
    assert srv.calls[0][0] == "/v1/permits/..%2Fusage%3Fx%3D1"


# ---- the new tools: signals, changes, tags, usage ---------------------------------------

def test_signals_carry_stage_size_and_source_url():
    srv = FixtureServer()
    out, err = T.call_tool("search_signals", {"geo_id": "cty_06037", "large_only": True,
                                              "min_value": 1e6, "source": ["ceqanet"]},
                           api(srv))
    assert not err, out
    assert srv.calls[0][1] == {"geo_id": "cty_06037", "large_only": "true", "min_value": 1e6,
                               "source": "ceqanet", "limit": 10}
    row = out["items"][0]
    assert row["id"].startswith("sig_") and row["status"] == "approved"
    assert row["source_url"].startswith("https://")
    out, err = T.call_tool("get_signal", {"id": "sig_lwzmzsozu2zgi2tbki6q"}, api())
    item = out["item"]
    assert item["size"] == {"units": 120.0, "sqft": 80472.0, "acres": 3.13}
    assert item["apns"] == ["646-100-7100"] and item["project_id"].startswith("prj_")


def test_signal_stage_and_status_are_separate_fields():
    """MCP-13: `stage` is the canonical lifecycle stage, `status` the source's own text;
    the tool used to report status under the key `stage`."""
    body = {"items": [{"id": "sig_x", "stage": "entitlement", "status": "Agenda Ready",
                       "url": "https://a"}], "next_cursor": None}
    out, err = T.call_tool("search_signals", {}, api(FixtureServer(status=200, body=body)))
    assert not err, out
    assert out["items"][0]["stage"] == "entitlement"
    assert out["items"][0]["status"] == "Agenda Ready"


def test_signals_pass_national_sources_through():
    """A national source key or the `national` group goes to the API unchanged (the API
    validates it; the key list grows with the national store, so the schema has no enum)."""
    srv = FixtureServer()
    args = {"geo_id": "WY", "source": ["wy_wogcc_apd", "national"]}
    out, err = T.call_tool("search_signals", args, api(srv))
    assert not err, out
    assert srv.calls[0][1] == {"geo_id": "WY", "source": "wy_wogcc_apd,national", "limit": 10}
    schema = next(t for t in T.list_tools() if t["name"] == "search_signals")
    assert "enum" not in schema["inputSchema"]["properties"]["source"]["items"]


def test_recent_changes_rows_and_resume_cursor():
    srv = FixtureServer()
    out, err = T.call_tool("recent_changes", {"geo_id": "cty_04013", "tags": ["solar"],
                                              "since": "2026-10-15"}, api(srv))
    assert not err, out
    assert srv.calls[0][1] == {"geo_id": "cty_04013", "tags": "solar",
                               "since": "2026-10-15", "limit": 10}
    row = out["items"][0]
    assert row["type"] == "created" and row["permit_id"].startswith("pmt_")
    assert row["source_url"].startswith("https://") and row["address"]
    body = EXAMPLES["GET /v1/changes"]["body"]
    assert out["next_cursor"] == body["next_cursor"] and out["has_more"] is True
    assert out["published_through"] == body["meta"]["published_through"]


def test_recent_changes_reuses_a_saved_webhook_filter():
    srv = FixtureServer()
    out, err = T.call_tool("recent_changes", {"webhook_id": "whk_4627a6423a8334e1c711",
                                              "limit": 5}, api(srv))
    assert not err, out
    assert [c[0] for c in srv.calls] == ["/v1/webhooks/whk_4627a6423a8334e1c711",
                                         "/v1/changes"]
    saved = EXAMPLES["GET /v1/webhooks/{webhook_id}"]["body"]["filter"]
    assert srv.calls[1][1] == {"geo_id": saved["geo_id"], "tags": ",".join(saved["tags"]),
                               "types": ",".join(saved["types"]), "backfill": "false",
                               "limit": 5}
    # an explicit argument wins over the saved filter
    T.call_tool("recent_changes", {"webhook_id": "whk_x", "geo_id": "CA"}, api(srv))
    assert srv.calls[-1][1]["geo_id"] == "CA"


def test_list_tags_and_my_usage():
    out, err = T.call_tool("list_tags", {}, api())
    assert not err and out["items"][0] == {
        "id": "new_construction", "description": out["items"][0]["description"],
        "status": "reliable", "permits": 2945896}
    out, err = T.call_tool("my_usage", {}, api())
    assert not err
    assert out["item"]["used"] == 0 and out["item"]["reset_date"] == "2026-11-01"
    assert "remaining" in out["item"] and "limit" in out["item"]  # null = no monthly cap


# ---- transports (optional mcp SDK) -------------------------------------------------------

def _texts(result):
    return json.loads(result.content[0].text)


def test_sdk_server_lists_and_calls_tools_in_process():
    pytest.importorskip("mcp")
    import anyio
    from mcp import Client

    from buildingactivity.mcp import server

    async def go():
        async with Client(server.build_server(api())) as c:
            listed = await c.list_tools()
            names = {t.name for t in listed.tools}
            ok = await c.call_tool("geo_lookup", {"q": "Marin"})
            bad = await c.call_tool("get_permit", {})
            return names, ok, bad

    names, ok, bad = anyio.run(go)
    assert names == set(CALLS)
    assert not ok.is_error and _texts(ok)["items"][0]["id"] == "cty_06041"
    assert bad.is_error and _texts(bad)["error"]["param"] == "id"


def test_http_transport_uses_the_callers_key_and_refuses_none():
    pytest.importorskip("mcp")
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient

    from buildingactivity.mcp import server

    srv = FixtureServer()
    app = server.http_app(T.Api("http://fixture", "env-key-not-used", srv))
    hdr = {"Accept": "application/json, text/event-stream",
           "Content-Type": "application/json", "MCP-Protocol-Version": "2025-06-18"}
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "t", "version": "1"}}}
    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "geo_lookup", "arguments": {"q": "Marin"}}}
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        assert c.post("/mcp", json=init, headers=hdr).status_code == 401
        r = c.post("/mcp", json=init, headers={**hdr, "X-API-Key": KEY})
        assert r.status_code == 200, r.text
        r = c.post("/mcp", json=call, headers={**hdr, "Authorization": f"Bearer {KEY}"})
        assert r.status_code == 200, r.text
        result = r.json()["result"]
    assert not result.get("isError") and "cty_06041" in result["content"][0]["text"]
    assert srv.calls[-1][2]["X-API-Key"] == KEY  # the caller's key, not the env key


def test_request_key_reads_both_headers():
    from buildingactivity.mcp.server import request_key

    assert request_key({"x-api-key": " k1 "}) == "k1"
    assert request_key({"authorization": "Bearer k2"}) == "k2"
    assert request_key({"authorization": "Basic k3"}) is None
    assert request_key({}) is None and request_key(None) is None


HDR = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
       "MCP-Protocol-Version": "2025-06-18"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "t", "version": "1"}}}
CALL = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "my_usage", "arguments": {}}}


def test_http_key_in_the_url_path_for_clients_without_headers():
    pytest.importorskip("mcp")
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient

    from buildingactivity.mcp import server

    srv = FixtureServer()
    app = server.http_app(T.Api("http://fixture", None, srv))
    with TestClient(app, base_url="http://127.0.0.1:8765") as c:
        r = c.post(f"/mcp/{KEY}", json=CALL, headers=HDR)
        assert r.status_code == 200, r.text
        assert not r.json()["result"].get("isError")
        # a header key is replaced by the path key, never merged
        r = c.post(f"/mcp/{KEY}", json=CALL, headers={**HDR, "X-API-Key": "other"})
        assert r.status_code == 200
        assert c.post("/mcp/a/b", json=CALL, headers=HDR).status_code in (401, 404)
        assert c.post("/mcp/k\u00e9y\u4e2d", json=CALL, headers=HDR).status_code == 401
        assert c.get("/healthz").json()["ok"] is True
    assert {call[2]["X-API-Key"] for call in srv.calls} == {KEY}


def test_hosted_allowed_hosts_refuse_other_host_headers():
    pytest.importorskip("mcp")
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient

    from buildingactivity.mcp import server

    def app():  # one app per client: the SDK session manager runs once per instance
        return server.http_app(T.Api("http://fixture", None, FixtureServer()),
                               host="0.0.0.0", allowed_hosts=["mcp.buildingactivity.com"])

    hdr = {**HDR, "X-API-Key": KEY}
    with TestClient(app(), base_url="https://mcp.buildingactivity.com") as c:
        assert c.post("/mcp", json=CALL, headers=hdr).status_code == 200
    with TestClient(app(), base_url="https://evil.example") as c:
        assert c.post("/mcp", json=CALL, headers=hdr).status_code in (400, 421)

