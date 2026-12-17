"""MCP tool layer: a thin client of the /v1 HTTP API with compact, budgeted answers.

Every tool makes one GET to /v1 (recent_changes with a webhook_id makes two: the saved
filter, then the feed), so it inherits the API's auth, metering and error shape; nothing
here reads a database. A tool answer is one JSON object:

    {"items": [...compact rows...], "next_cursor": "..." | null, "records_charged": 10}

or {"item": {...}} for one-record tools. `records_charged` is the API's
`X-Records-Request` header for that call. Rows keep a few selected fields; record rows
(permits, decisions, projects, signals) always carry `source_url`, null only when the
issuer gave none. Long text is clipped so a page of ten rows stays under TOKEN_BUDGET
(chars / 4). An API error passes the API's own error body through intact: every field of
its `error` object (`doc_url`, `details`, a 402 gate's `upgrade_url`/`areas_needed`, ...),
plus `status`, `request_id`, `records_charged: 0` and, on a 429, `retry_after` and
`rate_limit_remaining` from the response headers.

Tool input schemas are not written here: each tool declares the /v1 routes it calls and
`mcp/schemas.py` builds the parameters from the bundled OpenAPI spec, so a parameter the
API gains appears without a code change (see `drift()`). Every tool carries a Title Case
`title` and read-only annotations (readOnlyHint true, destructiveHint false,
openWorldHint false, idempotentHint true) for the Claude Connectors Directory and the
ChatGPT app review.

This module has no MCP SDK dependency: server.py adapts it to the SDK's transports, and
tests drive call_tool() directly.
"""
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import quote

from buildingactivity.mcp import schemas
from buildingactivity.mcp.schemas import Params
from buildingactivity.mcp.usage import CLIENT_VALUE_MAX

ENV_URL = "BUILDINGACTIVITY_API_URL"
ENV_KEY = "BUILDINGACTIVITY_API_KEY"
DEFAULT_URL = "https://api.buildingactivity.com"
TOKEN_BUDGET = 4000  # per ten-row page, estimated as len(json) / 4
TEXT_MAX = 160  # characters kept of a description or title
DETAIL_TEXT_MAX = 2000  # characters kept of a detail answer's title or description
FIELD_MAX = 80  # characters kept of any other text field (IDs and URLs are kept whole)
SIGNAL_ROW_TEXT_MAX = 100  # search_signals descriptions only: 160 chars overflow the budget
METRIC_ROWS = 36  # rows of one metrics answer unless the caller passes limit
TIMEOUT = 30.0
# Client identity, sent only by the MCP server (server.py): which MCP client a request came
# through. The plain SDK sends none of these.
CLIENT_HEADER = "X-BA-Client"
CLIENT_NAME_HEADER = "X-BA-Client-Name"
CLIENT_VERSION_HEADER = "X-BA-Client-Version"

_SPEC = schemas.spec()
PERMIT_SORTS = schemas.enum(_SPEC, "/v1/permits/search", "sort")
PERMIT_STATUSES = schemas.enum(_SPEC, "/v1/permits/search", "status")
# The spec's enum omits unclassified although its own text accepts it ("construction work
# plus unclassified records") and the API's PERMIT_SEARCH_CATEGORIES has it; the tool adds
# it so a caller can ask for the permits the classifier could not place.
PERMIT_CLASSES = (*schemas.enum(_SPEC, "/v1/permits/search", "category"), "unclassified")
GEO_LEVELS = schemas.enum(_SPEC, "/v1/geo/search", "level")
METRIC_DIMS = ("month", "tag", "class", "status", "jurisdiction")
# These four vocabs have no enum in the spec, only a description naming the values; the
# tool keeps the enum for client-side validation and tests/test_mcp_tools.py checks every
# value still appears in the spec text (a rename fails there instead of at the API).
CONTRACTOR_SORTS = ("permits_desc", "value_desc", "last_permit_desc")
PROJECT_TYPES = schemas.enum(_SPEC, "/v1/projects", "type")
SIGNAL_KINDS = schemas.enum(_SPEC, "/v1/signals", "kind")
CHANGE_TYPES = ("created", "changed")
CHANGE_FIELDS = ("status", "status_detail", "record_date", "permit_type", "description",
                 "address", "source_url", "value", "contractor", "date_applied", "date_issued",
                 "date_finaled", "date_expires")

# The only parameters a tool deliberately leaves out, with the reason. schemas.check()
# fails the suite when a route gains a parameter that is neither exposed nor listed here.
WITHIN = ("feed scope, not a record filter: it picks the calling organization's area feed "
          "and a keys-file key gets 400; kept out so one tool call has one meaning")
TALLIES = "the tool returns the compact row, which drops tallies; search_contractors has it"
# The spec's q text runs past the schema description budget; these are the same rules,
# compressed (the full text stays in the API docs and the server instructions).
Q_PERMITS = 'all words appear (whole words); "quoted phrase" = adjacent words'
Q_SIGNALS = ("every word must appear in title or description, any order; whole words, no "
             'plurals (center misses centers); "quoted phrase" = adjacent')
Q_PROJECTS = ("every word must appear as part of a word (ware matches software) in name, "
              "titles, descriptions, address or location; no quotes")
KIND_TEXT = ("site: one place; policy: ordinance, moratorium, code/zoning change, ballot "
             "measure; program: plan over many sites (general plan, CIP); other: unplaced "
             "(rules only)")


# ---- HTTP ------------------------------------------------------------------------------

def _client_value(value):
    """A client-supplied string as a header value: printable ASCII only, control characters
    removed, at most CLIENT_VALUE_MAX characters; None when nothing is left. Printable
    ASCII also keeps the value encodable by any HTTP stack (requests wants latin-1)."""
    if value is None:
        return None
    s = "".join(ch for ch in str(value) if " " <= ch <= "~")[:CLIENT_VALUE_MAX].strip()
    return s or None


