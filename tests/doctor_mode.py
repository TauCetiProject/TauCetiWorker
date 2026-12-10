#!/usr/bin/env python3
"""`tauceti doctor` checks the project when run inside a Lean checkout and the host otherwise, so a
contributor who installs the worker and runs doctor from their Tau Ceti clone gets the long project
report instead of the host table the install guide describes.

This pins: project mode announces itself and names `--host` on stderr (stdout stays clean for
--json); `--host` reaches the host table inside a checkout; `--host` refuses project-only flags;
outside a checkout the host table runs as before.

Exit 0 = all agree; 1 = a mismatch."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import io
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_tools.cli

from tauceti_worker import cli
from tauceti_worker.config import Die

fails = 0


def check(name, ok):
    global fails
    fails += not ok
    print(f"[{'OK ' if ok else 'XX '}] {name}")


def run(argv, cwd):
    """Run doctor in `cwd`; return (which doctor ran, stdout, stderr, project flags or Die)."""
    calls = []
    out, err = io.StringIO(), io.StringIO()
    saved = Path.cwd()
    os.chdir(cwd)
    try:
        with (
            patch.dict(os.environ, {}, clear=False),
            patch.object(tauceti_tools.cli, "main", lambda flags: calls.append(("project", flags)) or 0),
            patch.object(cli, "cmd_host_doctor", lambda args: calls.append(("host", None)) or 0),
            patch.object(cli, "gh_too_old", lambda: None),
            patch.object(cli, "workflow_scope_missing", lambda: None),
            patch.object(cli, "_virtualenv_data_problem", lambda: None),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            os.environ.pop("TAUCETI_CONF", None)
            os.environ.pop("TAUCETI_CONF_SOURCE", None)
            try:
                cli.cmd_doctor(cli.build_parser().parse_args(argv))
            except Die as e:
                calls.append(("die", str(e)))
    finally:
        os.chdir(saved)
    return calls, out.getvalue(), err.getvalue()


with tempfile.TemporaryDirectory() as tmp:
    checkout = Path(tmp) / "TauCeti"
    checkout.mkdir()
    (checkout / "lakefile.toml").write_text('name = "TauCeti"\n')
    plain = Path(tmp) / "home"
    plain.mkdir()

    calls, out, err = run(["doctor"], checkout)
    check("a Lean checkout runs the project doctor", [c[0] for c in calls] == ["project"])
    check("project mode names --host on stderr", "tauceti doctor --host" in err and str(checkout) in err)
    check("project mode keeps the notice off stdout", "--host" not in out)

    calls, out, err = run(["doctor", "--host"], checkout)
    check("--host runs the host table inside a checkout", calls == [("host", None)])
    check("--host prints no project notice", "--host" not in err)

    calls, _, _ = run(["doctor", "--host", "--check", "files.tauceti.toml"], checkout)
    check("--host refuses --check", calls and calls[0][0] == "die" and "--check" in calls[0][1])
    calls, _, _ = run(["doctor", "--host", "--no-extras"], checkout)
    check("--host refuses --no-extras", calls and calls[0][0] == "die" and "--no-extras" in calls[0][1])

    calls, out, err = run(["doctor"], plain)
    check("outside a checkout the host table runs", calls == [("host", None)])
    check("outside a checkout there is no --host notice", "--host" not in err)

sys.exit(1 if fails else 0)
