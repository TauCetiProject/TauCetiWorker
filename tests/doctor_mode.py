#!/usr/bin/env python3
"""`tauceti doctor` checks the project when run inside a Lean checkout and the host otherwise, so a
contributor who installs the worker and runs doctor from their Tau Ceti clone gets the long project
report instead of the host table the install guide describes.

This pins: project mode announces itself and names `--host` on stderr (stdout stays clean for
--json); `--host` reaches the host table inside a checkout; `--host` refuses project-only flags;
outside a checkout the host table runs as before.

Importing the package loads the project configuration and exits when it is broken, so `--host` is
recognised before that (tauceti_worker/cli_flags.py). This also pins: the recogniser reads each
command line as argparse does and only for the tauceti CLI; the console script, `python -m
tauceti_worker` and the ./tauceti shim reach the host table in a checkout whose tauceti.toml is
invalid, and with a $TAUCETI_CONF naming a missing file; every other command still stops there.

Exit 0 = all agree; 1 = a mismatch."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import io
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_tools.cli

import tauceti_worker
from tauceti_worker import cli
from tauceti_worker.cli_flags import host_doctor_invocation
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

# --- recognising `doctor --host` before the package loads the project ------------------------------


def real_reading(arguments):
    """What cli.main()'s parser makes of `arguments`: "host", "help", "other" or "error"."""
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            args = cli.build_parser().parse_args(arguments)
    except SystemExit as e:
        return "help" if e.code == 0 else "error"
    return "host" if args.cmd == "doctor" and args.host else "other"


HOST = [
    ["doctor", "--host"],
    ["--github-account", "bob", "doctor", "--host"],  # global options before the subcommand
    ["--github-acc=bob", "--review-first", "--no-github", "doctor", "--host"],
    ["--github-state-url", "", "doctor", "--host"],
    ["doctor", "--github-account", "bob", "--host"],  # --host after other doctor options
    ["doctor", "--json", "--host"],  # cmd_doctor refuses it: no project needed for that either
    ["doctor", "--ho"],  # abbreviations argparse accepts
    ["doctor", "--hos"],
    ["doctor", "--host", "--host"],
    ["--", "doctor", "--host"],  # argparse drops a leading --
    ["doctor", "--host", "--help"],  # help prints before any check
    ["doctor", "-h", "--host"],
]
NOT_HOST = [
    [],
    ["doctor"],
    ["status"],
    ["work", "--loop"],
    ["doctor", "--help"],
    ["doctor", "--check=--host"],  # --host is the value of --check
    ["doctor", "--check", "--host"],  # argparse: --check expected one argument
    ["doctor", "--", "--host"],  # a positional, which doctor does not take
    ["doctor", "--h"],  # ambiguous: --help or --host
    ["doctor", "--host=1"],
    ["doctor", "--HOST"],
    ["doctor", "--hostx"],
    ["doctor", "--host", "extra"],
    ["--host", "doctor"],
    ["--github-account", "doctor", "--host"],  # doctor is the login; --host is not a global option
    ["workers", "doctor", "--host"],
    ["doctor", "--no-extras", "--extras", "--host"],
    ["--conf", "tauceti.toml", "doctor", "--host"],  # an explicit project configuration is loaded
    ["--conf=tauceti.toml", "doctor", "--host"],
    ["doctor", "--host", "--conf", "tauceti.toml"],
]
for arguments in HOST:
    check(f"tauceti {' '.join(arguments)} is host-only", host_doctor_invocation(["tauceti", *arguments], []))
    check(f"  and argparse agrees: {real_reading(arguments)}", real_reading(arguments) in ("host", "help"))
for arguments in NOT_HOST:
    check(f"tauceti {' '.join(arguments)} keeps the bootstrap", not host_doctor_invocation(["tauceti", *arguments], []))

python = "/usr/bin/python3"
for argv, orig, expected in (
    (
        ["/home/u/.local/bin/tauceti", "doctor", "--host"],
        [python, "/home/u/.local/bin/tauceti", "doctor", "--host"],
        True,
    ),
    (["./tauceti", "doctor", "--host"], [python, "./tauceti", "doctor", "--host"], True),
    (["-m", "doctor", "--host"], [python, "-m", "tauceti_worker", "doctor", "--host"], True),
    (["-m", "doctor", "--host"], [python, "-I", "-X", "dev", "-m", "tauceti_worker", "doctor", "--host"], True),
    (["-m", "doctor", "--host"], [python, "-Imtauceti_worker", "doctor", "--host"], True),
    (["-m", "doctor", "--host"], [python, "-m", "tauceti_queue", "doctor", "--host"], False),
    (["-m", "doctor", "--host"], [python, "-m", "tauceti_worker.cli", "doctor", "--host"], False),
    (["-c", "doctor", "--host"], [python, "-c", "import tauceti_worker", "doctor", "--host"], False),
    (["/usr/bin/tauceti-queue", "doctor", "--host"], [python, "/usr/bin/tauceti-queue", "doctor", "--host"], False),
    (["tests/doctor_mode.py", "doctor", "--host"], [python, "tests/doctor_mode.py", "doctor", "--host"], False),
):
    check(
        f"{' '.join(orig[1:])}: {'the' if expected else 'not the'} tauceti CLI",
        host_doctor_invocation(argv, orig) == expected,
    )

