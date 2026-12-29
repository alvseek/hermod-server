"""`ProjectRepository` over the shared project view of Valaskjalf's records.

The store is not Hermod's. The Memory package holds the SQL, and this class turns its records
into Hermod's own entities and errors. A **shared** entry, a **private** entry and the
orientation map are all `knowledge` records that carry a `project` (ADR-027). What that asks of a
caller:

- **A tenant on every call.** The repository is constructed with the authorized workspace, or the
  importer's explicit target, and is never process-wide.
- **An agent for the private layer.** Without one, a private listing would answer with every
  agent's rows at once.
- **`title` is the theme, and a name only.** Two entries may carry one theme. Every op that acts
  on one entry takes its `uuid`.

PostgreSQL only: the deployed store is the only one Hermod reads. It never runs a migration.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager

import psycopg
from valaskjalf_memory.entities import (
    EpisodeMetadata,
    GrepHit,
    MemoryRecord,
    RecordType,
    SearchHit,
    SharedRecord,
)
from valaskjalf_memory.errors import MissingAgent
from valaskjalf_memory.opening import Storage
from valaskjalf_memory.postgres_project import MAP_TITLE, PostgresProjectView
from valaskjalf_memory.rows import COL, SHARED_COL
from valaskjalf_memory.search import Filters
from valaskjalf_workspace_access import PostgresWorkspaceAccess

from hermod.data_entities.awakening import CodingPattern, Episode, EpisodeIndexEntry
from hermod.data_entities.project_context import (
    ContextEntry,
    ContextHit,
    ContextPage,
    ContextScope,
    OrientationMap,
)

__all__ = [
    "CODING_REASONING_TYPE",
    "EPISODE_TYPE",
    "MAP_TITLE",
    "RECORD_TYPE",
    "MissingAgentError",
    "RecordProjectRepository",
]

#: The types of the records this server reads: project context and maps, episodes, coding rules.
RECORD_TYPE = RecordType.knowledge.value
EPISODE_TYPE = RecordType.episode.value
CODING_REASONING_TYPE = RecordType.coding_reasoning.value

#: The columns an insert names. The tests check their copy of the schema against these.
_SHARED_INSERT = SHARED_COL[1:]
_MEMORY_INSERT = COL[1:]


class MissingAgentError(ValueError):
    """A private write named an agent this account has no row for.

    A ``ValueError`` like the duplicate refusal, because both are caller mistakes and both surface
    the same way through the served tools — but a *distinct* type, because the two mean opposite
    things to a caller that counts outcomes: one says "already there", the other says "not written".
    The importer relies on that difference, and collapsing them made a missing agent read as an
    entry that was already present.
    """


@contextmanager
def _missing_agent() -> Iterator[None]:
    """Report the package's refusal as this server's own error type."""
    try:
        yield
    except MissingAgent as exc:
        raise MissingAgentError(
            f"no agent {exc.agent_id!r} exists for this account, so it cannot own an agent-scoped "
            "context entry yet. Create the agent in the memory store first."
        ) from exc


class RecordProjectRepository:
    """Implements ``ProjectRepository`` (structural) over the shared project view."""

    def __init__(self, *, user_id: str, db_url: str) -> None:
        self._view = PostgresProjectView(db_url, user_id=user_id)

    @classmethod
    def for_caller(cls, *, home_user_id: str, db_url: str) -> RecordProjectRepository:
        """Open a request-scoped repository only after checking the current grant."""
        storage = Storage(
            lambda user_id: cls(user_id=user_id, db_url=db_url), PostgresWorkspaceAccess(db_url)
        )
        return storage.for_caller(home_user_id)

    def _conn(self) -> AbstractContextManager[psycopg.Connection]:
        """The view's own connection, for tests that seed or inspect rows directly."""
        return self._view._conn()  # noqa: SLF001

    def _require_agent(self, agent: str | None) -> str:
        if not agent:
            raise ValueError(
                "the agent layer is agent-scoped: pass agent=<domain>, or use "
                "list_shared_context for the cross-agent layer"
            )
        return agent

    # --- project context -----------------------------------------------------------

    def list_shared_context(self, *, project: str) -> Sequence[ContextEntry]:
        """The project's live shared entries, in theme order."""
        return [_to_entry(note) for note in self._view.list_shared_notes(project=project)]

    def list_agent_context(self, *, project: str, agent: str) -> Sequence[ContextEntry]:
        """The project's live entries for one agent, in theme order."""
        notes = self._view.list_agent_notes(project=project, agent_id=self._require_agent(agent))
        return [_to_entry(note) for note in notes]

    def create_shared_context_entry(self, entry: ContextEntry) -> ContextEntry:
        """Insert a shared entry, assigning its uuid. A second row on one theme is allowed."""
        return self._create(entry, agent=None)

    def create_agent_context_entry(self, entry: ContextEntry, *, agent: str) -> ContextEntry:
        """Insert one agent's entry, assigning its uuid.

        The token names the person rather than the agent, so the caller has to name the owner.
        """
        return self._create(entry, agent=self._require_agent(agent))

    def _create(self, entry: ContextEntry, *, agent: str | None) -> ContextEntry:
        with _missing_agent():
            return _to_entry(
                self._view.create_note(
                    project=entry.project,
                    title=entry.theme,
                    full_content=entry.full_content,
                    agent_id=agent,
                    content_summary=entry.content_summary,
                    tags=entry.tags or [],
                    created_date=entry.created_date,
                    modified_date=entry.modified_date,
                )
            )

    def search_context(
        self,
        text: str,
        *,
        project: str | None,
        agent: str | None,
        tag: str | None,
        limit: int,
    ) -> ContextPage:
        """Word search over the live entries the view lets this caller see, best match first."""
        page = self._view.find(text, filters=_filters(project, agent, tag), limit=limit)
        return ContextPage(total=page.total, hits=[_to_hit(hit) for hit in page.hits])

    def grep_context(
        self,
        pattern: str,
        *,
        case_sensitive: bool,
        project: str | None,
        agent: str | None,
        tag: str | None,
        limit: int,
    ) -> ContextPage:
        """Regex search over the same entries, newest change first."""
        page = self._view.grep(
            pattern,
            case_sensitive=case_sensitive,
            filters=_filters(project, agent, tag),
            limit=limit,
        )
        return ContextPage(total=page.total, hits=[_to_hit(hit) for hit in page.hits])

    def promote_context_entry(self, *, uuid: str) -> ContextEntry:
        """Move one entry from the agent layer into the shared one, keeping its uuid."""
        return _to_entry(self._view.promote_note(uuid))

    def demote_context_entry(self, *, uuid: str, agent: str) -> ContextEntry:
        """Move one entry from the shared layer into one agent's, keeping its uuid."""
        with _missing_agent():
            return _to_entry(self._view.demote_note(uuid, agent_id=self._require_agent(agent)))

    # --- the orientation map ------------------------------------------------------

    def get_map(self, *, project: str) -> OrientationMap | None:
        """The project's map, whole, or ``None``."""
        found = self._view.get_map(project=project)
        return _to_map(found) if found else None

    def create_map(self, orientation_map: OrientationMap) -> OrientationMap:
        """Insert the project's map. Refuses a second one with ``ValueError``."""
        return _to_map(
            self._view.create_map(
                project=orientation_map.project,
                full_content=orientation_map.full_content,
                content_summary=orientation_map.content_summary,
                created_date=orientation_map.created_date,
                modified_date=orientation_map.modified_date,
            )
        )

    def update_map(self, orientation_map: OrientationMap) -> OrientationMap:
        """Rewrite the project's map. ``LookupError`` when there is none: this never creates."""
        return _to_map(
            self._view.update_map(
                project=orientation_map.project,
                full_content=orientation_map.full_content,
                content_summary=orientation_map.content_summary,
            )
        )

    # --- the memory rows the coding awakening reads --------------------------------

    def newest_episode_per_project(
        self, *, agent: str, projects: Sequence[str]
    ) -> Sequence[Episode]:
        """One newest live episode per project, in the set's own order. A project without one is
        absent, so a caller can tell "no episode" from "an episode with no body"."""
        found = self._view.newest_episode_per_project(agent_id=agent, projects=projects)
        return [_to_episode(record) for record in found]

    def coding_lane(self) -> Sequence[CodingPattern]:
        """The whole lane, in title order. It is shared, so no agent is asked for."""
        return [_to_pattern(record) for record in self._view.coding_rules()]

    def episode_index(
        self, *, agent: str, projects: Sequence[str]
    ) -> Sequence[EpisodeIndexEntry]:
        """Every live episode of the set, newest first, without bodies."""
        found = self._view.episode_index(agent_id=agent, projects=projects)
        return [_to_index_entry(record) for record in found]


