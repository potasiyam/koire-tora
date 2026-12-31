"""Mention parsing for message bodies (issue #16).

Recipients are parsed once, at write time, from the body an author sent. The
rules are line-based and deliberately small:

- A mention is ``@`` at the start of a line or after a non-word, non-``@``
  character, followed by a letter or digit and then letters, digits, ``-``,
  ``_``, ``.`` or ``/``. This covers ``harness/model/session`` IDs.
- Trailing punctuation is not part of the name.
- Lines inside a fenced code block, and lines whose first non-space
  character is ``>``, are ignored.
- Names are compared case-insensitively; the first spelling is kept.
- ``@all`` is stored as ``all``. Without ``broadcast`` it also adds a
  warning tag, because nothing fans out to the whole channel by accident.

The body itself is never modified.
"""
from __future__ import annotations

import re
from collections.abc import Iterator

MENTION_RE = re.compile(r"(?<![\w@])@([A-Za-z0-9][A-Za-z0-9._/-]*)")
_TRAILING = ".,;:!?)]}\"'"
_FENCE_RE = re.compile(r"`{3,}|~{3,}")
ALL = "all"
BROADCAST_WARNING = "warning:broadcast-required"


def _addressed_lines(body: str) -> Iterator[str]:
    """Yield lines that can carry a mention: outside fences, not quoted."""
    fence = None
    for line in body.splitlines():
        stripped = line.lstrip()
        if fence is not None:
            if stripped.startswith(fence):
                fence = None
            continue
        opening = _FENCE_RE.match(stripped)
        if opening:
            fence = opening.group(0)
            continue
        if stripped.startswith(">"):
            continue
        yield line


def parse_mentions(body: str, broadcast: bool = False) -> tuple[list[str], list[str]]:
    """Return ``(mentions, warning_tags)`` parsed from ``body``.

    ``mentions`` is deduplicated case-insensitively, keeping the first
    spelling. ``warning_tags`` holds ``warning:broadcast-required`` at most
    once, when ``@all`` is used without ``broadcast=True``.
    """
    found: list[str] = []
    seen: set[str] = set()
    warnings: list[str] = []
    for line in _addressed_lines(body):
        for match in MENTION_RE.finditer(line):
            name = match.group(1).rstrip(_TRAILING)
            if not name:
                continue
            if name.casefold() == ALL:
                name = ALL
                if not broadcast and BROADCAST_WARNING not in warnings:
                    warnings.append(BROADCAST_WARNING)
            key = name.casefold()
            if key not in seen:
                seen.add(key)
                found.append(name)
    return found, warnings
