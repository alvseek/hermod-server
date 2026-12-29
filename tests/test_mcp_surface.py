"""The served surface, driven through a real MCP client.

An in-memory client rather than a description of one, because the registration path has sharp
edges that asserting constants would not touch: a prompt's arguments are derived from a function
signature (both ``__signature__`` and ``__annotations__`` are load-bearing), and a resource has to
register as *static* rather than as a URI template.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastmcp import Client, FastMCP

from hermod.api_mcp.server import INSTRUCTIONS, build_mcp
from hermod.business_services.awakening_service import AwakeningService
from hermod.business_services.context_service import ContextService
from hermod.content.loader import ContentLoader, ContentSource
from hermod.data_entities.awakening import CodingPattern
from hermod.data_repositories.project_repository import ProjectRepository
from hermod.data_repositories.record_project_repository import RecordProjectRepository

ROOT = Path(__file__).resolve().parents[1]
CONTENT = ROOT / "agent-memory-project"

SERVED = [
    "anchor-coding-memory",
    "awaken-coder",
    "git-check",
    "load-project-context",
    "map-orientation",
    "project-wrap-up",
    "pull-project",
    "push-project",
    "set-project-task-workflow",
    "update-coding-reasoning",
    "update-project-context",
    "update-project-memory",
]


@pytest.fixture
def mcp(tmp_path) -> FastMCP:
    content = ContentLoader([ContentSource(name="project", root=CONTENT)])
    service = ContextService(
        # Never connected: this file drives the registration, and no tool it calls reaches the
        # store. The literal is what the config would hold, not a server anywhere.
        lambda: RecordProjectRepository(user_id="unused", db_url="postgresql://unused"),
        {name: content.template_version(name) for name in content.list_resources()},
    )
    awakening = AwakeningService(
        lambda: RecordProjectRepository(user_id="unused", db_url="postgresql://unused")
    )
    return build_mcp(content, service, awakening)


async def test_a_client_lists_exactly_the_served_prompts(mcp: FastMCP) -> None:
    async with Client(mcp) as client:
        prompts = await client.list_prompts()
    assert sorted(p.name for p in prompts) == SERVED


async def test_the_menu_is_readable(mcp: FastMCP) -> None:
    """Derived titles and descriptions have to tell the procedures apart, or the menu is a list."""
    async with Client(mcp) as client:
        prompts = await client.list_prompts()
    assert len({p.title for p in prompts}) == len(prompts), "two prompts share a title"
    assert len({p.description for p in prompts}) == len(prompts), "two share a description"


async def test_the_exclusions_never_reach_the_handshake(mcp: FastMCP) -> None:
    async with Client(mcp) as client:
        names = {p.name for p in await client.list_prompts()}
    assert "push-all" not in names
    assert "pull-all" not in names


async def test_a_client_lists_the_served_resources(mcp: FastMCP) -> None:
    async with Client(mcp) as client:
        resources = await client.list_resources()
    assert sorted(r.name for r in resources) == [
        "coding-anchor-installer",
        "git-check",
        "orientation-map-template",
        "project-context-template",
    ]


async def test_the_script_resource_uses_the_scripts_uri_and_python_mime(mcp: FastMCP) -> None:
    async with Client(mcp) as client:
        resources = {resource.name: resource for resource in await client.list_resources()}
        contents = await client.read_resource("resource://scripts/git-check")
    script = resources["git-check"]
    assert str(script.uri) == "resource://scripts/git-check"
    assert script.mime_type == "text/x-python"
    assert "git-check" not in {
        resource.name
        for resource in resources.values()
        if str(resource.uri).startswith("resource://templates/")
    }
    expected = (CONTENT / "scripts" / "git-check.py").read_text(encoding="utf-8")
    assert contents[0].text == expected


async def test_read_procedure_round_trips(mcp: FastMCP) -> None:
    async with Client(mcp) as client:
        result = await client.call_tool("read_procedure", {"name": "awaken-coder"})
    assert result.data["served"] is True
    assert result.data["content"].startswith("# Awaken Coder")
    assert "/components/" not in result.data["content"]


async def test_an_unserved_name_is_an_answer_not_an_error(mcp: FastMCP) -> None:
    """A tool's caller is an agent typing what a procedure told it to type."""
    async with Client(mcp) as client:
        result = await client.call_tool("read_procedure", {"name": "generate-readme"})
    assert result.data["served"] is False
    assert "list_procedures()" in result.data["note"]


