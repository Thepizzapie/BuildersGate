"""One answer for everybody who asks the same thing at the same moment.

One event on the bus makes every open panel refetch, all within the same
150 ms, and several of them ask for the same large document. Each used to be
built from scratch. MEASURED on a 379-item board with one tab open and an
event every two seconds: 148 MB of JSON in 30 s and most of a CPU core.

An answer is reused only while ALL of these hold:
  * nothing has been committed to the project database since it was built;
  * no mutating request has reached this server since (state held in memory);
  * it is younger than ``ttl``, which covers what neither of those sees
    (files on disk, a live agent's log).

It also carries an ETag, so a browser whose copy is still right gets a 304.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable

from fastapi import Request, Response
from fastapi.encoders import jsonable_encoder

from bgate_core.store import db

_MAX = 48
_guard = threading.Lock()
_locks: dict[tuple, threading.Lock] = {}
_kept: dict[tuple, tuple[float, tuple, bytes, str]] = {}
_watchers: dict[str, sqlite3.Connection] = {}
_generation = 0


def touched() -> None:
    """A mutating request ran: nothing built before now may be reused."""
    global _generation
    _generation += 1


def _stamp(root: Path) -> tuple:
    """Moves whenever any connection commits to this project's database.

    ``data_version`` reports commits made by OTHER connections, so it is asked
    on one that never writes.
    """
    path = str(db.db_path(root))
    with _guard:
        try:
            conn = _watchers.get(path)
            if conn is None:
                conn = _watchers[path] = sqlite3.connect(
                    path, check_same_thread=False, isolation_level=None)
            version = conn.execute("PRAGMA data_version").fetchone()[0]
        except sqlite3.Error:
            _watchers.pop(path, None)
            version = time.monotonic_ns()       # unknown: never reuse
    return (_generation, version)


def answer(request: Request, root: Path, build: Callable[[], object], *,
           ttl: float = 0.5) -> Response:
    key = (str(root), request.url.path, request.url.query)
    with _guard:
        if len(_locks) > _MAX:
            _locks.clear()
            _kept.clear()
        lock = _locks.setdefault(key, threading.Lock())
    with lock:
        stamp = _stamp(root)
        kept = _kept.get(key)
        if kept and kept[1] == stamp and time.monotonic() - kept[0] < ttl:
            body, tag = kept[2], kept[3]
        else:
            body = json.dumps(build(), ensure_ascii=False, separators=(",", ":"),
                              default=jsonable_encoder).encode("utf-8")
            tag = '"' + hashlib.blake2b(body, digest_size=12).hexdigest() + '"'
            _kept[key] = (time.monotonic(), stamp, body, tag)
    headers = {"ETag": tag, "Cache-Control": "no-cache"}
    if tag in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)
