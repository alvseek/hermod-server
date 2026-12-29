"""Keep what callers pass out of the log.

A memory, a lesson or a search can hold anything, also a password somebody pasted by mistake.
The libraries below Hermod write such values down in many places: rejected arguments, messages
of exceptions, whole requests at debug level, the query of a URL. Some build the text before
they log it, so no filter could tell a value from the words around it.

So this does not look for values. It works where every log record of the process is made, for
every logger, level and handler, and trusts text by its source only. A logger that is not on the
short list below keeps its level, name and place in the code, and loses its text. An exception
keeps its types, its frames and the rejected fields, and loses its message.
"""

from __future__ import annotations

import logging
import sys
import traceback
from collections.abc import Iterator
from typing import Any

from pydantic import ValidationError

#: Loggers whose text is kept, with their children. None of them writes a caller's value, apart
#: from uvicorn's request lines, which lose their query below. ``uvicorn.asgi`` is left out
#: because it writes whole requests.
_TRUSTED = ("hermod", "uvicorn.error", "uvicorn.access", "fastmcp.server.auth")

#: A long list of wrong items need not fill the log. A malformed MCP request is tried against
#: every kind of request, which alone gives some fifty.
_MAX_FIELDS = 100


def _chain(exc: BaseException | None) -> Iterator[BaseException]:
    """An exception, then what caused it, each once."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)


def _fields(exc: ValidationError) -> str:
    errors = exc.errors(include_url=False, include_context=False, include_input=False)
    fields = [f"{'.'.join(map(str, error['loc']))}: {error['type']}" for error in errors]
    more = [f"{len(fields) - _MAX_FIELDS} more"] if len(fields) > _MAX_FIELDS else []
    return ", ".join(fields[:_MAX_FIELDS] + more)


def describe(exc: BaseException) -> str:
    """An exception in one line without its message: the types, and which fields were wrong."""
    names: list[str] = []
    fields = ""
    for link in _chain(exc):
        name = type(link).__name__
        if name not in names:  # FastMCP wraps Pydantic's ValidationError in its own
            names.append(name)
        if isinstance(link, ValidationError) and not fields:
            fields = f" ({_fields(link)})"
    return " from ".join(names) + fields


def _outline(exc: BaseException) -> str:
    """A traceback without the messages of its exceptions."""
    lines: list[str] = []
    for link in _chain(exc):
        lines += traceback.format_tb(link.__traceback__)
        fields = f" ({_fields(link)})" if isinstance(link, ValidationError) else ""
        lines.append(f"{type(link).__name__}{fields}\n")
        if isinstance(link, BaseExceptionGroup):
            lines += [_outline(member) + "\n" for member in link.exceptions]
    return "".join(lines).rstrip("\n")


def _trusted(name: str) -> bool:
    return any(name == known or name.startswith(f"{known}.") for known in _TRUSTED)


def _without_query(arg: Any) -> Any:
    return f"{arg.partition('?')[0]}?..." if isinstance(arg, str) and "?" in arg else arg


def _record(
    name: str, level: int, path: str, line: int, msg: Any, args: Any, exc_info: Any,
    func: str | None = None, sinfo: str | None = None, **kwargs: Any,
) -> logging.LogRecord:
    if not _trusted(name):
        # Without the text, the exception being handled is the best hint at what happened.
        current = sys.exc_info()[1]
        reason = f": {describe(current)}" if current else ""
        msg, args = f"{name} {func}:{line} (text withheld){reason}", ()
    elif name.startswith("uvicorn.") and isinstance(args, tuple):
        args = tuple(map(_without_query, args))
    exc = exc_info[1] if exc_info else None
    record = logging.LogRecord(name, level, path, line, msg, args, None, func, sinfo, **kwargs)
    if exc is not None:
        # Formatters print this text as it is; with ``exc_info`` they would add the message.
        record.exc_text = _outline(exc)
    return record


def keep_values_out_of_logs() -> None:
    """Apply this to every log record the process makes from now on."""
    logging.setLogRecordFactory(_record)
