#!/usr/bin/env python3
"""gh before 2.82.1 asks GitHub for the retired Projects (classic) `projectCards` field, so every
`gh pr edit` fails and a round cannot update the PR it worked on (issue #1113, cli/cli#11983).

This pins: the `gh --version` parse (distribution builds, dev builds); that gh_version() reads the
real gh rather than the worker's proxy; that preflight refuses PR-editing rounds on an old gh, but
not review-only rounds and not when the version is unknown; and the doctor row.

Exit 0 = all agree; 1 = a mismatch."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc
from tauceti_worker import github

fails = 0


def check(name, ok):
    global fails
    fails += not ok
    print(f"[{'OK ' if ok else 'XX '}] {name}")


# --- parsing ----------------------------------------------------------------------------------------
UBUNTU = "gh version 2.46.0 (2025-01-13 Debian 2.46.0-3)\nhttps://github.com/cli/cli/releases/tag/v2.46.0\n"
check("distribution build parsed", github.parse_gh_version(UBUNTU) == (2, 46, 0))
check("release parsed", github.parse_gh_version("gh version 2.82.1 (2025-10-22)\n") == (2, 82, 1))
check("dev build is unknown", github.parse_gh_version("gh version DEV\n") is None)
check("empty output is unknown", github.parse_gh_version("") is None)
check("2.82.0 is below the floor", (2, 82, 0) < github.GH_MIN_VERSION)
check("2.100.0 compares numerically, not as text", (2, 100, 0) >= github.GH_MIN_VERSION)

# --- gh_version() runs the real gh named by TAUCETI_REAL_GH, not the proxy on PATH ------------------
with tempfile.TemporaryDirectory() as tmp:
    fake = Path(tmp) / "gh"
    fake.write_text('#!/bin/sh\n[ "$1" = --version ] && echo "gh version 2.45.0 (2025-07-18 Ubuntu 2.45.0-1)"\n')
    fake.chmod(0o755)
    saved = os.environ.get("TAUCETI_REAL_GH")
    os.environ["TAUCETI_REAL_GH"] = str(fake)
    try:
        check("gh_version reads TAUCETI_REAL_GH", github.gh_version() == (2, 45, 0))
        check("gh_too_old reports the old version", github.gh_too_old() == (2, 45, 0))
    finally:
        if saved is None:
            os.environ.pop("TAUCETI_REAL_GH", None)
        else:
            os.environ["TAUCETI_REAL_GH"] = saved

# --- preflight ------------------------------------------------------------------------------------
installed = {"value": None}
github.gh_version = lambda: installed["value"]
tc.cli.gh_version = github.gh_version
tc.cli._have = lambda tool: True
tc.cli.workflow_scope_missing = lambda: False  # the other host check; tests/workflow_scope.py pins it
CFG = object()


def refused(only, version):
    installed["value"] = version
    calls = []
    tc.cli.gh_too_old = lambda: calls.append(1) or github.gh_too_old()
    opts = tc.RoundOpts(only=only, agent="claude", work_model="claude", sandbox_host=True, dry_run=False)
    try:
        tc.cli.preflight(CFG, opts)
    except tc.Die as e:
        return "2.82.1" in str(e) and github.GH_INSTALL_URL in str(e), calls
    return False, calls


check("fix round on gh 2.46.0 IS refused, with the install link", refused(["fix"], (2, 46, 0))[0])
check("fix round on gh 2.82.1 is not refused", not refused(["fix"], (2, 82, 1))[0])
check("fix round on an unknown gh is not refused", not refused(["fix"], None)[0])
blocked, calls = refused(["review"], (2, 46, 0))
check("review-only round is never refused and never checks", not blocked and not calls)
os.environ["TAUCETI_WORKER_FORGES"] = "forgejo"
blocked, calls = refused(["fix"], (2, 46, 0))
check("Forgejo-only fix round is never refused and never checks", not blocked and not calls)
os.environ["TAUCETI_WORKER_FORGES"] = "both"
check("a worker that also works on GitHub IS refused", refused(["fix"], (2, 46, 0))[0])
os.environ.pop("TAUCETI_WORKER_FORGES", None)

# --- doctor row -----------------------------------------------------------------------------------
installed["value"] = (2, 46, 0)
name, ok, note = tc.cli._gh_version_row()
check("doctor row fails on 2.46.0", name == "gh version" and not ok and github.GH_INSTALL_URL in note)
installed["value"] = (2, 106, 0)
check("doctor row passes on 2.106.0", tc.cli._gh_version_row()[1])
installed["value"] = None
check("doctor row does not fail on an unknown version", tc.cli._gh_version_row()[1])

sys.exit(1 if fails else 0)