async def test_task_workflow_authoring_reaches_prompt_and_tool(mcp: FastMCP) -> None:
    marker = "Use the existing tracker connection; save incomplete if unavailable."
    async with Client(mcp) as client:
        tool = await client.call_tool(
            "read_procedure", {"name": "set-project-task-workflow", "argument": marker}
        )
        prompt = await client.get_prompt("set-project-task-workflow", {"argument": marker})

    text = tool.data["content"]
    assert tool.data["served"] is True
    assert prompt.messages[0].content.text == text
    assert text.startswith("# Set Project Task Workflow")
    assert marker in text
    assert "$ARGUMENTS" not in text
    assert "/components/" not in text
    assert "Start at Step 3 of `/update-project-context`" in text
    assert "Wait for explicit approval before saving" in text


async def test_read_resource_round_trips(mcp: FastMCP) -> None:
    async with Client(mcp) as client:
        result = await client.call_tool("read_resource", {"name": "project-context-template"})
    assert result.data["served"] is True
    on_disk = (CONTENT / "templates" / "project-context-template.md").read_text(encoding="utf-8")
    assert result.data["content"] == on_disk, "a resource must be served verbatim"


async def test_ping_and_help(mcp: FastMCP) -> None:
    async with Client(mcp) as client:
        pong = await client.call_tool("ping", {})
        help_payload = (await client.call_tool("help", {})).data
    assert pong.data == "pong"
    assert help_payload["instructions"] == INSTRUCTIONS
    assert len(help_payload["procedures"]) == len(SERVED)


def test_the_instructions_state_the_template_rule() -> None:
    """A served procedure names a template by path, and a client has no such checkout.

    The rule belongs in the instructions because it is the one thing a client cannot derive: the
    route and the resource share a flat name, so a path's stem is its URL.
    """
    assert "downloaded, not retyped" in INSTRUCTIONS
    assert "/content/<stem>" in INSTRUCTIONS


async def test_a_prompt_argument_fills_the_placeholder(mcp: FastMCP) -> None:
    """The slot exists to save a round trip, and it must actually reach the text."""
    async with Client(mcp) as client:
        result = await client.get_prompt("map-orientation", {"mode": "create"})
    text = result.messages[0].content.text
    assert "$ARGUMENTS" not in text
    assert "create" in text


STORE_TOOLS = {
    "list_shared_context",
    "list_agent_context",
    "search_context",
    "grep_context",
    "create_shared_context_entry",
    "create_agent_context_entry",
    "promote_context_entry",
    "demote_context_entry",
    "read_map",
    "create_map",
    "update_map",
}

#: The names this store used to serve and no longer does. Reading a body, writing one, writing
#: metadata and retiring a row are the memory layer's, and the file-era checks were each answered
#: by an op that already existed.
DROPPED_TOOLS = {
    "list_context_entries",
    "read_context_entry",
    "create_context_entry",
    "update_context_entry",
    "move_context_entry",
    "delete_context_entry",
    "check_entry_size",
    "map_exists",
    "write_map",
}


async def test_the_store_tools_share_the_face(mcp: FastMCP) -> None:
    """Discovery, creation and the map are reachable through the same door as the content, which
    is what makes a served db mechanic resolvable by the agent reading it.

    The dropped names are asserted absent in the same pass: a face that keeps a tool nobody
    documents is worse than one that dropped it where it can be seen.
    """
    async with Client(mcp) as client:
        names = {tool.name for tool in await client.list_tools()}
    assert STORE_TOOLS <= names
    assert not (DROPPED_TOOLS & names)


