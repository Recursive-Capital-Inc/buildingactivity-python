"""buildingactivity CLI: exit codes, pagination, dry run, 429 retry, commands from the
bundled spec, offline schema, property and changes tail. HTTP is a scripted fake session;
tests/test_spec.py covers the spec snapshot itself."""
import copy
import hashlib
import importlib.metadata
import io
import json
import os
import pathlib
import stat

import pytest
import requests

from buildingactivity.cli import main as cli

KEY = "k-cli-secret-123"


class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code, self._body, self.headers = status, body, headers or {}

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class Session:
    def __init__(self, *responses):
        self.responses, self.calls, self.writes = list(responses), [], []

    def get(self, url, params=None, headers=None, timeout=None, stream=False):
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        return self._next()

    def post(self, url, json=None, headers=None, timeout=None):
        self.writes.append(("POST", url, json, dict(headers or {})))
        return self._next()

    def delete(self, url, headers=None, timeout=None):
        self.writes.append(("DELETE", url, None, dict(headers or {})))
        return self._next()

    def _next(self):
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class FileResp:
    """A streamed response: a body, its headers, and iter_content the way requests has it."""

    def __init__(self, content=b"", status=200, headers=None):
        self.status_code, self.content, self.headers = status, content, headers or {}

    def json(self):
        return json.loads(self.content)

    def iter_content(self, chunk_size=65536):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i:i + chunk_size]


def err_body(type_, message="nope", status=None):
    return {"error": {"type": type_, "message": message, "param": None,
                      "doc_url": "/docs/api/v1.md"}, "request_id": "req_" + "a" * 32}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv(cli.ENV_KEY, KEY)
    monkeypatch.setenv(cli.ENV_CONFIG, str(tmp_path / "config.json"))
    monkeypatch.delenv(cli.ENV_URL, raising=False)
    sleeps = []
    monkeypatch.setattr(cli, "_sleep", sleeps.append)
    state = {"sleeps": sleeps}

    def use(*responses):
        s = Session(*responses)
        monkeypatch.setattr(cli, "_session", lambda: s)
        state["session"] = s
        return s
    state["use"] = use
    return state


