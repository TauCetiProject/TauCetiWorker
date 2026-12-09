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
assert rules == sorted(check.EXPECTED_CACHE_LIFECYCLE), rules
# Main's scope must never fall under an expiry rule.
for prefix, _, action in rules:
    if action.startswith("Expire"):
        assert not "artifacts/TauCetiProject/TauCeti/x".startswith(prefix), prefix
        assert not "revisions/TauCetiProject/TauCeti/x".startswith(prefix), prefix
# Two rules on one prefix are both kept, so an extra global expiry can't hide behind the multipart rule.
extra = LIFECYCLE.replace(
    "name:     Default Multipart Abort Rule",
    "name:     surprise\nenabled:  Yes\nprefix:   (all prefixes)\naction:   Expire objects after 1 days\n\n"
    "name:     Default Multipart Abort Rule",
)
assert len(check.parse_lifecycle(extra)) == 4
assert ("(all prefixes)", "Yes", "Expire objects after 1 days") in check.parse_lifecycle(extra)

# A failing command on a host is reported, not read as an empty matching answer.
probe = check.parse_host_probe("@@dropins\nenabled\n@@dedupe\n@@env 5\n")
assert probe["env_status"] == 5 and probe["env"] == [] and probe["dedupe"] == ["enabled"], probe
assert "env" not in check.parse_host_probe("ssh: connect to host x: Connection refused\n")

# An exception's text never reaches the output, and earlier results survive a later failure.
results = [check.Result("forgejo", "first", "DRIFT", "recorded before the failure")]


def leaky() -> check.Result:
    raise ValueError("Invalid header value b'token SECRET-LOOKING-VALUE\\n'")


check.guarded(results, "forgejo", "second", leaky)
assert [r.status for r in results] == ["DRIFT", "SKIP"], results
assert "SECRET" not in results[1].detail and "token" not in results[1].detail, results[1]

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
# Compared by their own checks (runner groups, org settings) or kept as a recreation record only.
OTHER = {
    "runner-groups.json",
    "org-settings.json",
    "apps.json",
    "direct-collaborators.json",
    "teams.json",
    "variables.json",
}
unmapped = [name for name in files if name not in mapped and name not in OTHER]
assert not unmapped, unmapped
for name in files:
    if name == "runner-groups.json":  # group ids are the point of this file (G4)
        continue
    data = json.loads((SNAPSHOTS / name).read_text())
    assert check.strip_volatile(data) == data, f"{name} keeps volatile fields"

# The strip ignores GitHub's ids and links at any depth.
assert check.strip_volatile({"id": 1, "a": [{"url": "x", "b": 2}]}) == {"a": [{"b": 2}]}

print("production_config_check: ok")
