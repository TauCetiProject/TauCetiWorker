#!/usr/bin/env python3
"""What a round wrote is recorded from git, not recovered from the transcript.

"What did this round actually write?" and "did it build after its last edit?" were not answerable
from a log. An agent edits through a structured tool, a `python3 - <<EOF` heredoc, or `apply_patch`,
and a long command is truncated before its target path is reached. Recovering the paths by
pattern-matching command text was tried and withdrawn: it claimed a write for `jq '.a > .b'` and
missed `2>err.log`, and no amount of regex fixes that without a shell parser. git already knows
exactly.

Pinned here:

  1. A round that committed reports its committed files, from `pre..HEAD`.
  2. A round that left the tree dirty reports that separately, including untracked files, which is
     the case a `git diff` alone would miss entirely.
  3. Both at once, for a round that committed and then kept editing.
  4. A clean round says nothing, so the log does not grow a line per round for no reason.
  5. Output is bounded, and says how many it elided.
  6. Every git failure is silent: this is a log line and must never fail a round that succeeded.
  7. Only the round's own commits count, through dispatch: not what the checkout held before the round
     prepared it, nor main's files when the round merges main or rebases onto it.

Exit 0 = all assertions hold; 1 = a mismatch.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc

fails = 0
lines: list[str] = []


def check(name, cond):
    global fails
    fails += not cond
    print(f"[{'OK ' if cond else 'BAD'}] {name}")


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)


def fresh_repo(root: Path) -> Path:
    repo = root / "checkout"
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "t")
    (repo / "seed.txt").write_text("seed\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "seed")
    return repo


def run(repo, pre_head):
    lines.clear()
    orig = tc.work_units.log
    tc.work_units.log = lambda m: lines.append(str(m))
    try:
        tc.work_units.log_round_file_changes(types.SimpleNamespace(checkout=repo), pre_head)
    finally:
        tc.work_units.log = orig
    return "\n".join(lines)


class Rounds:
    """Real roadmap, fix and rebase rounds through dispatch, against a local origin with two open PRs.

    Both PRs start at main's first commit. PR 7 changes shared.txt and seven.txt, PR 8 eight.txt; main
    has since gained others.txt. A round's agent is a list of git commands and {file: text} edits."""

    def __init__(self, root: Path, worktrees: str):
        self.root, self.origin = root, fresh_repo(root / "upstream")
        self.env = {
            "TAUCETI_ROUND_WORKTREES": worktrees,
            "TAUCETI_HOST_REPOSITORIES": str(root / "host"),
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        git(self.origin, "branch", "-M", "main")
        self.commit(self.origin, {"shared.txt": "one\n"})
        for pr, files in ((7, {"shared.txt": "seven\n", "seven.txt": "7\n"}), (8, {"eight.txt": "8\n"})):
            git(self.origin, "checkout", "-qb", f"pr-{pr}", "main")
            self.commit(self.origin, files)
        git(self.origin, "checkout", "-q", "main")
        self.main_gains({"others.txt": "x\n"})
        self.cfg = types.SimpleNamespace(
            checkout=root / "state" / "checkout",
            state=root / "state",
            home=root / "home",
            data_home=root / "home",
            logdir=root / "logs",
            quota_cache=root / "quota",
            wid="test",
        )
        self.cfg.state.mkdir()
        self.candidate = None

    def commit(self, repo, files):
        for name, text in files.items():
            (repo / name).write_text(text)
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "change " + " ".join(files))

    def play(self, repo, steps):
        for step in steps:
            if isinstance(step, dict):
                for name, content in step.items():
                    (repo / name).parent.mkdir(parents=True, exist_ok=True)
                    if isinstance(content, Path):
                        (repo / name).symlink_to(content)
                    else:
                        (repo / name).write_text(content)
            elif callable(step):
                step()
            else:
                git(repo, *(step if isinstance(step, tuple) else step.split()))

    def conflict(self, start, on_pr, on_main, resolve):
        """A rebase round on a new PR 7 that `resolve`s its conflict with main; both begin from `start`."""
        commit = ["add -A", "commit -qm work"]
        self.play(self.origin, [start, *commit, "checkout -qB pr-7", *on_pr, *commit])
        self.play(self.origin, ["checkout -qf main", *on_main, {"others.txt": self.head(7)}, *commit])
        merge = ["fetch -q origin", "merge -q --no-edit origin/main"]
        return self.round("rebase", [*merge, *resolve, "add -A", "commit -qm merge"], pr=7)

    def main_gains(self, files):
        self.commit(self.origin, files)

    def head(self, pr):
        return git(self.origin, "rev-parse", f"pr-{pr}").stdout.strip()

    def round(self, stage, steps, *, pr=0, head=None, again=False, prepared=True):
        """The committed and uncommitted halves of what the round logged, each None when absent."""
        work = tc.work_units
        head = head or (self.head(pr) if pr else "")
        if not again:
            self.candidate = tc.Candidate(pr, head, "Algebra", rebase_budget_key="rebase-test")
        opened = [
            tc.PRInfo(n, self.head(n), f"pr-{n}", "o", "r", False, "CONFLICTING", "a", True, False) for n in (7, 8)
        ]
        survey = tc.Survey(worker_id="test", open_prs=opened, me_login="me")
        counters = types.SimpleNamespace(read=lambda _: 0, write=lambda *_: None, incr=lambda _: None)
        worker = types.SimpleNamespace(
            cfg=self.cfg,
            counters=counters,
            gh=types.SimpleNamespace(
                pr_view=lambda *_: None, rebase_request_body=lambda *_: None, rebase_requested=lambda *_: False
            ),
            rs=types.SimpleNamespace(bust=lambda _: None),
            claims=types.SimpleNamespace(begin_branch_work=lambda *_a, **_k: True),
        )
        opts = tc.RoundOpts(only=[stage], agent="claude", work_model="claude", sandbox_host=True, dry_run=False)

        def gh_run(argv, cwd):
            git(cwd, "fetch", "-q", "origin", f"pr-{argv[3]}")
            return git(cwd, "checkout", "-q", "--force", "-B", f"local-{argv[3]}", "FETCH_HEAD")

        def agent(checkout, *_args, **_kwargs):
            self.play(checkout, steps)
            return 0

        def fetch_ref(_repo, dest):
            Path(dest).mkdir(parents=True, exist_ok=True)
            return True

        lines.clear()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, self.env))
            for name, value in (
                ("log", lambda m: lines.append(str(m))),
                ("gh_run", gh_run),
                ("run_agent_host", agent),
                ("fetch_ref", fetch_ref),
                ("ensure_fork", lambda: "me/TauCeti"),
                ("avoid_list", lambda *_: "none"),
                ("claims_repo", lambda: "me/TauCeti"),
                ("_still_actionable", lambda *_a, **_k: True),
                ("_host_agent_binary", lambda *_: "python3"),
                ("_check_stage_read_quota", lambda _: None),
                ("_progress_snapshot", lambda *_: {}),
                ("_progressed", lambda *_: True),
                ("report_runtime", lambda *_a, **_k: None),
                *(() if prepared else (("prepare_checkout", lambda *_a, **_k: False),)),
            ):
                stack.enter_context(patch.object(work, name, value))
            stack.enter_context(patch.object(tc.agents, "CHECKOUT_URL", str(self.origin)))
            stack.enter_context(patch("tauceti_worker.round_worktrees.FETCH_INTERVAL", 0))
            stack.enter_context(patch("tauceti_worker.claude_api.api_mode", return_value=False))
            stack.enter_context(
                patch("tauceti_worker.claude_api.api_context", side_effect=lambda *_a, **_k: contextlib.nullcontext())
            )
            stack.enter_context(patch("tauceti_worker.self_tested_label.label_round_pushes", return_value=[]))
            work.dispatch(stage, worker, survey, self.candidate, opts)
        halves = {"committed": None, "uncommitted": None}
        half = None
        for line in lines:
            if line.startswith("  files "):
                half = "committed" if "committed this round" in line else "uncommitted"
                halves[half] = []
            elif half and line.startswith("    "):
                # With conflicts the whole line counts: a mark on the files in conflict, no line counts.
                name = line.strip() if any(ln.endswith(" | conflict") for ln in lines) else line.split("|")[0].strip()
                halves[half].append(name if half == "committed" else name.split()[-1])
            else:
                half = None
        committed = halves["committed"]
        if committed and re.match(r"\d+ files? changed", committed[-1]):
            committed.pop()  # git's summary line
        return committed and sorted(committed), halves["uncommitted"] and sorted(halves["uncommitted"])


