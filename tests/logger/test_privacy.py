"""The record factory that keeps callers' values out of every log line."""

from __future__ import annotations

import io
import logging
from collections.abc import Iterator

import pytest
from pydantic import TypeAdapter, ValidationError

from hermod.logger import privacy

SECRET = "hunter2xLEAKME"


@pytest.fixture
def log() -> Iterator[io.StringIO]:
    """Everything logged at any level, with the factory in place for this test only."""
    before = logging.getLogRecordFactory()
    privacy.keep_values_out_of_logs()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    hermod = logging.getLogger("hermod")
    hermod_was = (hermod.level, hermod.propagate)
    hermod.setLevel(logging.DEBUG)
    hermod.propagate = True  # once configured it keeps its lines from the root logger
    yield stream
    hermod.setLevel(hermod_was[0])
    hermod.propagate = hermod_was[1]
    root.setLevel(level)
    root.removeHandler(handler)
    logging.setLogRecordFactory(before)


def test_an_unlisted_logger_keeps_its_place_and_loses_its_text(log: io.StringIO) -> None:
    logger = logging.getLogger("some.new.library")
    logger.debug("called with %s", {"password": SECRET})
    logger.warning(f"already formatted {SECRET}")
    logging.warning("the root logger too: %s", SECRET)
    text = log.getvalue()
    assert SECRET not in text
    assert "some.new.library test_an_unlisted_logger_keeps_its_place_and_loses_its_text:" in text
    assert text.count("(text withheld)") == 3


def test_a_withheld_line_says_which_error_was_being_handled(log: io.StringIO) -> None:
    try:
        TypeAdapter(dict[str, int]).validate_python({"age": SECRET})
    except ValidationError as exc:
        logging.getLogger("library").warning(f"failed: {exc}")
    text = log.getvalue()
    assert SECRET not in text
    assert "ValidationError (age: int_parsing)" in text


@pytest.mark.parametrize("name", ["library", "uvicorn.error", "hermod.identity"])
def test_a_traceback_keeps_types_and_frames_without_messages(
    log: io.StringIO, name: str
) -> None:
    def fail() -> None:
        try:
            raise ValueError(SECRET)
        except ValueError as exc:
            raise ExceptionGroup(SECRET, [LookupError(SECRET), RuntimeError(SECRET)]) from exc

    try:
        fail()
    except ExceptionGroup:
        logging.getLogger(name).exception("it broke")
    text = log.getvalue()
    assert SECRET not in text
    for expected in ("ValueError", "ExceptionGroup", "LookupError", "RuntimeError", "in fail"):
        assert expected in text
    assert ("it broke" in text) is (name != "library")


def test_uvicorn_keeps_its_request_line_without_the_query(log: io.StringIO) -> None:
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "127.0.0.1:5", "GET", f"/api/search?text={SECRET}", "1.1", 200
    )
    logging.getLogger("uvicorn.asgi").info("scope=%s", {"query_string": SECRET})
    text = log.getvalue()
    assert SECRET not in text
    assert '127.0.0.1:5 - "GET /api/search?... HTTP/1.1" 200' in text


def test_a_long_list_of_wrong_items_is_cut(log: io.StringIO) -> None:
    with pytest.raises(ValidationError) as failure:
        TypeAdapter(list[int]).validate_python([SECRET] * 500)
    line = privacy.describe(failure.value)
    assert "0: int_parsing" in line and line.endswith("400 more)")


def test_hermods_own_text_is_kept(log: io.StringIO) -> None:
    logging.getLogger("hermod.boot").info("starting on %s", "127.0.0.1")
    assert "starting on 127.0.0.1" in log.getvalue()
