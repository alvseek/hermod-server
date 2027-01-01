"""Read the coding awakening's payload and the coding permanent layer.

The awakening assembles what a coding session needs before it starts (ADR-029). The permanent
layer projects just the active coding conclusions for a client's always-on instructions.

Two of its parts are Munnin's records — the episodes and the coding lane — and two are this
server's — the project context and the orientation map. Nothing here writes anything, which is
what keeps the reach narrow: this service filters and returns.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Sequence
from typing import Literal

from hermod.business_services.episode_page import (
    DEFAULT_MAX_BODY_BYTES,
    EpisodePage,
    page_body,
)
from hermod.data_entities.awakening import CodingPattern, Episode, EpisodeIndexEntry
from hermod.data_entities.project_context import ContextEntry, OrientationMap
from hermod.data_repositories.project_repository import ProjectRepository

#: How many timestamp groups one project's episode body carries in the awakening. The same
#: bounded starting context Munnin's chat awakening uses: enough to pick up where the last
#: session stopped, with a cursor when the record holds more.
AWAKEN_BLOCK_LIMIT = 3

# Match Munnin's permanent layer: the capsule runs from the template marker to the end.
_FINAL_CONCLUSION = re.compile(r"\*\*Final Conclusion\*\*:\s*(.*)\Z", re.DOTALL)
_NONE_DECLARED = "none declared"
# The short name a rule gives itself on its own line; older rules have none.
_DISPLAY_NAME = re.compile(r"\*\*Display Name\*\*:[ \t]*([^\r\n]*)")

#: How the coding lane arrives: whole rules (the default) or one index row per rule.
CodingReasoning = Literal["bodies", "index"]


class AwakeningService:
    """Read the coding awakening and the always-on slice of its coding lane."""

    def __init__(
        self,
        repository_for: Callable[[], ProjectRepository],
        *,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    ) -> None:
        # A factory for the same reason ContextService takes one: the tenant is a property of the
        # verified token on *this* call, never of the process.
        if isinstance(max_body_bytes, bool) or not isinstance(max_body_bytes, int):
            raise ValueError("max_body_bytes must be a whole number of bytes")
        if max_body_bytes < 1:
            raise ValueError("max_body_bytes must be a positive number of bytes")
        self._repository_for = repository_for
        self._max_body_bytes = max_body_bytes

    def awaken(
        self,
        *,
        domain: str,
        projects: Sequence[str],
        reasoning: CodingReasoning = "bodies",
    ) -> dict[str, object]:
        """The payload for one coding awakening.

        ``projects`` is the resolved project plus the repositories related to it, and **the first
        element is the session's repository**. That element is the session's home, not a filter:
        every list the payload carries spans the whole set, because the set widens the recall
        rather than moving the session. A set whose first element is a related repository therefore
        names that one as the home, which is why the convention is stated here rather than left to
        be inferred.

        ``episodes`` holds at most two pages: the home project's newest live episode, then the
        newest live episode of the whole set when that is a different one, or only the set's
        newest when the home has none. The rest of the set stays in ``episode_index`` without
        bodies, because a coding session needs the open items of where it works and of where the
        latest session was filed, and a body read for every related project costs far more than
        the index that already summarises it.

        ``domain`` is not validated: it is the domain Munnin's ``awaken`` answered for a moment
        earlier, so an agent that does not exist has already failed one call, and a second check
        here would be a second opinion about a table this server does not own.

        ``reasoning`` chooses the coding lane's form. ``bodies`` returns whole rules under
        ``coding_lane``, as every existing caller expects. ``index`` returns one
        ``{uuid, name, conclusion}`` row per rule under ``coding_lane_index`` instead and omits
        ``coding_lane``, so one key never carries two shapes; a caller reads a body with
        Munnin's ``get_memory(uuid)``. With the index comes ``anchor_hash``, the hash of
        ``coding_permanent_layer()``, as Munnin sends its own: an agent compares both with the
        ones in its installed always-on file and so knows whether that copy is old.
        """
        if reasoning not in ("bodies", "index"):
            raise ValueError(f"unknown reasoning form: {reasoning}")
        ordered = list(projects)
        # An empty element is refused rather than filtered out: `projects[0]` *is* the session's
        # repository, so quietly dropping a blank would answer about a different one.
        if not ordered or any(not project for project in ordered):
            raise ValueError(
                "a coding awakening needs at least one project, and every entry must name one: "
                "the first is the session's own repository"
            )
        repo = self._repository_for()

        context: list[dict[str, object]] = []
        for project in ordered:
            # Both layers, in the order the single call used to return them: the shared one first,
            # then this agent's own. A layer is a separate op now, which is what taking the scope
            # argument off the interface costs here.
            context += [
                _context_row(entry) for entry in repo.list_shared_context(project=project)
            ]
            context += [
                _context_row(entry)
                for entry in repo.list_agent_context(project=project, agent=domain)
            ]

        maps: list[dict[str, object]] = []
        for project in ordered:
            found = repo.get_map(project=project)
            if found is not None:
                maps.append(_map_row(found))

        lane = repo.coding_lane()
        coding = (
            {
                "coding_lane_index": [_coding_index_row(pattern) for pattern in lane],
                "anchor_hash": _always_on_block(lane)["hash"],
            }
            if reasoning == "index"
            else {"coding_lane": [_pattern_row(pattern) for pattern in lane]}
        )
        return {
            # the overlay's own lane, whole or as an index: it is what makes this an awakening
            # for a coder
            **coding,
            # the set's episodes: the index to choose from, and at most two pages, which is where
            # the open items a session carries forward actually live. A page, not a body: each
            # row names its uuid and cursor so the rest is one Munnin `get_memory` away, and the
            # two-call awakening stays two calls.
            "episode_index": [
                _index_row(entry) for entry in repo.episode_index(agent=domain, projects=ordered)
            ],
            "episodes": [
                _episode_row(
                    episode,
                    page_body(
                        episode.full_content or "",
                        limit=AWAKEN_BLOCK_LIMIT,
                        max_body_bytes=self._max_body_bytes,
                    ),
                )
                for episode in _episodes_to_carry(
                    repo.newest_episode_per_project(agent=domain, projects=ordered),
                    home=ordered[0],
                )
            ],
            # this server's own: the context index for the set, and one map per project that has
            # one, both in the set's order
            "context_index": context,
            "maps": maps,
        }

    def coding_permanent_layer(self) -> dict[str, object]:
        """Project the current workspace's active coding rules into an always-on block."""
        return _always_on_block(self._repository_for().coding_lane())