def dispatched_rounds(root: Path, worktrees: str):
    rounds = Rounds(root, worktrees)
    mode = "worktree" if worktrees == "1" else "clone"

    def expect(name, got, committed, uncommitted=None):
        check(f"{mode}: {name}" + ("" if got == (committed, uncommitted) else f" (got {got})"), got[0] == committed)
        check(f"{mode}: ...and its uncommitted files", got[1] == uncommitted)

    commit = ["add -A", "commit -qm work"]
    expect(
        "a first roadmap round lists its commit",
        rounds.round("roadmap", ["checkout -qb a", {"a.txt": "a\n"}, *commit]),
        ["a.txt"],
    )
    rounds.main_gains({"others2.txt": "x\n"})
    expect(
        "a roadmap round on a checkout left at an older main",
        rounds.round("roadmap", ["checkout -qb b", {"b.txt": "b\n"}, *commit]),
        ["b.txt"],
    )
    expect("a roadmap round that commits nothing", rounds.round("roadmap", []), None)
    expect("a fix round", rounds.round("fix", [{"fix8.txt": "f\n"}, *commit], pr=8), ["fix8.txt"])
    expect(
        "a fix round on a checkout left on another PR's branch, with two commits and a leftover",
        rounds.round("fix", [{"f1.txt": "f\n"}, *commit, {"f2.txt": "f\n"}, *commit, {"left.txt": "l\n"}], pr=7),
        ["f1.txt", "f2.txt"],
        ["left.txt"],
    )
    expect(
        "a round whose checkout is never ready reports only the leftover",
        rounds.round("fix", [], pr=7, again=True, prepared=False),
        None,
        ["left.txt"],
    )
    expect("a round whose PR moved starts no agent", rounds.round("fix", [], pr=7, head="f" * 40), None)
    expect(
        "an amended commit",
        rounds.round("fix", [{"f1.txt": "f\n"}, "add -A", "commit -q --amend --no-edit"], pr=7),
        ["f1.txt"],
    )
    expect("a round that ends back on main", rounds.round("fix", ["checkout -q --detach origin/main"], pr=7), None)

    def main_moves():
        rounds.main_gains({"others3.txt": "x\n"})

    merge = [main_moves, "fetch -q origin", "merge -q --no-edit origin/main"]
    expect("a merge of main alone", rounds.round("fix", merge, pr=7), None)
    expect("a fix that also merges main", rounds.round("fix", [*merge, {"f.txt": "f\n"}, *commit], pr=7), ["f.txt"])
    rounds.main_gains({"shared.txt": "main\n"})
    resolve = [{"shared.txt": "both\n"}, "add -A"]
    expect(
        "a merge of main with a conflict lists the resolved file",
        rounds.round("rebase", [*merge[1:], *resolve, "commit -qm merge"], pr=7),
        ["shared.txt | conflict"],
    )
    expect(
        "a rebase onto main with a conflict likewise",
        rounds.round("rebase", ["rebase -q origin/main", *resolve, "-c core.editor=true rebase --continue"], pr=7),
        ["shared.txt | conflict"],
    )
    expect("a clean rebase onto main", rounds.round("rebase", ["rebase -q origin/main"], pr=8), None)

    # A round that ends in the middle of a rebase: HEAD lacks the PR's commits not replayed yet.
    rounds.play(rounds.origin, ["checkout -qB pr-7 main", {"first.txt": "1\n"}, *commit])
    rounds.play(rounds.origin, [{"shared.txt": "pr\n", "later.txt": "2\n"}, *commit, "checkout -q main"])
    rounds.main_gains({"shared.txt": "main again\n"})

    def expect_note(present):
        noted = "  a rebase is still in progress: files committed this round are not listed" in lines
        check(f"{mode}: ...and {'says' if present else 'does not say'} that a rebase is in progress", noted is present)

    stopped = ["later.txt", "shared.txt"]
    expect("a rebase left at a conflict", rounds.round("rebase", ["rebase -q origin/main"], pr=7), None, stopped)
    expect_note(True)
    expect(
        "a rebase with the apply backend left at a conflict",
        rounds.round("rebase", ["rebase --quit", "rebase -q --apply origin/main"], pr=7),
        None,
        stopped,
    )
    expect_note(True)

    # Git keeps the rebase's state until `git rebase --continue`, also when HEAD is already complete.
    committed = [{"shared.txt": "both\n"}, "add -A", "commit -qm resolved"]
    give_up = [("reset", "-q", "--hard", rounds.head(7)), "merge -q --no-edit origin/main"]
    for backend in ("--merge", "--apply"):
        start = ["rebase --quit", f"rebase -q {backend} origin/main"]
        for name, steps in (
            ("finished with a commit", [*start, *committed]),
            ("given up for a merge of main", [*start, *give_up, *committed]),
        ):
            expect(f"a rebase {backend} {name}", rounds.round("rebase", steps, pr=7), ["shared.txt | conflict"])
            expect_note(False)
    rounds.play(rounds.origin, ["checkout -q pr-7", {"last.txt": "3\n"}, *commit, "checkout -q main"])
    amend = [{"next.txt": "n\n"}, "add -A", "commit -q --amend --no-edit"]  # HEAD no longer contains the PR's head
    for backend in ("--merge", "--apply"):
        start = ["rebase --quit", f"rebase -q {backend} origin/main"]
        give_up = [("reset", "-q", "--hard", rounds.head(7)), "merge -q --no-edit origin/main"]
        expect(
            f"a rebase {backend} given up with a commit left to replay",
            rounds.round("rebase", [*start, *give_up, *committed], pr=7),
            ["shared.txt | conflict"],
        )
        expect_note(False)
        name = f"a rebase {backend} with a commit left to replay"
        expect(name, rounds.round("rebase", [*start, *committed], pr=7), None)
        expect_note(True)
        # A clone keeps that rebase's state.
        expect("the next round, on its own branch", rounds.round("fix", amend, pr=8), ["next.txt"])
        expect_note(False)
    rounds.play(rounds.origin, ["checkout -q pr-7", "reset -q --hard HEAD~1", "checkout -q main"])

    patches = str(root / "patches")
    export = ("format-patch", "-q", "-2", "--numbered-files", "-o", patches, "origin/pr-7")
    expect(
        "an amended commit with patches applied up to a conflict",
        rounds.round(
            "fix",
            [
                "rebase --quit",
                "checkout -q --detach",
                *amend,
                export,
                ("am", "-q", "-3", f"{patches}/1", f"{patches}/2"),
            ],
            pr=8,
        ),
        ["first.txt", "next.txt"],
        stopped,
    )
    expect_note(False)

    # The branch the worker authors against need not be main.
    rounds.play(rounds.origin, ["checkout -qb develop", {"develop.txt": "d\n"}, *commit, "checkout -q main"])
    rounds.env["TAUCETI_BASE_BRANCH"] = "develop"
    expect(
        "a merge of another base branch",
        rounds.round("fix", ["merge -q --no-edit origin/develop", {"f.txt": "f\n"}, *commit], pr=8),
        ["f.txt"],
    )
    del rounds.env["TAUCETI_BASE_BRANCH"]

    # Conflicts of structure leave no markers in git's merged tree, or a file under a made-up name there.
    text = "".join(f"{n}\n" for n in range(20))
    dropped = ["rm -q --cached --ignore-unmatch link link~HEAD link~origin_main", "clean -fdq"]
    child = [("rm", "-q", "d f.txt"), {"d f.txt/child.txt": "c\n"}]
    for name, start, on_pr, on_main, resolve, expected in (
        (
            "a file main deleted, kept, with another edit",
            {"gone.txt": text},
            [{"gone.txt": text + "pr\n"}],
            ["rm -q gone.txt"],
            [{"mine.txt": "m\n"}],
            ["gone.txt | conflict", "mine.txt"],
        ),
        (
            "a file main deleted, deleted",
            {"gone2.txt": text},
            [{"gone2.txt": text + "pr\n"}],
            ["rm -q gone2.txt"],
            ["rm -q gone2.txt"],
            ["gone2.txt | conflict"],
        ),
        (
            "a file main made a directory, dropped",
            {"d f.txt": text},
            [{"d f.txt": text + "pr\n"}],
            child,
            [("rm", "-q", "d f.txt~HEAD")],
            ["d f.txt | conflict"],
        ),
        (
            "a file main made a directory, kept",
            {"df.txt": text},
            [{"df.txt": text + "pr\n"}],
            ["rm -q df.txt", {"df.txt/child.txt": "c\n"}],
            ["rm -qrf df.txt", "add -A", "mv df.txt~HEAD df.txt"],
            ["df.txt | conflict", "df.txt/child.txt"],
        ),
        (
            "a renamed file main deleted",
            {"old.txt": text},
            [("mv", "old.txt", "new name.txt")],
            ["rm -q old.txt"],
            [],
            ["new name.txt | conflict"],
        ),
        (
            "a file renamed on both sides",
            {"r.txt": text},
            ["mv r.txt r-pr.txt"],
            ["mv r.txt r-main.txt"],
            ["rm -q r-main.txt"],
            ["r-main.txt | conflict", "r-pr.txt | conflict"],
        ),
        (
            "a file added on both sides",
            {},
            [{"both~added.txt": "pr\n"}],
            [{"both~added.txt": "main\n"}],
            [{"both~added.txt": "both\n"}],
            ["both~added.txt | conflict"],
        ),
        (
            "a file added with two modes",
            {},
            [{"mode.txt": text}, "add -A", "update-index --chmod=+x mode.txt", "commit -qm mode", "reset -q --hard"],
            [{"mode.txt": text}],
            [],
            ["mode.txt | conflict"],
        ),
        (
            "a link main added as a file",
            {},
            [{"link": Path("others.txt")}],
            [{"link": "main\n"}],
            [*dropped, {"link": "both\n"}],
            ["link | conflict"],
        ),
        (
            "a file main added to a directory the PR renamed, moved along",
            {"was/a.txt": text},
            ["mv was now"],
            [{"was/b.txt": "b\n"}],
            [],
            ["now/b.txt | conflict"],
        ),
        (
            "the same, put back",
            {"was2/a.txt": text},
            ["mv was2 now2"],
            [{"was2/b.txt": "b\n"}],
            ["add -A", {"was2/b.txt": "b\n"}, "rm -qf now2/b.txt"],
            ["was2/b.txt | conflict"],
        ),
        (
            "the same, deleted",
            {"was3/a.txt": text},
            ["mv was3 now3"],
            [{"was3/b.txt": "b\n"}],
            ["rm -qf now3/b.txt"],
            ["was3/b.txt | conflict"],
        ),
        (
            "the same, moved elsewhere",
            {"was4/a.txt": text},
            ["mv was4 now4"],
            [{"was4/b.txt": "b\n"}],
            ["add -A", "mv now4/b.txt b4.txt"],
            ["b4.txt", "was4/b.txt | conflict"],
        ),
        (
            "a file main renamed into a directory the PR renamed, deleted",
            {"was5/a.txt": text, "x5.txt": "x5\n" + text},
            ["mv was5 now5"],
            ["mv x5.txt was5/x5.txt"],
            ["rm -qf now5/x5.txt"],
            ["was5/x5.txt | conflict"],
        ),
        (
            "the same, where the PR had deleted the file",
            {"was6/a.txt": text, "x6.txt": "x6\n" + text},
            ["mv was6 now6", "rm -q x6.txt"],
            ["mv x6.txt was6/x6.txt"],
            ["rm -qf now6/x6.txt"],
            ["was6/x6.txt | conflict"],
        ),
        (
            "a file main added to it that the PR also added there",
            {"was7/a.txt": text},
            ["mv was7 now7", {"now7/b.txt": "pr\n"}],
            [{"was7/b.txt": "b\n"}],
            [{"now7/b.txt": "both\n"}],
            ["now7/b.txt | conflict"],
        ),
        (
            "a file main added to both directories, left there",
            {"was0/a.txt": text},
            ["mv was0 now0"],
            [{"was0/b.txt": "b\n", "now0/b.txt": "n\n"}],
            [],
            ["now0/b.txt | conflict", "was0/b.txt | conflict"],
        ),
        (
            "two files main added that the PR's renames would put in one place, left there",
            {"was8/a.txt": text, "was9/c.txt": "c\n" + text},
            [{"now8/n.txt": "n\n"}, "mv was8/a.txt now8/a.txt", "mv was9/c.txt now8/c.txt"],
            [{"was8/b.txt": "8\n", "was9/b.txt": "9\n"}],
            [],
            ["was8/b.txt | conflict", "was9/b.txt | conflict"],
        ),
        (
            "a file main added to a directory the PR split, left there",
            {"split/a.txt": text, "split/c.txt": "c\n" + text},
            [{"half1/n.txt": "1\n", "half2/n.txt": "2\n"}, "mv split/a.txt half1/a.txt", "mv split/c.txt half2/c.txt"],
            [{"split/b.txt": "b\n"}],
            [],
            ["split/b.txt | conflict"],
        ),
        (
            "a file renamed onto one main added",
            {"from.txt": text},
            ["mv from.txt onto.txt"],
            [{"onto.txt": "main\n"}],
            [{"onto.txt": "both\n"}],
            ["onto.txt | conflict"],
        ),
        (
            "a renamed file main deleted, deleted",
            {"old2.txt": text},
            ["mv old2.txt new2.txt"],
            ["rm -q old2.txt"],
            ["rm -qf new2.txt"],
            ["new2.txt | conflict"],
        ),
        (
            "a file renamed on both sides, deleted",
            {"r2.txt": text},
            ["mv r2.txt r2-pr.txt"],
            ["mv r2.txt r2-main.txt"],
            ["rm -qf r2-pr.txt r2-main.txt r2.txt"],
            ["r2-main.txt | conflict", "r2-pr.txt | conflict"],
        ),
        (
            "a link main added as a file, deleted",
            {},
            [{"link2": Path("others.txt")}],
            [{"link2": "main\n"}],
            ["rm -q --cached --ignore-unmatch link2 link2~HEAD link2~origin_main", "clean -fdq"],
            ["link2 | conflict"],
        ),
        (
            "a binary file",
            {"b.bin": "\0one"},
            [{"b.bin": "\0pr"}],
            [{"b.bin": "\0main"}],
            ["checkout --ours b.bin"],
            ["b.bin | conflict"],
        ),
    ):
        expect("a conflict over " + name, rounds.conflict(start, on_pr, on_main, resolve), expected)