def client_headers(name=None, version=None):
    """The X-BA-Client headers: the kind always, the client's name and version only when it
    gave them at initialize. Nothing else can reach them: the values are the cleaned
    clientInfo strings, never the key or an argument."""
    out = {CLIENT_HEADER: "mcp"}
    if (n := _client_value(name)):
        out[CLIENT_NAME_HEADER] = n
    if (v := _client_value(version)):
        out[CLIENT_VERSION_HEADER] = v
    return out


@dataclass
class Reply:
    status: int
    body: object
    records: int | None
    request_id: str | None
    headers: dict = field(default_factory=dict)


class Api:
    """GETs against one API base URL with one key. `session` is anything with a
    requests-style `get(url, params=, headers=, timeout=)` (requests.Session, a
    starlette TestClient). The key is sent as X-API-Key and never logged or returned.

    `mcp_client`, when set, is the (name, version) to name in the X-BA-Client headers
    (`client_headers`): the MCP server sets it, every other caller leaves it None and
    sends no such header."""

    def __init__(self, base_url=None, key=None, session=None, timeout=TIMEOUT,
                 mcp_client=None):
        self.base_url = (base_url or os.environ.get(ENV_URL) or DEFAULT_URL).rstrip("/")
        self._key = key if key is not None else os.environ.get(ENV_KEY)
        self._session = session
        self.timeout = timeout
        self.mcp_client = mcp_client

    def __repr__(self):
        return f"Api(base_url={self.base_url!r}, key={'set' if self._key else 'unset'})"

    @property
    def has_key(self):
        return bool(self._key)

    def with_key(self, key):
        return Api(self.base_url, key, self._session, self.timeout, self.mcp_client)

    def with_client(self, name=None, version=None):
        """A copy that names this MCP client on every request; (None, None) names the kind
        only. For the MCP server, never for a plain SDK caller."""
        return Api(self.base_url, self._key, self._session, self.timeout, (name, version))

    def _http(self):
        if self._session is None:
            import requests

            self._session = requests.Session()
        return self._session

    def get(self, path, params=None):
        query = {k: _wire(v) for k, v in (params or {}).items() if v is not None and v != []}
        headers = {"X-API-Key": self._key or "", "Accept": "application/json"}
        if self.mcp_client is not None:
            headers.update(client_headers(*self.mcp_client))
        try:
            resp = self._http().get(self.base_url + path, params=query,
                                    headers=headers, timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001 - any transport failure is one error type
            raise ToolError("unavailable", f"cannot reach the API at {self.base_url}: "
                            f"{type(exc).__name__}") from None
        headers = resp.headers or {}
        try:
            body = resp.json()
        except ValueError:
            body = None
        rec = headers.get("X-Records-Request")
        return Reply(resp.status_code, body, int(rec) if rec and rec.isdigit() else None,
                     headers.get("X-Request-Id"), dict(headers))


def _wire(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, list | tuple):
        return ",".join(str(x) for x in v)
    return v


class ToolError(Exception):
    """A tool or API error, carrying the API's own error body fields unchanged."""

    def __init__(self, type_, message, param=None, status=None, request_id=None, *,
                 error=None, fields=None, headers=None):
        super().__init__(message)
        self.type, self.message, self.param = type_, message, param
        self.status, self.request_id = status, request_id
        self.error = dict(error or {})   # the API's error object, as sent
        self.fields = dict(fields or {})  # any sibling top-level fields of the API body
        self.headers = {str(k).lower(): v for k, v in (headers or {}).items()}

    def payload(self):
        # spread the API's error object so doc_url, details and a 402 gate's upgrade_url
        # and areas_needed all reach the caller; type/message/param are always present
        err = {**self.error, "type": self.type, "message": self.message, "param": self.param}
        out: dict = {"error": err}
        out.update({k: v for k, v in self.fields.items()
                    if k not in ("error", "status", "request_id", "records_charged")})
        if self.status is not None:
            out["status"] = self.status
        if self.request_id:
            out["request_id"] = self.request_id
        if self.status == 429:
            for key, header in (("retry_after", "retry-after"),
                                ("rate_limit_remaining", "x-ratelimit-remaining")):
                v = self.headers.get(header)
                if v is not None:
                    out[key] = int(v) if str(v).isdigit() else v
        out["records_charged"] = 0
        return out


def _fetch(api, path, params=None):
    if not api.has_key:
        raise ToolError("auth_error", f"no API key: set {ENV_KEY} (or send X-API-Key to the "
                        "HTTP transport)")
    r = api.get(path, params)
    if r.status >= 400 or not isinstance(r.body, dict):
        err = (r.body or {}).get("error") if isinstance(r.body, dict) else None
        if isinstance(err, dict):
            fields = {k: v for k, v in r.body.items()
                      if k not in ("error", "request_id") and v is not None}
            raise ToolError(err.get("type") or "server_error", err.get("message") or "",
                            err.get("param"), r.status, r.request_id,
                            error=err, fields=fields, headers=r.headers)
        raise ToolError("server_error", f"HTTP {r.status} without a v1 error body",
                        status=r.status, request_id=r.request_id, headers=r.headers)
    return r


def _seg(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ToolError("validation_error", f"{name} is required", name)
    return quote(value.strip(), safe=":")


# ---- compact rows ----------------------------------------------------------------------

def _clip(text, n=TEXT_MAX):
    if not isinstance(text, str):
        return text
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 3].rstrip() + "..."


def _whole(key):
    return key == "id" or key.endswith(("_id", "_url", "_ids"))


LONG_TEXT = ("description", "title", "name")


def _fit(key, v):
    if isinstance(v, str):
        return v if _whole(key) else _clip(v, TEXT_MAX if key in LONG_TEXT else FIELD_MAX)
    if isinstance(v, list):
        return [_fit(key, x) for x in v]
    return v


def _prune(row, keep=("source_url",)):
    """Drop null and empty fields, except those in `keep`, and clip text fields to
    FIELD_MAX characters (descriptions and titles arrive clipped to TEXT_MAX)."""
    return {k: _fit(k, v) for k, v in row.items()
            if k in keep or v not in (None, "", [], {})}


def permit_row(p):
    link = p.get("contractor_link") or {}
    return _prune({
        "id": p.get("id"),
        "permit_number": p.get("permit_number") or p.get("record_id"),
        "agency": p.get("agency"),
        "agency_name": p.get("agency_name"),
        "address": p.get("address"),
        "status": p.get("status_code") or p.get("status"),
        "type": p.get("permit_type"),
        "class": p.get("permit_class"),
        "description": _clip(p.get("description") or p.get("project_name")),
        "value_usd": None if p.get("value_suspect") else p.get("value_usd"),
        "applied": p.get("date_applied"),
        "issued": p.get("date_issued"),
        "finaled": p.get("date_finaled"),
        "record_date": p.get("record_date"),
        "contractor": p.get("contractor_name"),
        "contractor_id": link.get("contractor_id"),
        "source_url": p.get("source_url"),
        "source_url_kind": p.get("source_url_kind"),  # record page, or the issuer's portal
    })


def address_row(a):
    return _prune({"id": a.get("id"), "formatted": a.get("formatted"),
                   "permit_count": a.get("permit_count"), "match": a.get("match"),
                   "county_fips": a.get("county_fips"),
                   "jurisdiction_id": a.get("jurisdiction_id")}, keep=())


def property_row(p):
    addr = p.get("address") or {}
    return _prune({
        "id": p.get("id"), "kind": p.get("kind"), "address_id": p.get("address_id"),
        "address": addr.get("formatted") if isinstance(addr, dict) else addr,
        "parcel_ids": (p.get("parcel_ids") or [])[:5], "permit_count": p.get("permit_count"),
        "total_value_usd": p.get("total_value_usd"),
        "last_permit_date": p.get("last_permit_date"), "agencies": p.get("agencies"),
        "tags": (p.get("tags") or [])[:10],
        "contractors": [c.get("name") for c in (p.get("contractors") or [])[:5]
                        if isinstance(c, dict)],
        "distance_m": p.get("distance_m"),
    }, keep=())


def contractor_row(c):
    lic = c.get("license") or {}
    health = c.get("license_health") or {}
    scoped = c.get("scoped") or {}
    return _prune({
        "id": c.get("id"), "name": c.get("name"), "kind": c.get("kind"),
        "state": c.get("state"),
        "license": lic.get("number"), "license_status": health.get("status_class")
        or lic.get("status_class"),
        "license_source": lic.get("source"),
        "classifications": (c.get("classification_derived") or [])[:5],
        "phone": c.get("phone"), "permit_count": c.get("permit_count"),
        "total_job_value": c.get("total_job_value"),
        "last_permit_date": c.get("last_permit_date"),
        "scoped_permits": scoped.get("permits"),
    }, keep=())


def decision_row(d):
    return _prune({
        "id": d.get("id"), "title": _clip(d.get("title")), "category": d.get("category"),
        "subcategory": d.get("subcategory"), "status": d.get("status"),
        "decision_date": d.get("decision_date"), "body": d.get("body"),
        "place": d.get("place_name"), "state": d.get("state"),
        "address_id": d.get("address_id"), "case_numbers": (d.get("case_numbers") or [])[:3],
        "source": d.get("source"), "source_url": d.get("source_url"),
    })


def project_row(p):
    stage = p.get("stage") or {}
    urls = p.get("source_urls") or []
    t = p.get("type")
    return _prune({
        "id": p.get("id"), "kind": p.get("kind"),
        "name": _clip(p.get("name"), 120), "state": p.get("state"),
        "city": p.get("city"), "address": p.get("address"), "value_usd": p.get("value_usd"),
        "type": t.get("type") if isinstance(t, dict) else t,
        "stage": stage.get("stage"), "stage_date": stage.get("date"),
        "permit_count": p.get("permit_count"), "signal_count": p.get("signal_count"),
        "latest_item_date": p.get("latest_item_date"),
        "source_url": urls[0] if urls else None,
    })


def project_item_row(i):
    return _prune({"id": i.get("id"), "kind": i.get("kind"), "title": _clip(i.get("title"), 100),
                   "date": i.get("date"), "status": i.get("status"),
                   "source_url": i.get("source_url")})


SIZE_FIELDS = ("units", "sqft", "acres", "mw", "stated_value_usd")


def signal_row(s):
    """An early signal: `stage` is the canonical lifecycle stage (concept, entitlement, ...)
    and `status` the source's own status text; size is what its text states (units, sqft,
    acres, MW, dollars), with `large` and its basis."""
    size = {k: s.get(k) for k in SIZE_FIELDS if s.get(k) is not None}
    return _prune({
        "id": s.get("id"), "kind": s.get("kind"), "title": _clip(s.get("title"), 120),
        "category": s.get("category"), "type": s.get("type"),
        "description": _clip(s.get("description"), SIGNAL_ROW_TEXT_MAX), "location": s.get("location"),
        "apns": sorted(set(s.get("apns") or []))[:3],
        "doc_type": s.get("doc_type"), "stage": s.get("stage"), "status": s.get("status"),
        "filed": s.get("filed_date"), "event_date": s.get("event_date"),
        "agency": s.get("agency"), "jurisdiction": s.get("jurisdiction"),
        "state": s.get("state"), "size": size, "large": s.get("large") or None,
        "size_basis": (s.get("size_basis") or [])[:3], "project_id": s.get("project_id"),
        "source_url": s.get("url") or s.get("source_url"),
    })


def change_row(e):
    p = e.get("permit") or {}
    row = {"seq": e.get("seq"), "type": (e.get("type") or "").removeprefix("permit."),
           "at": e.get("observed_at"), "permit_id": e.get("permit_id"),
           "backfill": e.get("backfill") or None, "field": e.get("field"),
           "old": _clip(e.get("old"), 60), "new": _clip(e.get("new"), 60)}
    if p:
        row.update({"permit_number": p.get("permit_number") or p.get("record_id"),
                    "agency": p.get("agency"), "agency_name": p.get("agency_name"),
                    "address": p.get("address"),
                    "city": p.get("city"), "status": p.get("status_code") or p.get("status"),
                    "class": p.get("permit_class"),
                    "description": _clip(p.get("description"), 100),
                    "value_usd": p.get("value_usd"), "issued": p.get("date_issued"),
                    "source_url": p.get("source_url")})
    return _prune(row, keep=())


def geo_row(g):
    return _prune({"id": g.get("id"), "level": g.get("level"), "name": g.get("name"),
                   "state": g.get("state")}, keep=())


def _page(r, rows, **extra):
    body = r.body
    out = {"items": rows, "next_cursor": body.get("next_cursor")}
    out.update({k: v for k, v in extra.items() if v is not None})
    out["records_charged"] = r.records
    return out


def _batch(r, rows):
    """One batch answer: the rows, the API's meta lists (missing IDs, rows it did not
    return and would have charged, out-of-scope or aliased IDs), nothing empty."""
    meta = r.body.get("meta") or {}
    out = {"items": rows}
    out.update({k: meta[k] for k in ("missing", "not_returned", "out_of_scope", "aliased")
                if meta.get(k)})
    out["records_charged"] = r.records
    return out


def _one(r, row, **extra):
    out = {"item": row}
    out.update({k: v for k, v in extra.items() if v is not None})
    out["records_charged"] = r.records
    return out


# ---- tools -----------------------------------------------------------------------------

# Every tool is one read of the API: nothing here writes, deletes or reaches beyond the
# BuildingActivity dataset, so the same annotations hold for all of them (Claude
# Connectors Directory and ChatGPT app review fields).
READ_ONLY_ANNOTATIONS = {"readOnlyHint": True, "destructiveHint": False,
                         "openWorldHint": False, "idempotentHint": True}

# Title Case names for the connectors directory; a tool not listed takes its name.
TITLES = {"geo_lookup": "Look Up Area", "metrics": "Permit Metrics",
          "coverage": "Data Coverage", "list_tags": "List Work Tags",
          "recent_changes": "Recent Changes", "my_usage": "My Usage"}


@dataclass
class Tool:
    name: str
    title: str
    description: str
    params: Params
    run: Callable[[Api, dict], dict] = field(repr=False)

    def schema_for(self, spec=None):
        return self.params.schema(spec)

    @property
    def schema(self):
        return self.schema_for()

    @property
    def annotations(self):
        """A fresh copy, so a caller cannot edit the shared default."""
        return dict(READ_ONLY_ANNOTATIONS)


TOOLS: dict[str, Tool] = {}


def _s(desc, **kw):
    return {"type": "string", "description": desc, **kw}


def _i(desc, lo=1, hi=None, default=None):
    out = {"type": "integer", "description": desc, "minimum": lo}
    if hi is not None:
        out["maximum"] = hi
    if default is not None:
        out["default"] = default
    return out


def utcnow():
    """The clock for the default metrics window (tests monkeypatch this)."""
    return datetime.now(UTC)


def _month_window(now=None):
    """(from, to) YYYY-MM covering the 36 months ending with the current UTC month."""
    now = now or utcnow()
    total = now.year * 12 + now.month - 1 - (METRIC_ROWS - 1)
    y, m0 = divmod(total, 12)
    return f"{y:04d}-{m0 + 1:02d}", f"{now.year:04d}-{now.month:02d}"


def tool(name, description, params):
    def deco(fn):
        title = TITLES.get(name) or name.replace("_", " ").title()
        TOOLS[name] = Tool(name, title, description, params, fn)
        return fn
    return deco


def _params(name):
    return TOOLS[name].params


def _limit(name, params, default=None):
    """The caller's limit, else the tool's own default, else the route's spec default."""
    if params.get("limit") is None:
        params["limit"] = default if default is not None else _params(name).default("limit")
    return params



@tool("resolve_address",
      "Find address IDs (adr_...) for street text, best match first, with permit counts. "
      "Pass an id to search_permits(address_id=...) for the permits there.",
      Params(routes=("/v1/addresses/search",), rename={"q": "address"},
             required=("address",)))
def resolve_address(api, a):
    params = _limit("resolve_address", _params("resolve_address").wire(a))
    r = _fetch(api, "/v1/addresses/search", params)
    return _page(r, [address_row(x) for x in r.body.get("items") or []],
                 resolution=r.body.get("resolution"))


@tool("get_property",
      "One property (a location: address or parcel) with permit rollups. Give exactly one "
      "of: id (prp_ or adr_), address (with optional city/state/zip), apn with "
      "county_fips, or lat with lon.",
      Params(routes=("/v1/properties/lookup", "/v1/properties/near"),
             extra={"id": _s("prp_... or adr_...")},
             overrides={"limit": {"default": 10, "maximum": 50}}))
def get_property(api, a):
    ways = [k for k in ("id", "address", "apn", "lat") if a.get(k) is not None]
    if len(ways) != 1:
        raise ToolError("validation_error", "give exactly one of id, address, apn, lat/lon")
    p = _params("get_property")
    if a.get("id"):
        r = _fetch(api, "/v1/properties/" + _seg(a["id"], "id"))
        return _one(r, property_row(r.body))
    if a.get("lat") is not None:
        if a.get("lon") is None:
            raise ToolError("validation_error", "lon is required with lat", "lon")
        params = _limit("get_property", p.wire(a, route="/v1/properties/near"))
        r = _fetch(api, "/v1/properties/near", params)
        return _page(r, [property_row(x) for x in r.body.get("items") or []],
                     resolution=r.body.get("resolution"))
    params = _limit("get_property", p.wire(a, route="/v1/properties/lookup"))
    r = _fetch(api, "/v1/properties/lookup", params)
    return _page(r, [property_row(x) for x in r.body.get("items") or []],
                 resolution=r.body.get("resolution"), match=r.body.get("match_quality"))


@tool("search_permits",
      "Permits by area, tags, class, contractor, licence, dates, size. Construction "
      "classes only unless category ['all']. Dates: issued, else applied, else record. "
      "Sort: issued_desc (API: value_desc).",
      Params(routes=("/v1/permits/search",), exclude={
          "within": WITHIN,
          "owner": "personal names are not offered on self-serve plans (permit-intel U4)",
          "applicant": "personal names are not offered on self-serve plans (permit-intel U4)"},
             overrides={"category": {"items": {"type": "string",
                                               "enum": list(PERMIT_CLASSES)}},
                        "q": {"description": Q_PERMITS}}))
def search_permits(api, a):
    cat = a.get("category")
    if cat and len(cat) > 1 and "all" in cat:
        raise ToolError("validation_error", "category 'all' cannot be combined with other "
                        "classes; pass ['all'] alone or list classes", "category")
    params = _limit("search_permits", _params("search_permits").wire(a))
    params.setdefault("sort", "issued_desc")
    r = _fetch(api, "/v1/permits/search", params)
    count = r.body.get("total_count")
    if a.get("include_count"):
        if isinstance(count, dict):
            pass
        elif isinstance(count, int) and not isinstance(count, bool):
            count = {"value": count, "relation": "eq"}
        else:
            # the API's count ran out of time; total_estimate would ignore event-date
            # windows, so it is not surfaced
            count = {"value": None, "relation": "unknown", "reason": "timeout"}
    else:
        count = None
    return _page(r, [permit_row(x) for x in r.body.get("items") or []],
                 total_count=count,
                 excluded_classes=r.body.get("excluded_classes") or None)


@tool("get_permit",
      "One permit by ID (pmt_...), with its source_url. Owner and applicant names appear "
      "only on plans that include personal names (the API returns them null otherwise).",
      Params(extra={"id": _s("pmt_...")}, required=("id",)))
def get_permit(api, a):
    r = _fetch(api, "/v1/permits/" + _seg(a["id"], "id"))
    p = r.body
    row = permit_row(p)
    # the detail tool: title and description kept to DETAIL_TEXT_MAX, like get_signal
    if p.get("title"):
        row["title"] = _clip(p.get("title"), DETAIL_TEXT_MAX)
    if p.get("description") or p.get("project_name"):
        row["description"] = _clip(p.get("description") or p.get("project_name"),
                                   DETAIL_TEXT_MAX)
    # owner and applicant names are plan-gated (D1): the API returns them null without
    # a plan that includes personal names, and _prune drops nulls
    row.update(_prune({"zip5": p.get("zip5"), "apn": p.get("apn"), "owner": p.get("owner_name"),
                       "applicant": p.get("applicant_name"),
                       "license": p.get("contractor_license"),
                       "approval_days": p.get("approval_days"),
                       "construction_days": p.get("construction_days"),
                       "lat": p.get("lat"), "lon": p.get("lon")}, keep=()))
    return _one(r, row)


@tool("permit_history",
      "Status and field changes of one permit since the change feed began (2026-10-12).",
      Params(routes=("/v1/permits/{permit_id}/history",), extra={"id": _s("pmt_...")},
             required=("id",)))
def permit_history(api, a):
    params = _limit("permit_history", _params("permit_history").wire(a))
    r = _fetch(api, f"/v1/permits/{_seg(a['id'], 'id')}/history", params)
    rows = [_prune({"type": e.get("type"), "at": e.get("observed_at"), "field": e.get("field"),
                    "old": _clip(e.get("old"), 80), "new": _clip(e.get("new"), 80)}, keep=())
            for e in r.body.get("items") or []]
    meta = r.body.get("meta") or {}
    return _page(r, rows, permit_id=r.body.get("permit_id"),
                 history_start=meta.get("history_start"))


CONTRACTORS_GEO = ("a state (CA or 06), county (cty_06041), metro (msa_41860) or "
                   "jurisdiction (jur_...), as geo_lookup returns; the whole US and "
                   "postal codes are rejected (422).")


@tool("search_contractors",
      "Contractors by area, derived trade (classification), licence status, name, permit "
      "tags or activity window; give licence (with optional state) to look one up.",
      Params(routes=("/v1/contractors/lookup", "/v1/contractors/search"),
             # The spec's description for this route advertises US, which resolve_geo
             # rejects on /v1/contractors/search ("no state 'US'"); the tool says what the
             # route accepts (MCP-14).
             overrides={"geo_id": {"description": CONTRACTORS_GEO},
                        "sort": {"enum": list(CONTRACTOR_SORTS)}}))
def search_contractors(api, a):
    p = _params("search_contractors")
    if a.get("license"):
        extra = sorted(set(a) - {"license", "state"})
        if extra:
            raise ToolError("validation_error", f"license looks one license up and takes only "
                            f"state; drop {', '.join(extra)} or search without license",
                            extra[0])
        if isinstance(a.get("state"), list) and len(a["state"]) != 1:
            raise ToolError("validation_error", "license lookup takes one state", "state")
        r = _fetch(api, "/v1/contractors/lookup", p.wire(a, route="/v1/contractors/lookup"))
    else:
        params = _limit("search_contractors", p.wire(a, route="/v1/contractors/search"))
        params.setdefault("sort", "permits_desc")
        r = _fetch(api, "/v1/contractors/search", params)
    return _page(r, [contractor_row(x) for x in r.body.get("items") or []])


@tool("get_contractor", "One contractor by ID (ctr_...): license, health, activity.",
      Params(routes=("/v1/contractors/{contractor_id}",), exclude={"include_tallies": TALLIES},
             extra={"id": _s("ctr_...")}, required=("id",)))
def get_contractor(api, a):
    r = _fetch(api, "/v1/contractors/" + _seg(a["id"], "id"))
    c = r.body
    row = contractor_row(c)
    health = c.get("license_health") or {}
    lic = c.get("license") or {}
    row.update(_prune({"legal_name": c.get("legal_name"),
                       "license_expires": health.get("expiration_date"),
                       "license_classes": lic.get("classes"),
                       "license_as_of": lic.get("as_of"),
                       "first_permit_date": c.get("first_permit_date")}, keep=()))
    return _one(r, row)


@tool("geo_lookup",
      "Find area IDs (state, metro, county, jurisdiction, ZIP) by name for geo_id filters.",
      Params(routes=("/v1/geo/search",), required=("q",)))
def geo_lookup(api, a):
    params = _limit("geo_lookup", _params("geo_lookup").wire(a))
    r = _fetch(api, "/v1/geo/search", params)
    return _page(r, [geo_row(x) for x in r.body.get("data") or []])


@tool("metrics",
      "Permit counts and values by month, tag, class, status or jurisdiction (one or two, "
      "comma-separated); months: applied, else issued, else record. Latest 36 months "
      "without from/to.",
      Params(routes=("/v1/metrics",),
             overrides={"limit": {"default": METRIC_ROWS, "maximum": 10000,
                                  "description": "at most this many rows; the API allows "
                                                 "10000 (default 36)"}},
             required=("geo_id",)))
def metrics(api, a):
    dims = [d.strip() for d in str(a.get("group_by") or "month").split(",") if d.strip()]
    bad = [d for d in dims if d not in METRIC_DIMS]
    if not dims or len(dims) > 2 or bad:
        raise ToolError("validation_error", f"group_by takes one or two of "
                        f"{', '.join(METRIC_DIMS)}", "group_by")
    params = _params("metrics").wire(a)
    params["group_by"] = ",".join(dims)
    limit = params.setdefault("limit", METRIC_ROWS)
    if "month" in dims and a.get("from") is None and a.get("to") is None:
        # the API returns months ascending, so no window means the 36 oldest; ask for the
        # latest 36 instead
        for k, v in zip(("from", "to"), _month_window()):
            params.setdefault(k, v)
    r = _fetch(api, "/v1/metrics", params)
    keep = (*dims, "permits", "permits_with_value", "value_sum", "issued", "finaled",
            "value_p50", "approval_days_p50")
    # keep the group_by dimension keys on every row (null means the unattributed
    # bucket); other dimension fields stay pruned
    rows = [_prune({k: x.get(k) for k in keep}, keep=dims)
            for x in r.body.get("data") or []]
    meta = r.body.get("meta") or {}
    shown = rows[:limit]
    available = meta.get("rows_available")
    if isinstance(available, int) and available > len(shown):
        not_shown = available - len(shown)
    else:
        not_shown = len(rows) - limit if len(rows) > limit else None
    return _page(r, shown, geo=r.body.get("geo"), rows_not_shown=not_shown,
                 truncated=meta.get("truncated") or None)


@tool("coverage",
      "How complete our data is for an area: permits held and field fill rates (tiers).",
      Params(routes=("/v1/meta/coverage",), required=("geo_id",)))
def coverage(api, a):
    r = _fetch(api, "/v1/meta/coverage", _params("coverage").wire(a))
    rows = [_prune({k: x.get(k) for k in ("field", "fill_pct", "tier", "available")}, keep=())
            for x in r.body.get("items") or []]
    return _page(r, rows, permits_total=r.body.get("permits_total"),
                 agencies=r.body.get("agencies"))


@tool("search_projects",
      "Big construction projects (permits plus early signals such as CEQA filings): kind, "
      "type, stage, parties, value and movement. Newest first, with source_url.",
      Params(routes=("/v1/projects",),
             overrides={"q": {"description": Q_PROJECTS},
                        "kind": {"description": KIND_TEXT}}))
def search_projects(api, a):
    params = _limit("search_projects", _params("search_projects").wire(a))
    params.setdefault("sort", "newest")
    r = _fetch(api, "/v1/projects", params)
    return _page(r, [project_row(x) for x in r.body.get("items") or []])


PROJECT_ITEMS = 10  # items kept with a single get_project id
BATCH_ITEMS = 3  # items kept per project when get_project gets ids


@tool("get_project",
      "One or more big projects (prj_...) with stage and newest items with source_url. Give "
      "id, or ids for up to 10 in one call (3 items each unless items is set).",
      Params(routes=("/v1/projects/batch",), rename={"id": "ids"},
             extra={"id": _s("prj_..."),
                    "items": _i("items to return, default 10 with id, 3 each with ids", hi=50)},
             overrides={"ids": {"maxItems": 10,
                                "description": "up to 10 prj_... IDs; use instead of id"}}))
def get_project(api, a):
    if bool(a.get("id")) == bool(a.get("ids")):
        raise ToolError("validation_error", "give exactly one of id or ids")
    ids = a.get("ids")
    if ids:
        r = _fetch(api, "/v1/projects/batch",
                   _params("get_project").wire(a, route="/v1/projects/batch"))
        n = a.get("items", BATCH_ITEMS)
        rows = []
        for p in r.body.get("items") or []:
            rows.append(_project_detail(p, n))
        return _batch(r, rows)
    r = _fetch(api, "/v1/projects/" + _seg(a["id"], "id"))
    return _one(r, _project_detail(r.body, a.get("items", PROJECT_ITEMS)))


def _project_detail(p, n):
    row = project_row(p)
    items = p.get("items") or []
    row["items"] = [project_item_row(i) for i in items[:n]]
    if len(items) > n:
        row["items_not_shown"] = len(items) - n
    return row


@tool("search_decisions",
      "Zoning, land-use and CEQA decisions (rezoning, variance, subdivision, ...) with "
      "source_url; get_decision re-fetches one by ID.",
      Params(routes=("/v1/decisions/search",)))
def search_decisions(api, a):
    params = _limit("search_decisions", _params("search_decisions").wire(a))
    r = _fetch(api, "/v1/decisions/search", params)
    return _page(r, [decision_row(x) for x in r.body.get("items") or []],
                 total_count=r.body.get("total_count"))


@tool("get_decision",
      "One or more decisions (dec_...) with full text and source_url. Give id, or ids for "
      "up to 50 in one call.",
      Params(routes=("/v1/decisions",), rename={"id": "ids"},
             extra={"id": _s("dec_...")},
             overrides={"ids": {"maxItems": 50,
                                "description": "up to 50 dec_... IDs; use instead of id"}}))
def get_decision(api, a):
    if bool(a.get("id")) == bool(a.get("ids")):
        raise ToolError("validation_error", "give exactly one of id or ids")
    if a.get("ids"):
        r = _fetch(api, "/v1/decisions", _params("get_decision").wire(a, route="/v1/decisions"))
        return _batch(r, [_decision_detail(d) for d in r.body.get("items") or []])
    r = _fetch(api, "/v1/decisions/" + _seg(a["id"], "id"))
    return _one(r, _decision_detail(r.body))


def _decision_detail(d):
    row = decision_row(d)
    if d.get("description"):
        row["description"] = _clip(d.get("description"), DETAIL_TEXT_MAX)
    row.update(_prune({"land_use": d.get("land_use"), "filed": d.get("filed_date"),
                       "scale": d.get("scale")}, keep=()))
    return row


@tool("search_signals",
      "Early signals, newest first: CEQA, council, planning, national. Kind, stage, status, "
      "size, location, APNs, description, source_url. Default delivery hides agenda noise; "
      "include=all shows every signal.",
      # the signal type vocabulary is the project type list the spec names in prose
      Params(routes=("/v1/signals",),
             overrides={"type": {"items": {"type": "string",
                                           "enum": list(PROJECT_TYPES)}},
                        "q": {"description": Q_SIGNALS},
                        "kind": {"description": KIND_TEXT}}))
def search_signals(api, a):
    params = _limit("search_signals", _params("search_signals").wire(a))
    r = _fetch(api, "/v1/signals", params)
    return _page(r, [signal_row(x) for x in r.body.get("items") or []])


@tool("get_signal",
      "One or more early signals (sig_...) with full size fields, location, APNs and text. "
      "Give id, or ids for up to 20 in one call. Each signal is one record, once a month.",
      Params(routes=("/v1/signals/batch",), rename={"id": "ids"},
             extra={"id": _s("sig_...")},
             overrides={"ids": {"maxItems": 20,
                                "description": "up to 20 sig_... IDs; use instead of id"}}))
def get_signal(api, a):
    if bool(a.get("id")) == bool(a.get("ids")):
        raise ToolError("validation_error", "give exactly one of id or ids")
    if a.get("ids"):
        r = _fetch(api, "/v1/signals/batch",
                   _params("get_signal").wire(a, route="/v1/signals/batch"))
        return _batch(r, [_signal_detail(s) for s in r.body.get("items") or []])
    r = _fetch(api, "/v1/signals/" + _seg(a["id"], "id"))
    return _one(r, _signal_detail(r.body))


def _signal_detail(s):
    """The single-signal row: the search row plus location, applicant, up to 5 APNs and
    case numbers, coordinates, and title and description kept to DETAIL_TEXT_MAX."""
    row = signal_row(s)
    row.update(_prune({"location": s.get("location"), "applicant": s.get("applicant"),
                       "apns": sorted(set(s.get("apns") or []))[:5],
                       "case_numbers": (s.get("case_numbers") or [])[:5],
                       "lat": s.get("lat"), "lon": s.get("lon")}, keep=()))
    if s.get("title"):
        row["title"] = _clip(s.get("title"), DETAIL_TEXT_MAX)
    if s.get("description"):
        row["description"] = _clip(s.get("description"), DETAIL_TEXT_MAX)
    return row


@tool("recent_changes",
      "New and changed permits, oldest first. Filter by area, tags, events, fields, "
      "contractor, or webhook_id for a saved filter. Changed events carry permit_id, field, "
      "old and new; get_permit has the rest.",
      Params(routes=("/v1/changes",), exclude={"within": WITHIN},
             overrides={"types": {"items": {"type": "string", "enum": list(CHANGE_TYPES)}},
                        "fields": {"items": {"type": "string", "enum": list(CHANGE_FIELDS)}}},
             extra={"webhook_id": _s("whk_...: use this saved filter")}))
def recent_changes(api, a):
    p = _params("recent_changes")
    params = p.wire(a)
    since, cursor = params.pop("since", None), params.pop("cursor", None)
    limit = params.pop("limit", None) or p.default("limit")
    if a.get("webhook_id"):
        hook = _fetch(api, "/v1/webhooks/" + _seg(a["webhook_id"], "webhook_id")).body
        saved = hook.get("filter") or {}
        # every saved key the route declares survives (contractor_id and backfill included);
        # an explicit argument wins
        filt = {k: v for k, v in saved.items()
                if v is not None and p.takes("/v1/changes", k)}
        filt.update(params)
    else:
        filt = params
    r = _fetch(api, "/v1/changes", {**filt, "since": since, "cursor": cursor,
                                    "limit": limit})
    meta = r.body.get("meta") or {}
    return _page(r, [change_row(x) for x in r.body.get("items") or []],
                 has_more=r.body.get("has_more"),
                 published_through=meta.get("published_through"))


@tool("list_tags",
      "Permit work tags (solar, roofing, adu, ...) for the tags filters, with permit counts "
      "and reliable/beta status.", Params())
def list_tags(api, a):
    r = _fetch(api, "/v1/lists/tags")
    rows = [_prune({"id": x.get("id"), "description": _clip(x.get("description"), 70),
                    "status": x.get("status"), "permits": x.get("permits_count")}, keep=())
            for x in r.body.get("data") or []]
    return _page(r, rows)


@tool("my_usage", "Your plan, records used and remaining this UTC calendar month, and the reset date. Free.", Params())
def my_usage(api, a):
    r = _fetch(api, "/v1/usage")
    u = r.body
    hooks = u.get("webhooks") or {}
    row = _prune({"plan": u.get("plan"), "used": u.get("used"), "limit": u.get("limit"),
                  "remaining": u.get("remaining"), "over_limit": u.get("is_over_limit"),
                  "period_start": u.get("period_start"), "reset_date": u.get("reset_date"),
                  "rate_limit_rpm": u.get("rate_limit_rpm"),
                  "last_days": (u.get("daily_usage") or [])[-7:],
                  "webhooks_paused": hooks.get("paused") or None,
                  "webhooks_paused_reason": hooks.get("reason")},
                 keep=("limit", "remaining"))
    return _one(r, row)


# ---- argument checks and dispatch -------------------------------------------------------

_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool,
          "array": list, "object": dict}


