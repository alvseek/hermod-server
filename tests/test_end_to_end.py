"""The served face over real HTTP, driven by a real MCP client.

The in-memory client in ``test_mcp_surface.py`` proves the registration; this proves the
*transport*. A live uvicorn on a loopback port is what a coding agent actually connects to, and
the failure this catches is the one a description cannot: a session manager that never started,
an SSE frame that mangles a line, a mount that answers the wrong path.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.exceptions import ToolError
from valaskjalf_workspace_access import HomeAccountNotFound, PostgresWorkspaceAccess

from hermod.app import MCP_MOUNT_PATH, build_app
from hermod.configuration.config import Config
from hermod.content.loader import ContentLoader, ContentSource
from hermod.data_repositories.record_project_repository import CODING_REASONING_TYPE
from tests.conftest import TEST_ISSUER, auth_for, token_for
from tests.valaskjalf_schema import make_store

ROOT = Path(__file__).resolve().parents[1]
CONTENT = ROOT / "agent-memory-project"

#: A caller for the round trip. The tenant comes from a token, so a test that writes to the store
#: has to present one; `auth_for` is the doubled verifier that accepts exactly this string.
SUBJECT = "e2e"
TOKEN = token_for(SUBJECT)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def live_server() -> Iterator[str]:
    """A real uvicorn on a loopback port, yielding the MCP URL a client would be given.

    Guarded by a doubled verifier and pointed at a real store, because the two facts the round
    trip depends on are structural: the tenant comes from a token, and the rows are records in
    Valaskjalf's tables. It skips without a database, since the store is PostgreSQL and nothing
    else (decision 9).
    """
    import os

    url = os.getenv("HERMOD_PG_TEST_URL")
    if not url:
        pytest.skip("HERMOD_PG_TEST_URL not set")
    # The mapping is seeded so the resolver lands on the tenant whose agent rows exist: a private
    # write needs an agent for its foreign key, and a tenant invented at first contact would have
    # none.
    make_store(url, user_id="alvi", agents=("meta",), identity=(TEST_ISSUER, SUBJECT))
    port = _free_port()
    config = uvicorn.Config(
        build_app(
            Config(port=port, db_url=url, content_roots=(CONTENT,)),
            auth=auth_for(SUBJECT, "bob"),
        ),
        host="127.0.0.1",
        port=port,
        log_level="warning",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        threading.Event().wait(0.05)
    assert server.started, "the server never came up"
    yield f"http://127.0.0.1:{port}{MCP_MOUNT_PATH}"
    server.should_exit = True
    thread.join(timeout=10)


async def test_a_real_client_answers_over_http(live_server: str) -> None:
    async with Client(live_server, auth=TOKEN) as client:
        pong = await client.call_tool("ping", {})
        prompts = await client.list_prompts()
    assert pong.data == "pong"
    # Compared against the loader rather than against a number. The served count was written as a
    # literal in three test files and drifted in all three when a procedure was added, so the
    # claim here is the one that actually matters: the transport serves what the loader composes.
    served = ContentLoader([ContentSource(name="overlay", root=CONTENT)]).list_prompts()
    assert sorted(prompt.name for prompt in prompts) == sorted(served)


async def test_a_real_client_reads_a_composed_procedure(live_server: str) -> None:
    async with Client(live_server, auth=TOKEN) as client:
        result = await client.call_tool("read_procedure", {"name": "awaken-coder"})
    assert result.data["served"] is True
    assert result.data["content"].startswith("# Awaken Coder")
    assert "/components/" not in result.data["content"]


async def test_the_transport_does_not_alter_the_prompt(live_server: str) -> None:
    """Parity between what the loader composes and what arrives over the wire.

    A served procedure and the instruction an agent follows have to be the same text; the
    transport is the only layer between them that nobody looks at.
    """
    loader = ContentLoader([ContentSource(name="overlay", root=CONTENT)])
    async with Client(live_server, auth=TOKEN) as client:
        for name in loader.list_prompts():
            result = await client.call_tool("read_procedure", {"name": name})
            assert result.data["content"] == loader.get_prompt(name), name


async def test_health_answers_on_the_live_server(live_server: str) -> None:
    """The smoke probe: the other face answers on the same process."""
    import httpx

    base = live_server.removesuffix(MCP_MOUNT_PATH)
    async with httpx.AsyncClient() as client:
        response = await client.get(f"{base}/health")
    assert response.status_code == 200
    assert response.json()["service"] == "hermod"


async def test_a_context_entry_is_created_and_discoverable(live_server: str) -> None:
    """Write through the capture op, find it through the load op's listing.

    The two procedures call different tools — one creates an entry, the other lists a layer — so a
    round trip across both proves the store is reachable from the served face over real HTTP, and
    that the layer written is the layer listed. What the entry *body* is read with is the memory
    layer's `get(uuid)`, which is not connected here, so what this test can prove is that the
    create hands back the uuid which makes that read possible.
    """
    loader = ContentLoader([ContentSource(name="overlay", root=CONTENT)])
    stamp = loader.template_version("project-context-template")
    assert stamp, "the served context-entry template carries no stamp"
    async with Client(live_server, auth=TOKEN) as client:
        created = (
            await client.call_tool(
                "create_agent_context_entry",
                {
                    "project": "agent-memory-project",
                    "agent": "meta",
                    "theme": "hermod-server-build",
                    "content": "# Hermod Server Build\n\nWhat the build left behind.\n",
                    "template_version": stamp,
                    "content_summary": "the hermod-server build",
                    "tags": ["hermod-server"],
                },
            )
        ).data
        assert created["scope"] == "agent"
        assert created["content_summary"] == "the hermod-server build"
        assert created["uuid"], "the create must return the uuid the entry is addressed by"

        listed = (
            await client.call_tool(
                "list_agent_context", {"project": "agent-memory-project", "agent": "meta"}
            )
        ).data
        assert [(row["scope"], row["theme"], row["uuid"]) for row in listed] == [
            ("agent", "hermod-server-build", created["uuid"])
        ]

        # The other layer is untouched: the entry lands where the call said, not in both.
        assert (
            await client.call_tool(
                "list_shared_context", {"project": "agent-memory-project"}
            )
        ).data == []


async def test_workspace_selection_revocation_and_recovery(live_server: str, monkeypatch) -> None:
    """The normal authenticated MCP path resolves each request, including writes."""
    import os

    url = os.environ["HERMOD_PG_TEST_URL"]
    stamp = ContentLoader([ContentSource(name="overlay", root=CONTENT)]).template_version(
        "project-context-template"
    )
    async with Client(live_server, auth=TOKEN) as alice, Client(
        live_server, auth=token_for("bob")
    ) as bob:
        async def create(client, theme):
            return (await client.call_tool("create_shared_context_entry", {
                "project": "workspace-test",
                "theme": theme,
                "content": f"# {theme}",
                "template_version": stamp,
                "content_summary": theme,
            })).data

        async def themes(client):
            result = await client.call_tool("list_shared_context", {"project": "workspace-test"})
            return {row["theme"] for row in result.data}

        await create(alice, "alice")
        await create(bob, "bob")
        assert await themes(alice) == {"alice"}
        assert await themes(bob) == {"bob"}
        with psycopg.connect(url) as conn:
            bob_id = conn.execute(
                "SELECT user_id FROM user_identity WHERE iss = %s AND sub = %s",
                (TEST_ISSUER, "bob"),
            ).fetchone()[0]
            assert bob_id != "alvi"
            conn.execute(
                "INSERT INTO tenant_access (tenant_user_id, member_user_id, granted_date) "
                "VALUES (%s, %s, '2026-01-01')",
                (bob_id, "alvi"),
            )
            conn.execute(
                "UPDATE account SET active_user_id = %s WHERE user_id = %s", (bob_id, "alvi")
            )
        assert await themes(alice) == {"bob"}
        created = await create(alice, "shared-write")
        assert await themes(bob) == {"bob", "shared-write"}
        with psycopg.connect(url) as conn:
            assert conn.execute(
                "SELECT user_id FROM shared_record WHERE uuid = %s", (created["uuid"],)
            ).fetchone()[0] == bob_id
            conn.execute(
                "UPDATE tenant_access SET revoked_date = '2026-01-01' "
                "WHERE tenant_user_id = %s AND member_user_id = %s",
                (bob_id, "alvi"),
            )
        with pytest.raises(ToolError, match="revoked"):
            await themes(alice)
        with pytest.raises(ToolError, match="revoked"):
            await create(alice, "must-not-write")
        with psycopg.connect(url) as conn:
            assert conn.execute(
                "SELECT count(*) FROM shared_record WHERE title = 'must-not-write'"
            ).fetchone()[0] == 0
            conn.execute("UPDATE account SET active_user_id = NULL WHERE user_id = %s", ("alvi",))
        assert await themes(alice) == {"alice"}

        with monkeypatch.context() as patcher:
            def missing_home(self, home):
                raise HomeAccountNotFound(home)

            patcher.setattr(PostgresWorkspaceAccess, "resolve_workspace", missing_home)
            with pytest.raises(ToolError, match="home account no longer exists"):
                await themes(alice)

        def no_database(*args, **kwargs):
            raise AssertionError("non-store operation consulted the database")

        monkeypatch.setattr(psycopg, "connect", no_database)
        assert (await alice.call_tool("ping", {})).data == "pong"
        assert (await alice.call_tool("read_procedure", {"name": "awaken-coder"})).data["served"]


@pytest.mark.postgres
async def test_coding_permanent_layer_uses_the_authorized_workspace(live_server: str) -> None:
    import os

    url = os.environ["HERMOD_PG_TEST_URL"]
    async with Client(live_server, auth=TOKEN) as alice, Client(
        live_server, auth=token_for("bob")
    ) as bob:
        async def layer(client):
            return (await client.call_tool("coding_permanent_layer", {})).data

        assert await layer(bob) == {
            "version": "",
            "hash": "e3b0c44298fc",
            "content": "",
            "skipped": [],
        }

        with psycopg.connect(url) as conn, conn.cursor() as cur:
            bob_id = cur.execute(
                "SELECT user_id FROM user_identity WHERE iss = %s AND sub = %s",
                (TEST_ISSUER, "bob"),
            ).fetchone()[0]
            cur.executemany(
                "INSERT INTO shared_record (uuid, user_id, record_type, title, full_content, "
                "created_date, modified_date, archived_date, deleted_date) "
                "VALUES (%s, %s, %s, %s, '**Final Conclusion**: Keep.', "
                "'2026-01-01', '2026-01-02', %s, %s)",
                [
                    ("alice-live", "alvi", CODING_REASONING_TYPE, "Alice", None, None),
                    ("bob-live", bob_id, CODING_REASONING_TYPE, "Bob", None, None),
                    ("universal", "alvi", "reasoning", "Universal", None, None),
                    ("archived", "alvi", CODING_REASONING_TYPE, "Archived", "2026-01-03", None),
                    ("deleted", "alvi", CODING_REASONING_TYPE, "Deleted", None, "2026-01-03"),
                ],
            )

        home = await layer(alice)
        shared = await layer(bob)
        assert home["content"] == "### Alice (aliceliv)\nKeep."
        assert shared["content"] == "### Bob (boblive)\nKeep."

        with psycopg.connect(url) as conn:
            conn.execute(
                "INSERT INTO tenant_access (tenant_user_id, member_user_id, granted_date) "
                "VALUES (%s, 'alvi', '2026-01-01')",
                (bob_id,),
            )
            conn.execute("UPDATE account SET active_user_id = %s WHERE user_id = 'alvi'", (bob_id,))
        assert await layer(alice) == shared

        with psycopg.connect(url) as conn:
            conn.execute(
                "UPDATE tenant_access SET revoked_date = '2026-01-03' "
                "WHERE tenant_user_id = %s AND member_user_id = 'alvi'",
                (bob_id,),
            )
        with pytest.raises(ToolError, match="revoked"):
            await layer(alice)
        assert await layer(bob) == shared


@pytest.mark.postgres
async def test_awaken_coder_returns_the_coding_lane_as_bodies_or_as_an_index(
    live_server: str,
) -> None:
    """Over real HTTP and a real store: the default keeps whole rules under ``coding_lane``,
    and ``reasoning=index`` returns ``coding_lane_index`` rows carrying the record id instead."""
    import os

    url = os.environ["HERMOD_PG_TEST_URL"]
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO shared_record (uuid, user_id, record_type, title, full_content, "
            "created_date, modified_date) VALUES (%s, 'alvi', %s, %s, %s, '2026-01-01', "
            "'2026-01-02')",
            (
                "3f7a1c85-2d64-4e0b-9a37-c81f5b2e94d6",
                CODING_REASONING_TYPE,
                "A COMPONENT MUST NOT REASON ABOUT ITS CONTAINER",
                "**Display Name**: Container Boundary\n"
                "**Final Conclusion**: A component receives facts about its container.",
            ),
        )
    call = {"domain": "meta", "projects": ["home"]}
    async with Client(live_server, auth=TOKEN) as client:
        bodies = (await client.call_tool("awaken_coder", call)).data
        index = (await client.call_tool("awaken_coder", {**call, "reasoning": "index"})).data
        block = (await client.call_tool("coding_permanent_layer", {})).data

    assert "coding_lane_index" not in bodies
    assert [row["title"] for row in bodies["coding_lane"]] == [
        "A COMPONENT MUST NOT REASON ABOUT ITS CONTAINER"
    ]
    assert "coding_lane" not in index
    assert index["coding_lane_index"] == [
        {
            "uuid": "3f7a1c85-2d64-4e0b-9a37-c81f5b2e94d6",
            "name": "Container Boundary",
            "conclusion": "A component receives facts about its container.",
        }
    ]
    assert index.pop("anchor_hash") == block["hash"]
    del bodies["coding_lane"], index["coding_lane_index"]
    assert index == bodies
