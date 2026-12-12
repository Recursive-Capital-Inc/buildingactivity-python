"""MCP tool input schemas, built from the bundled OpenAPI snapshot.

The CLI is generated from ``cli/spec.json``; the MCP schemas used to be hand-kept and
drifted from the API (filters missing, limits below the route's, enums stale). Every tool
now declares the ``/v1`` routes it calls (``Params``) and its input schema is built from
those routes' declared query parameters:

- every query parameter of the route is exposed, unless the tool's ``exclude`` names it
  together with a reason (``check`` in this module enforces both directions);
- type, enum, bounds, default and description come from the spec; a description is
  clipped to ``DESC_MAX`` characters because the schema is prompt text sent on every
  session;
- a parameter the API gains appears in the tool with no code change, and a parameter the
  API renames or drops fails ``check`` instead of being silently ignored by the API;
- tool-only arguments (an ID taken from the path, an ``ids`` array, ``items``) are
  declared as ``extra``.

Nothing here calls the API; the spec is the same file the CLI ships.
"""
from dataclasses import dataclass, field
from functools import lru_cache

from buildingactivity.cli import main as cli

DESC_MAX = 120  # characters kept of a spec description (schemas are prompt text)


@lru_cache(maxsize=1)
def spec():
    """The bundled spec, loaded once (callers that test a modified copy pass theirs in)."""
    return cli.load_spec()


def _branch(schema):
    for b in schema.get("anyOf") or ():
        if b.get("type") != "null":
            return b
    return schema


def text(desc):
    """One line, at most DESC_MAX characters, cut at a word and marked with '...'."""
    desc = " ".join((desc or "").split())
    if len(desc) <= DESC_MAX:
        return desc
    cut = desc[:DESC_MAX]
    return cut[: cut.rfind(" ")].rstrip(" ,;:.") + "..."


def _scalar(schema):
    out = {"type": schema.get("type") or "string"}
    for key in ("enum", "minimum", "maximum", "exclusiveMinimum", "pattern", "maxLength",
                "minLength"):
        if key in schema:
            out[key] = schema[key]
    return out


def prop(param):
    """The JSON Schema property for one OpenAPI parameter."""
    s = _branch(param.get("schema") or {})
    if s.get("type") == "array":
        out = {"type": "array", "items": _scalar(_branch(s.get("items") or {}))}
        for key in ("minItems", "maxItems"):
            if key in s:
                out[key] = s[key]
    else:
        out = _scalar(s)
    if "default" in s:
        out["default"] = s["default"]
    desc = text(param.get("description"))
    if desc:
        out["description"] = desc
    return out


def param(spec_, path, name):
    for p in spec_["paths"][path]["get"].get("parameters", []):
        if p.get("name") == name:
            return p
    raise KeyError(f"{path} has no parameter {name}")


def enum(spec_, path, name):
    """The enum of a query parameter (or of its items, for an array); None without one."""
    s = _branch(param(spec_, path, name)["schema"])
    if s.get("type") == "array":
        s = _branch(s.get("items") or {})
    values = s.get("enum")
    return tuple(values) if values else None


def description(spec_, path, name):
    return text(param(spec_, path, name).get("description"))


MCP_DEFAULT_ROWS = 10


@dataclass(frozen=True)
class Params:
    """A tool's parameters: the routes it calls, plus what is deliberately not exposed."""

    routes: tuple[str, ...] = ()
    exclude: dict[str, str] = field(default_factory=dict)   # API name -> why not exposed
    rename: dict[str, str] = field(default_factory=dict)    # API name -> tool argument
    overrides: dict[str, dict] = field(default_factory=dict)  # tool argument -> fields
    extra: dict[str, dict] = field(default_factory=dict)    # tool-only arguments
    required: tuple[str, ...] = ()

    # -- schema -------------------------------------------------------------------------

    def properties(self, spec_=None, route=None):
        """{tool argument: JSON Schema property} for the tool (or one of its routes)."""
        spec_ = spec_ or spec()
        out = {k: dict(v) for k, v in self.extra.items()}
        for r in ((route,) if route else self.routes):
            for p in spec_["paths"][r]["get"].get("parameters", []):
                if p.get("in") != "query" or p["name"] in self.exclude:
                    continue
                out[self.rename.get(p["name"], p["name"])] = prop(p)
        lim = out.get("limit")
        if lim is not None and "default" not in self.overrides.get("limit", {}):
            # The API meters distinct records per month and each row costs model context, so a
            # tool asks for MCP_DEFAULT_ROWS unless told otherwise; the maximum stays the route's.
            lim["default"] = min(lim.get("default", MCP_DEFAULT_ROWS), MCP_DEFAULT_ROWS)
        for arg, patch in self.overrides.items():
            if arg not in out:
                raise KeyError(f"override names an argument the routes do not declare: {arg}")
            out[arg] = {**out[arg], **patch}
        return out

    def schema(self, spec_=None):
        out = {"type": "object", "properties": self.properties(spec_),
               "additionalProperties": False}
        missing = sorted(set(self.required) - set(out["properties"]))
        if missing:
            raise KeyError(f"required arguments not declared: {missing}")
        if self.required:
            out["required"] = list(self.required)
        return out

    # -- the wire -----------------------------------------------------------------------

    def wire_names(self, route, spec_=None):
        return {p["name"] for p in (spec_ or spec())["paths"][route]["get"].get("parameters", [])
                if p.get("in") == "query" and p["name"] not in self.exclude}

    def takes(self, route, arg, spec_=None):
        return self._back().get(arg, arg) in self.wire_names(route, spec_)

    def wire(self, args, route=None, spec_=None):
        """{API query name: value} for the arguments this route declares, None dropped."""
        spec_ = spec_ or spec()
        names = set()
        for r in ((route,) if route else self.routes):
            names |= self.wire_names(r, spec_)
        back = self._back()
        return {back.get(k, k): v for k, v in args.items()
                if v is not None and back.get(k, k) in names}

    def default(self, arg, spec_=None):
        return self.properties(spec_).get(arg, {}).get("default")

    def _back(self):
        return {v: k for k, v in self.rename.items()}


def check(spec_, tools):
    """Every way the tool schemas disagree with the spec, as human-readable strings.

    Both directions matter: a route parameter the tool does not expose is a filter the
    agent cannot use, and a tool argument the route does not declare is a filter the API
    silently ignores. When two routes of one tool share a parameter name (state on the
    contractor search and lookup), the later route's shape is the one that wins in the
    schema, matching Params.properties().
    """
    problems = []
    for tool in tools:
        p = tool.params
        props = p.properties(spec_)
        expected = {}
        for r in p.routes:
            for prm in spec_["paths"][r]["get"].get("parameters", []):
                if prm.get("in") != "query":
                    continue
                name = prm["name"]
                if name in p.exclude:
                    if not p.exclude[name].strip():
                        problems.append(f"{tool.name}: {name} is excluded without a reason")
                    continue
                expected[p.rename.get(name, name)] = (name, prm)
        for arg, (name, prm) in expected.items():
            if arg not in props:
                problems.append(f"{tool.name}: route parameter {name} is not exposed")
            elif name not in p.rename and arg not in p.overrides:
                want, got = prop(prm), props[arg]
                if arg == "limit":  # the tool's default is MCP_DEFAULT_ROWS by design
                    want, got = ({k: v for k, v in d.items() if k != "default"}
                                 for d in (want, got))
                if got != want:
                    problems.append(f"{tool.name}: {name} does not match the spec: "
                                    f"{got} != {want}")
        for arg in p.required:
            if arg not in props:
                problems.append(f"{tool.name}: required {arg} is not a property")
    return problems