def _check_value(name, spec, v):
    t = spec.get("type")
    if t == "array" and isinstance(v, str):
        # the API takes a repeated or comma-separated parameter; one scalar is the
        # one-element form, and the tools have always accepted it (address_id=adr_...)
        _check_value(name, spec.get("items", {}), v)
        return
    ok = isinstance(v, _TYPES.get(t, object)) and not (t in ("integer", "number")
                                                         and isinstance(v, bool))
    if not ok:
        raise ToolError("validation_error", f"{name} must be a {t}", name)
    if "enum" in spec and v not in spec["enum"]:
        raise ToolError("validation_error", f"{name} must be one of {', '.join(spec['enum'])}",
                        name)
    if t in ("integer", "number"):
        if "minimum" in spec and v < spec["minimum"]:
            raise ToolError("validation_error", f"{name} must be >= {spec['minimum']}", name)
        if "exclusiveMinimum" in spec and v <= spec["exclusiveMinimum"]:
            raise ToolError("validation_error", f"{name} must be > "
                            f"{spec['exclusiveMinimum']}", name)
        if "maximum" in spec and v > spec["maximum"]:
            raise ToolError("validation_error", f"{name} must be <= {spec['maximum']}", name)
    if t == "string":
        if "maxLength" in spec and len(v) > spec["maxLength"]:
            raise ToolError("validation_error", f"{name} must be at most "
                            f"{spec['maxLength']} characters", name)
        if "minLength" in spec and len(v) < spec["minLength"]:
            raise ToolError("validation_error", f"{name} must be at least "
                            f"{spec['minLength']} characters", name)
        if "pattern" in spec and not re.fullmatch(spec["pattern"], v):
            raise ToolError("validation_error", f"{name} must match {spec['pattern']}", name)
    if t == "array":
        if isinstance(v, str):
            # the API takes a repeated or comma-separated parameter; one scalar is the
            # one-element form, and the tools have always accepted it (address_id=adr_...)
            _check_value(name, spec.get("items", {}), v)
            return
        if "maxItems" in spec and len(v) > spec["maxItems"]:
            raise ToolError("validation_error", f"{name} must have at most "
                            f"{spec['maxItems']} items", name)
        for x in v:
            _check_value(name, spec.get("items", {}), x)