def main():
    for worktrees in ("0", "1"):
        with tempfile.TemporaryDirectory() as tmp:
            dispatched_rounds(Path(tmp), worktrees)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        repo = fresh_repo(root)
        head = git(repo, "rev-parse", "HEAD").stdout.strip()

        candidate = tc.Candidate(1, head)
        cfg = types.SimpleNamespace(checkout=repo, home=repo.parent / "home", quota_cache=repo.parent / "quota")
        check(
            "an unchanged candidate can yield to other work",
            tc.work_units._candidate_checkout_unchanged(cfg, candidate),
        )
        check(
            "roadmap work is never discarded as a declined PR",
            not tc.work_units._candidate_checkout_unchanged(cfg, tc.Candidate(0, head)),
        )
        (repo / "unpublished.txt").write_text("retained work\n")
        check(
            "uncommitted work prevents declining the candidate",
            not tc.work_units._candidate_checkout_unchanged(cfg, candidate),
        )
        git(repo, "add", "unpublished.txt")
        git(repo, "commit", "-qm", "retained publication")
        check(
            "unpublished commits prevent declining the candidate",
            not tc.work_units._candidate_checkout_unchanged(cfg, candidate),
        )
        git(repo, "reset", "--hard", head)

        # Exercise the actual dispatch/cascade: a paid no-change fix consumes
        # its target allowance but does not stop another actionable PR.
        cfg.wid, cfg.logdir, cfg.state = "test", root / "logs", root / "state"
        counts, attempts = {}, []
        counters = types.SimpleNamespace(
            read=lambda key: counts.get(key, 0),
            write=lambda key, value: counts.__setitem__(key, value),
        )
        worker = types.SimpleNamespace(cfg=cfg, counters=counters, gh=None, rs=None)
        survey = tc.Survey(worker_id="test")
        survey.needs_fix.actionable = [candidate, tc.Candidate(2, head)]
        opts = tc.RoundOpts(only=["fix"], agent="claude", work_model="claude", sandbox_host=True, dry_run=False)

        def fake_fix(_w, _sv, c, _opts, _bubble):
            attempts.append(c.pr)
            key = f"fix-{c.pr}-{c.head[:12]}"
            counters.write(key, counters.read(key) + 1)
            return 0

        with (
            patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": str(root / "shared")}),
            patch.object(tc.work_units, "mirror_creds"),
            patch.object(tc.work_units, "survey", return_value=survey),
            patch.object(tc.work_units, "spread_candidates", side_effect=lambda cs: cs),
            # Fix candidates are otherwise an age-weighted random permutation.
            patch.object(tc.work_units, "age_spread", side_effect=lambda cs: cs),
            patch.object(tc.work_units, "_still_actionable", return_value=True),
            patch.object(tc.work_units, "_host_agent_binary", return_value="python3"),
            patch.object(tc.work_units, "_progress_snapshot", return_value={}),
            patch.object(tc.work_units, "_progressed", side_effect=lambda _w, c, _pre: c.pr == 2),
            patch.object(tc.work_units, "do_fix", side_effect=fake_fix),
            patch("tauceti_worker.github_transport.observed_budget", return_value={}),
            patch("tauceti_worker.claude_api.api_mode", return_value=False),
            patch("tauceti_worker.claude_api.api_context", side_effect=lambda *_a, **_k: contextlib.nullcontext()),
        ):
            check(
                "no-change target falls through to another actionable target",
                tc.work_units.run_round(worker, opts) == 0 and attempts == [1, 2],
            )
            check("the no-change target attempt stays charged", counters.read(f"fix-1-{head[:12]}") == 1)
            # Retain unfinished local edits instead of switching checkouts.
            (repo / "retained.txt").write_text("unfinished\n")
            try:
                tc.work_units.dispatch("fix", worker, survey, candidate, opts)
            except tc.NoProgress:
                check("unpublished edits retain the recovery path", True)
            else:
                check("unpublished edits retain the recovery path", False)
            (repo / "retained.txt").unlink()
            from tauceti_worker.github_outbox import directory

            pending = directory() / "retained.json"
            pending.parent.mkdir(parents=True, exist_ok=True)
            pending.write_text("{}")
            check(
                "pending publications prevent declining the candidate",
                not tc.work_units._candidate_checkout_unchanged(cfg, candidate),
            )
            pending.unlink()
            # A roadmap-fork intent has no unpublished work for this PR. It
            # must not strand a clean maintenance checkout in global backoff.
            pending.write_text(json.dumps({"argv": ["repo", "fork", "TauCetiProject/TauCetiRoadmap"]}))
            check(
                "unrelated publication permits other PR work",
                tc.work_units._candidate_checkout_unchanged(cfg, candidate),
            )
            pending.write_text(json.dumps({"argv": ["pr", "comment", "1", "--repo", "TauCetiProject/TauCeti"]}))
            check(
                "same-PR publication retains its recovery path",
                not tc.work_units._candidate_checkout_unchanged(cfg, candidate),
            )
            pending.write_text(json.dumps({"argv": ["pr", "comment", "2", "--repo", "TauCetiProject/TauCeti"]}))
            check(
                "another PR publication does not stall this checkout",
                tc.work_units._candidate_checkout_unchanged(cfg, candidate),
            )
            pending.write_text(json.dumps({"argv": ["pr", "comment", "--body", "pending"], "context": {"pr": "1"}}))
            check(
                "same-PR branch-relative publication is retained",
                not tc.work_units._candidate_checkout_unchanged(cfg, candidate),
            )
            pending.unlink()

        # Closing a superseded PR is progress even without a push/comment;
        # a stale merged/closed snapshot is not a new state transition.
        for before, after, expected in (
            ("OPEN", "CLOSED", True),
            ("OPEN", "MERGED", True),
            ("OPEN", "OPEN", False),
            ("CLOSED", "CLOSED", False),
        ):
            gh = types.SimpleNamespace(
                pr_progress_state=lambda _, after=after: {"head": head, "ncomments": 0, "state": after}
            )
            pre = {"head": head, "ncomments": 0, "state": before}
            with patch.object(tc.work_units, "_round_mutated", return_value="closure" if expected else None):
                check(
                    "PR transition " + before + " -> " + after,
                    tc.work_units._progressed_direct(types.SimpleNamespace(gh=gh), candidate, pre) == expected,
                )

        for state, changed_head, expected in (("OPEN", head, False), ("CLOSED", head, True), ("OPEN", "b" * 40, True)):
            gh = types.SimpleNamespace(
                pr_progress_state=lambda _, state=state, changed_head=changed_head: {
                    "head": changed_head,
                    "ncomments": 1,
                    "state": state,
                }
            )
            pre = {"head": head, "ncomments": 0, "state": "OPEN", "require_push": True}
            if changed_head != head:
                pre["published"] = changed_head
            with patch.object(
                tc.work_units, "_round_mutated", return_value="closure" if state == "CLOSED" else "reply"
            ):
                check(
                    "final resolution requires push or closure: " + state,
                    tc.work_units._progressed_direct(types.SimpleNamespace(gh=gh), candidate, pre) == expected,
                )

        # A finding that only the PR description can answer (a quality-pass report) leaves no source
        # change to push. Replacing the description and replying on its thread completes even the
        # final attempt; a reply alone, or nothing, still does not.
        gh = types.SimpleNamespace(pr_progress_state=lambda _: {"head": head, "ncomments": 1, "state": "OPEN"})
        pre = {"head": head, "ncomments": 0, "state": "OPEN", "require_push": True}
        for mutated, expected in (("description-reply", True), ("reply", False), (None, False)):
            with patch.object(tc.work_units, "_round_mutated", return_value=mutated):
                check(
                    "final resolution accepts a description repair with its reply: " + str(mutated),
                    tc.work_units._progressed_direct(types.SimpleNamespace(gh=gh), candidate, pre) == expected,
                )
        final = tc.work_units.FINAL_ATTEMPT_INSTRUCTION
        check(
            "the final-attempt instruction keeps its rule and names the exception",
            "A comment alone does not complete this attempt" in final
            and "update the description and reply on the finding's thread" in final,
        )

        from tauceti_worker import github_transport as transport

        gh = types.SimpleNamespace(
            pr_progress_state=lambda _: {
                "head": "b" * 40 if transport.direct_reads() else head,
                "ncomments": 0,
                "state": "OPEN",
            }
        )
        baseline = tc.work_units._progress_snapshot(types.SimpleNamespace(gh=gh), candidate)
        check("baseline bypasses the stale mirror", baseline["head"] == "b" * 40)
        check(
            "an earlier push is not this round's progress",
            tc.work_units._progressed(types.SimpleNamespace(gh=gh), candidate, baseline) is False,
        )
        check(
            "an unattributed head change stays unknown",
            tc.work_units._progressed(
                types.SimpleNamespace(gh=gh), candidate, {"head": head, "ncomments": 0, "state": "OPEN"}
            )
            is None,
        )
        journal = root / "mutations.jsonl"
        journal.write_text("")
        with patch.dict(os.environ, TAUCETI_FLEET_EVENTS=str(journal), TAUCETI_FLEET_MACHINE_ID="test"):
            baseline = {
                "head": "b" * 40,
                "ncomments": 0,
                "state": "OPEN",
                "round_id": "this-round",
                "mutation_cursor": tc.work_units._mutation_cursor(),
            }
            from tauceti_worker import fleet_events

            command = {"argv": ["pr", "comment", "1", "--repo", "TauCetiProject/TauCeti"], "created": 1}
            with patch.dict(os.environ, TAUCETI_ACTIVITY_ROUND_ID="other-round"):
                fleet_events.mutation(
                    command | {"context": {"activity": {"round_id": "other-round"}}},
                    types.SimpleNamespace(stdout=""),
                )
            check("a peer's reply is not attributed", tc.work_units._round_mutated(candidate, baseline) is None)
            with patch.dict(os.environ, TAUCETI_ACTIVITY_ROUND_ID="this-round"):
                fleet_events.mutation(
                    command
                    | {
                        "created": 2,
                        "context": {"activity": {"round_id": "this-round"}},
                        "argv": [
                            "api",
                            "-X",
                            "POST",
                            "repos/TauCetiProject/TauCeti/pulls/1/comments/42/replies",
                            "--repo",
                            "TauCetiProject/TauCeti",
                        ],
                    },
                    types.SimpleNamespace(stdout=""),
                )
            check("this round's reply is attributed", tc.work_units._round_mutated(candidate, baseline) == "reply")
            check(
                "a confirmed reply remains useful",
                tc.work_units._progressed(types.SimpleNamespace(gh=gh), candidate, baseline) is True,
            )
            baseline["mutation_cursor"] = tc.work_units._mutation_cursor()
            for method in ("DELETE", "PATCH"):
                with patch.dict(os.environ, TAUCETI_ACTIVITY_ROUND_ID="this-round"):
                    fleet_events.mutation(
                        command
                        | {
                            "created": method,
                            "context": {"activity": {"round_id": "this-round"}},
                            "argv": [
                                "api",
                                "-X",
                                method,
                                "repos/TauCetiProject/TauCeti/pulls/1/comments/42",
                                "--repo",
                                "TauCetiProject/TauCeti",
                            ],
                        },
                        types.SimpleNamespace(stdout=""),
                    )
                check(method + " is not a new reply", tc.work_units._round_mutated(candidate, baseline) is None)

            def record(created, argv, round_id="this-round"):
                # The journal takes an action's round from the command's own context.
                context = {"activity": {"round_id": round_id}}
                with patch.dict(os.environ, TAUCETI_ACTIVITY_ROUND_ID=round_id):
                    fleet_events.mutation(
                        command | {"created": created, "argv": argv, "context": context},
                        types.SimpleNamespace(stdout=""),
                    )

            edit = ["pr", "edit", "1", "--repo", "TauCetiProject/TauCeti", "--body-file", "/tmp/body.md"]
            reply = ["api", "-X", "POST", "repos/TauCetiProject/TauCeti/pulls/1/comments/42/replies"]
            final = baseline | {"require_push": True}
            baseline["mutation_cursor"] = final["mutation_cursor"] = tc.work_units._mutation_cursor()
            record("label", ["pr", "edit", "1", "--repo", "TauCetiProject/TauCeti", "--add-label", "x"])
            record("peer-edit", edit, round_id="other-round")
            record("reply-1", reply)
            check(
                "a reply without this round's description edit stays a reply",
                tc.work_units._round_mutated(candidate, final) == "reply",
            )
            check(
                "a reply alone does not complete a final attempt",
                tc.work_units._progressed(types.SimpleNamespace(gh=gh), candidate, final) is False,
            )
            baseline["mutation_cursor"] = final["mutation_cursor"] = tc.work_units._mutation_cursor()
            record("edit", edit)
            check(
                "a description edit alone is not a publication",
                tc.work_units._round_mutated(candidate, final) is None,
            )
            record("reply-2", reply)
            check(
                "a description edit with its reply is attributed",
                tc.work_units._round_mutated(candidate, final) == "description-reply",
            )
            check(
                "a description repair with its reply completes a final attempt",
                tc.work_units._progressed(types.SimpleNamespace(gh=gh), candidate, final) is True,
            )
            check(
                "and an ordinary one",
                tc.work_units._progressed(types.SimpleNamespace(gh=gh), candidate, baseline) is True,
            )
            baseline["mutation_cursor"] = final["mutation_cursor"] = tc.work_units._mutation_cursor()
            record("rest-edit", ["api", "-X", "PATCH", "repos/TauCetiProject/TauCeti/pulls/1", "-f", "body=new text"])
            record("reply-3", reply)
            check(
                "the REST form of a description edit counts the same",
                tc.work_units._round_mutated(candidate, final) == "description-reply",
            )
            baseline["mutation_cursor"] = tc.work_units._mutation_cursor()
            journal.unlink()
            check(
                "missing journal leaves observation unknown", tc.work_units._round_mutated(candidate, baseline) is None
            )
            journal.write_text("[]\n")
            baseline["mutation_cursor"] = (str(journal), journal.stat().st_ino, 0)
            check("malformed journal stays nonblocking", tc.work_units._round_mutated(candidate, baseline) is None)
        check(
            "claimed bubble uses its current direct baseline",
            tc.work_units._progressed(
                types.SimpleNamespace(gh=gh),
                candidate,
                {"head": head, "ncomments": 0, "state": "OPEN", "claimed_bubble": True},
            )
            is True,
        )

        # The journal is optional and best effort, so it cannot be what completes a final attempt.
        # Without its answer the same repair is read from the PR: the description's edit time moved,
        # a comment was added, and the source says both are this account's.
        class Source:
            def __init__(self, reports_edits=True):
                self.edited, self.ncomments, self.repair, self.asked = None, 0, True, []
                self.reports_edits = reports_edits

            def pr_progress_state(self, _pr):
                state = {"head": head, "ncomments": self.ncomments, "state": "OPEN"}
                return state | {"edited": self.edited} if self.reports_edits else state

            def pr_description_repair(self, pr, edited, ncomments):
                self.asked.append((pr, edited, ncomments))
                return self.repair

        def final_attempt(edit=True, reply=True, repair=True, final=True, source=None):
            source = source or Source()
            w = types.SimpleNamespace(gh=source)
            pre = tc.work_units._progress_snapshot(w, candidate)
            pre["require_push"] = final
            if edit:
                source.edited = "2026-11-13T12:00:00Z"
            source.ncomments += reply
            source.repair = repair
            return tc.work_units._progressed(w, candidate, pre), pre["mutation_cursor"], source.asked

        with patch.dict(os.environ):
            os.environ.pop("TAUCETI_FLEET_EVENTS", None)
            check("with the journal unset, a description repair completes a final attempt", final_attempt()[0] is True)
            check("...read from the PR, from where the round began", final_attempt()[1:] == (None, [(1, None, 0)]))
            check("a reply alone still does not", final_attempt(edit=False) == (False, None, []))
            check("nor a description edit alone", final_attempt(reply=False) == (False, None, []))
            check("a peer's edit or reply is not this round's", final_attempt(repair=False)[0] is False)
            check("a repair that cannot be read stays unknown", final_attempt(repair=None)[0] is None)
            check(
                "a source that reports no edit time answers as before",
                final_attempt(source=Source(reports_edits=False)) == (False, None, []),
            )
            check("an ordinary round is judged as before", final_attempt(final=False) == (None, None, []))
        with patch.dict(os.environ, TAUCETI_FLEET_EVENTS=str(root / "absent.jsonl"), TAUCETI_FLEET_MACHINE_ID="test"):
            check("with the journal missing when the round began, likewise", final_attempt()[:2] == (True, None))
            check("...and a reply alone still does not", final_attempt(edit=False)[0] is False)
        journal.write_text("")
        with patch.dict(os.environ, TAUCETI_FLEET_EVENTS=str(journal), TAUCETI_FLEET_MACHINE_ID="test"):
            # The journal recorded this round's reply and lost its description edit.
            source = Source()
            lost = {"head": head, "ncomments": 0, "state": "OPEN", "edited": None, "require_push": True}
            lost |= {"round_id": "this-round", "mutation_cursor": tc.work_units._mutation_cursor()}
            record("reply-4", reply)
            source.edited, source.ncomments = "2026-11-13T12:00:00Z", 1
            check("the journal has the reply alone", tc.work_units._round_mutated(candidate, lost) == "reply")
            check(
                "a journal that lost the edit does not hide the repair",
                tc.work_units._progressed(types.SimpleNamespace(gh=source), candidate, lost) is True,
            )

        # The source's own answer, from one request for the PR's edit time, editor and newest comments.
        from tauceti_worker import github

        def written(*comments, total=None):
            nodes = [{"createdAt": at, "author": {"login": who} if who else None} for who, at in comments]
            return {"totalCount": len(nodes) if total is None else total, "nodes": nodes}

        def pull(edited, editor, issue=(), threads=(), nthreads=None):
            return {
                "lastEditedAt": edited,
                "editor": {"login": editor} if editor else None,
                "comments": written(*issue),
                "reviewThreads": {
                    "totalCount": len(threads) if nthreads is None else nthreads,
                    "nodes": [{"comments": written(*thread)} for thread in threads],
                },
            }

        def repaired(pull_request, edited=None, ncomments=1, **answer):
            payload = {"data": {"viewer": {"login": "worker"}, "repository": {"pullRequest": pull_request}}} | answer
            client = types.SimpleNamespace(
                repo="TauCetiProject/TauCeti",
                _gh=lambda _args: types.SimpleNamespace(returncode=0, stdout=json.dumps(payload)),
            )
            return github.GitHub.pr_description_repair(client, 1, edited, ncomments)

        finding, later = ("reviewer", "2026-11-13T10:00:00Z"), "2026-11-13T12:05:00Z"
        check(
            "this account's edit and its reply on the thread are a repair",
            repaired(pull("2026-11-13T12:00:00Z", "Worker", threads=[[finding, ("worker", later)]])) is True,
        )
        check(
            "an earlier edit is not this round's",
            repaired(
                pull("2026-11-13T09:00:00Z", "worker", threads=[[finding, ("worker", later)]]), "2026-11-13T09:00:00Z"
            )
            is False,
        )
        check(
            "nor a description never edited",
            repaired(pull(None, None, threads=[[finding, ("worker", later)]])) is False,
        )
        check(
            "a peer's edit is not attributed",
            repaired(pull("2026-11-13T12:00:00Z", "peer", threads=[[finding, ("worker", later)]])) is False,
        )
        check(
            "a peer's reply is not attributed",
            repaired(pull("2026-11-13T12:00:00Z", "worker", threads=[[finding, ("peer", later)]])) is False,
        )
        check(
            "nor a deleted account's",
            repaired(pull("2026-11-13T12:00:00Z", "worker", threads=[[finding, (None, later)]])) is False,
        )
        check(
            "this account's comment from before the round is not its reply",
            repaired(pull("2026-11-13T12:00:00Z", "worker", [("worker", "2026-11-13T09:00:00Z")], [[("peer", later)]]))
            is False,
        )
        check(
            "its reply counts among several new comments",
            repaired(
                pull(
                    "2026-11-13T12:00:00Z", "worker", [finding, ("worker", "2026-11-13T12:01:00Z")], [[("peer", later)]]
                )
            )
            is True,
        )
        crowded = pull("2026-11-13T12:00:00Z", "worker", threads=[[("worker", later)] * 10])
        crowded["reviewThreads"]["nodes"][0]["comments"]["totalCount"] = 12
        check("more new comments than the request shows stay unknown", repaired(crowded) is None)
        check(
            "and so do more threads than it shows",
            repaired(pull("2026-11-13T12:00:00Z", "worker", threads=[[finding, ("worker", later)]], nthreads=101))
            is None,
        )
        check(
            "a rejected query is unknown",
            repaired(pull("2026-11-13T12:00:00Z", "worker", threads=[[finding, ("worker", later)]]), errors=[{}])
            is None,
        )
        check("a missing PR is unknown", repaired(None) is None)
        failed = types.SimpleNamespace(repo="o/r", _gh=lambda _args: types.SimpleNamespace(returncode=1, stdout=""))
        check("a failed read is unknown", github.GitHub.pr_description_repair(failed, 1, None, 0) is None)

        def progress_state(pull_request):
            payload = {"data": {"repository": {"pullRequest": pull_request}}}
            client = types.SimpleNamespace(
                repo="TauCetiProject/TauCeti",
                _gh=lambda _args: types.SimpleNamespace(returncode=0, stdout=json.dumps(payload)),
            )
            with transport.read_context(direct=True):
                return github.GitHub.pr_progress_state(client, 1)

        counted = {"headRefOid": head, "state": "OPEN", "comments": {"totalCount": 2}}
        counted["reviewThreads"] = {"totalCount": 1, "nodes": [{"comments": {"totalCount": 3}}]}
        check(
            "the progress read carries the description's edit time",
            progress_state(counted | {"lastEditedAt": "2026-11-13T12:00:00Z"})
            == {"head": head, "ncomments": 5, "state": "OPEN", "edited": "2026-11-13T12:00:00Z"},
        )
        check(
            "...None for a description never edited", progress_state(counted | {"lastEditedAt": None})["edited"] is None
        )
        check("...and nothing when the answer has none", "edited" not in progress_state(counted))

        # 4) a round that changed nothing is silent.
        check("a clean round logs nothing", run(repo, head) == "")

        # 1) committed work, the normal success path: the agent commits and pushes, so the tree is
        # clean and the evidence is only in the range.
        (repo / "TauCeti").mkdir()
        (repo / "TauCeti" / "New.lean").write_text("theorem t : True := trivial\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "feat: add")
        out = run(repo, head)
        check("committed files are reported", "files committed this round" in out)
        check("...naming the file", "TauCeti/New.lean" in out)
        check("...and nothing is claimed uncommitted", "left uncommitted" not in out)

        # 2) an untracked new file left behind: invisible to `git diff`, which is exactly why
        # status --porcelain is the right question.
        head2 = git(repo, "rev-parse", "HEAD").stdout.strip()
        (repo / "TauCeti" / "Abandoned.lean").write_text("sorry\n")
        out = run(repo, head2)
        check("an untracked leftover is reported", "left uncommitted" in out and "Abandoned.lean" in out)
        check("...and no commit is claimed", "files committed" not in out)

        # 3) both halves at once.
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "feat: more")
        (repo / "TauCeti" / "Dirty.lean").write_text("x\n")
        out = run(repo, head2)
        check(
            "committed and dirty are both reported",
            "files committed" in out and "left uncommitted" in out and "Dirty.lean" in out,
        )

        # 5) bounded.
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "wip")
        head3 = git(repo, "rev-parse", "HEAD").stdout.strip()
        for i in range(60):
            (repo / "TauCeti" / f"F{i}.lean").write_text("x\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "many")
        out = run(repo, head3)
        body = [ln for ln in out.splitlines() if ln.strip().startswith("TauCeti/")]
        check("the file list is bounded", len(body) <= tc.work_units._MAX_CHANGED_FILES)
        check("...and says how many it elided", "more" in out)

        # 6) failures are silent, never raised.
        try:
            check("a missing checkout logs nothing", run(root / "does-not-exist", head) == "")
        except Exception as e:
            check(f"a missing checkout logs nothing (raised {e!r})", False)
        try:
            check("an unknown pre-head still reports the dirty half", "files committed" not in run(repo, "0" * 40))
        except Exception as e:
            check(f"an unknown pre-head does not raise (raised {e!r})", False)
        try:
            check("no pre-head still works", run(repo, None) == "")
        except Exception as e:
            check(f"no pre-head does not raise (raised {e!r})", False)

    # A roadmap round's PR is confirmed from the branch it published, without listing every open PR:
    # that listing is many pages on a large source and fails whenever one page does.
    marker = '<!--tauceti-target:v1 {"slug":"x"}-->'

    def roadmap_gh(heads, bodies, listing=None):
        def listed(*_args, **_kwargs):
            if listing is None:
                raise tc.work_units.ForgeError("listing page timed out")
            return [{"number": n} for n in listing]

        return types.SimpleNamespace(
            pull_for_head=lambda owner, branch: heads.get((owner, branch)),
            pr_view=lambda number, _fields: {"body": bodies[number]} if number in bodies else None,
            pr_list=listed,
        )

    published = {"published_branches": {"roadmap/x": "c" * 40}, "published_owner": "team"}
    roadmap = types.SimpleNamespace(pr=None, progress=None)
    for name, gh, pre, progress, expected in (
        (
            "its published branch's new PR",
            roadmap_gh({("team", "roadmap/x"): 9}, {9: marker}),
            {"prs": {1}},
            published,
            True,
        ),
        (
            "the same without a baseline",
            roadmap_gh({("team", "roadmap/x"): 9}, {9: marker}),
            None,
            published,
            True,
        ),
        (
            "a PR without a target marker",
            roadmap_gh({("team", "roadmap/x"): 9}, {9: "plain"}),
            {"prs": {1}},
            published,
            None,
        ),
        (
            "a PR open before the round",
            roadmap_gh({("team", "roadmap/x"): 9}, {9: marker}),
            {"prs": {9}},
            published,
            None,
        ),
        ("no published branch", roadmap_gh({}, {}), {"prs": {1}}, None, None),
        ("no published branch, listing unchanged", roadmap_gh({}, {}, listing=[1]), {"prs": {1}}, None, False),
        ("no baseline and no published branch", roadmap_gh({}, {}), None, None, None),
    ):
        roadmap.progress = None if progress is None else {**(pre or {}), **progress}
        check(
            "roadmap progress: " + name,
            tc.work_units._progressed(types.SimpleNamespace(gh=gh), roadmap, pre) is expected,
        )

    # Without a published branch the open listing decides, and every worker-authored PR carries a
    # target marker. A marked PR another contributor opened during the round is not this round's
    # work: counting it let a worker pinned to an exhausted roadmap rerun at once, every round.
    def listed_gh(views):
        return types.SimpleNamespace(
            pull_for_head=lambda _owner, _branch: None,
            pr_view=lambda number, _fields: views.get(number),
            pr_list=lambda *_args, **_kwargs: [{"number": n} for n in (1, *views)],
        )

    def view(body, login):
        return {"body": body, "author": {"login": login} if login else None}

    roadmap.progress = None
    for name, views, account, expected in (
        ("this account's marked PR", {9: view(marker, "Me")}, "me", True),
        ("another contributor's marked PR", {9: view(marker, "peer")}, "me", False),
        ("a peer's marked PR beside this account's", {8: view(marker, "peer"), 9: view(marker, "me")}, "me", True),
        ("this account's unmarked PR", {9: view("plain", "me")}, "me", False),
        ("a marked PR with no readable author", {9: view(marker, "")}, "me", None),
        ("a marked PR while this account is unknown", {9: view(marker, "peer")}, "", None),
        ("an unreadable new PR", {9: None}, "me", None),
    ):
        with patch.object(tc.work_units, "me", return_value=account):
            check(
                "roadmap progress from the listing: " + name,
                tc.work_units._progressed_direct(types.SimpleNamespace(gh=listed_gh(views)), roadmap, {"prs": {1}})
                is expected,
            )
    with patch.object(tc.work_units, "me", side_effect=tc.work_units.GitHubError("no login")):
        check(
            "roadmap progress from the listing: an unresolvable login stays unknown",
            tc.work_units._progressed_direct(
                types.SimpleNamespace(gh=listed_gh({9: view(marker, "peer")})), roadmap, {"prs": {1}}
            )
            is None,
        )

    # A host roadmap round pushes only through git-safe-push, which records each attempt under the
    # round's scope. A round that recorded none sent nothing, so a sibling worker's PR on the same
    # account is not its work; only a PR on this worker's own branch suffix can be (an agent that
    # pushed around the wrapper). A Bubble round has no such record and keeps the listing check.
    def quiet_gh(views, listing=True):
        def listed(*_args, **_kwargs):
            if not listing:
                raise tc.work_units.ForgeError("listing page timed out")
            return [{"number": n} for n in (1, *views)]

        return types.SimpleNamespace(
            pull_for_head=lambda _owner, _branch: None,
            pr_view=lambda number, _fields: views.get(number),
            pr_list=listed,
        )

    def headed(login, ref):
        return {"body": marker, "author": {"login": login}, "headRefName": ref}

    mac = types.SimpleNamespace(wid="mac")
    for name, record, views, pre, listing, expected in (
        ("a sibling worker's PR on this account", False, {9: headed("me", "roadmap/x-pc")}, {"prs": {1}}, True, False),
        ("another contributor's PR", False, {9: headed("peer", "roadmap/x-mac")}, {"prs": {1}}, True, False),
        ("a PR on this worker's branch suffix", False, {9: headed("me", "roadmap/x-mac")}, {"prs": {1}}, True, True),
        ("an unreadable new PR", False, {9: None}, {"prs": {1}}, True, False),
        ("an unreadable listing", False, {}, {"prs": {1}}, False, False),
        ("no baseline", False, {}, None, True, False),
        (
            "an attempted push keeps the listing check",
            True,
            {9: headed("me", "roadmap/x-pc")},
            {"prs": {1}},
            True,
            True,
        ),
        ("no record keeps the listing check", None, {9: headed("me", "roadmap/x-pc")}, {"prs": {1}}, True, True),
        ("no record and an unreadable listing", None, {}, {"prs": {1}}, False, None),
    ):
        roadmap.progress = None if record is None else {"push_attempted": record}
        with patch.object(tc.work_units, "me", return_value="me"):
            check(
                "roadmap progress with a push record: " + name,
                tc.work_units._progressed(types.SimpleNamespace(gh=quiet_gh(views, listing), cfg=mac), roadmap, pre)
                is expected,
            )
    roadmap.progress = None

    with tempfile.TemporaryDirectory() as scoped:
        scoped = Path(scoped)
        subprocess.run(["git", "init", "-q", str(scoped)], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(scoped),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "x",
            ],
            check=True,
        )
        attempted = tc.self_tested_label.scoped_push_attempted
        check("a scope with no push refs attempted nothing", attempted(scoped, "round-a") is False)
        for kind in ("push-attempt-scope", "pending-push", "push-rejected-scope", "published/scope"):
            ref = f"refs/tauceti/{kind}/round-a/roadmap/x-mac"
            subprocess.run(["git", "-C", str(scoped), "update-ref", ref, "HEAD"], check=True)
            check(f"a {kind} ref is an attempt", attempted(scoped, "round-a") is True)
            check(f"a {kind} ref in one scope is not another's", attempted(scoped, "round-b") is False)
            subprocess.run(["git", "-C", str(scoped), "update-ref", "-d", ref], check=True)
        check("an unreadable checkout is unknown", attempted(scoped / "missing", "round-a") is None)

    # The hook is wired only where an agent edits the host checkout.
    src = (REPO / "tauceti_worker" / "work_units.py").read_text()
    check("review is not in scope", "review" not in tc.work_units.FILE_CHANGE_STAGES)
    check("progress is not in scope", "progress" not in tc.work_units.FILE_CHANGE_STAGES)
    check(
        "roadmap and the fix-likes are",
        {"roadmap", "fix", "fix-ci", "rebase", "bump", "lint-repair"} == tc.work_units.FILE_CHANGE_STAGES,
    )
    check("a bubble round is skipped", "stage in FILE_CHANGE_STAGES and not bubble" in src)

    print("FAIL" if fails else "PASS")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
