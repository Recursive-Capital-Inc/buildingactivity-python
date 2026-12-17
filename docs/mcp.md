# MCP server

`buildingactivity-mcp` serves the BuildingActivity API v1 to agent hosts over the Model
Context Protocol, on stdio or streamable HTTP. It is a thin client of the HTTP API: every
tool is a `GET /v1/...` with your key, so auth, record metering, rate limits and the API's
error shape apply unchanged. It never reads a database.

It is built to keep agent context small: 19 tools whose input schemas are generated from
the API's own OpenAPI spec (so every filter the route has is exposed and the two cannot
drift; the whole tool list is about 7,600 tokens), compact rows instead of full objects, a
default page of 10 rows whatever the route's ceiling (pass `limit` for more; the API meters
distinct records a month, so a bigger default costs quota as well as context), a ten-row
page under 4,000 tokens, and one key from the environment (stdio) or from each caller's own
request (HTTP).

## Install and run

```
pipx install 'buildingactivity[mcp]'
export BUILDINGACTIVITY_API_KEY=<your key>
buildingactivity-mcp                                  # stdio
buildingactivity-mcp --transport http --port 8765     # streamable HTTP at http://127.0.0.1:8765/mcp
```

Or skip the install: `uvx --from 'buildingactivity[mcp]' buildingactivity-mcp`. The hosted
server runs the same code. In Claude.ai or ChatGPT, connect it as a custom connector at
`https://mcp.buildingactivity.com/mcp` and sign in with your BuildingActivity account; the
server publishes RFC 9728 metadata at `/.well-known/oauth-protected-resource/mcp`, so the
connector finds the authorization server at app.buildingactivity.com by itself. Clients
that cannot sign in use a key instead: `https://mcp.buildingactivity.com/mcp/<your key>`
with authentication **No authentication**, or `https://mcp.buildingactivity.com/mcp` with
`X-API-Key: <key>` (or `Authorization: Bearer <key>`). Full client setup, for every client
kind, is in [connect.md](connect.md).

### Keys

- stdio: the key comes from `BUILDINGACTIVITY_API_KEY`. With no key set, every tool
  answers `auth_error` without calling the API.
- streamable HTTP: the caller's credential is an OAuth access token or an API key, sent
  as `Authorization: Bearer <token>`, as `X-API-Key: <key>`, or, for clients that can only
  be given a URL, in the path as `/mcp/<key>`. The server forwards it to the API unchanged,
  so an OAuth token is metered and limited exactly like a key. A request to `/mcp` with no
  credential gets 401 with `WWW-Authenticate: Bearer resource_metadata="..."` before
  reaching MCP. For a single-user local setup, `--use-env-key` lets keyless requests use
  `BUILDINGACTIVITY_API_KEY` instead. The server binds 127.0.0.1 by default (with the SDK's
  DNS rebinding protection); `--allowed-host` names the public host when it runs behind a
  proxy.
- Keys and access tokens never appear in a log line or a tool answer, and the HTTP access
  log is off (a key can be in the path). Each tool call and each `initialize` writes one JSON usage event
  (stderr, and a daily JSONL file on the hosted service): a sha256 reference to the key
  (never the key), tool name, outcome, latency, records charged, argument names and sizes
  (never values) and the MCP client's name and version. See docs/hosted.md, "Usage events".

### Sign in with OAuth (hosted)

`https://mcp.buildingactivity.com` is an OAuth protected resource. Its authorization
server is the BuildingActivity app at `https://app.buildingactivity.com`, which issues
access tokens for the `read` scope. Connect from a client that speaks OAuth:

1. Add the custom connector URL `https://mcp.buildingactivity.com/mcp` and choose the
   sign-in option (Claude.ai, ChatGPT and Gemini show it when the server answers 401 with
   `WWW-Authenticate: Bearer resource_metadata=...`).
2. The client fetches
   `https://mcp.buildingactivity.com/.well-known/oauth-protected-resource/mcp`, opens
   `https://app.buildingactivity.com/oauth/authorize`, and you sign in and approve the
   connection.
3. The client sends `Authorization: Bearer <access token>` on every request. The server
   forwards the token to the API exactly as it forwards a key, so records, limits and the
   usage events are the same as for a key.
4. When a token expires or is revoked, the API answers 401 and the server turns that into
   HTTP 401 with the same `WWW-Authenticate` challenge inside the JSON-RPC exchange, so the
   client refreshes instead of reporting a tool error.

