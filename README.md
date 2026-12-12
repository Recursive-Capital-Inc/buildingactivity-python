# buildingactivity

Command line client and MCP server for the [BuildingActivity](https://buildingactivity.com)
API: US building permits, properties, contractors, zoning decisions, early project signals
and big projects, each record linked to the issuer's own page (`source_url`).

Both tools are thin HTTP clients of `https://api.buildingactivity.com`. You need an API key
from [buildingactivity.com](https://buildingactivity.com/api).

## Install

Python 3.11 or newer is required (`python3 --version`; on macOS the system `python3` is 3.9,
so `brew install python@3.12` first, then pass `--python 3.12` to pipx):

```
pipx install --python 3.12 buildingactivity            # the CLI: `buildingactivity`
pipx install --python 3.12 'buildingactivity[mcp]'     # adds the MCP server: `buildingactivity-mcp`
```

Or with uv: `uv tool install buildingactivity` (add `--with mcp --with uvicorn`, or install
`'buildingactivity[mcp]'`). The CLI needs only `requests`.

## CLI

```
export BUILDINGACTIVITY_API_KEY=...          # or: buildingactivity config set-key (reads stdin)
buildingactivity permits search --geo-id cty_06041 --tags solar --limit 20
buildingactivity property --address "50 Barbaree Way, Tiburon, CA 94920"
buildingactivity signals list --geo-id CA --large-only
buildingactivity changes tail --geo-id cty_04013 --tags solar
buildingactivity usage
buildingactivity schema                      # every command, offline
```

Commands are generated from the API's OpenAPI document bundled with the package, so every
`/v1` route has a command and its flags come from the same document: the reads are generated
and `webhooks create` / `webhooks delete` are the two hand-written writes, so "every route is
a command" is checked by the tests against the bundled spec. `/v0` is the earlier API and has
no commands. `buildingactivity --version` prints the package and bundled spec versions. JSON
on stdout, JSON errors on stderr, exit codes 0 ok, 1 client error, 2 auth, 3 rate limited,
4 records used up, 5 server or network. Details: [docs/cli.md](docs/cli.md).

## MCP server

Hosted, nothing to install. In Claude.ai or ChatGPT, add a custom connector with the URL
`https://mcp.buildingactivity.com/mcp/<your key>` and authentication **No authentication**:
those connectors cannot send a request header. Treat that URL as a secret — it contains your
key. Clients that can send a header (Cursor, Claude Code, VS Code, Claude connectors with a
**Request headers** section) use `https://mcp.buildingactivity.com/mcp` with `X-API-Key`
(or `Authorization: Bearer`) instead.

Local, over stdio (Claude Desktop, Cursor and most hosts):

```json
{"mcpServers": {"buildingactivity": {
  "command": "uvx", "args": ["--from", "buildingactivity[mcp]", "buildingactivity-mcp"],
  "env": {"BUILDINGACTIVITY_API_KEY": "<your key>"}}}}
```

19 tools generated from the API's OpenAPI spec, with compact answers (a ten-row default
page; a ten-row page stays under 4,000 tokens): permits, properties, addresses,
contractors, areas, metrics, coverage, projects, decisions, early signals, the change
feed, work tags and your usage. Setup for
each client: [docs/connect.md](docs/connect.md); tools and answers:
[docs/mcp.md](docs/mcp.md); running the hosted service: [docs/hosted.md](docs/hosted.md).

## License

MIT, see [LICENSE](LICENSE). The data you get from the API is governed by the
BuildingActivity terms of service, not by this license.
