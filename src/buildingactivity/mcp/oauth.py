"""OAuth resource side of the hosted MCP server (RFC 9728) and browser CORS.

The MCP host is a protected resource whose authorization server is the BuildingActivity
app (docs/mcp.md). Three things make a connector work from a URL alone:

- `GET /.well-known/oauth-protected-resource` and its path-suffixed form answer the
  RFC 9728 document naming the resource, its authorization server and the `read`
  scope.
- A request with no credential answers 401 with
  `WWW-Authenticate: Bearer resource_metadata="<document URL>"`.
- A credential the API rejects during a tool call (`auth_error`, 401, e.g. an expired
  access token) answers the same 401 and header instead of a tool error, so the client
  refreshes its token.

Key callers are untouched: `X-API-Key`, `Authorization: Bearer <key>` and the
key-in-URL route still reach the API exactly as before, and a request that carries a
key never sees the challenge.

Hosts come from the environment, never from literals on the request path:

    BUILDINGACTIVITY_MCP_RESOURCE_URL          default https://mcp.buildingactivity.com/mcp
    BUILDINGACTIVITY_MCP_AUTHORIZATION_SERVER  default https://app.buildingactivity.com
    BUILDINGACTIVITY_MCP_ALLOWED_ORIGINS       comma-separated browser origins

No key, token or credential-bearing URL is logged or echoed here.
"""
import json
import os
from urllib.parse import urlsplit

ENV_RESOURCE = "BUILDINGACTIVITY_MCP_RESOURCE_URL"
ENV_AUTHORIZATION_SERVER = "BUILDINGACTIVITY_MCP_AUTHORIZATION_SERVER"
ENV_ALLOWED_ORIGINS = "BUILDINGACTIVITY_MCP_ALLOWED_ORIGINS"
ENV_APPS_CHALLENGE = "BUILDINGACTIVITY_MCP_OPENAI_APPS_CHALLENGE"
ENV_APPS_CHALLENGE_FILE = "BUILDINGACTIVITY_MCP_OPENAI_APPS_CHALLENGE_FILE"
APPS_CHALLENGE_PATH = "/.well-known/openai-apps-challenge"

DEFAULT_RESOURCE = "https://mcp.buildingactivity.com/mcp"
DEFAULT_AUTHORIZATION_SERVER = "https://app.buildingactivity.com"
# Browser-based MCP clients that fetch the metadata and the endpoint cross-origin.
DEFAULT_ALLOWED_ORIGINS = ("https://claude.ai", "https://chatgpt.com",
                           "https://gemini.google.com")

WELL_KNOWN = "/.well-known/oauth-protected-resource"
SCOPES = ("read",)
METADATA_MAX_AGE = "300"
PREFLIGHT_MAX_AGE = "600"
ALLOW_METHODS = "GET, POST, DELETE, OPTIONS"
ALLOW_HEADERS = ("authorization, content-type, x-api-key, mcp-protocol-version, "
                 "mcp-session-id, last-event-id")
EXPOSE_HEADERS = ("mcp-session-id, www-authenticate, x-request-id, x-records-request, "
                  "x-ratelimit-limit, x-ratelimit-remaining, retry-after")
# scope["state"] key a tool call sets when the API refused the caller's credential.
STATE_AUTH = "buildingactivity_mcp_auth_error"


def _url(value):
    return (value or "").strip().rstrip("/")


def request_key(headers):
    """The caller's key or access token from X-API-Key or `Authorization: Bearer`."""
    if headers is None:
        return None
    key = headers.get("x-api-key")
    if key:
        return key.strip() or None
    auth = headers.get("authorization") or ""
    scheme, _, token = auth.partition(" ")
    return token.strip() or None if scheme.lower() == "bearer" else None


def apps_challenge_token(env=None):
    """OpenAI's domain-verification token for this host, or "" when none is configured.

    From BUILDINGACTIVITY_MCP_OPENAI_APPS_CHALLENGE, else the file named by
    BUILDINGACTIVITY_MCP_OPENAI_APPS_CHALLENGE_FILE (a mounted secret). Whitespace is
    trimmed; an unreadable file counts as unset, so the route answers 404.
    """
    env = os.environ if env is None else env
    token = (env.get(ENV_APPS_CHALLENGE) or "").strip()
    if token:
        return token
    path = (env.get(ENV_APPS_CHALLENGE_FILE) or "").strip()
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8-sig") as fh:
            return fh.read().strip()
    except (OSError, ValueError):
        return ""


class Config:
    """Resource URL, authorization server and browser origins for one MCP host."""

    def __init__(self, resource=None, authorization_server=None, origins=None):
        self.resource = _url(resource or os.environ.get(ENV_RESOURCE) or DEFAULT_RESOURCE)
        self.authorization_server = _url(
            authorization_server or os.environ.get(ENV_AUTHORIZATION_SERVER)
            or DEFAULT_AUTHORIZATION_SERVER)
        if origins is None:
            raw = os.environ.get(ENV_ALLOWED_ORIGINS)
            origins = raw.split(",") if raw else DEFAULT_ALLOWED_ORIGINS
        self.origins = frozenset(o for o in (_url(x) for x in origins) if o)

    def __repr__(self):
        return f"Config(resource={self.resource!r}, origins={sorted(self.origins)!r})"

    @property
    def resource_path(self):
        """The resource's own path, e.g. `/mcp`; empty for a host-root resource."""
        path = urlsplit(self.resource).path.rstrip("/")
        return "" if path in ("", "/") else path

    @property
    def metadata_paths(self):
        """Both RFC 9728 locations: bare, and suffixed with the resource path."""
        return (WELL_KNOWN, WELL_KNOWN + self.resource_path)

    @property
    def metadata_url(self):
        parts = urlsplit(self.resource)
        return f"{parts.scheme}://{parts.netloc}{WELL_KNOWN}{self.resource_path}"

    def metadata(self):
        return {"resource": self.resource,
                "authorization_servers": [self.authorization_server],
                "scopes_supported": list(SCOPES),
                "bearer_methods_supported": ["header"]}

    def challenge(self):
        return f'Bearer resource_metadata="{self.metadata_url}"'