def run(*argv, stdin=None):
    out, err = io.StringIO(), io.StringIO()
    code = cli.run(list(argv), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def page(items, nxt=None, key="items"):
    return Resp(200, {key: items, "size": len(items), "next_cursor": nxt})


# ---- exit codes ----------------------------------------------------------------------------

@pytest.mark.parametrize(("status", "type_", "code", "kind"), [
    (422, "validation_error", 1, "validation_error"),
    (400, "bad_request", 1, "client_error"),
    (404, "not_found", 1, "client_error"),
    (401, "auth_error", 2, "auth_error"),
    (402, "credit_exhausted", 4, "credit_exhausted"),
    (500, "server_error", 5, "server_error"),
    (503, "unavailable", 5, "server_error"),
])
def test_http_errors_map_to_exit_codes_with_json_on_stderr(env, status, type_, code, kind):
    env["use"](Resp(status, err_body(type_, "it broke")))
    rc, out, err = run("permits", "get", "pmt_aaaaaaaaaaaaaaaaaaaa")
    assert rc == code and out == ""
    body = json.loads(err)
    assert body["code"] == code and body["error_type"] == kind and body["status"] == status
    assert body["error"] == "it broke" and body["api_error_type"] == type_
    assert body["request_id"] == "req_" + "a" * 32
    assert KEY not in err


def test_ok_is_exit_0_with_the_body_on_stdout_and_the_key_in_the_header(env):
    s = env["use"](Resp(200, {"id": "pmt_x", "agency": "a"}))
    rc, out, err = run("permits", "get", "pmt_x", "--base-url", "http://h:1/")
    assert (rc, err) == (0, "") and json.loads(out) == {"id": "pmt_x", "agency": "a"}
    url, params, headers = s.calls[0]
    assert url == "http://h:1/v1/permits/pmt_x" and params == {}
    assert headers["X-API-Key"] == KEY and KEY not in out


def test_network_failure_is_exit_5(env):
    env["use"](requests.ConnectionError("refused"))
    rc, _out, err = run("usage")
    assert rc == 5 and json.loads(err)["error_type"] == "network_error"


def test_missing_key_is_exit_2_before_any_call(env, monkeypatch):
    monkeypatch.delenv(cli.ENV_KEY)
    s = env["use"]()
    rc, _out, err = run("permits", "search", "--geo-id", "CA")
    assert rc == 2 and json.loads(err)["error_type"] == "auth_error" and s.calls == []


def test_bad_flags_are_exit_1_not_argparse_2(env):
    s = env["use"]()
    for argv in (["permits", "search", "--nope"], ["permits", "search", "--status", "bogus"],
                 ["permits", "search", "--min-value", "abc"], ["geo", "states", "list",
                                                                  "--limit", "0"]):
        rc, _out, err = run(*argv)
        assert rc == 1 and json.loads(err)["error_type"] == "client_error", argv
    assert s.calls == []


# ---- pagination ------------------------------------------------------------------------------

def test_limit_all_follows_the_cursor_and_merges_pages(env):
    s = env["use"](page([1, 2], "c1"), page([3, 4], "c2"), page([5], None))
    rc, out, _err = run("permits", "search", "--geo-id", "cty_06041", "--limit", "all")
    body = json.loads(out)
    assert rc == 0 and body["items"] == [1, 2, 3, 4, 5] and body["size"] == 5
    assert body["next_cursor"] is None and body["cli"] == {"pages": 3, "records": 5}
    assert [c[1].get("cursor") for c in s.calls] == [None, "c1", "c2"]
    assert all(c[1]["geo_id"] == "cty_06041" and c[1]["limit"] == 200 for c in s.calls)


def test_limit_n_asks_only_for_what_is_left(env):
    s = env["use"](page([1, 2], "c1"), page([3], "c2"))
    rc, out, _err = run("permits", "search", "--limit", "3", "--page-size", "2")
    body = json.loads(out)
    assert rc == 0 and body["items"] == [1, 2, 3] and body["next_cursor"] == "c2"
    assert [c[1]["limit"] for c in s.calls] == [2, 1]


def test_max_records_caps_limit_all(env):
    s = env["use"](page([1, 2, 3], "c1"), page([4, 5, 6], "c2"))
    rc, out, _err = run("permits", "search", "--limit", "all", "--max-records", "4",
                        "--page-size", "3")
    assert rc == 0 and json.loads(out)["items"] == [1, 2, 3, 4]
    assert [c[1]["limit"] for c in s.calls] == [3, 1]


def test_without_limit_one_page_is_fetched(env):
    s = env["use"](page([1], "c1"))
    rc, out, _err = run("geo", "states", "list")
    assert rc == 0 and json.loads(out)["next_cursor"] == "c1" and len(s.calls) == 1
    assert "limit" not in s.calls[0][1]


def test_limit_keeps_paging_through_an_empty_page_with_has_more(env):
    # /v1/changes pages by scan window: a narrow filter can return an empty page and
    # still have more to scan, so --limit must not stop at the first empty page
    s = env["use"](Resp(200, {"items": [], "size": 0, "next_cursor": "10", "has_more": True}),
                   Resp(200, {"items": [{"n": 1}], "size": 1, "next_cursor": None}))
    rc, out, _err = run("changes", "list", "--contractor-id", "ctr_x", "--limit", "1")
    body = json.loads(out)
    assert rc == 0 and body["items"] == [{"n": 1}] and body["cli"] == {"pages": 2, "records": 1}
    assert [c[1].get("cursor") for c in s.calls] == [None, "10"]
    # an empty page that hands back its own cursor ends the walk instead of looping
    s = env["use"](Resp(200, {"items": [], "next_cursor": "10", "has_more": True}),
                   Resp(200, {"items": [], "next_cursor": "10", "has_more": True}))
    rc, out, _err = run("changes", "list", "--contractor-id", "ctr_x", "--limit", "1")
    assert rc == 0 and json.loads(out)["items"] == [] and len(s.calls) == 2


def test_data_lists_paginate_too_and_one_result_commands_refuse_limit(env):
    env["use"](page([1], "2", key="data"), page([2], None, key="data"))
    rc, out, _err = run("geo", "counties", "list", "--state", "CA", "--limit", "all")
    assert rc == 0 and json.loads(out)["data"] == [1, 2]
    rc, _out, err = run("permits", "get", "pmt_x", "--limit", "5")
    assert rc == 1 and "list commands" in json.loads(err)["error"]


# ---- dry run ------------------------------------------------------------------------------

def test_dry_run_prints_the_url_and_makes_no_call_even_without_a_key(env, monkeypatch):
    monkeypatch.delenv(cli.ENV_KEY)
    s = env["use"]()
    rc, out, err = run("permits", "search", "--geo-id", "cty_06041", "--tags", "solar,-pool",
                       "--status", "issued", "--include-count", "--limit", "10", "--dry-run",
                       "--base-url", "http://127.0.0.1:8470")
    assert (rc, err, s.calls) == (0, "", [])
    assert out.strip() == ("http://127.0.0.1:8470/v1/permits/search?geo_id=cty_06041&"
                           "tags=solar&tags=-pool&include_count=true&status=issued&limit=10")
    rc, out, _err = run("addresses", "permits", "adr_x:u:2B", "--dry-run")
    assert out.strip() == cli.DEFAULT_URL + "/v1/addresses/adr_x:u:2B/permits"


# ---- retries ------------------------------------------------------------------------------

def test_429_retries_honoring_retry_after(env):
    s = env["use"](Resp(429, err_body("rate_limited"), {"Retry-After": "7"}),
                   Resp(429, err_body("rate_limited"), {"Retry-After": "2"}),
                   Resp(200, {"used": 1}))
    rc, out, _err = run("usage")
    assert rc == 0 and json.loads(out) == {"used": 1}
    assert env["sleeps"] == [7.0, 2.0] and len(s.calls) == 3


def test_429_after_all_retries_is_exit_3(env):
    env["use"](*[Resp(429, err_body("rate_limited"), {"Retry-After": "1"})] * 3)
    rc, _out, err = run("usage", "--retries", "2")
    body = json.loads(err)
    assert rc == 3 and body["error_type"] == "rate_limited"
    assert body["error"].startswith("rate limited after 2 retries")
    assert env["sleeps"] == [1.0, 1.0]


def test_no_retry_fails_at_once_and_retry_after_is_capped(env):
    env["use"](Resp(429, err_body("rate_limited"), {"Retry-After": "9"}))
    rc, _out, _err = run("usage", "--no-retry")
    assert rc == 3 and env["sleeps"] == []
    env["use"](Resp(429, err_body("rate_limited"), {"Retry-After": "99999"}), Resp(200, {}))
    assert run("usage")[0] == 0 and env["sleeps"] == [cli.MAX_RETRY_WAIT]


# ---- spec, schema, commands --------------------------------------------------------------

def test_every_v1_get_has_exactly_one_command():
    spec = cli.load_spec()
    ops = cli.operations(spec)
    keys = {f"GET {p}" for p, m in spec["paths"].items() if "get" in m}
    assert {o.key for o in ops.values()} == keys
    names = {o.command for o in ops.values()}
    assert {"permits search", "permits get", "permits batch", "properties lookup",
            "geo states list", "geo states get", "usage", "metrics"} <= names


def test_schema_is_offline(env):
    s = env["use"]()
    rc, out, _err = run("schema")
    cmds = {c["command"]: c for c in json.loads(out)}
    assert rc == 0 and cmds["permits search"]["paginated"] is True
    rc, out, _err = run("schema", "permits", "search")
    body = json.loads(out)
    assert rc == 0 and body["path"] == "/v1/permits/search"
    assert body["flags"]["geo_id"] == "--geo-id" and "401" in body["responses"]
    assert run("schema", "nope")[0] == 1 and s.calls == []


# ---- property ---------------------------------------------------------------------------

def test_property_three_lookups_and_by_id(env):
    s = env["use"](*[Resp(200, {"items": []})] * 4)
    assert run("property", "--apn", "05506128", "--county-fips", "06041")[0] == 0
    assert run("property", "--address", "50 Barbaree Way, Tiburon, CA 94920")[0] == 0
    assert run("property", "--lat", "37.89", "--lon", "-122.5", "--radius-m", "300")[0] == 0
    assert run("property", "prp_vuoc6a72qoqzzmubcrva")[0] == 0
    paths = [c[0].split("/v1", 1)[1] for c in s.calls]
    assert paths == ["/properties/lookup", "/properties/lookup", "/properties/near",
                     "/properties/prp_vuoc6a72qoqzzmubcrva"]
    assert s.calls[0][1] == {"apn": "05506128", "county_fips": "06041"}
    assert s.calls[2][1] == {"lat": 37.89, "lon": -122.5, "radius_m": 300.0}


def test_property_needs_county_fips_with_apn_and_some_input(env):
    s = env["use"]()
    assert run("property", "--apn", "1")[0] == 1
    assert run("property")[0] == 1
    assert s.calls == []


# ---- changes tail --------------------------------------------------------------------------

def test_changes_tail_without_a_feed_says_so(env, monkeypatch):
    spec = copy.deepcopy(cli.load_spec())
    spec["paths"].pop("/v1/changes", None)
    monkeypatch.setattr(cli, "load_spec", lambda: spec)
    rc, _out, err = run("changes", "tail")
    body = json.loads(err)
    assert rc == 1 and body["error_type"] == "unsupported" and "/v1/changes" in body["error"]


def test_changes_tail_follows_the_feed(env, monkeypatch):
    spec = copy.deepcopy(cli.load_spec())
    spec["paths"]["/v1/changes"] = {"get": {"summary": "Changes", "responses": {}, "parameters": [
        {"name": "since", "in": "query", "schema": {"type": "string"}},
        {"name": "cursor", "in": "query", "schema": {"type": "string"}}]}}
    monkeypatch.setattr(cli, "load_spec", lambda: spec)
    s = env["use"](page([{"n": 1}, {"n": 2}], "c1"), page([], None),
                   page([{"n": 3}], "c2"), page([], None))
    rc, out, _err = run("changes", "tail", "--since", "2026-10-19", "--interval", "5",
                        "--max-records", "3")
    assert rc == 0 and [json.loads(x)["n"] for x in out.splitlines()] == [1, 2, 3]
    assert env["sleeps"] == [5.0]
    assert [c[1].get("cursor") for c in s.calls] == [None, "c1", "c1"]
    assert all(c[1]["since"] == "2026-10-19" for c in s.calls)
    s = env["use"](page([{"n": 4}], None))
    assert run("changes", "tail", "--once")[0] == 0 and len(s.calls) == 1
    assert run("changes", "list", "--dry-run")[1].strip().endswith("/v1/changes")


def test_changes_tail_keeps_paging_through_an_empty_page_with_has_more(env):
    # the bundled spec has the real /v1/changes: since and cursor parameters
    s = env["use"](Resp(200, {"items": [], "size": 0, "next_cursor": "10", "has_more": True}),
                   Resp(200, {"items": [{"n": 1}], "size": 1, "next_cursor": "20",
                              "has_more": False}))
    rc, out, _err = run("changes", "tail", "--once")
    assert rc == 0 and [json.loads(x)["n"] for x in out.splitlines()] == [1]
    assert [c[1].get("cursor") for c in s.calls] == [None, "10"]
    assert all("include_backfill" not in c[1] for c in s.calls)
    # the backfill opt-in reaches the feed (it is off unless asked for)
    rc, out, _err = run("changes", "tail", "--include-backfill", "--once", "--dry-run")
    assert rc == 0 and out.strip().endswith("/v1/changes?include_backfill=true")


# ---- config -----------------------------------------------------------------------------

def test_config_set_key_from_stdin_is_private_and_never_shown(env, monkeypatch):
    monkeypatch.delenv(cli.ENV_KEY)
    monkeypatch.setattr("sys.stdin", io.StringIO("k-from-stdin\n"))
    rc, out, _err = run("config", "set-key")
    assert rc == 0 and "k-from-stdin" not in out
    path = cli.config_path()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert cli.api_key() == ("k-from-stdin", "config")
    rc, out, _err = run("config", "show")
    assert "k-from-stdin" not in out and json.loads(out)["api_key"] == "set (from config file)"
    assert run("config", "set-url", "http://x:9/")[0] == 0 and cli.base_url() == "http://x:9"


# ---- end to end against the app ------------------------------------------------------------


def test_default_api_root_is_the_public_api(env, monkeypatch):
    monkeypatch.delenv(cli.ENV_URL, raising=False)
    assert cli.base_url() == "https://api.buildingactivity.com"
    rc, out, _err = run("usage", "--dry-run")
    assert rc == 0 and out.strip() == "https://api.buildingactivity.com/v1/usage"


# ---- every /v1 route is a command ---------------------------------------------------------

def test_every_v1_route_has_a_command_checked_against_the_bundled_spec():
    spec = cli.load_spec()
    generated = {op.key for op in cli.operations(spec).values()}
    every = {f"{method.upper()} {path}" for path, methods in spec["paths"].items()
             for method in methods}
    assert generated | set(cli.CUSTOM_OPS.values()) == every, "a /v1 route has no command"
    assert {cmd for cmd, key in cli.CUSTOM_OPS.items() if not key.startswith("GET")} == {
        "webhooks create", "webhooks delete"}


# ---- version --------------------------------------------------------------------------

def test_version_names_the_build_and_the_spec(env):
    rc, out, err = run("--version")
    spec_version = cli.load_spec()["info"]["version"]
    assert (rc, err) == (0, "")
    assert out.strip() == f"buildingactivity {cli.PACKAGE_VERSION} (API spec {spec_version})"
    assert cli.PACKAGE_VERSION == importlib.metadata.version("buildingactivity")


def test_schema_names_the_same_versions(env):
    rc, out, _err = run("schema", "permits", "search")
    body = json.loads(out)
    assert rc == 0 and body["version"] == cli.PACKAGE_VERSION
    assert body["spec_version"] == cli.load_spec()["info"]["version"]


def test_readme_states_the_python_floor():
    readme = (pathlib.Path(__file__).resolve().parents[1] / "README.md").read_text()
    assert "Python 3.11 or newer" in readme and "--python 3.12" in readme


# ---- limit below one page ---------------------------------------------------------------

def test_limit_below_one_page_is_sent_and_its_cursor_is_the_last_record(env):
    s = env["use"](page(list(range(10)), "cur_1"))
    rc, out, _err = run("permits", "search", "--geo-id", "cty_06041", "--limit", "10")
    body = json.loads(out)
    assert rc == 0 and body["size"] == 10 and body["items"] == list(range(10))
    # cur_1 is the server's cursor after record 10, so resuming from it skips nothing
    assert body["next_cursor"] == "cur_1" and body["cli"] == {"pages": 1, "records": 10}
    assert s.calls[0][1]["limit"] == 10 and s.calls[0][1]["geo_id"] == "cty_06041"


def test_a_page_that_overshoots_the_limit_hands_back_no_cursor(env):
    env["use"](page(list(range(50)), "cur_2"))
    rc, out, _err = run("permits", "search", "--limit", "10")
    body = json.loads(out)
    assert rc == 0 and body["items"] == list(range(10)) and body["size"] == 10
    assert body["next_cursor"] is None
    assert body["cli"] == {"pages": 1, "records": 10, "truncated": True}


def test_limit_resumes_from_the_last_record_not_the_page_end(env):
    s = env["use"](page(list(range(10)), "cur_1"), page(list(range(10, 20)), "cur_2"))
    rc, out, _err = run("permits", "search", "--limit", "20")
    body = json.loads(out)
    assert rc == 0 and body["items"] == list(range(20)) and body["next_cursor"] == "cur_2"
    assert [c[1]["limit"] for c in s.calls] == [20, 10]
    assert [c[1].get("cursor") for c in s.calls] == [None, "cur_1"]


def test_max_records_alone_is_sent_and_caps_the_response(env):
    s = env["use"](page(list(range(50)), "cur_2"))
    rc, out, _err = run("permits", "search", "--max-records", "5")
    body = json.loads(out)
    assert rc == 0 and body["items"] == list(range(5)) and body["size"] == 5
    assert body["next_cursor"] is None and body["cli"]["truncated"] is True
    assert s.calls[0][1]["limit"] == 5


# ---- exports get ------------------------------------------------------------------------

PARQUET = b"PAR1" + bytes(range(256)) * 8 + b"PAR1"
RELEASE = "base-20261020T122944Z"
EXPORT_FILE = "permits/p_state=AZ/part-00000.parquet"
SIG = "4cb17c58edb0cc75bff0fb77ecbbfde6c693e0a3dde0d5d83842c142a2a06198"
SIGNED_URL = f"/v1/exports/{RELEASE}/{EXPORT_FILE}?exp=1792503123&sig={SIG}"


def test_exports_get_streams_the_parquet_file_to_out(env, tmp_path):
    s = env["use"](FileResp(PARQUET, headers={
        "Content-Type": "application/vnd.apache.parquet",
        "Content-Length": str(len(PARQUET)), "X-Export-Rows": "464350"}))
    dest = tmp_path / "az" / "part-00000.parquet"
    rc, out, err = run("exports", "get", RELEASE, EXPORT_FILE, "--exp", "1792503123",
                       "--sig", SIG, "--out", str(dest), "--base-url", "http://h:1")
    assert (rc, err) == (0, "")
    assert dest.read_bytes() == PARQUET
    body = json.loads(out)
    assert body["bytes"] == len(PARQUET) and body["rows"] == 464350
    assert body["sha256"] == hashlib.sha256(PARQUET).hexdigest()
    assert body["path"] == str(dest.resolve())
    url, params, headers = s.calls[0]
    assert url == f"http://h:1/v1/exports/{RELEASE}/{EXPORT_FILE}"
    assert params == {"exp": 1792503123, "sig": SIG}
    assert cli.PARQUET in headers["Accept"] and headers["X-API-Key"] == KEY
    assert not list(tmp_path.rglob(".buildingactivity-*")), "a partial file was left behind"


def test_exports_get_url_flag_saves_the_files_own_name(env, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    s = env["use"](FileResp(PARQUET, headers={"Content-Type": "application/vnd.apache.parquet"}))
    rc, out, err = run("exports", "get", "--url", SIGNED_URL)
    assert (rc, err) == (0, "")
    assert (tmp_path / "part-00000.parquet").read_bytes() == PARQUET
    assert json.loads(out)["rows"] is None
    url, params, _headers = s.calls[0]
    assert url == cli.DEFAULT_URL + SIGNED_URL.split("?")[0]
    assert params == {"exp": 1792503123, "sig": SIG}
    # an absolute signed URL keeps its own host
    s = env["use"](FileResp(PARQUET, headers={"Content-Type": "application/vnd.apache.parquet"}))
    rc, _out, _err = run("exports", "get", "--url", "https://files.example.com" + SIGNED_URL,
                         "--out", str(tmp_path / "copy.parquet"))
    assert rc == 0 and s.calls[0][0] == "https://files.example.com" + SIGNED_URL.split("?")[0]


def test_exports_get_keeps_manifest_json_as_json(env, tmp_path):
    manifest = json.dumps({"release": RELEASE, "tables": {}}).encode()
    env["use"](FileResp(manifest, headers={"Content-Type": "application/json"}))
    rc, out, _err = run("exports", "get", RELEASE, "manifest.json", "--exp", "1", "--sig", SIG)
    assert rc == 0 and json.loads(out)["release"] == RELEASE
    dest = tmp_path / "manifest.json"
    env["use"](FileResp(manifest, headers={"Content-Type": "application/json"}))
    rc, out, _err = run("exports", "get", RELEASE, "manifest.json", "--exp", "1", "--sig", SIG,
                        "--out", str(dest))
    assert rc == 0 and dest.read_bytes() == manifest
    assert json.loads(out)["bytes"] == len(manifest)


def test_exports_get_refuses_a_short_file_or_a_wrong_sha256(env, tmp_path):
    dest = tmp_path / "x.parquet"
    env["use"](FileResp(PARQUET, headers={"Content-Type": "application/vnd.apache.parquet",
                                          "Content-Length": str(len(PARQUET) + 10)}))
    rc, out, err = run("exports", "get", RELEASE, EXPORT_FILE, "--exp", "1", "--sig", SIG,
                       "--out", str(dest))
    assert rc == 5 and out == "" and json.loads(err)["error_type"] == "checksum_mismatch"
    assert not dest.exists()
    env["use"](FileResp(PARQUET, headers={"Content-Type": "application/vnd.apache.parquet"}))
    rc, _out, err = run("exports", "get", RELEASE, EXPORT_FILE, "--exp", "1", "--sig", SIG,
                        "--out", str(dest), "--sha256", "0" * 64)
    assert rc == 5 and json.loads(err)["error_type"] == "checksum_mismatch" and not dest.exists()
    # the right checksum writes the file
    env["use"](FileResp(PARQUET, headers={"Content-Type": "application/vnd.apache.parquet"}))
    rc, _out, _err = run("exports", "get", RELEASE, EXPORT_FILE, "--exp", "1", "--sig", SIG,
                         "--out", str(dest), "--sha256", hashlib.sha256(PARQUET).hexdigest())
    assert rc == 0 and dest.read_bytes() == PARQUET


def test_exports_get_trusts_the_sha_not_the_length_of_a_gzip_encoded_download(env, tmp_path):
    # Content-Length is the compressed size; the bytes written are decoded.
    dest = tmp_path / "x.parquet"
    env["use"](FileResp(PARQUET, headers={"Content-Type": "application/vnd.apache.parquet",
                                          "Content-Encoding": "gzip",
                                          "Content-Length": str(len(PARQUET) // 2)}))
    rc, _out, _err = run("exports", "get", RELEASE, EXPORT_FILE, "--exp", "1", "--sig", SIG,
                         "--out", str(dest), "--sha256", hashlib.sha256(PARQUET).hexdigest())
    assert rc == 0 and dest.read_bytes() == PARQUET


def test_exports_get_reports_api_errors_as_the_api_sent_them(env):
    env["use"](Resp(404, err_body("not_found", "no such export file")))
    rc, out, err = run("exports", "get", RELEASE, EXPORT_FILE, "--exp", "1", "--sig", SIG)
    assert rc == 1 and out == "" and json.loads(err)["error"] == "no such export file"
    env["use"](Resp(402, err_body("credit_exhausted", "records used up")))
    assert run("exports", "get", RELEASE, EXPORT_FILE, "--exp", "1", "--sig", SIG)[0] == 4


def test_exports_get_needs_a_target_and_a_key(env, monkeypatch):
    s = env["use"]()
    assert run("exports", "get", RELEASE, EXPORT_FILE)[0] == 1
    assert run("exports", "get")[0] == 1
    rc, _out, err = run("exports", "get", "--url", "https://x/not-an-export")
    assert rc == 1 and "--url" in json.loads(err)["error"]
    assert s.calls == []
    rc, out, _err = run("exports", "get", "--url", SIGNED_URL, "--dry-run")
    assert rc == 0 and out.strip() == cli.DEFAULT_URL + SIGNED_URL
    monkeypatch.delenv(cli.ENV_KEY)
    assert run("exports", "get", "--url", SIGNED_URL)[0] == 2 and s.calls == []
    rc, _out, err = run("exports", "get", "--url", SIGNED_URL, "--limit", "5")
    assert rc == 1 and "list commands" in json.loads(err)["error"] and s.calls == []


def test_exports_get_stops_on_a_broken_stream_without_writing(env, tmp_path):
    class Broken(FileResp):
        def iter_content(self, chunk_size=65536):
            yield b"PAR1"
            raise requests.ConnectionError("reset by peer")

    dest = tmp_path / "broken.parquet"
    env["use"](Broken(headers={"Content-Type": "application/vnd.apache.parquet"}))
    rc, out, err = run("exports", "get", RELEASE, EXPORT_FILE, "--exp", "1", "--sig", SIG,
                       "--out", str(dest))
    assert rc == 5 and out == "" and json.loads(err)["error_type"] == "network_error"
    assert not dest.exists() and not list(tmp_path.rglob(".buildingactivity-*"))


# ---- webhook writes ---------------------------------------------------------------------

def test_webhooks_create_posts_the_url_the_filter_and_since(env):
    s = env["use"](Resp(200, {"id": "whk_1", "url": "https://x/hook"}))
    rc, out, err = run("webhooks", "create", "--url", "https://x/hook",
                       "--filter", '{"geo_id": "CA", "tags": ["solar"]}',
                       "--since", "2026-10-01")
    assert (rc, err) == (0, "") and json.loads(out)["id"] == "whk_1"
    method, url, body, headers = s.writes[0]
    assert method == "POST" and url == cli.DEFAULT_URL + "/v1/webhooks"
    assert body == {"url": "https://x/hook", "since": "2026-10-01",
                    "filter": {"geo_id": "CA", "tags": ["solar"]}}
    assert headers["Content-Type"] == "application/json" and headers["X-API-Key"] == KEY


def test_webhooks_create_rejects_a_filter_that_is_not_a_json_object(env):
    s = env["use"]()
    for bad in ("[1, 2]", "{oops", '"text"'):
        rc, _out, err = run("webhooks", "create", "--url", "https://x/hook", "--filter", bad)
        assert rc == 1 and "filter" in json.loads(err)["error"], bad
    assert s.writes == []


def test_webhooks_delete_deactivates_and_prints_the_answer(env):
    s = env["use"](Resp(200, {"id": "whk_1", "active": False}))
    rc, out, err = run("webhooks", "delete", "whk_1")
    assert (rc, err) == (0, "") and json.loads(out)["active"] is False
    assert s.writes[0][:3] == ("DELETE", cli.DEFAULT_URL + "/v1/webhooks/whk_1", None)
    # a bodyless 200 still says what was deleted
    env["use"](FileResp(b""))
    rc, out, _err = run("webhooks", "delete", "whk_1")
    assert rc == 0 and json.loads(out) == {"id": "whk_1", "deleted": True}


def test_webhooks_dry_run_shows_the_write_without_a_key(env, monkeypatch):
    monkeypatch.delenv(cli.ENV_KEY)
    s = env["use"]()
    rc, out, _err = run("webhooks", "create", "--url", "https://x/hook", "--dry-run",
                        "--filter", '{"geo_id": "CA"}')
    assert rc == 0 and json.loads(out) == {
        "method": "POST", "url": cli.DEFAULT_URL + "/v1/webhooks",
        "body": {"url": "https://x/hook", "filter": {"geo_id": "CA"}}}
    rc, out, _err = run("webhooks", "delete", "whk_1", "--dry-run")
    assert rc == 0 and json.loads(out) == {"method": "DELETE",
                                           "url": cli.DEFAULT_URL + "/v1/webhooks/whk_1"}
    assert s.writes == []