Browser clients get CORS on the metadata, on `/mcp` and on their preflight
(`https://claude.ai`, `https://chatgpt.com`, `https://gemini.google.com`). A key in the URL
path or in `X-API-Key` keeps working with no sign-in step.

The host, authorization server and allowed origins come from the environment, with those
production values as defaults:

```
BUILDINGACTIVITY_MCP_RESOURCE_URL=https://mcp.buildingactivity.com/mcp
BUILDINGACTIVITY_MCP_AUTHORIZATION_SERVER=https://app.buildingactivity.com
BUILDINGACTIVITY_MCP_ALLOWED_ORIGINS=https://claude.ai,https://chatgpt.com,https://gemini.google.com
```

Every request the server makes to the API also names the MCP client: `X-BA-Client: mcp`
always, and `X-BA-Client-Name` / `X-BA-Client-Version` from the `clientInfo` an
`initialize` gave, when it gave them (printable ASCII with control characters removed, at
most 100 characters each; the key and the arguments never go in a header). A tool call with
no `initialize` seen sends only `X-BA-Client: mcp`; a plain Python SDK caller sends none of
them.

## Answers

Every tool answers one JSON object (MCP text content):

```
{"items": [...], "next_cursor": "..." | null, "records_charged": 10, ...}
{"item": {...}, "records_charged": 1}                       one-record tools
{"error": {"type", "message", "param", "doc_url", ...}, "status", "request_id", "records_charged": 0}
```

- `next_cursor`: pass it back as `cursor` for the next page; null on the last page.
- Rows keep selected fields; nulls are dropped. Descriptions and titles are clipped to
  160 characters, other text fields to 80; IDs and URLs are never clipped. The detail
  tools (`get_permit`, `get_signal`) keep up to 2,000 characters of title and
  description.
- Record rows (permits, decisions, projects, project items, signals, changes) carry
  `source_url`, the issuer's own page; null only when the issuer gave none. Permit rows add
  `source_url_kind`: `record` (the permit's own page) or `portal` (the issuer's search page
  or dataset, when it has no per-record link).
- Errors keep the API's `type` (`validation_error`, `auth_error`, `credit_exhausted`,
  `rate_limited`, `not_found`, `unavailable`, ...) with `isError` set, and pass the API's
  error object through intact: `doc_url` and the FastAPI `details` of a validation error, a
  402 plan gate's `areas_needed`, `coverage_building` and `upgrade_url`, and, on a 429,
  `retry_after` and `rate_limit_remaining` from the response headers. Bad arguments are
  caught against the schema before any call (`records_charged: 0`).

### Records

The meter counts one record per distinct row, per organization, per UTC calendar month.
The month resets at 00:00 UTC on the 1st. `records_charged` is the API's
`X-Records-Request` for the call and counts only rows new to your organization this
month.

What is one record: each permit, signal, project, contractor, property, address or
decision row is one record, and each metrics row shown is one record. `search_permits`,
`get_permit`, `recent_changes` and `permit_history` charge for their permit rows.
`permit_history` charges one record, the permit; its history entries are free. Signals from `search_signals` and `get_signal`
share one key, so pulling the same signal twice through both tools charges
once. A project's items are free with the project. `metrics` shows 36 rows by default
(pass `limit` for more), and is charged at most one record per row shown; `rows_not_shown`
counts the rest and those are not charged.

Reading the same record again in the same month is free, from any tool and any key of
the organization. Free tools are `geo_lookup`, `coverage`, `list_tags` and `my_usage`.
Errors are free. Permit rows inside the organization's paid area feed are free.

## Tools