def check_args(t, args):
    if not isinstance(args, dict):
        raise ToolError("validation_error", "arguments must be an object")
    props = t.schema["properties"]
    unknown = sorted(set(args) - set(props))
    if unknown:
        raise ToolError("validation_error", f"unknown argument {unknown[0]}; allowed: "
                        f"{', '.join(props)}", unknown[0])
    for name in t.schema.get("required", ()):
        if args.get(name) in (None, ""):
            raise ToolError("validation_error", f"{name} is required", name)
    for name, v in args.items():
        if v is not None:
            _check_value(name, props[name], v)
    return {k: v for k, v in args.items() if v is not None}


def call_tool(name, args, api):
    """(payload dict, is_error). Never raises for tool or API errors."""
    t = TOOLS.get(name)
    try:
        if t is None:
            raise ToolError("not_found", f"unknown tool {name}; tools: {', '.join(TOOLS)}")
        return t.run(api, check_args(t, args or {})), False
    except ToolError as e:
        return e.payload(), True


def to_text(payload):
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False, default=str)


def estimate_tokens(text):
    return len(text) // 4


def drift(spec=None):
    """Every disagreement between the tool schemas and the bundled spec, as strings.

    Empty means the tools expose every route query parameter except the documented
    EXCLUDE ones, and every schema property is a parameter of a declared route.
    """
    return schemas.check(spec or schemas.spec(), TOOLS.values())


def list_tools(spec=None):
    """The MCP tools/list answer; `spec` lets a test render a modified spec."""
    return [{"name": t.name, "title": t.title, "description": t.description,
             "inputSchema": t.schema_for(spec), "annotations": t.annotations}
            for t in TOOLS.values()]