def _to_entry(record: SharedRecord) -> ContextEntry:
    """One entry. A record an agent owns is private, and any other is shared."""
    return ContextEntry(
        uuid=record.uuid,
        id=record.id,
        project=record.project,
        scope=ContextScope.agent if isinstance(record, MemoryRecord) else ContextScope.shared,
        theme=record.title,
        content_summary=record.content_summary,
        tags=record.tags,
        created_date=record.created_date,
        modified_date=record.modified_date,
        deleted_date=record.deleted_date,
        full_content=record.full_content,
    )


def _filters(project: str | None, agent: str | None, tag: str | None) -> Filters:
    """The caller's narrowing. An empty agent names none, as a listing would refuse it; the view
    adds the boundary itself (live notes, no maps, this account)."""
    return Filters(agent_id=agent or None, project=project, tag=tag)


#: A regex hit names the package's field; Hermod calls the title a theme, as its listings do.
_FIELD = {"title": "theme"}


def _to_hit(hit: SearchHit | GrepHit) -> ContextHit:
    """One hit labelled the way a listing labels an entry: an owner means the agent layer."""
    found = ContextHit(
        uuid=hit.uuid,
        project=hit.project,
        scope=ContextScope.shared if hit.agent_id is None else ContextScope.agent,
        theme=hit.title,
        content_summary=hit.content_summary,
        tags=hit.tags,
        created_date=hit.created_date,
        modified_date=hit.modified_date,
    )
    if isinstance(hit, GrepHit):
        found.matched_in = _FIELD.get(hit.matched_in, hit.matched_in)
        found.line = hit.line
    else:
        found.snippet = hit.snippet
    return found


def _to_map(record: SharedRecord) -> OrientationMap:
    return OrientationMap(
        id=record.id,
        project=record.project,
        content_summary=record.content_summary,
        created_date=record.created_date,
        modified_date=record.modified_date,
        full_content=record.full_content,
    )


def _to_episode(record: MemoryRecord) -> Episode:
    return Episode(
        id=record.id,
        uuid=record.uuid,
        agent=record.agent_id,
        project=record.project,
        title=record.title,
        tags=record.tags,
        created_date=record.created_date,
        modified_date=record.modified_date,
        full_content=record.full_content,
    )


def _to_pattern(record: SharedRecord) -> CodingPattern:
    return CodingPattern(
        id=record.id,
        uuid=record.uuid,
        title=record.title,
        tags=record.tags,
        created_date=record.created_date,
        modified_date=record.modified_date,
        full_content=record.full_content,
    )


def _to_index_entry(record: EpisodeMetadata) -> EpisodeIndexEntry:
    return EpisodeIndexEntry(
        uuid=record.uuid,
        title=record.title,
        content_summary=record.content_summary,
        project=record.project,
        tags=record.tags,
        created_date=record.created_date,
        modified_date=record.modified_date,
    )