# --- the row shapers ------------------------------------------------------------------
#
# One shaper per entity, so the payload's field names live in a single place and the entities
# keep their own.


def _always_on_block(lane: Sequence[CodingPattern]) -> dict[str, object]:
    """The coding rules' titles and conclusions as one block, with its date and hash."""
    parts: list[str] = []
    skipped: list[str] = []
    newest = ""
    # Preserve title order and use the persisted UUID to break ties.
    for pattern in sorted(lane, key=lambda each: (each.title or each.uuid, each.uuid)):
        title = pattern.title or pattern.uuid
        # The same derivation as the index rows, so a file line and an index line agree.
        conclusion = _final_conclusion(pattern.full_content or "")
        if not conclusion:
            skipped.append(title)
            continue
        if conclusion.casefold().startswith(_NONE_DECLARED):
            continue
        # The record id in brackets keeps the rule fetchable from the installed file alone;
        # an untitled rule already shows its id as the heading.
        heading = f"{title} ({_short_id(pattern.uuid)})" if pattern.title else title
        parts.append(f"### {heading}\n{conclusion}")
        newest = max(newest, pattern.modified_date or pattern.created_date or "")

    content = "\n\n".join(parts)
    return {
        "version": newest[:10],
        "hash": hashlib.sha256(content.encode("utf-8")).hexdigest()[:12],
        "content": content,
        "skipped": skipped,
    }


def _pattern_row(pattern: CodingPattern) -> dict[str, object]:
    return {
        "title": pattern.title,
        "tags": list(pattern.tags),
        "created_date": pattern.created_date,
        "modified_date": pattern.modified_date,
        "content": pattern.full_content,
    }


