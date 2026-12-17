"""MCP tool annotations: the fields the Claude Connectors Directory and ChatGPT review read.

Every tool carries a Title Case `title` and read-only annotations (readOnlyHint true,
destructiveHint false, openWorldHint false, idempotentHint true), and the SDK serves both
on tools/list, not just the tool layer's own list.
"""
import pytest

from buildingactivity.mcp import tools as T

READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False,
             "idempotentHint": True}


def test_every_tool_has_a_title_and_the_read_only_annotations():
    tools = T.list_tools()
    assert len(tools) == len(T.TOOLS) == 19
    for t in tools:
        assert t["title"] and t["title"].istitle(), t["name"]
        assert len(t["name"]) <= 64 and len(t["title"]) <= 64, t["name"]
        assert t["annotations"] == READ_ONLY, t["name"]
        assert t["title"] != t["name"], t["name"]  # a display name, not the wire name


def test_the_annotations_are_not_shared_mutable_state():
    first = T.list_tools()[0]["annotations"]
    first["readOnlyHint"] = False
    assert T.list_tools()[0]["annotations"] == READ_ONLY


def test_titles_are_distinct():
    titles = [t["title"] for t in T.list_tools()]
    assert len(titles) == len(set(titles))


def test_the_sdk_serves_the_titles_and_annotations():
    pytest.importorskip("mcp")
    import anyio
    from mcp import Client

    from buildingactivity.mcp import server

    async def go():
        async with Client(server.build_server(T.Api("http://fixture", "k"))) as c:
            return await c.list_tools()

    listed = anyio.run(go)
    assert {t.name for t in listed.tools} == set(T.TOOLS)
    for t in listed.tools:
        assert t.title and t.title.istitle(), t.name
        assert t.annotations is not None, t.name
        assert t.annotations.read_only_hint is True
        assert t.annotations.destructive_hint is False
        assert t.annotations.open_world_hint is False
        assert t.annotations.idempotent_hint is True