| Tool | API call | Default page | Notes |
|---|---|---|---|
| `resolve_address` | `GET /v1/addresses/search` | 10 (at most 50) | address text to `adr_` IDs, best first, with permit counts |
| `get_property` | `/v1/properties/{id}`, `/lookup`, `/near` | 10 (at most 50) | one of: `id`, `address` (with optional `city`/`state`/`zip`), `apn` + `county_fips`, `lat` + `lon` (with `radius_m`); `limit` |
| `search_permits` | `GET /v1/permits/search` | 10 (at most 200) | every filter of the route: `geo_id`, `address_id`/`property_id` (repeat or comma-separate), `zip`, `state`, `county`, `city`, `agency`, `q`, `tags`, `status`, `category` (permit classes; default construction work only, leaving out admin, business_license, code_enforcement, engineering_row, environmental_health, other and planning; `["all"]` for every class, `unclassified` for the leftover), `contractor`, `contractor_license`, `contractor_id`, `type`, `project_key`, `has_value`, `has_contractor`, `include_suspect`, `construction_only`, `min_value`, `max_value`, `include_count`, `sort` (default `issued_desc`; the API's is `value_desc`), `date_from`/`date_to` (event date: issued, else applied, else record date), `applied_from`/`applied_to`, `issued_from`/`issued_to`, `finaled_from`/`finaled_to`, `permit_from`/`permit_to`, `updated_from`/`updated_to`, `first_seen_from`/`first_seen_to`, `min_approval_days`, `min_construction_days`, `bbox` or `lat` + `lon` + `radius_km`, `limit`, `cursor`. `include_count` adds `total_count` {value, relation}: `eq` exact, `gte` at least 10,000, `unknown` (value null) when counting ran out of time. The answer carries `excluded_classes` when the default scope left classes out |
| `get_permit` | `GET /v1/permits/{id}` | 1 | adds license, APN, coordinates, day counts; owner and applicant names only on plans that include personal names; title and description up to 2,000 characters; dates include `record_date` |
| `permit_history` | `GET /v1/permits/{id}/history` | 10 (at most 1000) | status and field changes since 2026-10-12; `since` continues after a seq |
| `search_contractors` | `/v1/contractors/search` or `/lookup` | 10 (at most 100) | filters `geo_id` (a state, county, metro or jurisdiction, not US, a ZIP or an address), `state`, `classification` (the 13 derived trades; prefix `-` excludes), `license_status`, `kind`, `name`, `tags`, `permit_from`/`permit_to`, `min_permits`, `min_value`, `include_tallies`, `sort`, `limit`, `cursor`; `license` (with optional `state`, no other filter) goes to the license lookup |
| `get_contractor` | `GET /v1/contractors/{id}` | 1 | license health and activity |
| `geo_lookup` | `GET /v1/geo/search` | 10 (at most 100) | names to `geo_id` values for the area filters |
| `metrics` | `GET /v1/metrics` | 36 rows (`limit` up to 10,000) | monthly series or one breakdown; `group_by` takes one or two dimensions, comma-separated (`month,tag`, `month,class`, `jurisdiction,status`); no `from`/`to` asks for the latest 36 months ending with the current UTC month (the API returns months ascending); at most one record per row shown (re-reads in the same month are free), `records_charged` is the API's figure; `rows_not_shown` counts the rest (not charged). `permits` by applied month, else issued, else record date; `issued`/`finaled` by their own date, so issued can exceed permits (search_permits uses another date basis). `geo_id` takes no ZIP. Rows keep every `group_by` dimension key, null for the unattributed bucket (`jurisdiction`: agencies with no jurisdiction) |
| `coverage` | `GET /v1/meta/coverage` | all fields | permits held and field fill tiers for an area |
| `search_projects` | `GET /v1/projects` | 10 (at most 200) | filters `geo_id`, `state`, `min_value`, `date_from`/`date_to`, `q`, `stage`, `stage_changed_since`, `apn`, `address`, `address_id`, `changed_since`, `type`, `kind`, `party`, `party_role`, `sort`, `limit`, `cursor`; rows carry kind, type, stage and the first source URL |
| `get_project` | `GET /v1/projects/{id}`, `/v1/projects/batch` | 10 items, or 3 per project for `ids` | one project or up to 10 by `ids`; newest items with their `source_url`, project's `type`; answer has `missing`/`aliased` lists when the API sends them |
| `search_decisions` | `GET /v1/decisions/search` | 10 (at most 100) | zoning, land-use and CEQA decisions; filters `geo_id`, `category`, `subcategory`, `source`, `decision_from`/`decision_to`, `q`, `has_address`, `land_use`, `project_id`, `include_count`, `limit`, `cursor` |
| `get_decision` | `GET /v1/decisions/{id}`, `/v1/decisions?id=` | 1, or up to 50 by `ids` | one decision or up to 50 by `ids`, with full text and `source_url` |
| `search_signals` | `GET /v1/signals` | 10 (at most 200) | early signals (CEQA, council matters, planning cases; national filings such as grid queues, FAA, stormwater and drilling permits when `source` is `national` or a national key such as `wy_wogcc_apd`, a national `category`, or `large_only`): rows carry `kind`, `stage` (the canonical lifecycle stage), `status` (the source's own status text), stated `size` (units, sqft, acres, MW, USD), `large`, `location`, up to 3 `apns`, a short `description`, `type`; filters `geo_id`, `state`, `q`, `category`, `source`, `kind`, `type`, `event_type`, `stage`, `stage_from`, `include` (`default` hides routine agenda noise, `all` shows every signal), filed `date_from`/`date_to`, `large_only`, `min_value`, `project_id`, `limit`, `cursor` |
| `get_signal` | `GET /v1/signals/{id}`, `/v1/signals/batch` | 1, or up to 20 by `ids` | one signal or up to 20 by `ids`; adds applicant only on plans that include personal names, case numbers, lat/lon, up to 5 APNs and up to 2,000 characters of title and description; answer has `missing`/`not_returned`/`out_of_scope` lists when the API sends them |
| `recent_changes` | `GET /v1/changes` | 10 (at most 500) | new and changed permits, oldest first; filters `geo_id`, `tags`, `contractor_id`, `types`, `fields`, `include_backfill`, `backfill`, `since`, `cursor`, or `webhook_id` to reuse a saved webhook's filter (one more GET; every saved key the route declares is kept); changed events carry `permit_id`, `field`, `old` and `new` only (`get_permit` gives the rest); `has_more` and `next_cursor` to resume |
| `list_tags` | `GET /v1/lists/tags` | all | work tag IDs for the tag filters, permit counts, reliable or beta |
| `my_usage` | `GET /v1/usage` | 1 | plan, records used and remaining, reset date, last 7 days |

Text search (`q`): on `search_permits` and `search_signals` every word must appear
(whole words, no plurals: `center` misses `centers`), in any order, and a quoted
`"data center"` matches the words adjacent as a phrase. On `search_projects` every word
must appear as part of a word (`ware` matches `software`) in the name, titles,
descriptions, address or location, and quotes are not supported.

Measured answer sizes (chars / 4, `tests/test_mcp_tools.py`): on recorded API responses
35 to 330 tokens per answer; ten rows with every text field padded to 400 characters 35 to
3,944 tokens (`search_signals` the largest), all under the 4,000 budget. The tool list
itself is 19 tools and about 7,600 tokens, most of it the route parameters.

## For maintainers

- `src/buildingactivity/mcp/tools.py`: the tool layer, no SDK import. `TOOLS` (name,
  description, `Params`, handler), `call_tool(name, args, api) -> (answer, is_error)`,
  `drift()` and `Api` (base URL, key, any requests-style session).
- `src/buildingactivity/mcp/server.py`: the SDK adapter (`build_server`, `http_app`,
  `main`): stdio, and stateless streamable HTTP with JSON responses, the credential check,
  the `/mcp/<key>` path form, `/healthz`, and the 404 route table.
- `src/buildingactivity/mcp/oauth.py`: the OAuth resource side: RFC 9728 metadata at both
  `/.well-known/oauth-protected-resource` paths, the 401 `WWW-Authenticate` challenge, the
  401 for an API-refused credential inside a tool call, CORS for the browser clients, and
  OpenAI's apps domain token (`apps_challenge_token`, served by `server.py` at
  `/.well-known/openai-apps-challenge`, 404 when unset).
- `src/buildingactivity/mcp/schemas.py`: builds each tool's input schema from the bundled
  `cli/spec.json`. A tool declares the routes it calls as `Params(routes=...)`; every query
  parameter of those routes becomes a property (type, enum, bounds and description from the
  spec, descriptions clipped to 120 characters because the schema is prompt text; `limit`'s
  default is `MCP_DEFAULT_ROWS` = 10, or less where the route's own default is smaller,
  because the API meters distinct records a month, while its maximum is the route's).
  A parameter a tool must not expose goes in `exclude` with a reason. `drift()` (run by the
  suite) fails when a route parameter is missing from a schema or a schema property is not a
  route parameter. New tool: `@tool(name, description, Params(routes=(...)))`, a handler
  that sends `TOOLS[name].params.wire(args)` through `_fetch`, a compact row function, and
  entries in `CALLS` and `PATHS` in `tests/test_mcp_tools.py`. A parameter the API adds
  needs no code change here; a renamed or removed one fails the suite.
