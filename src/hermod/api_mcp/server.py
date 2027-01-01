"""FastMCP adapter — the agent-facing MCP face (streamable-HTTP transport).

Hermod serves the coding overlay's procedures as MCP **Prompts** and its templates as
**Resources** — and both again as tools (``read_procedure`` / ``read_resource``), because a
Prompt is user-invoked and a Resource client-attached, while a tool is the one primitive the
protocol lets the agent itself call. A served procedure that says "execute ``/map-orientation``"
is addressed to an agent with no picker to run it from, and ``read_procedure("map-orientation")``
is what that instruction resolves to here.

**The data tools are the store's ops.** The project store arrived in Phase 4, so this face also
registers one tool per ``db.md`` op — the context entries and the orientation map a served
procedure reads and writes. Those tools write, which is why an issuer-configured server carries a
token in front of this face: the guard is applied by the transport (``auth`` reaches ``FastMCP``),
so it covers every tool and every prompt at once rather than each one opting in.

A stranger who connects meets this surface cold, so the server says what it is: ``INSTRUCTIONS``
goes out in the ``initialize`` result (clients inject it into the system prompt), ``help`` returns
the same text for clients that show no instructions, and every tool carries a title and the
read-only hint a client shows before it lets a tool run.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Annotated, Any

from fastmcp import FastMCP
from fastmcp.server.auth import AuthProvider
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from pydantic import Field
from valaskjalf_memory.search import DEFAULT_LIMIT, MAX_LIMIT

from hermod.api_mcp.content_prompts import ContentPromptProvider
from hermod.business_services.awakening_service import AwakeningService, CodingReasoning
from hermod.business_services.context_service import ContextService
from hermod.content.loader import ContentLoader
from hermod.data_entities.project_context import ContextEntry, ContextPage
from hermod.logger.privacy import describe

_log = logging.getLogger("hermod.mcp")

#: What a client is told at ``initialize``. claude.ai and Claude Code inject it into the system
#: prompt, so it is re-sent on every call of every session — which is why it is six sentences and
#: not a manual: enough to act on with no other reading, and nothing the tool list already says.
#: ``help`` returns the same text for clients that ignore it.
INSTRUCTIONS = (
    "Hermod serves the coding overlay: the procedures for working in a repository — the "
    "coding awakening, project context, the orientation map, the session wrap-up, and "
    "push/pull.\n"
    'Start with read_procedure("awaken-coder") and follow it; help() lists everything served.\n'
    "Project context and the orientation map are the memory store's records, scoped by project; "
    "the store tools create, list and search them.\n"
    "A context entry is one of Munnin's records, so reading or editing one goes through Munnin's "
    "own ops, by the uuid a listing returned; agent memory is Munnin's too: a coding client "
    "connects both.\n"
    "Procedures come from read_procedure(name), never from slash commands.\n"
    "Templates are downloaded, not retyped: a procedure that says to take "
    "`[path-to-agent-memory-<repo>]/<dir>/<stem>.md` means `GET /content/<stem>`, which returns "
    "the file's bytes."
)

# Clients read these before letting a tool run. Every tool on this face is read-only, so none of
# them needs a confirmation prompt, and ``openWorldHint`` is false throughout: nothing here
# reaches past the overlay checkout.
_READ = {"readOnlyHint": True, "openWorldHint": False}
# The store tools write project memory, so they say so. Still no open world: the store is one local
# file and nothing here reaches past it.
_WRITE = {"readOnlyHint": False, "openWorldHint": False}

# Describe repeated semantics once without changing input validation or defaults.
ProjectName = Annotated[
    str,
    Field(
        description="Exact project identity, normally the repository's remote basename "
        "without .git. Use the same name for its entries and map, not a filesystem path."
    ),
]
AgentDomain = Annotated[
    str,
    Field(
        description="Existing agent's kebab-case domain, e.g. software-architect, not a display "
        "name. Discover domains with Munnin list_agents; the login does not identify an agent."
    ),
]
EntryRef = Annotated[
    str,
    Field(
        description="Full context-entry UUID from a Hermod listing/create response. "
        "Not a theme or project name; short UUID prefixes are not resolved by this tool."
    ),
]
EntryTheme = Annotated[
    str,
    Field(
        description="Display name identifying this entry's topic. Not a unique key: duplicate "
        "themes are allowed, so list existing entries before creating another. "
        "Do not use orientation-map, which is reserved for the map tools."
    ),
]
EntryContent = Annotated[
    str,
    Field(
        description="Filled-in project-context body, without the Markdown file header "
        "or template version. Maximum 1000 lines; split larger topics."
    ),
]
EntryStamp = Annotated[
    str,
    Field(
        description="Current template_version from read_resource('project-context-template'). "
        "Required write gate; pass separately rather than storing it in content."
    ),
]
EntrySummary = Annotated[
    str,
    Field(
        description="Required nonblank one-line description shown in listings. "
        "Supply it as a record field, not as YAML in the body."
    ),
]
EntryTags = Annotated[
    list[str] | None,
    Field(description="Tag strings to store on the new entry; omit/null for an empty list."),
]
SearchProject = Annotated[
    str | None, Field(description="Exact project name; omit/null to search every project.")
]
SearchAgent = Annotated[
    str | None,
    Field(description="Agent domain whose own entries are searched too; omit/null for shared."),
]
SearchTag = Annotated[str | None, Field(description="One tag, matched exactly; omit/null for any.")]
SearchLimit = Annotated[
    int, Field(description=f"Most hits returned, 1 to {MAX_LIMIT}; total counts every match.")
]
MapContent = Annotated[
    str,
    Field(
        description="Complete orientation-map document, including frontmatter and excluding "
        "the template_version stamp. A whole document, not a patch or append."
    ),
]
MapStamp = Annotated[
    str,
    Field(
        description="Current template_version from read_resource('orientation-map-template'). "
        "Required for create and update; the stamp is not stored."
    ),
]


class _FailureLog(Middleware):
    """Say which tool failed, on which fields and with what kind of error, but never the values.

    FastMCP writes its own line with the rejected arguments in it; ``logger.privacy`` withholds
    that text, and this line takes its place."""

    async def on_call_tool(self, context: MiddlewareContext[Any], call_next: CallNext) -> Any:
        try:
            return await call_next(context)
        except Exception as exc:
            _log.warning("tool %r failed: %s", context.message.name, describe(exc))
            raise


def _procedure_rows(content: ContentLoader) -> list[dict[str, str]]:
    """Name, title and one-line purpose of every served procedure — the menu ``help`` and
    ``list_procedures`` both show, empty when no overlay content is available."""
    if not content.available():
        return []
    rows = []
    for name in content.list_prompts():
        title, description, _argument = content.prompt_info(name)
        rows.append({"name": name, "title": title, "description": description})
    return rows


def build_mcp(
    content: ContentLoader,
    service: ContextService,
    awakening: AwakeningService,
    auth: AuthProvider | None = None,
) -> FastMCP:
    """The MCP face: the overlay's content, and the project store behind it.

    ``auth=None`` leaves the face open, which is the laptop shape: it is reached exactly when no
    issuer is configured, and then only under a loopback bind. Passing a provider hands it to the
    transport, so the guard covers the whole face — prompts, resources and tools — with no
    per-handler wiring.
    """
    mcp: FastMCP = FastMCP(
        "hermod", instructions=INSTRUCTIONS, auth=auth, middleware=[_FailureLog()]
    )

    @mcp.tool(title="Liveness check", annotations=_READ)
    def ping() -> str:
        """Check that the MCP handler responds; returns the string 'pong'.

        Takes no parameters and changes nothing. Does not verify database connectivity,
        template availability or completeness of project memory.
        """
        return "pong"

    # Registered whether or not content is available: it is the fallback for a client that never
    # shows ``instructions``, so it has to exist in every configuration.
    @mcp.tool(name="help", title="What Hermod is and where to start", annotations=_READ)
    def help_() -> dict[str, Any]:
        """Start here to understand Hermod and choose a repository-work procedure.

        Takes no parameters. Returns initialize instructions and the served procedure menu
        (name/title/description). With no available content the menu is empty. Read-only:
        fetching guidance does not awaken an agent, modify a repository or write project memory.
        Munnin supplies memory-body reads/edits; Hermod supplies project discovery and creation.
        """
        return {"instructions": INSTRUCTIONS, "procedures": _procedure_rows(content)}

    _register_content(mcp, content)
    _register_store(mcp, service)
    _register_awakening(mcp, awakening)
    return mcp


def _register_awakening(mcp: FastMCP, awakening: AwakeningService) -> None:
    """Register the coding awakening and the permanent layer derived from its coding lane."""

    @mcp.tool(
        name="awaken_coder",
        title="Assemble the coding half of an awakening",
        annotations=_READ,
    )
    def awaken_coder(
        domain: AgentDomain,
        projects: Annotated[
            list[str],
            Field(
                description="Nonempty repository-name list: the current repository first, "
                "then related repositories. No blank names. Order sets the session's home; "
                "all payload sections span the full set, not just the first project."
            ),
        ],
        reasoning: Annotated[
            CodingReasoning,
            Field(
                description="bodies (default) returns whole coding rules under coding_lane. "
                "index returns one {uuid, name, conclusion} row per rule under "
                "coding_lane_index instead; read a body with Munnin's get_memory(uuid). "
                "It also returns anchor_hash, the current hash of coding_permanent_layer."
            ),
        ] = "bodies",
    ) -> dict[str, Any]:
        """One call for a coding awakening: the coding lane, the project set's episode index and
        at most two episode pages, that set's project context index, and its orientation maps.

        The overlay's ``/awaken-coder`` procedure issues this call together with Munnin's
        ``awaken``; together the two are the whole awakening.

        ``projects`` is the session's own repository **first**, then the repositories related to
        it. That first element is the session's home, not a filter: every part of the payload spans
        the whole set, because the related set widens the recall rather than moving the session. A
        reordered list makes a different repository the session's home.

        ``episodes`` holds at most two rows: the home project's newest live episode, then the
        newest live episode of the whole set when that is a different episode. With no home
        episode, the set's newest is the only row. "Newest" is the latest ``modified_date``,
        falling back to ``created_date``. The other projects' episodes are in ``episode_index``
        without bodies; read one with Munnin's ``get_memory(uuid)`` when the work touches
        that repository.

        Each row of ``episodes`` is a **page**, not the whole rolling body: up to three timestamp
        groups, with ``blocks_returned``/``blocks_total`` and a ``next_cursor`` when more remains.
        Every row carries ``uuid``, because finishing the read is Munnin's
        ``get_memory(uuid, cursor=…)``
        and that is the only address it accepts. ``episode_index`` is unchanged.
        Read-only; returns coding_lane (or coding_lane_index), episode_index, episodes,
        context_index and maps.
        A project without an episode or map is absent from that section, not auto-created. Each
        episode row names its own ``project``, so a set's newest never passes for the home's.
        Follow read_procedure("awaken-coder") for repository resolution and processing.
        """
        return awakening.awaken(domain=domain, projects=projects, reasoning=reasoning)

    @mcp.tool(title="Read the coding permanent layer", annotations=_READ)
    def coding_permanent_layer() -> dict[str, Any]:
        """Read always-on coding conclusions for the selected workspace.

        Takes no parameters. Returns Markdown content, the newest included rule's date as
        version, the first 12 hex digits of its UTF-8 SHA-256 hash, and skipped rule titles.
        An empty block has an empty version and the hash of empty content. Read-only.
        """
        return awakening.coding_permanent_layer()


def _register_content(mcp: FastMCP, content: ContentLoader) -> None:
    """Register the served procedures as Prompts, the templates as Resources, and both as tools.

    All read live from the overlay checkout, so editing a procedure changes what is served with
    no re-import. The tools are the same content through a door the agent can open itself.
    """
    if not content.available():
        return

    mcp.add_provider(ContentPromptProvider(content))

    def _make_resource(resource: str) -> Callable[[], str]:
        # Zero-arg, so FastMCP registers a static resource rather than a URI template.
        def fn() -> str:
            return content.get_resource(resource)

        fn.__name__ = f"resource_{resource.replace('-', '_')}"
        return fn

    for name in content.list_resources():
        script = content.is_script(name)
        mcp.resource(
            f"resource://{'scripts' if script else 'templates'}/{name}",
            name=name,
            title=content.title_resource(name),
            description=content.describe_resource(name),
            mime_type="text/x-python" if script else "text/markdown",
            # A fill-in template is written by an agent and read by nobody else, so the audience
            # is the assistant. The priority sits near the floor because `priority` scores whether
            # a client should pull something into context unasked, and a template earns its place
            # only when deliberately fetched. Not 0.0: that is the spec's "entirely optional",
            # which a client could read as "hide" — and these belong in a picker.
            annotations={"audience": ["assistant"], "priority": 0.1},
        )(_make_resource(name))

    # --- the same content as tools: the one primitive the agent may invoke itself ---

    def _not_served(kind: str, name: str, listing: str) -> dict[str, Any]:
        # A tool's caller is an agent typing whatever a procedure told it to type, so an unknown
        # name is an answer to give rather than an error to raise. The raise is right for the
        # Prompt surface, where a client can only ask for a registered name.
        return {
            "served": False,
            "name": name,
            "note": f"no served {kind} named {name!r}; call {listing} to see what is",
        }

    @mcp.tool(title="List served procedures", annotations=_READ)
    def list_procedures() -> list[dict[str, str]]:
        """List the overlay procedures this server serves — name, title, one-line purpose.

        Takes no parameters. A procedure is the how-to an agent follows before acting. Pass
        a returned name to read_procedure. Read-only discovery; does not execute instructions,
        scan a repository or write project memory.
        """
        return _procedure_rows(content)

    @mcp.tool(title="Read a served procedure", annotations=_READ)
    def read_procedure(
        name: Annotated[
            str, Field(description="Exact served name from list_procedures, without / or .md.")
        ],
        argument: Annotated[
            str | None,
            Field(
                description="Optional text for $ARGUMENTS in the procedure's documented format "
                "(e.g. an agent domain for awaken-coder). Omit/null/empty leaves authored text."
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Read a served overlay procedure, composed for this server's storage backend.

        Use this whenever a procedure or instruction tells you to execute, invoke or run a slash
        command such as `/map-orientation`: call read_procedure("map-orientation") instead of the
        slash command and follow what it returns. `argument` fills the procedure's `$ARGUMENTS`
        slot (a domain for awaken-coder, a mode for map-orientation). A name that is not served
        returns served=false rather than an error. Success returns served=true, name and content;
        a miss includes name and a discovery note. Read-only: fetching does not perform the
        repository operations or memory writes described by the procedure.
        """
        try:
            text = content.get_prompt(name, argument)
        except KeyError:
            return _not_served("procedure", name, "list_procedures()")
        return {"served": True, "name": name, "content": text}

    @mcp.tool(title="List served resources", annotations=_READ)
    def list_resources() -> list[dict[str, str]]:
        """List the templates this server serves — name, title, one-line purpose.

        Takes no parameters. A resource is a template a procedure copies into the repository by
        path. Pass a returned name to read_resource. Lists metadata only; does not download files,
        create documents or validate a proposed write.
        """
        return [
            {
                "name": name,
                "title": content.title_resource(name),
                "description": content.describe_resource(name),
            }
            for name in content.list_resources()
        ]

    @mcp.tool(title="Read a served resource", annotations=_READ)
    def read_resource(
        name: Annotated[
            str,
            Field(
                description="Exact resource stem from list_resources, "
                "without directory, extension or resource URI."
            ),
        ],
    ) -> dict[str, Any]:
        """Read a served template verbatim.

        Use this when a served instruction points at a template by path: a reference to
        `templates/project-context-template.md` is read_resource("project-context-template"). A
        name that is not served returns served=false rather than an error. Success returns
        served=true, name and content; a miss includes a discovery note. Does not save a file.
        For template-gated writes, declare the template_version separately from the document.
        """
        try:
            text = content.get_resource(name)
        except KeyError:
            return _not_served("resource", name, "list_resources()")
        return {"served": True, "name": name, "content": text}


