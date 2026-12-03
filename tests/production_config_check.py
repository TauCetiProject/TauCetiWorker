#!/usr/bin/env python3
"""Offline checks for scripts/production-config-check.py: parsing, and that every snapshot is compared."""

from __future__ import annotations

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import importlib.util
import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SNAPSHOTS = REPO / "docs" / "production-config" / "github"

spec = importlib.util.spec_from_file_location(
    "production_config_check", REPO / "scripts" / "production-config-check.py"
)
assert spec and spec.loader
check = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = check  # dataclasses look the module up while defining Result
spec.loader.exec_module(check)

# The text format of `wrangler r2 bucket lifecycle list` (wrangler 4.118).
LIFECYCLE = """Listing lifecycle rules for bucket 'tauceti-cache'...
name:     Default Multipart Abort Rule
enabled:  Yes
prefix:   (all prefixes)
action:   Abort incomplete multipart uploads after 7 days

name:     delete unaudited artifacts after two days
enabled:  Yes
prefix:   artifacts/TauCetiProject/TauCeti-unaudited/
action:   Expire objects after 2 days

name:     delete unaudited revisions after two days
enabled:  Yes
prefix:   revisions/TauCetiProject/TauCeti-unaudited/
action:   Expire objects after 2 days
"""
rules = check.parse_lifecycle(LIFECYCLE)
assert {prefix: rule for prefix, rule in rules.items()} == {
    prefix: ("Yes", action) for prefix, action in check.EXPECTED_CACHE_LIFECYCLE.items()
}, rules
# Main's scope must never fall under an expiry rule: a prefix ending in "TauCeti-unaudited/" can't match it.
for prefix in rules:
    assert not "artifacts/TauCetiProject/TauCeti/x".startswith(prefix) or prefix == "(all prefixes)"
    assert not "revisions/TauCetiProject/TauCeti/x".startswith(prefix) or prefix == "(all prefixes)"

# inventory.json: two entries claiming the same host are drift; distinct hosts are not.
inventory = {
    "chungus4": {"target": "chungus4", "aliases": ["chungus4"]},
    "chungus4.lean-fro.org": {"target": "chungus4", "aliases": ["chungus4", "chungus4.lean-fro.org"]},
    "tauchonki": {"target": "tauchonki", "aliases": ["tauchonki"]},
}
assert check.duplicate_hosts(inventory) == ["chungus4 (chungus4, chungus4.lean-fro.org)"], check.duplicate_hosts(
    inventory
)
assert check.duplicate_hosts({"local": {"target": "local", "aliases": ["local"]}}) == []

# Every snapshot file is mapped to an API path, so none is silently left unchecked, and each is
# valid JSON without the fields GitHub adds on GET.
files = sorted(name for name in os.listdir(SNAPSHOTS) if name.endswith(".json"))
mapped = {name for name, _ in check.snapshot_paths()}
unmapped = [name for name in files if name not in mapped and name != "runner-groups.json"]
assert not unmapped, unmapped
for name in files:
    if name == "runner-groups.json":  # group ids are the point of this file (G4)
        continue
    data = json.loads((SNAPSHOTS / name).read_text())
    assert check.strip_volatile(data) == data, f"{name} keeps volatile fields"

# The strip ignores GitHub's ids and links at any depth.
assert check.strip_volatile({"id": 1, "a": [{"url": "x", "b": 2}]}) == {"a": [{"b": 2}]}

print("production_config_check: ok")
