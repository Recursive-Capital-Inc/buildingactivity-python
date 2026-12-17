"""GET /.well-known/openai-apps-challenge: OpenAI's domain-verification token as plain text."""
import asyncio

from buildingactivity.mcp import oauth, server


def _call(app, path, method="GET"):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": method, "path": path, "headers": []}
    asyncio.run(app(scope, receive, send))
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], dict(start["headers"]), body


def _app():
    async def inner(scope, receive, send):  # never reached for the challenge path
        raise AssertionError("the challenge must not reach the MCP app")
    return server.RequireKey(inner, "/mcp")


def test_the_token_is_served_as_plain_text_without_a_key(monkeypatch):
    monkeypatch.setenv(oauth.ENV_APPS_CHALLENGE, "  tok-123\n")
    status, headers, body = _call(_app(), oauth.APPS_CHALLENGE_PATH)
    assert (status, body) == (200, b"tok-123")
    assert headers[b"content-type"].startswith(b"text/plain")


def test_a_trailing_slash_and_head_are_served(monkeypatch):
    monkeypatch.setenv(oauth.ENV_APPS_CHALLENGE, "tok-123")
    assert _call(_app(), oauth.APPS_CHALLENGE_PATH + "/")[0] == 200
    assert _call(_app(), oauth.APPS_CHALLENGE_PATH, "HEAD")[:3:2] == (200, b"")


def test_unset_is_404(monkeypatch):
    monkeypatch.delenv(oauth.ENV_APPS_CHALLENGE, raising=False)
    monkeypatch.delenv(oauth.ENV_APPS_CHALLENGE_FILE, raising=False)
    assert _call(_app(), oauth.APPS_CHALLENGE_PATH)[0] == 404


def test_the_file_is_read_and_an_unreadable_one_is_unset(monkeypatch, tmp_path):
    monkeypatch.delenv(oauth.ENV_APPS_CHALLENGE, raising=False)
    f = tmp_path / "token"
    f.write_text("tok-file\n")
    monkeypatch.setenv(oauth.ENV_APPS_CHALLENGE_FILE, str(f))
    assert _call(_app(), oauth.APPS_CHALLENGE_PATH)[2] == b"tok-file"
    monkeypatch.setenv(oauth.ENV_APPS_CHALLENGE_FILE, str(tmp_path / "missing"))
    assert _call(_app(), oauth.APPS_CHALLENGE_PATH)[0] == 404


def test_other_well_known_paths_stay_404(monkeypatch):
    monkeypatch.setenv(oauth.ENV_APPS_CHALLENGE, "tok-123")
    assert _call(_app(), "/.well-known/oauth-authorization-server")[0] == 404


def test_a_bom_file_serves_the_bare_token_and_a_non_utf8_file_is_unset(monkeypatch, tmp_path):
    monkeypatch.delenv(oauth.ENV_APPS_CHALLENGE, raising=False)
    f = tmp_path / "token"
    f.write_bytes("\ufefftok-bom\r\n".encode("utf-8"))
    monkeypatch.setenv(oauth.ENV_APPS_CHALLENGE_FILE, str(f))
    assert _call(_app(), oauth.APPS_CHALLENGE_PATH)[2] == b"tok-bom"
    f.write_bytes("tok".encode("utf-16"))
    assert _call(_app(), oauth.APPS_CHALLENGE_PATH)[0] == 404


def test_a_post_or_a_blank_value_is_404(monkeypatch):
    monkeypatch.setenv(oauth.ENV_APPS_CHALLENGE, "tok-123")
    assert _call(_app(), oauth.APPS_CHALLENGE_PATH, "POST")[0] != 200
    monkeypatch.setenv(oauth.ENV_APPS_CHALLENGE, "   ")
    monkeypatch.delenv(oauth.ENV_APPS_CHALLENGE_FILE, raising=False)
    assert _call(_app(), oauth.APPS_CHALLENGE_PATH)[0] == 404
