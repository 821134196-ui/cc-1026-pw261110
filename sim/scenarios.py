"""Scenario discovery and loading.

The JSON files under ``scenarios/`` are the single source of truth.  Add a
new drill by dropping a file there; ``python -m sim list`` shows what is
available and ``python -m sim <name>`` runs it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

SCENARIO_DIR = Path(__file__).resolve().parent.parent / "scenarios"


def load(path: str | Path) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    validate(data)
    return data


def validate(data: dict[str, Any]) -> None:
    required = ("name", "classes", "instances", "incidents")
    missing = [k for k in required if k not in data]
    if missing:
        raise ValueError(f"scenario missing keys: {missing}")
    names = [i["name"] for i in data["instances"]]
    if len(set(names)) != len(names):
        raise ValueError("duplicate instance names")
    for inc in data["incidents"]:
        if inc["instance"] not in names:
            raise ValueError(f"incident targets unknown instance {inc['instance']}")
        if inc["cls"] not in data["classes"]:
            raise ValueError(f"incident uses unknown class {inc['cls']}")
    for cls_name, rule in data.get("rules", {}).items():
        if cls_name not in data["classes"]:
            raise ValueError(f"rule for unknown class {cls_name}")
        playbook = rule.get("playbook")
        if playbook not in {
            "register", "restart_now", "contain_then_escalate",
            "preserve_then_restart", "preserve_then_escalate",
        }:
            raise ValueError(f"unknown playbook {playbook!r} for {cls_name}")


def available() -> list[str]:
    if SCENARIO_DIR.is_dir():
        return sorted(p.stem for p in SCENARIO_DIR.glob("*.json"))
    return []


def builtin(name: str) -> dict[str, Any]:
    """Load a scenario by its file stem, e.g. ``"night-shift"``."""
    path = SCENARIO_DIR / f"{name}.json"
    if not path.exists():
        raise KeyError(
            f"unknown scenario {name!r}; available: "
            f"{', '.join(available()) or 'none (scenarios/ missing)'}"
        )
    return load(path)
