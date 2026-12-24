"""Episode paging under Hermod's names, over the shared Memory package.

Munnin cuts pages with the same code, so a cursor from an awakening resumes there at the same
block.
"""

from __future__ import annotations

from valaskjalf_memory import episode_page
from valaskjalf_memory.episode_page import DEFAULT_MAX_BODY_BYTES
from valaskjalf_memory.episode_page import PageBody as EpisodePage

__all__ = ["DEFAULT_MAX_BODY_BYTES", "EpisodePage", "count_groups", "page_body"]


def count_groups(content: str, *, split: bool = True) -> int:
    """How many page units a body holds: the ``blocks_total`` a listing needs."""
    return episode_page.count_groups(content, splittable=split)


def page_body(
    content: str,
    *,
    cursor: str | None = None,
    limit: int | None = None,
    max_body_bytes: int | None = None,
    split: bool = True,
) -> EpisodePage:
    """One page of ``content``. ``split=False`` treats the whole text as one block."""
    return episode_page.page_body(
        content, cursor=cursor, limit=limit, max_body_bytes=max_body_bytes, splittable=split
    )