def _header(scope, name):
    for k, v in scope.get("headers") or ():
        if k == name:
            return v.decode("latin-1")
    return None


def _state(scope):
    return scope.setdefault("state", {})


async def _respond(send, status, body, headers):
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def _json_body(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode()


class ResourceApp:
    """ASGI wrapper: metadata document, CORS for browser clients, the 401 challenge.

    `app` is the MCP streamable HTTP app. `require_key` is False only for a
    single-user `--use-env-key` deployment, which never answers 401 for a missing
    credential but still serves the metadata and CORS. `auth_message` replaces the
    default "send a key or connect with OAuth" text when the host has more ways in
    (this one also takes the key in the URL path).
    """

    def __init__(self, app, config=None, require_key=True, auth_message=None):
        self.app = app
        self.config = config or Config()
        self.require_key = require_key
        self.auth_message = auth_message or (
            "send your BuildingActivity key as X-API-Key or "
            "Authorization: Bearer, or connect with OAuth")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = (scope.get("path") or "/").rstrip("/") or "/"
        origin = _header(scope, b"origin")
        state = _state(scope)
        if scope["method"] == "OPTIONS":
            await self._preflight(scope, send, origin)
            return
        if path in self.config.metadata_paths:
            headers = [(b"content-type", b"application/json"),
                       (b"cache-control", f"public, max-age={METADATA_MAX_AGE}".encode())]
            headers += self._cors(origin, public=True)
            await _respond(send, 200, _json_body(self.config.metadata()), headers)
            return
        if self.require_key and not request_key(self._headers(scope)):
            await self._challenge(send, origin, {
                "type": "auth_error", "param": None, "message": self.auth_message})
            return
        if scope["method"] == "POST":
            await self._post(scope, receive, send, origin, state)
            return
        await self.app(scope, receive, self._cors_send(send, origin))

    @staticmethod
    def _headers(scope):
        return {k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in scope.get("headers") or ()}

    def _cors(self, origin, *, public=False, preflight=False):
        """CORS response headers. `public` documents answer `*` when unlisted."""
        allowed = bool(origin) and origin in self.config.origins
        if allowed:
            headers = [(b"access-control-allow-origin", origin.encode()),
                       (b"vary", b"origin")]
        elif public:
            headers = [(b"access-control-allow-origin", b"*")]
        else:
            return []
        if preflight:
            headers += [(b"access-control-allow-methods", ALLOW_METHODS.encode()),
                        (b"access-control-allow-headers", ALLOW_HEADERS.encode()),
                        (b"access-control-max-age", PREFLIGHT_MAX_AGE.encode())]
        else:
            headers.append((b"access-control-expose-headers", EXPOSE_HEADERS.encode()))
        return headers

    def _cors_send(self, send, origin):
        extra = self._cors(origin)

        async def wrapped(message):
            if extra and message["type"] == "http.response.start":
                message = {**message,
                           "headers": list(message.get("headers") or ()) + extra}
            await send(message)
        return wrapped

    async def _preflight(self, scope, send, origin):
        if not origin:
            await _respond(send, 204, b"", [])
            return
        if origin not in self.config.origins:
            headers = [(b"content-type", b"application/json")]
            await _respond(send, 403, _json_body({"error": {
                "type": "forbidden", "param": None,
                "message": f"origin {origin} is not an allowed MCP client"}}), headers)
            return
        headers = self._cors(origin, preflight=True)
        requested = _header(scope, b"access-control-request-headers")
        if requested:
            headers = [(k, v) for k, v in headers
                       if k != b"access-control-allow-headers"]
            headers.append((b"access-control-allow-headers", requested.encode()))
        await _respond(send, 204, b"", headers)

    async def _challenge(self, send, origin, error):
        headers = [(b"content-type", b"application/json"),
                   (b"www-authenticate", self.config.challenge().encode()),
                   (b"cache-control", b"no-store")]
        await _respond(send, 401, _json_body({"error": error}),
                       headers + self._cors(origin))

    async def _post(self, scope, receive, send, origin, state):
        """Run a POST and turn an API auth failure into HTTP 401 + the challenge.

        The MCP SDK answers a tool error inside a 200 JSON-RPC body, which a client
        reads as "the tool failed", not "your token expired". Buffering the (small,
        JSON) response lets the wrapper answer 401 with `WWW-Authenticate` so an
        OAuth client refreshes instead. A successful call replays byte for byte.
        """
        held = []

        async def capture(message):
            held.append(message)

        await self.app(scope, receive, capture)
        error = state.pop(STATE_AUTH, None)
        if error:
            await self._challenge(send, origin, error)
            return
        extra = self._cors(origin)
        for i, message in enumerate(held):
            if i == 0 and extra and message["type"] == "http.response.start":
                message = {**message,
                           "headers": list(message.get("headers") or ()) + extra}
            await send(message)