async def test_each_search_points_at_the_other_and_at_the_body_read(mcp: FastMCP) -> None:
    """Every agent carries these descriptions, so they say only what a caller must know."""
    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    for name, other in (("search_context", "grep_context"), ("grep_context", "search_context")):
        tool = tools[name]
        assert f"use {other}" in tool.description
        assert "get_memory(uuid)" in tool.description
        assert "{total, hits}" in tool.description
        assert tool.annotations.read_only_hint is True
        assert len(tool.description) < 500, name
        assert set(tool.input_schema["required"]) == {"pattern" if "grep" in name else "text"}
        assert tool.input_schema["properties"]["limit"]["default"] == 20


async def test_the_awakening_tool_is_registered_and_refuses_an_empty_set(mcp: FastMCP) -> None:
    """The coding awakening is named here so it cannot be dropped silently.

    Called with no projects it refuses before reading anything, which is what lets this test prove
    the tool is reachable without a database behind it: the guard is the service's first line, so
    nothing here reaches the store.
    """
    async with Client(mcp) as client:
        names = {tool.name for tool in await client.list_tools()}
        assert "awaken_coder" in names
        with pytest.raises(Exception, match="at least one project"):
            await client.call_tool("awaken_coder", {"domain": "meta", "projects": []})
        # A blank element is refused too: `projects[0]` is the session's repository, so filtering
        # one out would answer about a different repository than the caller named.
        with pytest.raises(Exception, match="must name one"):
            await client.call_tool("awaken_coder", {"domain": "meta", "projects": [""]})


async def test_coding_permanent_layer_projects_the_lane() -> None:
    repo = Mock(spec=ProjectRepository)
    patterns = [
        CodingPattern(
            uuid="duplicate-b",
            title="Same title",
            full_content="**Final Conclusion**: Second.",
            created_date="2026-02-05T00:00:00+00:00",
        ),
        CodingPattern(uuid="untitled", title=None, full_content=None),
        CodingPattern(
            uuid="duplicate-a",
            title="Same title",
            full_content="Background.\r\n**Final Conclusion**:\r\nFirst,\tthen café.\r\n",
            created_date="2026-01-01",
            modified_date="2026-03-04T12:00:00+00:00",
        ),
        CodingPattern(
            uuid="blank",
            title="Blank conclusion",
            full_content="**Final Conclusion**:\n\t",
            modified_date="2026-09-01",
        ),
        CodingPattern(
            uuid="opt-out",
            title="Opt out",
            full_content="**Final Conclusion**:  None   DECLARED.",
            modified_date="2026-10-01",
        ),
    ]
    repo.coding_lane.return_value = patterns
    mcp = build_mcp(ContentLoader([]), ContextService(lambda: repo), AwakeningService(lambda: repo))
    # Each heading carries the first eight characters of its record id (both doubles here
    # happen to share them; a real id is a UUID).
    expected_content = (
        "### Same title (duplicat)\nFirst, then café.\n\n### Same title (duplicat)\nSecond."
    )
    expected = {
        "version": "2026-03-04",
        "hash": hashlib.sha256(expected_content.encode("utf-8")).hexdigest()[:12],
        "content": expected_content,
        "skipped": ["Blank conclusion", "untitled"],
    }
    empty = {"version": "", "hash": "e3b0c44298fc", "content": "", "skipped": []}
    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        tool = tools["coding_permanent_layer"]
        assert tool.annotations.read_only_hint is True
        assert not tool.input_schema.get("properties")

        assert (await client.call_tool("coding_permanent_layer", {})).data == expected
        repo.coding_lane.return_value = list(reversed(patterns))
        assert (await client.call_tool("coding_permanent_layer", {})).data == expected

        repo.coding_lane.return_value = patterns[:1]
        result = (await client.call_tool("coding_permanent_layer", {})).data
        assert result["version"] == "2026-02-05"

        repo.coding_lane.return_value = patterns[3:]
        assert (await client.call_tool("coding_permanent_layer", {})).data == {
            **empty,
            "skipped": ["Blank conclusion"],
        }
        repo.coding_lane.return_value = []
        assert (await client.call_tool("coding_permanent_layer", {})).data == empty


