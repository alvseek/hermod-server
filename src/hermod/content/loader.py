"""Serves the overlay's procedures and templates, read live from the checkout.

A procedure is served as an MCP **Prompt** — the how-to an agent reads before acting — and a
template as an MCP **Resource**. Content is read from a source's checkout on every call, so
editing a procedure changes what is served with no re-import and no second copy to keep in step.

Format 2 procedures use the installed shared composer with a scoped view of the selected source,
its component owner and the configured backend owner. Legacy procedures retain the legacy inliner
and heading-based seam. A served DB prompt and an installed Markdown command may legitimately
have different backend instructions.

**What is not served.** ``push-all`` and ``pull-all`` compose the memory store's push and pull,
and the memory write is durable on every insert, so there is nothing left for them to do here.
That list is the server's only say over the overlay's content, and it is a constant so that
adding to it is a visible one-liner rather than a branch somewhere.

**Sources are ordered.** A procedure is selected from the first source that contains it.

**The backend document is configuration.** A served client has no local store, so a served
prompt normally composes onto the store's ops rather than the markdown ones; a configuration
override may select the Markdown backend instead.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from procedure_composer import CompositionError, expand_regions

from hermod.configuration.config import DEFAULT_BACKEND_DOC
from hermod.content import legacy_seam
from hermod.content.composition import (
    authored_metadata,
    compose_procedure,
    is_format2,
    missing_components,
)
from hermod.content.inline import _COMPONENT_LINK, inline_components
from hermod.content.safety import safe_path

_PROCEDURES_DIR = "procedures"
_COMPONENTS_DIR = "components"
# The directories a template can live in, in search order. The overlay keeps its two in
# ``templates/``; a planning cluster that copies plan templates to disk keeps them in
# ``plan-templates/``. The resource namespace is flat across both, because MCP resources are
# addressed by name, so a stem has to be unique and the earlier source wins.
_RESOURCE_DIRS = ("templates", "plan-templates")
_SCRIPTS_DIR = "scripts"
# Agent-facing executable scripts served beside templates. Only a script a served procedure
# tells an agent to RUN belongs here; authored name -> (title, description), because Python
# source has no prose opening paragraph to derive either from.
_SERVED_SCRIPTS: dict[str, tuple[str, str]] = {
    "git-check": (
        "Git Check",
        "Discover the home-first repository list for a coding awakening from a selected directory.",
    ),
}
_ARGUMENTS_PLACEHOLDER = "$ARGUMENTS"

# The server's only say over the overlay's content.
EXCLUDED_PROCEDURES = frozenset({"push-all", "pull-all"})

# Compatibility names/help for existing prompt arguments, as ``(name, description)``.
#
# This is not a procedure inventory. The literal $ARGUMENTS token in a procedure's source
# determines whether it takes input; an unlisted procedure with that token gets one optional
# generic slot. Keep existing names so clients using domain/keyword/mode/context still work.
# Prose argument sections are not parsed: their varying shapes do not define a machine contract.
PROMPT_ARGUMENTS: dict[str, tuple[str, str]] = {
    "awaken-coder": ("domain", "the agent domain to awaken; asks if omitted"),
    "load-project-context": ("keyword", "match context files by keyword; lists all if omitted"),
    "map-orientation": (
        "mode",
        "`create` for a first-time full scan, or `--session-touched <paths>` to refresh named "
        "entries; loads the map if omitted",
    ),
    "project-wrap-up": (
        "mode",
        "`all` or `agent` push mode, plus `fresh` to re-evaluate the whole session",
    ),
    "push-project": ("mode", "`all` or `agent`, optionally followed by a commit message"),
    "update-project-context": ("context", "the project context to capture; asks if omitted"),
}

# `§ op` — the abstract op reference, and its definition in a backend section. Both patterns
# mirror the overlay compiler's, because they are the *reporting* half of the seam: the seam
# module extracts and substitutes sections, and says nothing about which ops a body asked for.
_OP_RE = re.compile(r"§\s*([a-z][a-z0-9-]*)")
_OP_DEF_RE = re.compile(r"^#{1,6}\s*§\s*([a-z][a-z0-9-]*)", re.MULTILINE)
_REGION_RE = re.compile(r"(?m)^[ \t]*@start[ \t]+region\b")

# The stamp a template carries below its title, read here and never stored. It exists so a writer
# can prove it read the template it follows, which is the gate the store enforces.
_TEMPLATE_VERSION_RE = re.compile(r"^template_version:\s*(\S+)\s*$", re.MULTILINE)
# A block of YAML frontmatter, which is metadata in the same sense. One served template may lead
# with either shape, so the description derivation skips by shape rather than by the one it happens
# to see today.
_FRONTMATTER_BLOCK = re.compile(r"^---\n.*\n---$", re.DOTALL)

_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_MD_EMPHASIS = re.compile(r"\*\*|\*|`")
_OPENERS, _CLOSERS, _TERMINATORS = "([", ")]", ".!?"


@dataclass(frozen=True)
class ContentSource:
    """One place prompts and resources come from."""

    name: str
    root: Path


def _first_sentence(paragraph: str) -> str:
    """``paragraph`` up to its first sentence terminator, outside any parenthetical.

    A ``.``, ``!`` or ``?`` ends the sentence only when followed by whitespace or the end, and
    never inside ``(...)`` or ``[...]``: a question mark in a bracketed aside is part of the
    sentence, not the end of it.
    """
    depth = 0
    for i, ch in enumerate(paragraph):
        if ch in _OPENERS:
            depth += 1
        elif ch in _CLOSERS:
            depth = max(0, depth - 1)
        elif ch in _TERMINATORS and depth == 0:
            if i + 1 == len(paragraph) or paragraph[i + 1].isspace():
                return paragraph[: i + 1]
    return paragraph


def _plain(text: str) -> str:
    """Markdown flattened to prose: a link becomes its label, emphasis is dropped."""
    return _MD_EMPHASIS.sub("", _MD_LINK.sub(r"\1", text))


def _lead_sentence(text: str) -> str:
    """The first sentence of a document's opening paragraph, as plain prose.

    Every procedure opens with its ``#`` title and then a paragraph whose first sentence says
    what the procedure is for; the storage-backend caveat is always a later sentence, so stopping
    at the first one drops the part no client needs. Returns ``""`` when there is no prose.

    **Metadata is skipped, by shape rather than by example.** A bare ``template_version:`` stamp
    line is not prose, which is the rule Munnin's loader already applies to its own templates, and
    a leading YAML frontmatter block is the same kind of thing in the shape this overlay's
    templates use. Either way the reader gets the template's prose, never its bookkeeping.
    """
    body = text.replace("\r\n", "\n")
    for block in body.split("\n\n"):
        paragraph = " ".join(block.split())
        if not paragraph or paragraph.startswith("#"):
            continue
        if _TEMPLATE_VERSION_RE.fullmatch(paragraph) or _FRONTMATTER_BLOCK.match(block.strip()):
            continue
        return _plain(_first_sentence(paragraph)).strip()
    return ""


def _h1_title(text: str) -> str:
    """The document's own ``#`` heading, as a display title.

    Derived rather than authored, so the two cannot drift: a title that reads badly is a signal
    to fix the heading, not to keep a second name beside it.
    """
    for line in text.replace("\r\n", "\n").split("\n"):
        if line.startswith("# "):
            return _plain(line[2:]).strip()
    return ""


def _body_without_mechanics(text: str, marker: str) -> str:
    """The procedure text with its storage-mechanics section removed.

    Isolates the ops the *body* references from the ops the backend *defines*.
    """
    lines = text.splitlines(keepends=True)
    start = next((i for i, ln in enumerate(lines) if ln.strip() == marker), None)
    if start is None:
        return text
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].startswith("## ") or lines[j].strip() == "---":
            end = j
            break
    return "".join(lines[:start] + lines[end:])


def _legacy_backend_text(path: Path) -> str:
    """Legacy backend documents are plain text; converted ones have named-region scaffolding."""
    text = path.read_text(encoding="utf-8")
    return expand_regions(text) if _REGION_RE.search(text) else text


class ContentLoader:
    """Reads and composes served overlay content from one or more checkouts."""

    def __init__(
        self,
        sources: list[ContentSource] | tuple[ContentSource, ...],
        backend_doc: str = DEFAULT_BACKEND_DOC,
    ) -> None:
        self._sources = tuple(sources)
        self._backend_doc = backend_doc

    # --- sources ---------------------------------------------------------------

    def sources(self) -> tuple[ContentSource, ...]:
        """The configured sources, in precedence order."""
        return self._sources

    def available(self) -> bool:
        """True when every source's checkout is present.

        A missing checkout is not fatal: the loader serves nothing from it, so a server without
        content still boots. Composing a prompt that *is* found still raises, because a
        half-composed procedure is worse than none.
        """
        return bool(self._sources) and all(source.root.is_dir() for source in self._sources)

    def _backend_path(self) -> Path | None:
        """The configured backend document, from the first source that has it."""
        relative = Path(self._backend_doc)
        for source in self._sources:
            choices = [relative]
            if relative.parts[:1] == ("storage-backends",):
                choices.insert(0, Path("procedures/memory") / relative)
            for choice in choices:
                candidate = safe_path(source.root, choice)
                if candidate.is_file():
                    return candidate
        return None

    # --- prompts (procedures, composed) ----------------------------------------

    def _procedures(self) -> dict[str, Path]:
        """The served procedures, name to source file, discovered on every call.

        Read live, like the content itself: a file that appears is served, a file that goes is
        not, and neither needs a server edit. An absent checkout yields nothing rather than
        failing.
        """
        found: dict[str, Path] = {}
        for source in self._sources:
            directory = safe_path(source.root, _PROCEDURES_DIR)
            if not directory.is_dir():
                continue
            for path in sorted(directory.glob("*.md")):
                if path.stem not in EXCLUDED_PROCEDURES:
                    try:
                        safe_path(source.root, Path(_PROCEDURES_DIR) / path.name)
                    except ValueError:
                        continue
                    if path.is_file():
                        found.setdefault(path.stem, path)
        return found

    def _procedure_path(self, name: str) -> Path:
        """The source file of a served procedure. Raises ``KeyError`` for any other name."""
        if name not in EXCLUDED_PROCEDURES:
            for source in self._sources:
                directory = safe_path(source.root, _PROCEDURES_DIR)
                if directory.is_dir():
                    for path in directory.glob("*.md"):
                        if path.stem == name:
                            try:
                                safe_path(source.root, Path(_PROCEDURES_DIR) / path.name)
                            except ValueError:
                                continue
                            if path.is_file():
                                return path
        raise KeyError(f"unknown prompt: {name}")

    def list_prompts(self) -> list[str]:
        """The served procedure names."""
        return sorted(self._procedures())

    def title_prompt(self, name: str) -> str:
        """A display title from Format 2 metadata, or a legacy document's heading."""
        return self.prompt_info(name)[0]

    def describe_prompt(self, name: str) -> str:
        """A one-line purpose for a served procedure, read from the procedure itself.

        Descriptions are what a client shows in its command menu, so procedures sharing one
        templated sentence leave the menu unable to tell them apart. Reading each procedure's own
        opening sentence fixes that and keeps the two from drifting.
        """
        return self.prompt_info(name)[1]

    def argument_prompt(self, name: str) -> tuple[str, str] | None:
        """This procedure's single optional argument as ``(name, description)``.

        The source's exact placeholder declares input, including for a newly discovered source
        or procedure. Existing names override the generic slot, not whether input exists.
        Omission leaves the procedure to use its documented default or ask for missing input.
        A source without the placeholder takes no argument; unknown names raise ``KeyError``.
        """
        return self.prompt_info(name)[2]

    def prompt_info(self, name: str) -> tuple[str, str, tuple[str, str] | None]:
        """Inspect one header once, without composing or parsing referenced content."""
        path = self._procedure_path(name)
        raw = path.read_bytes()
        try:
            metadata = authored_metadata(path, raw)
        except (CompositionError, UnicodeError):
            # Keep broken documents discoverable; their own read still fails closed.
            return name, (
                f"Procedure '{name}'. Read with read_procedure and follow its steps; "
                "fetching the instructions does not execute them."
            ), None
        if metadata is not None:
            title = metadata.title
            purpose = metadata.description
            argument = (
                (metadata.argument_name, metadata.argument_description)
                if metadata.argument_name is not None and metadata.argument_description is not None
                else None
            )
        else:
            source = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            title = _h1_title(source) or name
            purpose = _lead_sentence(source) or f"Procedure '{name}'."
            argument = None
            if _ARGUMENTS_PLACEHOLDER in source:
                argument = PROMPT_ARGUMENTS.get(
                    name,
                    ("argument", "Input text in the format described by this procedure's "
                     "Arguments section"),
                )
        description = (
            f"{purpose} Read with read_procedure and follow its steps; "
            "fetching the instructions does not execute them."
        )
        return title, description, argument

    def get_prompt(self, name: str, arguments: str | None = None) -> str:
        """Return the composed procedure, with ``arguments`` filled in when one is given.

        A procedure's ``$ARGUMENTS`` placeholder is filled from what the user typed, just as
        in an installed slash command. Substitution happens **only when an argument is
        supplied**, which keeps a no-argument served Prompt identical to the command it mirrors.
        """
        text = self._compose_prompt(name)
        return text.replace(_ARGUMENTS_PLACEHOLDER, arguments) if arguments else text

    def _components_dir(self, root: Path) -> Path | None:
        """The component directory a procedure's references resolve against.

        The procedure's own source first, then the others in precedence order. A component lives
        beside the procedures that reference it, and the fallback keeps a cross-repository
        reference resolving rather than quietly dropping the body.
        """
        for candidate in [root, *(source.root for source in self._sources)]:
            directory = safe_path(candidate, _COMPONENTS_DIR)
            if directory.is_dir():
                return directory
        return None

    def _inlined(self, text: str, root: Path) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
        """Inline every component reference; returns ``(text, used, missing)``.

        ``missing`` is carried rather than dropped: an unresolvable component is de-linked and its
        body left out, so the prompt ships with a hole where a paragraph should be, and nothing
        further down the pipeline would notice.
        """
        directory = self._components_dir(root)
        if directory is None:
            return text, (), ()
        for _label, name in _COMPONENT_LINK.findall(text):
            safe_path(directory, f"{name}.md")
        text, used, missing = inline_components(text, directory)
        return text, tuple(dict.fromkeys(used)), tuple(dict.fromkeys(missing))

    def missing_components(self, name: str) -> tuple[str, ...]:
        """Component references this procedure's served form could not resolve."""
        path = self._procedure_path(name)
        if is_format2(path):
            backend = "markdown" if Path(self._backend_doc).stem == "markdown" else "db"
            return missing_components(
                path, tuple(source.root for source in self._sources), self._backend_path(), backend
            )
        _text, _used, missing = self._inlined(path.read_text(encoding="utf-8"), path.parent.parent)
        return missing

    def _compose_format2(self, path: Path):
        backend = "markdown" if Path(self._backend_doc).stem == "markdown" else "db"
        return compose_procedure(
            path, tuple(source.root for source in self._sources), self._backend_path(), backend
        )

    def _compose_prompt(self, name: str) -> str:
        """Inline the components, then substitute the backend's ops for the mechanics marker.

        The backend body is this procedure's own ``## [procedure]`` section plus a
        ``## [component]`` section for each component inlined into it, so ops arriving via a
        component resolve without being restated under every caller. Falls back to the inlined
        core when the procedure has no marker or the backend defines nothing for it.
        """
        path = self._procedure_path(name)
        if is_format2(path):
            return self._compose_format2(path).text
        core, components, _missing = self._inlined(
            path.read_text(encoding="utf-8"), path.parent.parent
        )

        backend = self._backend_path()
        if backend is None:
            return core
        # The backend may come from another root. The legacy interpreter is server-owned, so
        # even a legacy procedure using a converted backend never imports content checkout code.
        compose = legacy_seam
        try:
            section = compose.compose_backend_section(
                _legacy_backend_text(backend), name, components
            )
            composed = compose.substitute_storage_mechanics(core, section)
        except KeyError:
            return core
        return self._inlined(composed, path.parent.parent)[0]

    def components_used(self, name: str) -> list[str]:
        """The components inlined into this procedure's served form, in order.

        Exposed for the fidelity check: the overlay's compiler reports the same list, and this is
        the one half of composition that is carried here rather than imported, so it is the half
        that needs comparing.
        """
        path = self._procedure_path(name)
        if is_format2(path):
            result = self._compose_format2(path)
            return list(dict.fromkeys(
                Path(span.path).stem for span in result.spans if span.kind == "component"
            ))
        _text, used, _missing = self._inlined(path.read_text(encoding="utf-8"), path.parent.parent)
        return list(used)

    def unresolved_ops(self, name: str) -> list[str]:
        """Ops the composed prompt references that its backend section does not define.

        The seam substitutes a section and says nothing about what the body asked for, so this is
        the reporting half: a served prompt carrying an op nothing defines is a real defect with
        no user on this side to notice it.
        """
        path = self._procedure_path(name)
        if is_format2(path):
            result = self._compose_format2(path)
            body = "".join(span.text for span in result.spans if span.kind in ("text", "component"))
            mechanics = "".join(span.text for span in result.spans if span.kind == "storage")
            return sorted(set(_OP_RE.findall(body)) - set(_OP_DEF_RE.findall(mechanics)))
        source_text = path.read_text(encoding="utf-8")
        backend = self._backend_path()
        if backend is None:
            return []
        compose = legacy_seam
        marker = compose.STORAGE_MARKER
        referenced = set(_OP_RE.findall(_body_without_mechanics(source_text, marker)))
        if not referenced:
            return []
        _core, components, _missing = self._inlined(source_text, path.parent.parent)
        try:
            section = compose.compose_backend_section(
                _legacy_backend_text(backend), name, components
            )
        except KeyError:
            return sorted(referenced)
        return sorted(referenced - set(_OP_DEF_RE.findall(section)))

    # --- resources (templates, verbatim) ---------------------------------------

    def _script_path(self, name: str) -> Path | None:
        """The served ``scripts/<name>.py`` file, when allowlisted and present."""
        if name not in _SERVED_SCRIPTS:
            return None
        for source in self._sources:
            candidate = safe_path(source.root, Path(_SCRIPTS_DIR) / f"{name}.py")
            if candidate.is_file():
                return candidate
        return None

    def is_script(self, name: str) -> bool:
        """True when ``name`` is a served script rather than a template."""
        return name in _SERVED_SCRIPTS

    def list_resources(self) -> list[str]:
        """The served resource names — template stems plus allowlisted scripts.

        A name carried by two sources resolves to the earlier one, and within a source to
        ``templates/`` first. The flat set is what both the MCP resources and the content route
        address, which is why a duplicate is a naming mistake rather than a second entry.
        """
        names: set[str] = set()
        for source in self._sources:
            for dirname in _RESOURCE_DIRS:
                directory = safe_path(source.root, dirname)
                if directory.is_dir():
                    for path in directory.glob("*.md"):
                        try:
                            safe_path(source.root, Path(dirname) / path.name)
                        except ValueError:
                            continue
                        if path.is_file():
                            names.add(path.stem)
        for name in _SERVED_SCRIPTS:
            if self._script_path(name) is not None:
                names.add(name)
        return sorted(names)

    def _resource_path(self, name: str) -> Path:
        """The source file of a served resource. Raises ``KeyError`` if absent."""
        if name in _SERVED_SCRIPTS:
            path = self._script_path(name)
            if path is not None:
                return path
            raise KeyError(f"unknown resource: {name}")
        for source in self._sources:
            for dirname in _RESOURCE_DIRS:
                directory = safe_path(source.root, dirname)
                if directory.is_dir():
                    for candidate in directory.glob("*.md"):
                        if candidate.stem == name:
                            safe_path(source.root, Path(dirname) / candidate.name)
                            if candidate.is_file():
                                return candidate
        raise KeyError(f"unknown resource: {name}")

    def get_resource(self, name: str) -> str:
        """Return a template verbatim. Raises ``KeyError`` if absent."""
        return self._resource_path(name).read_text(encoding="utf-8")

    def read_resource_bytes(self, name: str) -> bytes:
        """The template's file, byte for byte. Raises ``KeyError`` if absent.

        The content route serves this rather than the decoded text, so a download is a copy of
        the file and never a round trip through an encoding.
        """
        return self._resource_path(name).read_bytes()

    def template_version(self, name: str) -> str | None:
        """The ``template_version`` stamp a served template carries, or ``None`` if unstamped.

        This is where served content and the store's writes meet: a writer is told to read the
        template and declare its stamp, and this is the stamp it has to declare. ``None`` means the
        template carries none, which the store refuses rather than waving through.
        """
        match = _TEMPLATE_VERSION_RE.search(self.get_resource(name))
        return match.group(1) if match else None

    def title_resource(self, name: str) -> str:
        """A display title for a resource: authored for a script, heading-derived for a template."""
        if self.is_script(name):
            return _SERVED_SCRIPTS[name][0]
        return _h1_title(self.get_resource(name)) or name

    def describe_resource(self, name: str) -> str:
        """A one-line purpose for a resource, from the template itself or the script allowlist."""
        if self.is_script(name):
            return (
                f"{_SERVED_SCRIPTS[name][1]} Read with read_resource; fetching the script "
                "does not save or execute it. Follow the calling procedure before running it."
            )
        purpose = _lead_sentence(self.get_resource(name)) or f"Template '{name}'."
        return (
            f"{purpose} Read verbatim with read_resource and use the relevant procedure "
            "to fill it; fetching does not create a document. If stamped, pass template_version "
            "separately for gated writes rather than storing it in the document."
        )
