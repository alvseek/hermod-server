"""Fidelity: server diagnostics match the overlay's standalone compiler.

The installed command is Markdown; the server renders DB. Compare served text and
components against an independent DB composition. Check unresolved operations on both
backends; a Markdown-only component need not appear in a served prompt.
"""

from __future__ import annotations

import importlib.util
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from procedure_composer import FileSource, compose

from hermod.content import loader as loader_mod
from hermod.content.loader import ContentLoader, ContentSource

ROOT = Path(__file__).resolve().parents[1]
CONTENT = ROOT / "agent-memory-project"


def _overlay_compiler():
    """The overlay's own compiler, loaded by file path — the same way the server loads the seam."""
    spec = importlib.util.spec_from_file_location(
        "overlay_compile", CONTENT / "setup-scripts" / "compile-procedures.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["overlay_compile"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def loader() -> ContentLoader:
    return ContentLoader([ContentSource(name="project", root=CONTENT)])


@pytest.fixture(scope="module")
def compiler_reports(tmp_path_factory) -> dict:
    """One report per served procedure, from the overlay's own compile run."""
    compiler = _overlay_compiler()
    out = tmp_path_factory.mktemp("compiled")
    reports = {}
    for name in ContentLoader([ContentSource(name="project", root=CONTENT)]).list_prompts():
        src = CONTENT / "procedures" / f"{name}.md"
        reports[name] = compiler.compile_one(src, out, CONTENT)
    return reports


@pytest.fixture(scope="module")
def db_compositions(compiler_reports: dict) -> dict:
    source = FileSource(CONTENT)
    return {name: compose(name, "db", source) for name in compiler_reports}


def _component_names(result):
    return list(dict.fromkeys(Path(span.path).stem for span in result.spans
                              if span.kind == "component"))


def test_the_same_components_are_inlined(loader: ContentLoader, db_compositions: dict) -> None:
    for name, result in db_compositions.items():
        assert loader.components_used(name) == _component_names(result), name


def test_served_text_matches_db_composition(loader: ContentLoader, db_compositions: dict) -> None:
    for name, result in db_compositions.items():
        assert loader.get_prompt(name) == result.text, name


def test_both_substitute_a_mechanics_section(loader: ContentLoader, compiler_reports: dict) -> None:
    compiler = _overlay_compiler()
    marker = compiler._seam.STORAGE_MARKER
    for name in compiler_reports:
        served = loader.get_prompt(name)
        authored = (CONTENT / "procedures" / f"{name}.md").read_text(encoding="utf-8")
        if marker in authored:
            assert marker not in served, name
        if "@start storage" in authored:
            assert "@start storage" not in served, name
            assert loader._compose_format2(loader._procedure_path(name)).spans, name


def test_no_served_prompt_leaves_an_op_unresolved(
    loader: ContentLoader, compiler_reports: dict
) -> None:
    """The compiler's own strict run is clean, and the served form must be too."""
    for name, report in compiler_reports.items():
        assert report.unresolved_ops == [], name
        assert loader.unresolved_ops(name) == [], name


def test_the_check_can_fail(monkeypatch, loader: ContentLoader, db_compositions: dict) -> None:
    """Removing component spans must make the accounting differ from the compiler."""
    original = loader_mod.compose_procedure

    def without_component_spans(*args, **kwargs):
        result = original(*args, **kwargs)
        return replace(
            result, spans=tuple(span for span in result.spans if span.kind != "component")
        )

    monkeypatch.setattr(loader_mod, "compose_procedure", without_component_spans)
    diverged = [
        name
        for name, result in db_compositions.items()
        if loader.components_used(name) != _component_names(result)
    ]
    assert diverged, "the fidelity comparison did not notice a silent inliner"
