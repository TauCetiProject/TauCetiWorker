"""`tauceti audits queue`: the sections of goals that are due for an audit (docs/audit-queue.md)."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import audit_queue as aq

EPILOG = """\
examples:
  tauceti audits queue --roadmap ~/roadmap --goal PadicSimpson --claims ~/claims.git \\
      --landings landings.json --statements statements.json.gz --content ~/content --limit 30
  tauceti audits queue --roadmap ~/roadmap --all-goals --out queue.json
"""


def add_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "audits",
        help="list the sections of goals that are due for an audit",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Section audits. `queue` writes the sections due for an audit, in the order to audit\n"
        "them, as a tauceti-audit-queue/v1 file. It reads local inputs only.",
        epilog=EPILOG,
    )
    sub = p.add_subparsers(dest="audits_action", required=True)
    q = sub.add_parser("queue", help="write the tauceti-audit-queue/v1 file")
    q.add_argument("--roadmap", type=Path, required=True, help="a roadmap checkout: assessments, classifications")
    q.add_argument("--lists", type=Path, help="the checkout to read goals from (default: --roadmap)")
    which = q.add_mutually_exclusive_group(required=True)
    which.add_argument("--goal", action="append", metavar="NAME", help="a goal's items (repeatable)")
    which.add_argument("--all-goals", action="store_true", help="every goals/*-items.md")
    q.add_argument("--claims", type=Path, help="a local clone holding refs/tauceti-credits/v1/*")
    q.add_argument("--landings", type=Path, help="a tauceti-target-landings/v1 file")
    q.add_argument("--statements", type=Path, help="a tauceti-statements/v1 export (statements.json.gz)")
    q.add_argument("--content", type=Path, help="a content checkout, to place library revisions")
    q.add_argument("--content-ref", default="HEAD", help="the content history to place them on (default HEAD)")
    q.add_argument("--limit", type=int, help="at most N entries")
    q.add_argument("--out", type=Path, help="write here instead of standard output")


def _goals(lists: Path, names, every: bool):
    from .targets import GOAL_DIR, load_goal

    if every:
        names = sorted(p.name.removesuffix("-items.md") for p in (lists / GOAL_DIR).glob("*-items.md"))
    return [load_goal(lists, name) for name in names]


def command(args) -> int:
    from .config import Die

    if args.limit is not None and args.limit < 0:
        raise Die("audits queue: --limit must not be negative")
    notes = []
    try:
        chosen, skipped = aq.sections(_goals(args.lists or args.roadmap, args.goal, args.all_goals), args.roadmap)
        classifications, bulk = aq.read_classifications(args.roadmap)
        inputs = aq.Inputs(
            now=time.time(), assessments=aq.read_assessments(args.roadmap), classifications=classifications
        )
        if args.claims is not None:
            from .credits import StoreUnavailable, local_ledger

            try:
                inputs.ledger = local_ledger(args.claims)
            except StoreUnavailable as error:
                raise Die(f"audits queue: {error}") from None
        else:
            notes.append("no --claims: credit chains were not read")
        if args.landings is not None:
            landings = aq.read_landings(args.landings)
            inputs.landings = landings["pulls"]
            inputs.revisions.update(landings.get("revisions", {}))
            if landings.get("base"):
                inputs.base = landings["base"]
        else:
            notes.append("no --landings: target markers were not read")
        if args.statements is not None:
            inputs.validity = (aq.StatementsValidity(aq.read_statements(args.statements)),)
        else:
            notes.append("no --statements: declaration validity was not checked")
        if args.content is not None:
            inputs.revisions.update(aq.content_positions(args.content, args.content_ref))
        else:
            notes.append("no --content: library revisions are compared only when equal")
        unread: list[str] = []
        due = aq.entries(chosen, inputs, unread)
        if foreign := aq.left_out(chosen, inputs.landings):
            notes.append(aq.left_out_note(foreign))
    except aq.AuditQueueError as error:
        raise Die(f"audits queue: {error}") from None
    if skipped:
        notes.append(f"{len(skipped)} item(s) without one fingerprint left out: {', '.join(skipped[:10])}")
    if bulk:
        notes.append(f"{len(bulk)} [[roadmap]] classification(s) not expanded to sections: {', '.join(bulk[:5])}")
    if unread:
        notes.append(aq.unconverted_note(unread))
    text = json.dumps(aq.queue_file(due, args.limit), indent=2, sort_keys=True) + "\n"
    if args.out is not None:
        args.out.write_text(text, encoding="utf-8")
        notes.append(
            f"wrote {args.out}: {min(len(due), args.limit if args.limit is not None else len(due))} of {len(due)} due"
        )
    else:
        sys.stdout.write(text)
    for note in notes:
        print(f"audits queue: {note}", file=sys.stderr)
    return 0