with patch.object(tauceti_worker, "HOST_DOCTOR", True):
    try:
        cli.main(["status"])
        refused = False
    except Die as e:
        refused = "not loaded" in str(e)
check("a command other than doctor --host refuses to run without the bootstrap", refused)

# --- the real entry points, in a checkout whose project configuration is broken --------------------

with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    checkout = tmp / "TauCeti"
    checkout.mkdir()
    (checkout / "lakefile.toml").write_text('name = "TauCeti"\n')
    (checkout / "tauceti.toml").write_text("not valid toml\n")
    plain = tmp / "plain"
    plain.mkdir()
    (tmp / "home").mkdir()
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    # An unauthenticated gh: the host table makes no GitHub request and reports `gh auth` missing.
    (bin_dir / "gh").write_text("#!/bin/sh\nexit 1\n")
    (bin_dir / "gh").chmod(0o755)
    console = Path(sys.executable).with_name("tauceti")
    if not console.is_file():  # an interpreter without the project installed: the same wrapper
        console = bin_dir / "tauceti"
        console.write_text(
            f"#!{sys.executable}\nimport sys\nfrom tauceti_worker.cli import cli_main\nsys.exit(cli_main())\n"
        )
        console.chmod(0o755)
    # No inherited project, GitHub login or real gh; the isolated state comes from _isolated_state.
    unset = (
        "TAUCETI_CONF",
        "TAUCETI_CONF_SOURCE",
        "TAUCETI_CONF_SNAPSHOT",
        "TAUCETI_GITHUB_ACCOUNT",
        "TAUCETI_REAL_GH",
    )
    env = {k: v for k, v in os.environ.items() if k not in unset}
    env.update(
        HOME=str(tmp / "home"),
        TAUCETI_LEGACY_DATA_ROOT=str(tmp / "data"),
        PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        PYTHONPATH=str(REPO),
    )

    def entry(command, cwd, **extra):
        return subprocess.run(
            command,
            cwd=cwd,
            env={**env, **extra},
            capture_output=True,
            text=True,
            timeout=120,
            stdin=subprocess.DEVNULL,
        )

    def host_table(result):
        return (
            result.returncode == 1  # the host table's code: `gh auth` is missing
            and "tauceti doctor — worker" in result.stdout
            and "Configuration needs attention" not in result.stderr
        )

    for name, command in (
        ("python -m tauceti_worker", [sys.executable, "-m", "tauceti_worker"]),
        ("the ./tauceti shim", [sys.executable, str(REPO / "tauceti")]),
        ("the tauceti console script", [str(console)]),
    ):
        result = entry([*command, "doctor", "--host"], checkout)
        check(f"{name} doctor --host runs the host table beside an invalid tauceti.toml", host_table(result))
        if not host_table(result):
            print(result.returncode, result.stdout[-400:], result.stderr[-400:], sep="\n")
    result = entry(
        [sys.executable, "-m", "tauceti_worker", "doctor", "--host"], plain, TAUCETI_CONF=str(tmp / "gone.toml")
    )
    check("doctor --host runs the host table with $TAUCETI_CONF naming a missing file", host_table(result))

    for arguments in (["doctor"], ["status"], ["doctor", "--", "--host"], ["doctor", "--check=--host"]):
        result = entry([sys.executable, "-m", "tauceti_worker", *arguments], checkout)
        check(
            f"tauceti {' '.join(arguments)} still stops at the invalid tauceti.toml",
            result.returncode == 2 and "Invalid TOML" in result.stderr and not result.stdout,
        )
    result = entry([sys.executable, "-m", "tauceti_worker", "doctor"], plain, TAUCETI_CONF=str(tmp / "gone.toml"))
    check(
        "plain doctor still stops at a missing $TAUCETI_CONF",
        result.returncode == 2 and "does not exist" in result.stderr,
    )

sys.exit(1 if fails else 0)
