"""Command-line flags that the package reads before it loads the project configuration.

Importing tauceti_worker loads the project configuration (a checkout's tauceti.toml, $TAUCETI_CONF
or --conf) and exits when it is broken (tauceti_worker/__init__.py). `tauceti doctor --host` checks
only this host, so it must run whatever that configuration says: the package recognises it first
and skips the bootstrap. It parses the command line with the flag definitions cli.build_parser()
uses, so argparse decides abbreviations, `--opt=value`, `--` and option values the same way in both
places. This module imports nothing from the package, which is still initialising when it runs."""

from __future__ import annotations

import argparse
import os
import sys


def add_github_account_flag(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--github-state-url",
        default=argparse.SUPPRESS,
        help="shared GitHub state service URL (Tau Ceti public mirror by default; empty disables)",
    )
    p.add_argument(
        "--github-state-token-file",
        default=argparse.SUPPRESS,
        help="private service client token file (not needed for the public Tau Ceti mirror)",
    )
    p.add_argument(
        "--github-account",
        default=argparse.SUPPRESS,
        metavar="LOGIN",
        help="use this GitHub login without changing gh's active account; defaults to "
        "$TAUCETI_GITHUB_ACCOUNT, otherwise current gh authentication. Independent of --account (Codex)",
    )


def add_source_flags(parser):
    parser.add_argument(
        "--github",
        action=argparse.BooleanOptionalAction,
        default=argparse.SUPPRESS,
        help="discover GitHub PRs (default: enabled)",
    )
    parser.add_argument(
        "--forgejo",
        action=argparse.BooleanOptionalAction,
        default=argparse.SUPPRESS,
        help="discover Forgejo PRs (default: disabled; opt in for supervised trials)",
    )
    parser.add_argument(
        "--forges", choices=("both", "github", "forgejo"), default=argparse.SUPPRESS, help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--new-pr-forge",
        choices=("github", "forgejo"),
        default=argparse.SUPPRESS,
        help="destination for new PRs (default: github)",
    )
    parser.add_argument(
        "--prefer-forge",
        choices=("github", "forgejo"),
        default=argparse.SUPPRESS,
        help="within each landing tier, offer this forge's PR work first (default: no preference)",
    )
    parser.add_argument(
        "--review-first",
        action="store_true",
        default=argparse.SUPPRESS,
        help="offer re-reviews and first reviews before any other PR work (default: landing order)",
    )


def add_doctor_flags(doctor: argparse.ArgumentParser) -> None:
    add_github_account_flag(doctor)
    extras = doctor.add_mutually_exclusive_group()
    extras.add_argument(
        "--no-extras", dest="extras", action="store_false", help="Report only core project setup checks"
    )
    extras.add_argument("--extras", dest="extras", action="store_true", help=argparse.SUPPRESS)
    doctor.set_defaults(extras=True)
    doctor.add_argument("--online", action="store_true")
    doctor.add_argument("--workflow")
    doctor.add_argument("--field", action="append", default=[])
    doctor.add_argument("--check", metavar="CHECK_ID", help="Report only this check, with its full repair instructions")
    doctor.add_argument("--fix")
    doctor.add_argument("--apply", action="store_true")
    doctor.add_argument("--json", action="store_true")
    doctor.add_argument(
        "--host", action="store_true", help="Check only this host's prerequisites, even inside a project checkout"
    )


class _NotHostDoctor(Exception):
    pass


class _QuietParser(argparse.ArgumentParser):
    """argparse's reading of a command line without its output. Help is only noted: it prints and
    exits before any check runs, so it neither needs the project nor stops the rest of the line from
    being read. A line argparse rejects raises; the real parser reports it after the import."""

    def __init__(self, **kwargs):
        super().__init__(**{**kwargs, "add_help": False})
        self.add_argument("-h", "--help", action="store_true")

    def error(self, message):
        raise _NotHostDoctor(message)


def _runs_tauceti(argv: list[str], orig_argv: list[str]) -> bool:
    """The console script and the ./tauceti shim run as `tauceti`. While `python -m tauceti_worker`
    imports the package, argv[0] is "-m"; the module name is the interpreter argument just before
    the program's own (`-m tauceti_worker`, or `-mtauceti_worker`)."""
    if os.path.basename(argv[0]) == "tauceti":
        return True
    if argv[0] != "-m" or len(orig_argv) < len(argv):
        return False
    module = orig_argv[len(orig_argv) - len(argv)]
    if module.startswith("-"):
        module = module.partition("m")[2]
    return module == "tauceti_worker"


def host_doctor_invocation(argv: list[str] | None = None, orig_argv: list[str] | None = None) -> bool:
    """Whether this process is `tauceti [global options] doctor [options] --host`.

    Anything else keeps the bootstrap: another program, a line that names a project configuration
    with --conf, and a line argparse would read differently or reject (`doctor -- --host`,
    `doctor --check --host`, `doctor --h`)."""
    argv = sys.argv if argv is None else argv
    orig_argv = sys.orig_argv if orig_argv is None else orig_argv
    if not argv or not _runs_tauceti(argv, orig_argv):
        return False
    arguments = argv[1:]
    # tauceti_tools.project.conf_argument takes --conf from anywhere on the line.
    if any(argument == "--conf" or argument.startswith("--conf=") for argument in arguments):
        return False
    parser = _QuietParser(prog="tauceti")
    add_github_account_flag(parser)
    add_source_flags(parser)
    add_doctor_flags(parser.add_subparsers(dest="cmd").add_parser("doctor"))
    try:
        args = parser.parse_args(arguments)
    except _NotHostDoctor:
        return False
    return args.cmd == "doctor" and args.host