def _register_store(mcp: FastMCP, service: ContextService) -> None:
    """Register the project store's ops as tools.

    Discovery and creation only: a listing per layer, the two searches, a create per layer, the
    two direction ops, and the map's three. Everything addressed by a uuid that already exists is
    a tool on the memory layer (``get_memory``, the ``edit_memory_body`` family,
    ``edit_memory_metadata``, ``soft_delete_memory``), because those
    already act on these rows, so nothing here duplicates one. The three ops with no code behind
    them (``§ ensure-context-dir``, ``§ update-context-index``, ``§ check-entry-size``) get no
    tool: the backend document declares them no-ops, so there is nothing to call.

    Registered independently of ``content``: the store reaches the memory database by DSN, so its
    tools are served whether or not an overlay checkout is present.
    """

    def _entry(entry: ContextEntry) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "uuid": entry.uuid,
            "project": entry.project,
            "scope": entry.scope.value,
            "theme": entry.theme,
            "content_summary": entry.content_summary,
            "tags": entry.tags,
            "created_date": entry.created_date,
            "modified_date": entry.modified_date,
        }
        return payload

    @mcp.tool(title="List the shared project context", annotations=_READ)
    def list_shared_context(project: ProjectName) -> list[dict[str, Any]]:
        """List a project's shared context entries, the cross-agent half of its context index.

        Each row carries its `uuid`, and that uuid is how the entry is addressed from then on: a
        body comes from Munnin's `get_memory(uuid)`, is changed with its
        `edit_memory_body` family, has its summary
        and tags set with its `edit_memory_metadata`, and is retired with its
        `soft_delete_memory`. A row with
        either lifecycle flag set is retired, so it is absent here. Read-only; returns metadata
        in theme order, not bodies or the orientation map. No matches returns an empty list.
        All reads are scoped to the tenant resolved for this call.
        """
        return [_entry(entry) for entry in service.list_shared_context(project=project)]

    @mcp.tool(title="List one agent's project context", annotations=_READ)
    def list_agent_context(project: ProjectName, agent: AgentDomain) -> list[dict[str, Any]]:
        """List one agent's own context entries for a project.

        `agent` is required rather than optional, because those rows are owned: answering without
        it could only be every agent's rows at once. Each row carries its `uuid`, which is what
        Munnin's own ops address it by. Returns live metadata in theme order, not bodies,
        shared entries or the orientation map. No matches returns an empty list. Read-only
        and tenant-scoped; archived/deleted entries are excluded.
        """
        return [_entry(entry) for entry in service.list_agent_context(project=project, agent=agent)]

    def _page(page: ContextPage) -> dict[str, Any]:
        hits = []
        for hit in page.hits:
            row = {
                "uuid": hit.uuid,
                "project": hit.project,
                "scope": hit.scope.value,
                "theme": hit.theme,
                "content_summary": hit.content_summary,
                "tags": hit.tags,
                "created_date": hit.created_date,
                "modified_date": hit.modified_date,
            }
            if hit.line is not None:
                row |= {"matched_in": hit.matched_in, "line": hit.line}
            else:
                row["snippet"] = hit.snippet
            hits.append(row)
        return {"total": page.total, "hits": hits}

    @mcp.tool(title="Search project context by words", annotations=_READ)
    def search_context(
        text: Annotated[
            str, Field(description="What to find, in your own words; at most 1000 characters.")
        ],
        project: SearchProject = None,
        agent: SearchAgent = None,
        tag: SearchTag = None,
        limit: SearchLimit = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Find context entries holding any of the words, best match first.

        Shared entries; with `agent`, that agent's own too. Never maps. Returns {total, hits},
        each hit with uuid, project, scope, theme, summary, tags and a snippet. Read a body with
        Munnin's get_memory(uuid). For an exact pattern or several wordings, use grep_context.
        """
        return _page(
            service.search_context(text=text, project=project, agent=agent, tag=tag, limit=limit)
        )

    @mcp.tool(title="Search project context by regular expression", annotations=_READ)
    def grep_context(
        pattern: Annotated[
            str,
            Field(
                description="PostgreSQL regular expression, at most 500 characters; ^ and $ "
                "match at line ends."
            ),
        ],
        case_sensitive: Annotated[
            bool, Field(description="False (default) treats upper and lower case alike.")
        ] = False,
        project: SearchProject = None,
        agent: SearchAgent = None,
        tag: SearchTag = None,
        limit: SearchLimit = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Find context entries whose theme, summary, tags or text match a pattern, newest first.

        The same entries as search_context. Returns {total, hits}, each hit with the entry's
        metadata, matched_in and the matching line. A pattern running past 3 seconds is stopped.
        Read a body with Munnin's get_memory(uuid). For your own words, use search_context.
        """
        return _page(
            service.grep_context(
                pattern=pattern,
                case_sensitive=case_sensitive,
                project=project,
                agent=agent,
                tag=tag,
                limit=limit,
            )
        )

    @mcp.tool(title="Create a shared context entry", annotations=_WRITE)
    def create_shared_context_entry(
        project: ProjectName,
        theme: EntryTheme,
        content: EntryContent,
        template_version: EntryStamp,
        content_summary: EntrySummary,
        tags: EntryTags = None,
    ) -> dict[str, Any]:
        """Create one shared entry from a filled-in project-context template.

        Read `project-context-template` first and pass the `template_version` stamp it carries: it
        is a gate, not content, and no stored entry carries it. `theme` names the entry for a
        reader, while reading and writing are by `uuid` and never by theme. `content` is the
        entry body without a Markdown file header. `content_summary` is required, since it
        is the line a listing shows beside the theme. No theme is checked here, so list first and
        create only when nothing already covers it. Every later read or change of the entry goes
        through Munnin, by the uuid this returns.
        Creates a new tenant-scoped row, not an upsert. Returns its metadata and assigned uuid,
        not the body. Refuses a blank summary, stale/missing template stamp or over-1000-line body.
        """
        entry = service.create_shared_context_entry(
            project=project,
            theme=theme,
            content=content,
            template_version=template_version,
            content_summary=content_summary,
            tags=tags,
        )
        return _entry(entry)

    @mcp.tool(title="Create an agent's context entry", annotations=_WRITE)
    def create_agent_context_entry(
        project: ProjectName,
        agent: AgentDomain,
        theme: EntryTheme,
        content: EntryContent,
        template_version: EntryStamp,
        content_summary: EntrySummary,
        tags: EntryTags = None,
    ) -> dict[str, Any]:
        """Create one entry owned by an agent, from the same template and behind the same gates.

        `agent` must be a kebab domain the memory store already holds, because the row carries its
        owner. Read project-context-template first and pass its stamp separately; do not store it
        in content. Requires a nonblank summary and at most 1000 body lines. Creates a new row
        in the resolved tenant; does not deduplicate themes, so list this agent's entries first.
        Returns metadata with the assigned uuid, not the body. Later reads and changes go
        through Munnin by that uuid. Does not create an unknown agent.
        """
        entry = service.create_agent_context_entry(
            project=project,
            agent=agent,
            theme=theme,
            content=content,
            template_version=template_version,
            content_summary=content_summary,
            tags=tags,
        )
        return _entry(entry)

    @mcp.tool(title="Promote an entry into the shared layer", annotations=_WRITE)
    def promote_context_entry(uuid: EntryRef) -> dict[str, Any]:
        """Move one entry from an agent's layer into the shared one, body untouched.

        The uuid is kept, so a handle a caller already holds still resolves afterwards, and the
        source row is tombstoned rather than deleted, the same copy-then-delete shape the markdown
        backend has. Refused when the entry already lives in the shared layer. No theme is checked,
        so a move onto a theme the shared layer already holds leaves two rows on it, exactly as a
        create would; list the target layer first when that matters. Reading or editing its body
        afterwards goes through Munnin, by the uuid it keeps.
        Changes ownership/visibility within the resolved tenant and returns target metadata.
        Missing or retired entries are refused; this does not copy memory between tenants.
        """
        return _entry(service.promote_context_entry(uuid=uuid))

    @mcp.tool(title="Demote an entry into an agent's layer", annotations=_WRITE)
    def demote_context_entry(uuid: EntryRef, agent: AgentDomain) -> dict[str, Any]:
        """Move one shared entry into one agent's layer, body untouched and uuid kept.

        The owner is required, because the target row carries `agent_id` and a shared row has none
        to inherit. Reading or editing its body afterwards goes through Munnin, by the uuid it
        keeps.
        Moves ownership within the resolved tenant and returns target metadata. Refuses an
        unknown agent, missing/retired entry or entry already in the agent layer. Does not
        deduplicate themes; list the target agent's entries before moving when collisions matter.
        """
        return _entry(service.demote_context_entry(uuid=uuid, agent=agent))

    @mcp.tool(title="Read the orientation map", annotations=_READ)
    def read_map(project: ProjectName) -> dict[str, Any]:
        """Read the project's orientation map whole, or `found: False`.

        One call answers existence as well, since an absent map comes back as `found: False`, so
        nothing checks for one first.
        A found result includes project, content_summary, full content and dates. Read-only,
        tenant-scoped; does not create a missing map or list the project's context entries.
        """
        orientation_map = service.read_map(project=project)
        if orientation_map is None:
            return {"found": False}
        return {
            "found": True,
            "project": orientation_map.project,
            "content_summary": orientation_map.content_summary,
            "content": orientation_map.full_content,
            "created_date": orientation_map.created_date,
            "modified_date": orientation_map.modified_date,
        }

    @mcp.tool(title="Create the orientation map", annotations=_WRITE)
    def create_map(
        project: ProjectName,
        content: MapContent,
        template_version: MapStamp,
        content_summary: Annotated[
            str | None,
            Field(
                description="Optional authored one-line map summary; omit/null to store no summary."
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Create the project's orientation map, from the orientation-map template.

        Read `orientation-map-template` first and pass the `template_version` stamp it carries; the
        map never carries it. Refuses a second map, since a project has one and it is updated
        thereafter, and a missing or stale stamp.
        Writes in the resolved tenant. Returns project and created_date, not the stored body.
        Does not scan the repository or generate a map: supply the complete authored document.
        """
        orientation_map = service.create_map(
            project=project,
            content=content,
            template_version=template_version,
            content_summary=content_summary,
        )
        return {"project": orientation_map.project, "created_date": orientation_map.created_date}

    @mcp.tool(title="Update the orientation map", annotations=_WRITE)
    def update_map(
        project: ProjectName,
        content: MapContent,
        template_version: MapStamp,
        content_summary: Annotated[
            str | None,
            Field(
                description="Replacement one-line map summary; "
                "omit/null clears the stored summary, not preserves it."
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Rewrite the project's map wholesale.

        It must exist first, which is what keeps an update from quietly becoming a create, and it
        carries the same template stamp the create declares.
        Replaces the full content and summary in the resolved tenant; omission of the summary
        clears it. Returns project and modified_date. This is not a patch or a repository scan;
        use read_map first and supply the complete replacement document.
        """
        orientation_map = service.update_map(
            project=project,
            content=content,
            template_version=template_version,
            content_summary=content_summary,
        )
        return {"project": orientation_map.project, "modified_date": orientation_map.modified_date}
