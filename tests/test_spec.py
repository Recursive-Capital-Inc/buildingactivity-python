"""The bundled OpenAPI snapshot and the package contents.

spec.json must be exactly what specsync renders (so the CLI stays generated from the API),
carry nothing private, and the package must hold only the two thin HTTP clients.
Set BUILDINGACTIVITY_SPEC_SOURCE to a URL or file of the API's /openapi.json to also check
that spec.json is current against it (the scheduled spec-drift workflow does this).
"""
import json
import os
import pathlib
import re

import pytest

from buildingactivity.cli import main as cli
from buildingactivity.cli import specsync

ROOT = pathlib.Path(__file__).resolve().parents[1]
PKG = ROOT / "src" / "buildingactivity"


def test_bundled_spec_is_a_specsync_render():
    have = specsync.bundled_path().read_text()
    assert specsync.text(specsync.public_spec(json.loads(have))) == have, (
        "spec.json was edited by hand; run python -m buildingactivity.cli.specsync")


def test_bundled_spec_is_public():
    spec = cli.load_spec()
    assert spec["info"]["title"] == specsync.TITLE
    assert specsync.leaks(spec) == []
    for ops in spec["paths"].values():
        for op in ops.values():
            for resp in (op.get("responses") or {}).values():
                for media in (resp.get("content") or {}).values():
                    assert "example" not in media and "examples" not in media
    assert all(p.startswith("/v1/") for p in spec["paths"])


@pytest.mark.skipif(not os.environ.get("BUILDINGACTIVITY_SPEC_SOURCE"),
                    reason="set BUILDINGACTIVITY_SPEC_SOURCE to check against the live API")
def test_bundled_spec_matches_the_api():
    source = os.environ["BUILDINGACTIVITY_SPEC_SOURCE"]
    want = specsync.text(specsync.public_spec(specsync.load_source(source)))
    assert specsync.bundled_path().read_text() == want, (
        f"spec.json is stale against {source}; run "
        f"python -m buildingactivity.cli.specsync --from {source}")


@pytest.mark.parametrize("text", ["Permit Intel", "permit-intel", "PermitIntel key",
                                  "X-PermitIntel-Key"])
def test_codename_spellings_are_leaks(text):
    assert specsync.leaks({"d": text})
    assert not specsync.leaks({"d": "signed with X-PermitIntel-Signature"})


def test_specsync_refuses_internal_markers(tmp_path, monkeypatch):
    raw = json.loads(specsync.bundled_path().read_text())
    raw["paths"]["/v1/usage"]["get"]["description"] = "built from scratch index.serve.db"
    src = tmp_path / "openapi.json"
    src.write_text(json.dumps(raw))
    monkeypatch.setattr(specsync, "bundled_path", lambda: tmp_path / "spec.json")
    assert specsync.main(["--from", str(src)]) == 2
    assert not (tmp_path / "spec.json").exists()


# ---- spec-drift: an unreachable API is not drift ----------------------------------------

class _Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def test_specsync_retries_5xx_with_backoff_then_succeeds(monkeypatch):
    import requests

    body = json.loads(specsync.bundled_path().read_text())
    answers = [_Resp(503), _Resp(502), _Resp(200, body)]
    calls, slept = [], []
    monkeypatch.setattr(requests, "get", lambda url, **kw: (calls.append(url),
                                                            answers.pop(0))[1])
    out = specsync.load_source("https://api.example/openapi.json", waits=(1, 2, 3),
                               sleep=slept.append)
    assert out["paths"] == body["paths"] and len(calls) == 3
    assert slept == [1, 2]


def test_an_unreachable_api_is_a_labelled_failure_not_drift(monkeypatch, capsys):
    import requests

    calls = []
    monkeypatch.setattr(requests, "get",
                        lambda url, **kw: (calls.append(url), _Resp(503))[1])
    monkeypatch.setattr(specsync.time, "sleep", lambda s: None)
    assert specsync.main(["--from", "https://api.example/openapi.json", "--tries", "3"]) == 3
    err = capsys.readouterr().err
    assert "SPEC_SOURCE_UNAVAILABLE" in err and "not spec drift" in err
    assert len(calls) == 3


def test_a_configuration_4xx_is_not_retried(monkeypatch):
    import requests

    calls = []
    monkeypatch.setattr(requests, "get",
                        lambda url, **kw: (calls.append(url), _Resp(404))[1])
    with pytest.raises(specsync.SourceUnavailable):
        specsync.load_source("https://api.example/openapi.json", waits=(0,), sleep=lambda s: None)
    assert len(calls) == 1


# ---- package contents: only the CLI, the MCP server and the spec -------------------------

ALLOWED = {"__init__.py", "cli/__init__.py", "cli/__main__.py", "cli/main.py",
           "cli/specsync.py", "cli/spec.json", "mcp/__init__.py", "mcp/__main__.py",
           "mcp/oauth.py", "mcp/schemas.py", "mcp/server.py", "mcp/tools.py",
           "mcp/usage.py"}
# Words that would mean crawler, connector or storage code slipped into the client.
FORBIDDEN = (r"\bimport sqlite3\b", r"\bpsycopg\b", r"\bconnectors?\.", r"\bplaywright\b",
             r"\bselenium\b", r"\bbeautifulsoup|\bbs4\b", r"permit_intel", r"/Volumes/",
             r"\bscrap(e|er|ing)\b")


def test_package_holds_only_the_two_clients():
    files = {p.relative_to(PKG).as_posix() for p in PKG.rglob("*")
             if p.is_file() and "__pycache__" not in p.parts}
    assert files == ALLOWED


def test_no_crawler_or_storage_code():
    for rel in sorted(ALLOWED - {"cli/spec.json"}):
        text = (PKG / rel).read_text()
        for pat in FORBIDDEN:
            assert not re.search(pat, text, re.IGNORECASE), (rel, pat)

