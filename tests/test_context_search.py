"""``search_context`` and ``grep_context`` over MCP, on a real PostgreSQL store.

The ranking and the regex rules are the Memory package's and are tested there. What is Hermod's
is tested here: the boundary (shared entries, one named agent's own, never maps, memory records,
retired entries or another account's rows), the filters, the reply shape a listing also uses, and
that bad input comes back as a clear tool error.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from hermod.api_mcp.server import build_mcp
from hermod.business_services.awakening_service import AwakeningService
from hermod.business_services.context_service import ContextService
from hermod.content.loader import ContentLoader
from hermod.data_repositories.record_project_repository import RecordProjectRepository
from tests.valaskjalf_schema import make_store

pytestmark = pytest.mark.postgres

#: Catastrophic backtracking: every split of the text is tried, far past the 3-second limit.
SLOW_PATTERN = r"(.*)(.*)(.*)\3\2\1$"


@pytest.fixture
def url() -> Iterator[str]:
    value = os.getenv("HERMOD_PG_TEST_URL")
    if not value:
        pytest.skip("HERMOD_PG_TEST_URL not set")
    make_store(value, user_id="alvi", agents=("meta", "coder"))
    with psycopg.connect(value) as conn:
        conn.execute("INSERT INTO account (user_id, created_date) VALUES ('bob', '2026-01-01')")
        conn.execute(
            "INSERT INTO agent (user_id, agent_id, created_date) "
            "VALUES ('bob', 'meta', '2026-01-01')"
        )
    yield value


def _note(repo: RecordProjectRepository, **fields: Any) -> str:
    defaults = {"project": "hermod-server", "content_summary": None, "tags": ()}
    note = repo._view.create_note(**{**defaults, **fields})  # noqa: SLF001 — seeding is the seam
    return note.uuid


@pytest.fixture
def seeded(url: str) -> dict[str, str]:
    """A small store whose rows differ in exactly one thing each from a findable entry."""
    alvi = RecordProjectRepository(user_id="alvi", db_url=url)
    bob = RecordProjectRepository(user_id="bob", db_url=url)
    ids = {
        "shared": _note(
            alvi, title="tray-icon", full_content="The tray icon shows a stale checkmark.\n",
            content_summary="why the tray checkmark goes stale", tags=["anti-rollback"],
            modified_date="2026-03-01",
        ),
        "other_project": _note(
            alvi, project="munnin-deploy", title="deploy-notes",
            full_content="The tray checkmark in the deploy notes.\n", modified_date="2026-02-01",
        ),
        "meta_own": _note(
            alvi, agent_id="meta", title="meta-tray", full_content="Meta's own tray checkmark.\n",
            modified_date="2026-04-01",
        ),
        "coder_own": _note(
            alvi, agent_id="coder", title="coder-tray",
            full_content="Coder's own tray checkmark.\n", modified_date="2026-05-01",
        ),
        "deleted": _note(alvi, title="gone", full_content="A tray checkmark, deleted.\n"),
        "archived": _note(alvi, title="old", full_content="A tray checkmark, archived.\n"),
        "bob": _note(bob, title="bobs-tray", full_content="Bob's tray checkmark.\n"),
    }
    alvi._view.create_map(  # noqa: SLF001
        project="hermod-server", full_content="The map mentions the tray checkmark too.\n"
    )
    with psycopg.connect(url) as conn:
        conn.execute(
            "UPDATE shared_record SET deleted_date = '2026-06-01' WHERE uuid = %s",
            (ids["deleted"],),
        )
        conn.execute(
            "UPDATE shared_record SET archived_date = '2026-06-01' WHERE uuid = %s",
            (ids["archived"],),
        )
        # A memory record that is not project context: an episode with the same words.
        conn.execute(
            "INSERT INTO memory_record (uuid, user_id, agent_id, record_type, project, title, "
            "full_content, created_date, modified_date) VALUES ('episode', 'alvi', 'meta', "
            "'episode', 'hermod-server', 'tray episode', 'The tray checkmark, as an episode.', "
            "'2026-01-01', '2026-07-01')"
        )
    return ids


@pytest.fixture
def mcp(url: str) -> FastMCP:
    def repository() -> RecordProjectRepository:
        return RecordProjectRepository(user_id="alvi", db_url=url)

    return build_mcp(ContentLoader([]), ContextService(repository), AwakeningService(repository))


async def _call(mcp: FastMCP, tool: str, **arguments: Any) -> dict[str, Any]:
    async with Client(mcp) as client:
        return (await client.call_tool(tool, arguments)).data


def _ids(page: dict[str, Any]) -> list[str]:
    return [hit["uuid"] for hit in page["hits"]]


async def test_word_search_reads_shared_entries_only_without_an_agent(mcp, seeded) -> None:
    page = await _call(mcp, "search_context", text="why is the tray checkmark stale")
    assert set(_ids(page)) == {seeded["shared"], seeded["other_project"]}
    assert page["total"] == 2
    assert _ids(page)[0] == seeded["shared"]
    hit = page["hits"][0]
    assert {key: hit[key] for key in ("project", "scope", "theme", "content_summary", "tags")} == {
        "project": "hermod-server",
        "scope": "shared",
        "theme": "tray-icon",
        "content_summary": "why the tray checkmark goes stale",
        "tags": ["anti-rollback"],
    }
    assert "stale checkmark" in hit["snippet"]
    assert "full_content" not in hit and "content" not in hit


async def test_naming_an_agent_adds_its_own_entries_and_no_one_elses(mcp, seeded) -> None:
    for tool, query in (("search_context", {"text": "tray checkmark"}),
                        ("grep_context", {"pattern": "tray checkmark"})):
        page = await _call(mcp, tool, **query, agent="meta")
        assert set(_ids(page)) == {seeded["shared"], seeded["other_project"], seeded["meta_own"]}
        scopes = {hit["uuid"]: hit["scope"] for hit in page["hits"]}
        assert scopes[seeded["meta_own"]] == "agent"
        # Never: another agent's notes, a map, an episode, retired entries, another account.
        everything = await _call(mcp, tool, **query, agent="coder")
        assert seeded["meta_own"] not in _ids(everything)
        assert seeded["coder_own"] in _ids(everything)
        for absent in ("deleted", "archived", "bob"):
            assert seeded[absent] not in _ids(page) + _ids(everything)
        assert "episode" not in _ids(page)
        assert all(hit["theme"] != "orientation-map" for hit in page["hits"] + everything["hits"])


async def test_project_and_tag_narrow_both_searches(mcp, seeded) -> None:
    for tool, query in (("search_context", {"text": "tray checkmark"}),
                        ("grep_context", {"pattern": "checkmark"})):
        assert _ids(await _call(mcp, tool, **query, project="munnin-deploy")) == [
            seeded["other_project"]
        ]
        assert _ids(await _call(mcp, tool, **query, tag="anti-rollback")) == [seeded["shared"]]
        missing = await _call(mcp, tool, **query, project="no-such-project")
        assert missing == {"total": 0, "hits": []}


async def test_a_hyphenated_word_is_found_with_or_without_its_hyphen(mcp, seeded) -> None:
    for text in ("anti-rollback", "anti rollback"):
        assert _ids(await _call(mcp, "search_context", text=text)) == [seeded["shared"]]


async def test_the_limit_caps_hits_and_the_total_counts_them_all(mcp, seeded) -> None:
    for tool, query in (("search_context", {"text": "checkmark"}),
                        ("grep_context", {"pattern": "checkmark"})):
        page = await _call(mcp, tool, **query, agent="meta", limit=1)
        assert len(page["hits"]) == 1 and page["total"] == 3


async def test_grep_names_where_it_matched_newest_first(mcp, seeded) -> None:
    page = await _call(mcp, "grep_context", pattern="^the tray icon", agent="meta")
    assert _ids(page) == [seeded["shared"]]
    assert page["hits"][0]["matched_in"] == "text"
    assert page["hits"][0]["line"] == "The tray icon shows a stale checkmark."
    assert "snippet" not in page["hits"][0]
    themed = await _call(mcp, "grep_context", pattern="tray-icon$")
    assert themed["hits"][0]["matched_in"] == "theme"
    newest = await _call(mcp, "grep_context", pattern="checkmark", agent="meta")
    assert _ids(newest) == [seeded["meta_own"], seeded["shared"], seeded["other_project"]]
    assert (await _call(mcp, "grep_context", pattern="THE TRAY", case_sensitive=True))["total"] == 0
    assert (await _call(mcp, "grep_context", pattern="THE TRAY"))["total"] == 2


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        ("grep_context", {"pattern": "tray("}, "parentheses"),
        ("grep_context", {"pattern": "x" * 501}, "at most 500"),
        ("grep_context", {"pattern": ""}, "empty"),
        ("search_context", {"text": "x" * 1001}, "at most 1000"),
        ("search_context", {"text": "tray", "limit": 0}, "1 to 100"),
        ("grep_context", {"pattern": "tray", "limit": 101}, "1 to 100"),
    ],
)
async def test_bad_input_is_a_clear_tool_error(mcp, seeded, tool, arguments, message) -> None:
    with pytest.raises(ToolError, match=message) as refusal:
        await _call(mcp, tool, **arguments)
    if "pattern" in arguments and arguments["pattern"]:
        assert arguments["pattern"] not in str(refusal.value)


async def test_a_slow_pattern_is_stopped_with_its_own_message(mcp, url, seeded) -> None:
    alvi = RecordProjectRepository(user_id="alvi", db_url=url)
    _note(alvi, title="long", full_content="ab" * 500 + "c")
    with pytest.raises(ToolError, match="longer than 3 seconds") as refusal:
        await _call(mcp, "grep_context", pattern=SLOW_PATTERN)
    assert SLOW_PATTERN not in str(refusal.value)
