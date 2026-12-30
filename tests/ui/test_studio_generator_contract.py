"""Studio's shipped graph surface contains and runs generator nodes only."""
from __future__ import annotations

import re
from pathlib import Path

from bgate_core.board import wfnodes


ROOT = Path(__file__).resolve().parents[2]
PUBLIC = ROOT / "frontend" / "public"


def source(name: str) -> str:
    return (PUBLIC / name).read_text(encoding="utf-8")


def test_every_shipped_template_node_has_a_live_executor():
    core = source("wf.js")
    model = source("wf_steps_model.js")
    templates = model + "\n" + source("wf_steps_templates.js")

    browser_steps = set(re.findall(
        r'registerStep\s*\(\s*\{.*?\btype\s*:\s*"([^"]+)"',
        core + "\n" + model, flags=re.DOTALL))
    template_types = set(re.findall(
        r'\{\s*id\s*:\s*"[^"]+"\s*,\s*type\s*:\s*"([^"]+)"',
        templates, flags=re.DOTALL))
    executable = browser_steps | set(wfnodes.REGISTRY) | set(wfnodes.FLOW_TYPES)

    assert template_types
    assert template_types <= executable, sorted(template_types - executable)
