"""What a caller passes never reaches the log, proved on everything a real server writes.

The server runs as its own process, because the log is what comes out of that process: Hermod's
lines, FastMCP's, the MCP SDK's, uvicorn's, and whatever Python prints by itself.
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from hermod.content.loader import ContentLoader, ContentSource
from tests.conftest import TEST_ISSUER, token_for
from tests.valaskjalf_schema import make_store

SECRET = "hunter2xLEAKME"
PASSWORD = f"password: {SECRET}"

ROOT = Path(__file__).resolve().parents[2]
CONTENT = ROOT / "agent-memory-project"
SUBJECT = "log-test"
TOKEN = token_for(SUBJECT)

#: The tenant comes from a verified token, so the server is started with the doubled verifier the
#: other tests use. Only *which* issuer is trusted changes; the rest is ``python -m hermod``.
_TRUST = f"""
import hermod.app
from tests.conftest import auth_for
hermod.app.build_auth = lambda config: auth_for({SUBJECT!r})
"""
_USUAL = _TRUST + """
from hermod.__main__ import main
main()
"""
#: The server with every logger at its most talkative.
_DEBUG = _TRUST + """
import logging, uvicorn
logging.basicConfig(level=logging.DEBUG)
run = uvicorn.run
uvicorn.run = lambda app, **options: run(app, log_level="trace", **options)
from hermod.__main__ import main
main()
"""


class _Server:
    def __init__(self, url: str, log: Path) -> None:
        self.url = url
        self._log = log

    def log(self) -> str:
        """All output so far. Rich may break a line anywhere, so the spaces are evened out."""
        return re.sub(r"\s+", " ", self._log.read_text(encoding="utf-8", errors="replace"))


@pytest.fixture(params=["usual", "debug"])
def server(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[_Server]:
    db_url = os.getenv("HERMOD_PG_TEST_URL")
    if not db_url:
        pytest.skip("HERMOD_PG_TEST_URL not set")
    make_store(db_url, user_id="alvi", agents=("meta",), identity=(TEST_ISSUER, SUBJECT))
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    env = {name: value for name, value in os.environ.items() if not name.startswith("HERMOD_")}
    env |= {
        "HERMOD_PORT": str(port), "HERMOD_PUBLIC_BASE_URL": url, "HERMOD_DB_URL": db_url,
        "HERMOD_CONTENT_ROOTS": str(CONTENT), "COLUMNS": "2000", "PYTHONIOENCODING": "utf-8",
    }
    command = [sys.executable, "-c", _USUAL]
    if request.param == "debug":
        env["FASTMCP_LOG_LEVEL"] = "DEBUG"
        command = [sys.executable, "-c", _DEBUG]
    log = tmp_path / "server.log"
    with log.open("wb") as output:
        process = subprocess.Popen(command, stdout=output, stderr=output, env=env, cwd=ROOT)
        try:
            for _ in range(300):
                try:
                    httpx.get(f"{url}/health", timeout=1)
                    break
                except httpx.TransportError:
                    assert process.poll() is None, log.read_text(encoding="utf-8")
                    time.sleep(0.1)
            else:
                pytest.fail("the server did not start")
            yield _Server(url, log)
        finally:
            process.terminate()
            process.wait(timeout=20)


def _stamp(name: str) -> str:
    stamp = ContentLoader([ContentSource(name="overlay", root=CONTENT)]).template_version(name)
    assert stamp, name
    return stamp


async def test_no_argument_of_a_tool_call_reaches_the_log(server: _Server) -> None:
    entry = {
        "project": "log-test", "theme": "log-test", "content": PASSWORD,
        "template_version": _stamp("project-context-template"), "content_summary": PASSWORD,
        "tags": [PASSWORD],
    }
    a_map = {
        "project": "log-test", "content": PASSWORD,
        "template_version": _stamp("orientation-map-template"), "content_summary": PASSWORD,
    }
    failing = [
        # A missing field, a wrong type, and calls Hermod itself refuses, whose messages repeat
        # the value they refuse.
        ("create_shared_context_entry", {k: v for k, v in entry.items() if k != "content_summary"}),
        ("create_shared_context_entry", {**entry, "content": [PASSWORD]}),
        ("create_shared_context_entry", {**entry, "template_version": PASSWORD}),
        ("create_agent_context_entry", {**entry, "agent": PASSWORD}),
        ("promote_context_entry", {"uuid": PASSWORD}),
        ("demote_context_entry", {"uuid": PASSWORD, "agent": "meta"}),
        ("create_map", {**a_map, "template_version": PASSWORD}),
        ("update_map", {**a_map, "project": PASSWORD}),
        # The searches: a text too long, and patterns invalid, too long and stopped in time.
        ("search_context", {"text": PASSWORD * 100}),
        ("search_context", {"text": PASSWORD, "limit": PASSWORD}),
        ("grep_context", {"pattern": f"{SECRET}("}),
        ("grep_context", {"pattern": SECRET * 50}),
        ("grep_context", {"pattern": f"(?:{SECRET})?(.*)(.*)(.*)\\3\\2\\1$"}),
    ]
    async with Client(f"{server.url}/mcp", auth=TOKEN) as mcp:
        # A long line for the slow pattern to backtrack over.
        await mcp.call_tool("create_shared_context_entry", {**entry, "content": "ab" * 500 + "c"})
        answers = []
        for tool, arguments in failing:
            with pytest.raises(ToolError) as refusal:
                await mcp.call_tool(tool, arguments)
            answers.append(str(refusal.value))
        # Accepted calls count too: at debug level the libraries write down calls and answers.
        await mcp.call_tool("create_shared_context_entry", entry)
        await mcp.call_tool("create_agent_context_entry", {**entry, "agent": "meta"})
        await mcp.call_tool("create_map", a_map)
        await mcp.call_tool("update_map", a_map)
        await mcp.call_tool("read_map", {"project": PASSWORD})
        await mcp.call_tool("list_shared_context", {"project": PASSWORD})
        await mcp.call_tool("list_agent_context", {"project": PASSWORD, "agent": "meta"})
        await mcp.call_tool("awaken_coder", {"domain": "meta", "projects": [PASSWORD]})
        found = await mcp.call_tool("search_context", {"text": PASSWORD, "agent": "meta"})
        grepped = await mcp.call_tool("grep_context", {"pattern": SECRET, "agent": "meta"})
        assert found.data["total"] == grepped.data["total"] == 3

    log = server.log()
    assert SECRET not in log
    # The log still says which tool, which field and what kind of error.
    assert (
        "tool 'create_shared_context_entry' failed: "
        "ValidationError (content_summary: missing_argument)"
    ) in log
    assert (
        "tool 'create_shared_context_entry' failed: ValidationError (content: string_type)"
    ) in log
    assert "tool 'create_shared_context_entry' failed: ToolError from ValueError" in log
    assert "tool 'create_agent_context_entry' failed: ToolError from MissingAgentError" in log
    assert "tool 'promote_context_entry' failed: ToolError from LookupError" in log
    assert "tool 'update_map' failed: ToolError from LookupError" in log
    assert "tool 'search_context' failed: ToolError from ValueError" in log
    assert "tool 'search_context' failed: ValidationError (limit: int_parsing)" in log
    assert "tool 'grep_context' failed: ToolError from InvalidPattern" in log
    assert "tool 'grep_context' failed: ToolError from PatternTimeout" in log
    assert "context_service.py" in log  # where the unplanned refusal came from
    # The caller still reads what is wrong.
    assert "content_summary" in answers[0] and "Missing required argument" in answers[0]
    assert "does not match the served" in answers[2]
    assert "no live context entry" in answers[4]
    assert "at most 1000" in answers[8]
    assert "parentheses" in answers[10]
    assert "at most 500" in answers[11]
    assert "longer than 3 seconds" in answers[12]
    assert not any(SECRET in answer for answer in answers[10:])


async def test_a_call_that_is_no_call_at_all_stays_out_too(server: _Server) -> None:
    """The SDK refuses arguments that are not an object before FastMCP sees a tool call."""
    headers = {
        "Accept": "application/json, text/event-stream", "Authorization": f"Bearer {TOKEN}",
    }
    hello = {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    }
    async with httpx.AsyncClient(base_url=server.url, headers=headers, timeout=10) as http:

        async def send(method: str, params: dict, **ident: int) -> httpx.Response:
            return await http.post(
                "/mcp", json={"jsonrpc": "2.0", "method": method, "params": params, **ident}
            )

        first = await send("initialize", hello, id=1)
        http.headers["mcp-session-id"] = first.headers["mcp-session-id"]
        await send("notifications/initialized", {})
        call = {"name": "create_shared_context_entry", "arguments": PASSWORD}
        assert "error" in (await send("tools/call", call, id=2)).text
        await send("notifications/progress", {"progressToken": [PASSWORD]})
        await http.post("/mcp", content=f'{{"broken": "{PASSWORD}"',
                        headers={"Content-Type": "application/json"})
    log = server.log()
    assert SECRET not in log
    # Hermod's MCP SDK (2.x) answers a tool call without an argument object and logs nothing for
    # it; Munnin's (1.x) logs the rejected field. The malformed progress notice is logged by both.
    assert "(text withheld): ValidationError (params.progress" in log


async def test_no_http_value_reaches_the_log(server: _Server) -> None:
    """Hermod has no HTTP API; its open routes still take a query a caller may fill."""
    async with httpx.AsyncClient(base_url=server.url, timeout=10) as http:
        assert (await http.get("/health", params={"probe": SECRET})).status_code == 200
        assert (
            await http.get("/content/project-context-template", params={"v": SECRET})
        ).status_code == 200
    log = server.log()
    assert SECRET not in log
    assert '"GET /health?... HTTP/1.1" 200' in log
