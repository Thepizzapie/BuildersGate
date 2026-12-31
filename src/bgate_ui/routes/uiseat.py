"""One UI at a time on this machine.

The dashboard is not the only thing that can draw the board: another program
can sit on the same API. Two of them at once is two sets of polls and two
renderers for one pair of eyes, so whichever was opened last has the seat and
the dashboard unloads itself while something else holds it.

THE SEAT IS A FILE, ``~/.bgate/ui-seat.json``, because dashboards are separate
processes on separate ports (`bgate serve` per game, `bgate app` on whatever
port was free) and all of them have to step aside, not just the one the other
UI happens to talk to. The contract for that other UI:

  * take it by writing {"id": <unique>, "name": <what to call it>, "seen": <unix>};
  * write it again every few seconds, but only while "id" is still its own;
  * "id" is somebody else's or "": the seat is gone, so close.

``seen`` older than STALE_S means the holder died without letting go.
"""
from __future__ import annotations

import json
import os
import time

from fastapi import APIRouter

from bgate_core.store import envfile

router = APIRouter()

STALE_S = 15.0
_READ_EVERY_S = 0.25            # this is asked on every API response
HEADER = "X-Bgate-UI"

_cache: tuple[float, dict] = (-1.0, {})


def _path():
    return envfile.global_dir() / "ui-seat.json"


def _seat() -> dict:
    global _cache
    now = time.monotonic()
    if _cache[0] >= 0 and now - _cache[0] < _READ_EVERY_S:
        return _cache[1]
    try:
        got = json.loads(_path().read_text(encoding="utf-8"))
        seat = got if isinstance(got, dict) else {}
    except FileNotFoundError:
        seat = {}
    except (OSError, ValueError):
        seat = _cache[1]        # mid-write: what was true a moment ago still is
    _cache = (now, seat)
    return seat


def holder() -> str:
    """What has the seat instead of the dashboard, or ""."""
    seat = _seat()
    if not seat.get("id"):
        return ""
    try:
        fresh = abs(time.time() - float(seat.get("seen") or 0)) < STALE_S
    except (TypeError, ValueError):
        return ""
    return str(seat.get("name") or "another window")[:60] if fresh else ""


@router.get("/api/ui")
def ui() -> dict:
    who = holder()
    return {"ok": True, "away": bool(who), "holder": who}


@router.post("/api/ui/dashboard")
def ui_dashboard() -> dict:
    """The dashboard takes the seat back. The other UI sees that and closes."""
    global _cache
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"id": "", "name": "", "seen": 0}), encoding="utf-8")
    for tries in range(5):
        try:
            os.replace(tmp, path)
            break
        except PermissionError:     # Windows: the holder has it open this instant
            if tries == 4:
                raise
            time.sleep(0.05)
    _cache = (-1.0, {})
    return {"ok": True, "away": False, "holder": ""}


#: Rides in the dashboard page. Reloading is the whole mechanism: `/` answers
#: with RESTING while the seat is taken, so nothing of the dashboard stays
#: loaded. Once per page, so "stay" on an unsaved-changes prompt is respected.
WATCH = """<script>(function(){var gone=false;
function away(){if(!gone){gone=true;location.reload();}}
var f=window.fetch;window.fetch=function(){return f.apply(this,arguments).then(function(r){
if(r.headers.get('X-Bgate-UI')==='away')away();return r;});};
if(window.EventSource){var E=window.EventSource;window.EventSource=class extends E{
constructor(u,o){super(u,o);this.addEventListener('ui.away',away);}};}
})();</script>"""

RESTING = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>resting</title>
<style>html,body{height:100%;margin:0}body{background:#0b0e14;color:#d6deeb;font:16px/1.5 system-ui,sans-serif;
display:grid;place-items:center}main{max-width:26rem;padding:2rem}h1{font-size:1.35rem;margin:0 0 .4rem}
p{color:#8b98ad;margin:0 0 1.2rem}button{font:inherit;color:#0b0e14;background:#5cc8ff;border:0;border-radius:6px;
padding:.6rem 1rem;cursor:pointer}button:focus-visible{outline:2px solid #fff;outline-offset:2px}
nav{position:fixed;inset:0 0 auto;height:36px;display:none;justify-content:flex-end}
nav button{background:none;color:#8b98ad;padding:0 1rem;border-radius:0}</style></head>
<body><nav id="bar"><button id="min" aria-label="Minimise">&#8211;</button><button id="shut" aria-label="Close">&#215;</button></nav>
<main><h1 id="who"></h1><p id="why">The dashboard is unloaded so only one of them uses this computer. Work carries on.</p>
<button id="back">Use the dashboard instead</button></main><script>
var who=%s,say=document.getElementById('who'),why=document.getElementById('why');
say.textContent=who.charAt(0).toUpperCase()+who.slice(1)+' is open';
function post(p){return fetch(p,{method:'POST'});}
document.getElementById('back').onclick=function(){this.disabled=true;
post('/api/ui/dashboard').then(function(){location.reload();}).catch(function(){location.reload();});};
setInterval(function(){fetch('/api/ui').then(function(r){return r.json();}).then(function(d){
if(!d.away)location.reload();}).catch(function(){say.textContent='bgate has stopped';
why.textContent='This page comes back by itself when bgate is started again.';});},4000);
fetch('/api/window/state').then(function(r){return r.json();}).then(function(d){if(!d.available)return;
var bar=document.getElementById('bar');bar.style.display='flex';
bar.onmousedown=function(e){if(e.target===bar)post('/api/window/drag');};
document.getElementById('min').onclick=function(){post('/api/window/minimize');};
document.getElementById('shut').onclick=function(){post('/api/window/close');};});
</script></body></html>"""


def resting(who: str) -> str:
    return RESTING.replace("%s", json.dumps(who).replace("<", "\\u003c"), 1)
