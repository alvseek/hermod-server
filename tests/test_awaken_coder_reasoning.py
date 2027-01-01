"""awaken_coder's ``reasoning`` choice, through a real MCP client over a doubled repository.

The default — no ``reasoning`` argument — must stay exactly what it was before the choice
existed, because ``/awaken-coder`` without a flag and every Einherjar worker rely on it. The
snapshot below was recorded through this same client on the commit before the change.
``index`` swaps ``coding_lane`` for ``coding_lane_index`` rows that carry the record id.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastmcp import Client, FastMCP

from hermod.api_mcp.server import build_mcp
from hermod.business_services.awakening_service import AwakeningService
from hermod.business_services.context_service import ContextService
from hermod.content.loader import ContentLoader, ContentSource
from hermod.data_entities.awakening import CodingPattern, Episode, EpisodeIndexEntry
from hermod.data_entities.project_context import ContextEntry, ContextScope, OrientationMap
from hermod.data_repositories.project_repository import ProjectRepository

#: Recorded from ``hermod-server`` 9c5eed3 over ``_repository()`` below.
DEFAULT_SNAPSHOT = Path(__file__).with_name("awaken_coder_default_snapshot.json")

CALL = {"domain": "meta", "projects": ["home", "related"]}


def _repository() -> Mock:
    repo = Mock(spec=ProjectRepository)
    repo.coding_lane.return_value = [
        CodingPattern(
            uuid="356ef5de-13d7-44ec-99c0-95919b86c5d8",
            title="**DRY** ⭐ PATTERN ⭐",
            full_content="**Rule**: Extract repeated logic.\n"
            "**Final Conclusion**: Extract logic repeated three times.",
            tags=["dry"],
            created_date="2026-01-01",
            modified_date="2026-02-01",
        ),
        CodingPattern(
            uuid="3f7a1c852d644e0b9a37c81f5b2e94d6",
            title="A COMPONENT MUST NOT REASON ABOUT ITS CONTAINER",
            full_content="**Display Name**: Container Boundary\r\n"
            "**Final Conclusion**: A component receives facts about its container.\r\n",
            created_date="2026-01-02",
        ),
        CodingPattern(uuid="draft-rule", title=None, full_content="No capsule yet."),
    ]
    repo.episode_index.return_value = [
        EpisodeIndexEntry(
            uuid="ep-home", title="home-episode", project="home",
            content_summary="last session", created_date="2026-12-01",
        )
    ]
    repo.newest_episode_per_project.return_value = [
        Episode(
            uuid="ep-home", title="home-episode", project="home",
            full_content="### 2026-12-01 10.00 UTC - one\nbody", created_date="2026-12-01",
        )
    ]
    repo.list_shared_context.side_effect = lambda project: [
        ContextEntry(
            project=project, scope=ContextScope.shared, theme=f"{project}-theme",
            full_content="body", uuid=f"ctx-{project}", content_summary="summary",
        )
    ]
    repo.list_agent_context.return_value = []
    repo.get_map.side_effect = lambda project: (
        OrientationMap(project="home", full_content="# map", content_summary="map")
        if project == "home"
        else None
    )
    return repo


def _mcp(repo: Mock) -> FastMCP:
    return build_mcp(
        ContentLoader([]), ContextService(lambda: repo), AwakeningService(lambda: repo)
    )


async def _call(arguments: dict) -> dict:
    async with Client(_mcp(_repository())) as client:
        return (await client.call_tool("awaken_coder", arguments)).data


async def test_the_default_payload_is_the_recorded_snapshot() -> None:
    snapshot = json.loads(DEFAULT_SNAPSHOT.read_text(encoding="utf-8"))
    assert await _call(CALL) == snapshot
    assert await _call({**CALL, "reasoning": "bodies"}) == snapshot


async def test_index_replaces_the_coding_lane_with_addressable_rows() -> None:
    payload = await _call({**CALL, "reasoning": "index"})

    assert "coding_lane" not in payload
    assert payload["coding_lane_index"] == [
        {"uuid": "356ef5de-13d7-44ec-99c0-95919b86c5d8", "name": "**DRY** ⭐ PATTERN ⭐",
         "conclusion": "Extract logic repeated three times."},
        {"uuid": "3f7a1c852d644e0b9a37c81f5b2e94d6", "name": "Container Boundary",
         "conclusion": "A component receives facts about its container."},
        {"uuid": "draft-rule", "name": "draft-rule", "conclusion": None},
    ]


async def test_index_leaves_every_other_section_as_the_default_has_it() -> None:
    default = await _call(CALL)
    index = await _call({**CALL, "reasoning": "index"})
    del default["coding_lane"], index["coding_lane_index"], index["anchor_hash"]
    assert index == default


async def test_index_carries_the_hash_of_the_always_on_block() -> None:
    repo = _repository()
    service = AwakeningService(lambda: repo)
    before = service.coding_permanent_layer()["hash"]
    assert service.awaken(**CALL, reasoning="index")["anchor_hash"] == before
    assert (await _call({**CALL, "reasoning": "index"}))["anchor_hash"] == before

    repo.coding_lane.return_value = repo.coding_lane.return_value[:1]
    after = service.awaken(**CALL, reasoning="index")["anchor_hash"]
    assert after == service.coding_permanent_layer()["hash"] != before


async def test_an_unknown_reasoning_form_is_refused() -> None:
    with pytest.raises(Exception):
        await _call({**CALL, "reasoning": "summaries"})


def test_the_service_refuses_an_unknown_form_before_reading() -> None:
    repo = _repository()
    with pytest.raises(ValueError, match="unknown reasoning form"):
        AwakeningService(lambda: repo).awaken(
            domain="meta", projects=["home"], reasoning="summaries"  # type: ignore[arg-type]
        )
    repo.coding_lane.assert_not_called()


def _episodes_for(*rows: Episode, projects: list[str]) -> list[str]:
    repo = _repository()
    repo.newest_episode_per_project.return_value = list(rows)
    payload = AwakeningService(lambda: repo).awaken(domain="meta", projects=projects)
    return [row["uuid"] for row in payload["episodes"]]


def _ep(uuid: str, project: str, *, created: str, modified: str | None = None, row_id: int = 0):
    return Episode(
        uuid=uuid, title=uuid, project=project, full_content="body", created_date=created,
        modified_date=modified, id=row_id,
    )


def test_a_row_without_a_modified_date_is_dated_by_its_creation() -> None:
    home = _ep("home", "home", created="2026-12-01", modified=None)
    related = _ep("related", "related", created="2026-11-01", modified="2026-12-02")
    assert _episodes_for(home, related, projects=["home", "related"]) == ["home", "related"]
    older = _ep("related", "related", created="2026-11-01", modified="2026-11-30")
    assert _episodes_for(home, older, projects=["home", "related"]) == ["home"]


def test_the_creation_date_then_the_row_id_break_a_tie_and_the_home_wins_an_exact_one() -> None:
    home = _ep("home", "home", created="2026-12-01", modified="2026-12-05", row_id=1)
    later_created = _ep("later", "related", created="2026-12-02", modified="2026-12-05", row_id=1)
    assert _episodes_for(home, later_created, projects=["home", "related"]) == ["home", "later"]
    higher_id = _ep("higher", "related", created="2026-12-01", modified="2026-12-05", row_id=2)
    assert _episodes_for(home, higher_id, projects=["home", "related"]) == ["home", "higher"]
    identical = _ep("same", "related", created="2026-12-01", modified="2026-12-05", row_id=1)
    assert _episodes_for(home, identical, projects=["home", "related"]) == ["home"]


def test_without_a_home_episode_the_newest_related_one_is_the_only_row() -> None:
    older = _ep("older", "a", created="2026-12-01")
    newer = _ep("newer", "b", created="2026-12-03")
    assert _episodes_for(older, newer, projects=["home", "a", "b"]) == ["newer"]
    assert _episodes_for(projects=["home", "a", "b"]) == []


async def test_the_tool_declares_the_choice() -> None:
    async with Client(_mcp(_repository())) as client:
        tool = next(t for t in await client.list_tools() if t.name == "awaken_coder")
    schema = tool.input_schema["properties"]["reasoning"]
    assert schema["default"] == "bodies"
    assert set(schema["enum"]) == {"bodies", "index"}
    assert "get_memory" in schema["description"]
    assert tool.input_schema["required"] == ["domain", "projects"]


async def test_the_tool_describes_the_two_episode_pages() -> None:
    async with Client(_mcp(_repository())) as client:
        tool = next(t for t in await client.list_tools() if t.name == "awaken_coder")
    assert "at most two" in tool.description
    assert "the newest live episode of the whole set when that is a different episode" in (
        " ".join(tool.description.split())
    )


# --- the served procedure asks for the index unless told to load whole rules ---

CONTENT = Path(__file__).resolve().parents[1] / "agent-memory-project"


def _served(name: str, argument: str | None = None) -> str:
    loader = ContentLoader([ContentSource(name="project", root=CONTENT)])
    return loader.get_prompt(name, argument).replace("\r\n", "\n")


def test_awaken_coder_asks_both_calls_for_the_index_by_default() -> None:
    text = _served("awaken-coder", "software-architect")
    assert "`software-architect`" in text
    two_calls = (
        'the two calls are `awaken(domain, mode="fresh", reasoning="index")` and '
        '`awaken_coder(domain, projects, reasoning="index")`'
    )
    assert two_calls in text
    assert "only Hermod’s call takes `reasoning=\"index\"`" in text
    for key in ("coding_lane_index", "shared.reasoning_index", "reasoning_index"):
        assert key in text
    assert "Read `coding_lane_index` from the awakening response" in text
    assert "The first time a rule applies in this session" in text
    assert "get_memory(uuid)" in text and "do not fetch the same body twice" in text
    assert "**Reasoning:** Say whether the rules loaded whole or as an index." in text


def test_awaken_coder_loads_whole_rules_only_with_the_bodies_flag() -> None:
    text = _served("awaken-coder", "software-architect --bodies")
    assert "`software-architect --bodies`" in text
    assert "`--bodies` — load every reasoning rule whole." in text
    assert "with `--bodies`, leave `reasoning` out of both and every rule arrives whole" in text
    assert "With `--bodies`, read `coding_lane`, `shared.reasoning` and `reasoning` instead" in text


def test_awaken_coder_reports_an_old_anchor_and_leaves_renewing_it_to_the_user() -> None:
    text = _served("awaken-coder", "software-architect")
    assert "first hash with Munnin’s `shared.anchor_hash`" in text
    assert "second with Hermod’s `anchor_hash`" in text
    assert "`/anchor-coding-memory` renews it. Don’t run it yourself." in text


def test_an_empty_coding_lane_still_loads_munnins_index() -> None:
    # The coding step is the only place the index instruction lives, so an empty lane must
    # not skip it: a workspace with no coding rules would lose every core rule's fetch.
    text = _served("awaken-coder", "software-architect")
    assert "If the coding lane is empty, skip this step" not in text
    assert (
        "An empty coding lane leaves only the coding rows out: still read Munnin’s two "
        "lanes and follow them as above."
    ) in text


def test_the_index_flag_of_the_trial_is_still_accepted() -> None:
    text = _served("awaken-coder", "software-architect --index")
    assert "`software-architect --index`" in text
    assert "`--index` is still accepted and asks for that same default." in text


def test_update_coding_reasoning_replaces_the_add_only_procedure() -> None:
    loader = ContentLoader([ContentSource(name="project", root=CONTENT)])
    assert "update-coding-reasoning" in loader.list_prompts()
    assert "add-coding-reasoning" not in loader.list_prompts()


def test_update_coding_reasoning_compares_before_it_writes() -> None:
    text = _served("update-coding-reasoning")
    read = text.split("### § read-coding-lane\n", 1)[1].split("\n### ", 1)[0]
    assert 'list_memories(record_type="coding_reasoning")' in read
    assert 'record_type="reasoning"' in read and "For comparison only" in read
    for outcome in ("**Merge**", "**Skip**", "**Refine**", "**Add**"):
        assert outcome in text
    assert "report it for `/update-reasoning` instead of editing it here" in text
    assert "obtain explicit agreement before adding, editing or archiving" in text


def test_a_new_coding_rule_cites_its_own_record_id() -> None:
    save = _served("update-coding-reasoning").split("### § save\n", 1)[1]
    assert 'uuid="<new UUID>"' in save
    assert "the UUID the body cites is the record's own id" in save
    assert "any 8-4-4-4-12 will do" not in save


def test_refine_and_merge_are_guarded_and_every_write_names_the_re_anchor() -> None:
    save = _served("update-coding-reasoning").split("### § save\n", 1)[1]
    assert "include_edit_context=true" in save and "expected_revision" in save
    assert "archive_memory(uuid)" in save and "Never delete it." in save
    assert save.count("is behind the store") == 1
    assert "After any of the three writes" in save
    assert "`/anchor-coding-memory` refreshes it. Do not run it." in save