def _final_conclusion(body: str) -> str | None:
    match = _FINAL_CONCLUSION.search(body or "")
    if not match:
        return None
    return " ".join(match.group(1).split()) or None


def _display_name(body: str) -> str | None:
    match = _DISPLAY_NAME.search(body or "")
    if not match:
        return None
    return match.group(1).strip() or None


def _coding_index_row(pattern: CodingPattern) -> dict[str, object]:
    """One coding rule as an index row: its record id, a name and its conclusion.

    Hermod's own copy of Munnin's ``_reasoning_index_row``; the shared conformance vectors
    (``tests/conformance/reasoning_index_vectors.json``) are what keep the two equal. Unlike
    ``_pattern_row``, the row carries the record id, because the body is fetched by it."""
    body = pattern.full_content or ""
    conclusion = _final_conclusion(body)
    if conclusion is not None and conclusion.casefold().startswith(_NONE_DECLARED):
        conclusion = None
    return {
        "uuid": pattern.uuid,
        "name": _display_name(body) or pattern.title or pattern.uuid,
        "conclusion": conclusion,
    }


def _short_id(uuid: str) -> str:
    """The first eight hex characters of a record id, the prefix ``get_memory`` accepts."""
    return uuid.replace("-", "").lower()[:8]


def _recency(episode: Episode) -> tuple[str, str, int]:
    """Latest modification, falling back to creation, then creation and the store's row id."""
    return (
        episode.modified_date or episode.created_date or "",
        episode.created_date or "",
        episode.id or 0,
    )


def _episodes_to_carry(newest_per_project: Sequence[Episode], *, home: str) -> list[Episode]:
    """The home project's newest episode, then the set's newest when it is a different one.

    ``newest_per_project`` arrives in the set's own order, so the home's row comes first and
    wins an exact tie against another project's. Without a home episode the set's newest stands
    alone, and it keeps its own ``project`` so it never passes for the home's.
    """
    if not newest_per_project:
        return []
    home_episode = next((e for e in newest_per_project if e.project == home), None)
    set_newest = max(newest_per_project, key=_recency)
    if home_episode is None or home_episode is set_newest:
        return [set_newest]
    return [home_episode, set_newest]


def _episode_row(episode: Episode, page: EpisodePage) -> dict[str, object]:
    """One carried episode as a page, plus the uuid that makes it continuable.

    ``uuid`` is not decoration: the page's content is deliberately partial, and the only way to
    ask for the next timestamp group is Munnin's ``get_memory(uuid, cursor=…)``. A row
    without it hands a caller a body it cannot finish reading."""
    return {
        "uuid": episode.uuid,
        "project": episode.project,
        "title": episode.title,
        "created_date": episode.created_date,
        "modified_date": episode.modified_date,
        **page.fields(),
        "content": page.content,
    }


def _index_row(entry: EpisodeIndexEntry) -> dict[str, object]:
    return {
        "uuid": entry.uuid,
        "title": entry.title,
        "content_summary": entry.content_summary,
        "project": entry.project,
        "tags": list(entry.tags),
        "created_date": entry.created_date,
        "modified_date": entry.modified_date,
    }


def _context_row(entry: ContextEntry) -> dict[str, object]:
    """The index projection, never the body: a body arrives on relevance (decision 2).

    ``uuid`` is what makes the row addressable: a body is read, edited and retired by that value
    through the memory layer, so an index without it hands a caller rows it cannot act on.
    """
    return {
        "uuid": entry.uuid,
        "project": entry.project,
        "scope": entry.scope.value,
        "theme": entry.theme,
        "content_summary": entry.content_summary,
        "tags": list(entry.tags),
        "created_date": entry.created_date,
        "modified_date": entry.modified_date,
    }


def _map_row(found: OrientationMap) -> dict[str, object]:
    """The map whole, dates included: the bare ``/map-orientation`` load does an mtime check."""
    return {
        "project": found.project,
        "content_summary": found.content_summary,
        "created_date": found.created_date,
        "modified_date": found.modified_date,
        "content": found.full_content,
    }
