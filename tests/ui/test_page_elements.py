"""Every element the classic scripts look up by id is one something creates.

The page writes its connection state into `#offline`. With that element gone the
lookup is null, the poll throws, and the whole dashboard reads "no project" while
the server answers fine.
"""
from __future__ import annotations

import re
from pathlib import Path

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"


def _sources() -> str:
    files = [FRONTEND / "public" / "index.html"]
    files += [p for p in (FRONTEND / "public").rglob("*.js") if "vendor" not in p.parts]
    files += [p for p in (FRONTEND / "src").rglob("*.ts*")]
    return "\n".join(p.read_text(encoding="utf-8") for p in files)


def test_every_element_looked_up_by_id_is_made_somewhere():
    text = _sources()
    wanted = set(re.findall(r"""getElementById\(["']([\w-]+)["']\)""", text))
    made = set(re.findall(r"""\bid=\\?["'{ ]*([\w-]+)""", text))
    made |= set(re.findall(r"""(?:\.id\s*=|\bid:)\s*["']([\w-]+)""", text))
    assert len(wanted) > 50, "the scan found almost nothing, so it proves nothing"
    # floor-overlay.html is its own page and carries its own mount point.
    assert wanted - made - {"floor-overlay"} == set()


def test_a_state_answer_that_beats_the_bundle_is_not_lost():
    """The first poll can land before the React bundle has published BGState.
    Dropped, the shell reads "no project" until the next poll, 30 s later."""
    page = (FRONTEND / "public" / "index.html").read_text(encoding="utf-8")
    main = (FRONTEND / "src" / "main.tsx").read_text(encoding="utf-8")
    assert "window.BGStateLast = s" in page
    assert main.index("window.BGState = { push }") < main.index("push(window.BGStateLast)")
