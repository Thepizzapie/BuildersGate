"""Shared dependencies for the dashboard's route modules.

app.py historically held every endpoint. The per-seat workspaces add a lot of
new endpoints, so those live in bgate_ui/routes/*.py (auto-registered — see
routes/__init__.py). Anything a router needs from the app lives here to avoid a
circular import back into app.py.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable

from fastapi import HTTPException

from bgate_core.safepath import PathEscape, SuffixRefused, resolve_within
from bgate_core.store import db

STATIC = Path(__file__).with_name("static")

# Only ever serve images, and only from inside the project (mirrors app.py).
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif"}


def root() -> Path:
    """The active project root — BGATE_ROOT, else walk up from cwd, else
    whatever `bgate use` last pointed at. Same order as the MCP server's
    _root(); the `bgate use` pointer is last so that running the dashboard from
    inside a project still means that project.

    IT ALSO LOADS THE CREDENTIALS, for the same reason the MCP server's _root()
    does, and this is the one place both layers can be applied to every route at
    once. Machine-wide keys (~/.bgate/.env) are loaded by envfile.load_env; the
    adapters call envfile.load_project_env, which reads a PROJECT's .env only.
    So a key set with `bgate key set <provider> --global` and nowhere else was
    invisible to every panel that asks an adapter whether it is configured —
    MEASURED after the merge that brought machine-wide keys in: both
    /api/cinematic/options and /api/music/options reported no provider while
    `bgate key` listed the key as in force.

    Placed here rather than in each route because there are dozens of routes and
    one of them forgetting is a panel that lies about a key being missing, which
    is the most expensive kind of wrong this product can be about credentials.
    Never raises: a credential store that cannot be read must not take the
    dashboard down, and the adapters' own "not configured" answer is the correct
    fallback.
    """
    override = os.environ.get("BGATE_ROOT")
    resolved = Path(override) if override else db.resolve_root()
    if resolved is None:
        from bgate_core.store import project
        resolved = project.active_root()
    if resolved is None:
        raise HTTPException(503, "no .bgate project at or above the cwd — "
                                 "run the dashboard from inside a game project, "
                                 "or pick one with `bgate use <dir>`")
    try:
        from bgate_core.store import envfile
        envfile.load_env(resolved)
    except Exception:                                            # noqa: BLE001
        pass
    return resolved


def safe_under(root_dir: Path, rel: str, *, must_be_image: bool = False,
               suffixes: Iterable[str] | None = None) -> Path:
    """Resolve a project-relative path, refusing anything that escapes root.

    The containment rule itself lives in :mod:`bgate_core.safepath` and is shared
    with every other file-serving route; this is the HTTP skin on it. Pass
    ``suffixes`` for an explicit allow-list, or ``must_be_image=True`` for the
    image one, which is the common case and predates the general parameter.
    """
    allow = IMAGE_SUFFIXES if must_be_image else suffixes
    try:
        return resolve_within(root_dir, rel, suffixes=allow)
    except PathEscape:
        raise HTTPException(403, "path escapes the project root")
    except SuffixRefused:
        raise HTTPException(415, "not an image" if must_be_image
                            else "not a servable file type")
