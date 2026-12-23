"""The one containment check: resolve a caller-supplied relative path, and
refuse anything that lands outside the directory it was resolved against.

WHY THIS MODULE EXISTS. This check was written six times — ``bgate_ui.deps``,
``bgate_ui.routes.audio_ws``, ``bgate_core.board.proof`` and three times inline
in ``bgate_ui.app`` — and every copy was correct, which is exactly what made it
worth collapsing. Five used ``Path.relative_to`` and the sixth
``os.path.commonpath``: two idioms for one invariant is how the seventh copy
ends up subtly wrong, and the seventh copy is a path traversal in a dashboard
that serves files out of the user's game project.

RESOLVE BEFORE COMPARING, ALWAYS. ``(base / rel).resolve()`` is what makes this
work, and the order is the whole trick:

- it collapses ``..`` segments, so ``game/../../etc/passwd`` becomes an absolute
  path that plainly is not under base rather than a string that merely looks odd;
- it follows symlinks, so a link inside the project pointing at ``/etc`` is
  caught by where it LANDS, not by where it sits. Comparing the unresolved path
  would pass the link and then open the target;
- ``base`` is resolved too, because comparing a resolved path against an
  unresolved base fails on macOS, where ``/tmp`` is a symlink to
  ``/private/tmp`` and every containment check would refuse its own base.

An absolute ``rel``, or one with a drive letter, is handled by the same rule:
``Path("/a") / "/etc/passwd"`` is ``/etc/passwd``, which does not resolve under
base and is refused. Nothing here needs to pattern-match ``..`` or strip
prefixes, and nothing here should start: a check that reasons about the STRING
is the kind that a new encoding quietly walks through.

This module raises plain exceptions and knows nothing about HTTP. Callers map
them: ``bgate_ui.deps.safe_under`` turns them into 403/415, ``app`` into its own
structured ApiError, ``proof`` into the ValueError/LookupError its own callers
already catch.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Optional


class PathEscape(ValueError):
    """The resolved path is not under the base directory."""


class SuffixRefused(ValueError):
    """The resolved path is inside base but is not an allowed file type."""

    def __init__(self, suffix: str, allowed: tuple[str, ...]) -> None:
        super().__init__(f"{suffix or '(no suffix)'} is not one of {', '.join(allowed)}")
        self.suffix = suffix
        self.allowed = allowed


def resolve_within(base: str | os.PathLike[str], rel: str,
                   *, suffixes: Optional[Iterable[str]] = None) -> Path:
    """Resolve ``rel`` under ``base``; raise if it escapes or is the wrong type.

    ``suffixes`` is an allow-list, compared case-folded and with the leading dot
    (``{".png", ".webp"}``). Omit it to accept any file type — the containment
    check is independent of it, and several callers legitimately serve a whole
    build directory.

    Returns the resolved absolute path. Says NOTHING about whether the file
    exists: callers answer 404 differently, and a containment check that also
    stat()s invites a caller to skip its own existence check.
    """
    root = Path(base).resolve()
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise PathEscape(f"path escapes {root}") from exc
    if suffixes is not None:
        allowed = tuple(sorted(s.lower() for s in suffixes))
        if target.suffix.lower() not in allowed:
            raise SuffixRefused(target.suffix.lower(), allowed)
    return target


def is_within(base: str | os.PathLike[str], path: str | os.PathLike[str]) -> bool:
    """Whether ``path`` resolves inside ``base``. No exception, just the answer.

    The other entry point is for a RELATIVE path a caller supplied; this one is
    for an ABSOLUTE path already in hand — one read back out of the database,
    say — where there is nothing to join and the only question is containment.
    Resolving both sides is the same rule for the same reason as above.
    """
    root = Path(base).resolve()
    try:
        Path(path).resolve().relative_to(root)
    except ValueError:
        return False
    return True