def test_coding_headings_carry_the_short_record_id() -> None:
    repo = Mock(spec=ProjectRepository)
    repo.coding_lane.return_value = [
        CodingPattern(
            uuid="3F7A1C85-2d64-4e0b-9a37-c81f5b2e94d6",
            title="Container",
            full_content="**Final Conclusion**: Receive facts.",
        ),
        CodingPattern(
            uuid="7f2de68adddb401b897cbe0a3292ffe0",
            title="All Callers",
            full_content="**Final Conclusion**: Enumerate every caller.",
        ),
        CodingPattern(
            uuid="2128ab15-7067-4a51-a7ae-50af8e6cbf37",
            title=None,
            full_content="**Final Conclusion**: Untitled keeps its id.",
        ),
    ]
    layer = AwakeningService(lambda: repo).coding_permanent_layer()
    assert layer["content"] == (
        "### 2128ab15-7067-4a51-a7ae-50af8e6cbf37\nUntitled keeps its id.\n\n"
        "### All Callers (7f2de68a)\nEnumerate every caller.\n\n"
        "### Container (3f7a1c85)\nReceive facts."
    )
    assert layer["hash"] == hashlib.sha256(layer["content"].encode("utf-8")).hexdigest()[:12]


async def test_every_tool_and_parameter_explains_its_contract(mcp: FastMCP) -> None:
    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    for name, tool in tools.items():
        assert tool.description, name
        for parameter, schema in tool.input_schema.get("properties", {}).items():
            assert schema.get("description"), (name, parameter)
    assert tools["awaken_coder"].input_schema["required"] == ["domain", "projects"]
    assert tools["read_procedure"].input_schema["properties"]["argument"]["default"] is None
    assert tools["update_map"].input_schema["properties"]["content_summary"]["default"] is None
    assert (
        "clears"
        in (tools["update_map"].input_schema["properties"]["content_summary"]["description"])
    )
    assert (
        "prefixes are not resolved"
        in (tools["promote_context_entry"].input_schema["properties"]["uuid"]["description"])
    )
    assert "not an upsert" in tools["create_shared_context_entry"].description
    assert "1000" in tools["create_agent_context_entry"].description


async def test_all_sources_share_native_and_tool_metadata() -> None:
    content = ContentLoader(
        [
            ContentSource(name="project", root=CONTENT),
            ContentSource(name="wizards", root=ROOT / "agent-memory-wizards"),
        ]
    )

    # Discovery never needs a database. Refuse accidental dependency calls rather than using a DSN.
    def no_repository():
        raise AssertionError("metadata discovery must not access project memory")

    mcp = build_mcp(content, ContextService(no_repository), AwakeningService(no_repository))
    async with Client(mcp) as client:
        prompts = await client.list_prompts()
        resources = await client.list_resources()
        procedures = (await client.call_tool("list_procedures")).data
        templates = (await client.call_tool("list_resources")).data
    procedure_rows = {row["name"]: row for row in procedures}
    resource_rows = {row["name"]: row for row in templates}
    assert set(procedure_rows) == set(content.list_prompts())
    assert set(procedure_rows) == {prompt.name for prompt in prompts}
    assert set(resource_rows) == set(content.list_resources())
    assert set(resource_rows) == {resource.name for resource in resources}
    for prompt in prompts:
        assert prompt.description == procedure_rows[prompt.name]["description"]
        assert "does not execute" in prompt.description
        expected = content.argument_prompt(prompt.name)
        arguments = prompt.arguments or []
        assert len(arguments) == (1 if expected else 0)
        for argument in arguments:
            assert argument.name == expected[0]
            assert expected[1] in argument.description
            assert "$ARGUMENTS" in argument.description
            assert not argument.required
    for resource in resources:
        assert resource.description == resource_rows[resource.name]["description"]
        if content.is_script(resource.name):
            assert "fetching the script does not save or execute it" in resource.description
        else:
            assert "fetching does not create" in resource.description
