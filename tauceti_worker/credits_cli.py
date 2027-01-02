"""`tauceti credits`: list, show, confirm and withdraw credits (docs/credits.md)."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

from . import credits as cr

EPILOG = """\
examples:
  tauceti credits list
  tauceti credits list --targets goals/LLN-items.md
  tauceti credits show Probability/P.2.2
  tauceti credits confirm 545f8a8e --compared-whole-section --note "§2.2 is TauCeti.Prob.strongLaw"
  tauceti credits withdraw 545f8a8e --reason "the cited lemma assumes finite variance"
"""


def add_parser(subparsers) -> None:
    p = subparsers.add_parser(
        "credits",
        help="list, show, confirm and withdraw credits for sections already in the library",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Credits record that a section of a goal is already in the library. A live credit\n"
        "keeps the section from being handed out; a confirmation by another account makes it done.",
        epilog=EPILOG,
    )
    p.add_argument("--forge", choices=("github", "forgejo"), help="whose shared claims repository (default: github)")
    p.add_argument("--json", action="store_true")
    sub = p.add_subparsers(dest="credits_action", required=True)
    listing = sub.add_parser("list", help="every section and fingerprint with records, and its state")
    listing.add_argument("--targets", type=Path, help="only the items of this target list or goal items file")
    show = sub.add_parser("show", help="every record of one section, for each fingerprint")
    show.add_argument("key", metavar="AREA/SLUG")
    confirm = sub.add_parser("confirm", help="record that you compared a credit's evidence with the whole section")
    confirm.add_argument("credit", metavar="ID", help="the credit's record id, or 7 or more of its first digits")
    confirm.add_argument(
        "--compared-whole-section",
        action="store_true",
        required=True,
        help="state that you " + cr.STATEMENT + " (required)",
    )
    confirm.add_argument("--note", default="", help="what you compared, for later readers")
    withdraw = sub.add_parser("withdraw", help="record that a credit no longer stands")
    withdraw.add_argument("credit", metavar="ID")
    withdraw.add_argument("--reason", required=True)


def _day(stamp) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(stamp)) if stamp else "-"


def _summary(state: cr.PairState) -> dict:
    return {
        "area": state.pair.area,
        "slug": state.pair.slug,
        "fp_rule": state.pair.fp_rule,
        "fp": state.pair.fp,
        "state": state.state,
        "window_end": state.window_end,
        "problem": state.problem or None,
        "credits": [
            {
                "id": c.record.oid,
                "state": c.state,
                "author": c.author,
                "created_at": c.record.data["created_at"],
                "expires_at": c.record.data["expires_at"],
                "revision": c.record.data["content"]["revision"],
                "evidence": c.record.data["evidence"],
                "confirmed_by": [r.data["reviewer"] for r in c.confirmed_by],
                "withdrawn_by": [r.data["by"] for r in c.withdrawn_by],
            }
            for c in state.credits
        ],
    }


def _line(state: cr.PairState) -> str:
    head = f"{state.state:<10} {state.pair.key}  fp {state.pair.fp_rule}:{state.pair.fp}"
    if state.state == "malformed":
        return f"{head}  ({state.problem}; holds the item until the chain is repaired)"
    if state.problem:
        return f"{head}  ({state.problem})"
    latest = state.credits[-1]
    evidence = latest.record.data["evidence"]
    counts = ", ".join(
        f"{n} {what}"
        for n, what in (
            (len(evidence.get("pulls", [])), "pull requests"),
            (len(evidence.get("declarations", [])), "declarations"),
            (1 if evidence.get("mathlib") else 0, "Mathlib note"),
        )
        if n
    )
    who = f"by {latest.author}"
    if latest.confirmed_by:
        who += f", confirmed by {', '.join(r.data['reviewer'] for r in latest.confirmed_by)}"
    until = f", holds until {_day(state.window_end)}" if state.state == "live" else ""
    return f"{head}  credit {latest.record.oid[:12]} {who}{until}  ({counts})"


def _records(state: cr.PairState) -> list[str]:
    out = [_line(state)]
    for credit in state.credits:
        data = credit.record.data
        out.append(f"  credit {credit.record.oid}  [{credit.state}]")
        out.append(f"    author {data['author']}, {_day(data['created_at'])}, expires {_day(data['expires_at'])}")
        out.append(f"    inspected {data['content']['repository']} at {data['content']['revision']}")
        evidence = data["evidence"]
        for pull in evidence.get("pulls", []):
            out.append(f"    pull request {pull['url']}")
        for name in evidence.get("declarations", []):
            checked = "" if name.get("checked") else " (not checked)"
            out.append(f"    declaration {name['name']} in {name['in']}{checked}")
        if evidence.get("mathlib"):
            out.append(f"    Mathlib: {evidence['mathlib']}")
        out.append(f"    coverage: {evidence['coverage']}")
        for record in credit.confirmed_by:
            note = f": {record.data['note']}" if record.data.get("note") else ""
            out.append(f"    confirmed by {record.data['reviewer']}, {_day(record.data['at'])}{note}")
        for record in credit.withdrawn_by:
            out.append(f"    withdrawn by {record.data['by']}, {_day(record.data['at'])}: {record.data['reason']}")
    return out


def command(args) -> int:
    from .config import Config, Die

    if args.forge:
        os.environ[cr.FORGE_ENV] = args.forge
    if cr.credit_forge() == "github":
        # The account is the reviewer or withdrawer a record names, so it is selected as for `work`.
        account = getattr(args, "github_account", os.environ.get("TAUCETI_GITHUB_ACCOUNT"))
        if account is not None:
            from .config import AuthenticationWait, Halted
            from .github import pin_github_account

            try:
                args.github_account = pin_github_account(account)
            except (Halted, AuthenticationWait) as refusal:
                # Only `work` and its rounds halt or wait (cli.main); here a refused identity is an
                # ordinary failure that records nothing.
                raise Die(str(refusal)) from None
    state_dir = Config.resolve(os.environ.get("TAUCETI_WORKER_ID")).state
    store = cr.store_for(state_dir)
    try:
        if args.credits_action in ("list", "show"):
            return _read(args, store)
        if args.credits_action == "confirm":
            pair, oid = cr.confirm(store, args.credit, note=args.note)
            print(f"confirmed {args.credit} for {pair.key} (fp {pair.fp_rule}:{pair.fp}) as record {oid}")
            return 0
        pair, oid = cr.withdraw(store, args.credit, args.reason)
        print(f"withdrew {args.credit} for {pair.key} (fp {pair.fp_rule}:{pair.fp}) as record {oid}")
        return 0
    except (cr.StoreUnavailable, cr.NotWritable, cr.Refused) as error:
        raise Die(f"credits: {error}") from None


def _listed(path: Path, ledger: dict) -> list[cr.PairState]:
    """The credit pairs that count for the current text of each item of the list at `path`, or one of state
    `none` for an item with records for other texts alone. The fingerprint changes that carry an earlier
    text to the current one are those of the roadmap checkout whose `goals/` directory holds the list."""
    from . import audit_queue as aq
    from .config import Die
    from .targets import load_targets

    listed = load_targets(path)
    roadmap = path.resolve().parent.parent
    try:
        changes, _ = aq.read_classifications(roadmap)
        inputs = aq.Inputs(now=time.time(), classifications=changes, ledger=ledger)
        index, rows = aq.Index(inputs), []
        for section in aq.sections([listed], roadmap)[0]:
            pair = cr.Pair.of(section.item)
            if pair is None or (section.area, section.key) not in index.chains:
                continue
            none = cr.PairState(pair, "none", problem="records exist only for other fingerprints")
            rows += aq.credit_states(section, inputs, index).values() or [none]
    except aq.AuditQueueError as error:
        raise Die(f"credits: {error}") from None
    return rows


def _read(args, store: cr.Store) -> int:
    from .config import Die

    ledger = store.read()
    pairs = cr.states(ledger)
    if args.credits_action == "show":
        area, _, slug = args.key.partition("/")
        chosen = [s for p, s in sorted(pairs.items()) if (p.area, p.slug) == (area, slug)]
        if not chosen:
            raise Die(f"credits: no records for {args.key} in {store.name}")
        if args.json:
            print(json.dumps([_summary(s) for s in chosen], indent=2))
        else:
            print("\n".join(line for s in chosen for line in _records(s)))
        return 0
    rows = [s for _, s in sorted(pairs.items())]
    if args.targets is not None:
        rows = _listed(args.targets, ledger)
    if args.json:
        print(json.dumps([_summary(s) for s in rows], indent=2))
    elif not rows:
        print(f"no credits in {store.name}")
    else:
        print("\n".join(_line(s) for s in rows))
    return 0
