#!/usr/bin/env python3
"""The write wrappers are named by absolute path in every prompt that pushes.

PATH is not a reliable channel to a codex round. Codex runs its shell as `bash -lc`, and a login
shell re-runs the system profile; on NixOS /etc/profile REPLACES $PATH unless $__ETC_PROFILE_SOURCED
arrives with the environment, so the `HERE/scripts` prefix host_agent_argv exports is dropped. The
field evidence: `git-safe-push: command not found` on 131 of 1525 codex transcripts and none of 1161
claude ones (claude uses a non-login shell); 120 of those rounds burned turns locating the wrapper
after a green build, and 11 never pushed at all. The prompts therefore spell the wrapper as
`__BIN__/git-safe-push`, which no shell startup file can take away.

This harness pins the four properties that keep that true:

  1. `wrapper_bin()` names the staged directory on the host and `/opt/round` in bubble — the two
     places run_in_bubble copies the wrappers to.
  2. Every prompt that invokes a wrapper invokes it through `__BIN__`, never bare.
  3. Every bundled prompt renders with no placeholder left, using exactly the keys its call site
     passes — a leaked `__BIN__/git-safe-push` is the very failure being fixed.
  4. The bump and CI-repair prompts run the expired-shim gate and tell the worker how to migrate.
  5. `fill_prompt` raises on an unfilled placeholder in a bundled prompt, and stays quiet for a
     prompt served from elsewhere (TauCetiProgress owns the progress prompt's placeholder set).
  6. The quality-pass instructions are in the authoring, overlap-repair and fix prompts of both
     variants. Default workers render `prompts/v0/`, so an addition to the helper prompts alone
     reaches none of them.

Exit 0 = all assertions hold; 1 = a mismatch.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc

fill_prompt = tc.agents.fill_prompt
wrapper_bin = tc.agents.wrapper_bin
PROMPTS = tc.paths.HERE / "prompts"
WRAPPERS = ("git-safe-push", "gh-safe-pr-create", "claim.sh")

# The keys each call site passes, so a prompt that grows a placeholder without a substitution fails
# here rather than reaching an agent. Mirrors work_units._do_fixlike / do_roadmap.
VERIFY = dict(LOCAL_VERIFICATION="(local verification rules)")
QUALITY = dict(QUALITY_SCOPE="(quality scope)")
FIXLIKE = dict(PR=123, AGENT="Claude Code", BIN="/bin", SCOPE_POLICY="ordinary", **VERIFY, **QUALITY)
CALL_SITES = {
    "pr-outcome.md": dict(
        PR=123,
        HEAD="a" * 40,
        ROADMAP_CHECKOUT="The roadmaps are checked out read-only.",
        CLOSE_AUTHORITY="Closure authority is pinned by the worker.",
        DESCRIPTION_COMMAND=" (description command)",
    ),
    "overlap-scan.md": dict(BATCH="/tmp/batch.json", RESULT="/tmp/result.json"),
    "overlap-fix.md": dict(
        ISSUE=123,
        BODY="Evidence",
        RECLAIM="",
        FORK="alice/TauCeti",
        FORK_OWNER="alice",
        BIN="/bin",
        **VERIFY,
        **QUALITY,
    ),
    "fix.md": FIXLIKE,
    "fix-ci.md": FIXLIKE,
    "rebase.md": FIXLIKE,
    "rebase-findings.md": dict(PR=123),
    "bump.md": dict(FIXLIKE, SCOPE_POLICY="bump"),
    "lint-repair.md": dict(FIXLIKE, SCOPE_POLICY="lint-repair"),
    "local-verification.md": dict(
        SCOPE_POLICY="ordinary",
        CODEX_WAIT="Wait on the session.",
        LOCAL_CHECKS="/bin/tauceti-local-checks",
    ),
    "roadmap.md": dict(
        ONLY="CFSGStatement",
        SKIP="none",
        CORE="",
        CLAIMED="none",
        AGENT="Claude Code",
        FORK="alice",
        WORKERID="worker5",
        ROADMAP_DIR="/opt/roadmap/TauCetiRoadmap",
        ROADMAP_SHA="b" * 40,
        REPORT_ISSUE="",
        REVIEW_DIR="/opt/review",
        RUBRICS="/opt/rubrics/rubrics.md",
        SOURCE_GUIDANCE="",
        EXTRA_ROADMAP_PROMPT="",
        UMBRELLA="",
        TARGET_LIST="",
        CLAIM_LEASE=28800,
        BIN="/bin",
        **VERIFY,
        **QUALITY,
    ),
}
NO_WRAPPER = {"overlap-scan.md", "pr-outcome.md", "local-verification.md", "rebase-findings.md"}
# What each prompt must say about the quality pass, in either variant (see 7 below).
QUALITY_PASS = {
    "roadmap.md": (
        "proof-quality, quality-pass",
        "in this checkout has a `Quality pass:` block, run",
        "the body carries it completed",
    ),
    "fix.md": (
        "run its checks over those",
        "gh pr edit 123 --repo TauCetiProject/TauCeti --body-file <file>",
        "saying what you ran and updated",
        "starts no re-review",
        "skip this step",
    ),
    "overlap-fix.md": (
        "in this checkout has a `Quality pass:` block, run its",
        "over every declaration you add or change",
        "carries it completed",
        "skip this",
    ),
}

fails = 0


def check(name, cond):
    global fails
    fails += not cond
    print(f"[{'OK ' if cond else 'BAD'}] {name}")


def main():
    # 1) The two staging locations.
    check("host wrapper_bin is the shipped scripts dir", wrapper_bin() == str(tc.paths.HERE / "scripts"))
    check("bubble wrapper_bin is the read-only mount", wrapper_bin(bubble=True) == "/opt/round")
    for w in WRAPPERS:
        check(f"{w} is staged where wrapper_bin points", (Path(wrapper_bin()) / w).is_file())

    # 2) No bare wrapper invocation survives in any prompt. A bare name in prose ("only the
    # wrapper", "raw `git push`") is fine; what must not appear is a command line STARTING with the
    # wrapper name, which is what a shell would resolve through PATH.
    for p in sorted(PROMPTS.glob("*.md")):
        text = p.read_text()
        bare = [
            line.strip()
            for line in text.splitlines()
            if any(re.match(rf"^\s*\"?{re.escape(w)}\b", line) for w in WRAPPERS)
        ]
        check(f"{p.name}: no bare wrapper invocation", not bare)
        for w in WRAPPERS:
            if w in text:
                check(f"{p.name}: {w} is invoked through a quoted __BIN__", f'"__BIN__/{w}"' in text)

    # 3) Every bundled prompt renders clean with its call site's keys, and the wrapper lines come
    # out as absolute paths.
    for name, subs in CALL_SITES.items():
        out = fill_prompt(PROMPTS / name, **subs)
        left = sorted(set(re.findall(r"__[A-Z][A-Z0-9_]*__", out)))
        check(f"{name}: renders with no placeholder left", not left)
        invocations = [ln.strip() for ln in out.splitlines() if any(f"/{w}" in ln for w in WRAPPERS)]
        check(
            f"{name}: expected write-wrapper usage",
            bool(invocations) == (name not in NO_WRAPPER),
        )
        # Quoted, so an install directory containing a space stays one word.
        check(
            f"{name}: every wrapper invocation is absolute and quoted",
            all(ln.startswith(f'"{subs.get("BIN")}/') for ln in invocations),
        )
    check("every bundled prompt has a call site", {p.name for p in PROMPTS.glob("*.md")} == set(CALL_SITES))

    # Rollback selects the unchanged standalone V0 templates, while retaining literal substitutions.
    with patch.dict(os.environ, TAUCETI_VERIFY_HELPER="0"):
        for name in ("roadmap.md", "fix.md", "fix-ci.md", "rebase.md", "bump.md", "lint-repair.md", "overlap-fix.md"):
            substitutions = dict(CALL_SITES[name])
            substitutions["LOCAL_VERIFICATION"] = tc.agents.local_verification(
                substitutions.get("SCOPE_POLICY", "ordinary")
            )
            text = fill_prompt(PROMPTS / name, **substitutions)
            check(
                f"{name}: default prompts use shared local checks",
                "/tauceti-local-checks" in text and "/tauceti-verify" not in text,
            )

    # 4) Shim expiry is an autonomous repair input, not a notification-only dead end. Both workers
    # reproduce and verify the gate, and both know the registry is part of the source-only fix.
    for name in ("bump.md", "fix-ci.md"):
        prompt = (PROMPTS / name).read_text()
        check(f"{name}: reproduces shim expiry with helper", '"__BIN__/tauceti-verify" --stage shim-expiry' in prompt)
        check(
            f"{name}: describes strict shim ratchet",
            "--fail-on-available" in prompt and "--base-manifest" in prompt and "--base-root" in prompt,
        )
        check(f"{name}: no verification fetch", "git fetch -q origin main" not in prompt)
        check(f"{name}: migrates the AI-owned registry", "TauCeti/mathlib-shims.json" in prompt)
        check(f"{name}: forbids weakening exact targets", "never make the check green" in prompt)
    check("fix-ci.md: source PRs probe only changed obligations", "--only-new" in (PROMPTS / "fix-ci.md").read_text())
    # A bump round that merges main pushes a non-repair commit, which cancels the hours-long PR
    # build and keeps the bump from ever finishing CI (TauCeti PR 61090, Dec 2026).
    check(
        "bump.md: keeps main out of the bump branch",
        "Do not merge or rebase `origin/main` into this branch" in (PROMPTS / "bump.md").read_text(),
    )
    from tauceti_worker import bump_push

    check("bump_push.PROMPT: does not order a merge of main", "Integrate main with" not in bump_push.PROMPT)
    work_units_source = (Path(__file__).resolve().parents[1] / "tauceti_worker" / "work_units.py").read_text()
    check(
        "automatic bump appendix: overrides the cache-miss merge",
        "Do not merge or rebase origin/main into this branch" in work_units_source,
    )
    # Main changing its lakefile under an open bump fails bump-guard and the config attestation
    # until the bump merges main and takes main's lakefile (TauCeti PR 63449, Dec 2026).
    for name in ("bump.md", "v0/bump.md"):
        check(
            f"{name}: merges main when main changed the Lake configuration",
            "take main's lakefiles exactly" in (PROMPTS / name).read_text(),
        )
    check(
        "automatic bump appendix: merges main when main changed the Lake configuration",
        "take main's lakefiles exactly" in work_units_source,
    )

    # 5) Substituted VALUES are not templates and are not validated. `__CLAIMED__` carries text
    # copied from other contributors' intention issues, which is untrusted and documented as
    # fail-open: a claim containing a `__WORD__` must not abort the round, and one containing a real
    # placeholder must not be rewritten by a later substitution.
    hostile = dict(CALL_SITES["roadmap.md"], CLAIMED="avoid the __FOO__ lemma and __BIN__ helpers")
    try:
        out = fill_prompt(PROMPTS / "roadmap.md", **hostile)
        check("an untrusted claim containing __WORD__ does not abort the round", True)
        check("that claim survives verbatim", "avoid the __FOO__ lemma and __BIN__ helpers" in out)
        check("a claim's __BIN__ is not rewritten", out.count(hostile["BIN"] + "/git-safe-push") == 1)
    except tc.config.Die:
        check("an untrusted claim containing __WORD__ does not abort the round", False)
    # A value carrying a regex replacement escape is taken literally.
    esc = dict(CALL_SITES["roadmap.md"], CLAIMED=r"\g<0> and \1 and \\")
    check("a claim with regex escapes is literal", r"\g<0> and \1 and \\" in fill_prompt(PROMPTS / "roadmap.md", **esc))

    # 6) The guard fires for our prompts and stays out of the way for a foreign one.
    try:
        fill_prompt(PROMPTS / "fix.md", PR=1, AGENT="x")  # BIN omitted
        check("fill_prompt rejects an unfilled bundled placeholder", False)
    except tc.config.Die as e:
        check("fill_prompt rejects an unfilled bundled placeholder", "__BIN__" in str(e))
    with tempfile.TemporaryDirectory() as d:
        foreign = Path(d) / "progress.md"
        foreign.write_text("write __STATUS_OUT__ from __FACTS_FILE__\n")
        try:
            out = fill_prompt(foreign, STATUS_OUT="/tmp/s")
            check("fill_prompt leaves a foreign prompt's placeholders alone", "__FACTS_FILE__" in out)
        except tc.config.Die:
            check("fill_prompt leaves a foreign prompt's placeholders alone", False)

    # 7) The quality pass reaches an agent whichever variant is dispatched. Unset and "0" select
    # the default V0 prompts and "1" the helper prompts; the instructions are conditional on the
    # checkout's PR template, so both stay correct on a branch that predates the checklist.
    for helper in (None, "0", "1"):
        environment = {k: v for k, v in os.environ.items() if k != "TAUCETI_VERIFY_HELPER"}
        if helper is not None:
            environment["TAUCETI_VERIFY_HELPER"] = helper
        with patch.dict(os.environ, environment, clear=True):
            for name, phrases in QUALITY_PASS.items():
                text = fill_prompt(PROMPTS / name, **CALL_SITES[name])
                missing = [phrase for phrase in phrases if phrase not in text]
                check(f"{name}: quality-pass instructions present (TAUCETI_VERIFY_HELPER={helper})", not missing)
    for name in QUALITY_PASS:
        lines = [
            [ln for ln in (directory / name).read_text().splitlines() if "uality pass" in ln or "quality-pass" in ln]
            for directory in (PROMPTS, PROMPTS / "v0")
        ]
        check(f"{name}: both variants say the same about the quality pass", lines[0] and lines[0] == lines[1])

    # Authoring agents never keep a round open waiting for another PR to land, in either variant.
    no_wait = (
        "never wait for a landing",
        "do not poll the merge queue",
        "do not `sleep` waiting for a PR to land",
        "name that PR in your final report",
        "unless you retreat without a PR as below",
        "builds on current `main` and still makes genuine progress",
    )
    for helper in ("0", "1"):
        environment = {k: v for k, v in os.environ.items() if k != "TAUCETI_VERIFY_HELPER"}
        environment["TAUCETI_VERIFY_HELPER"] = helper
        with patch.dict(os.environ, environment, clear=True):
            text = fill_prompt(PROMPTS / "roadmap.md", **CALL_SITES["roadmap.md"])
        missing = [phrase for phrase in no_wait if phrase not in text]
        check(f"roadmap.md: never waits in-round for a landing (TAUCETI_VERIFY_HELPER={helper})", not missing)

    # Authoring agents hand the finished change once to a reader with a fresh context, in either variant:
    # after their own review and before the quality pass and the verification, which then see the final
    # text. A CLI that cannot start a subagent goes on at once, and the closing report says which it was.
    second_reader = (
        "start a subagent with a\nfresh context (one that starts without this conversation, not a fork of it)",
        "start exactly one, in\nthe foreground, and wait for its answer",
        "Do not launch another agent CLI from the shell for this",
        (
            "> Start with `git status --short` and `git diff HEAD`. In a file that already existed, judge only\n> the "
            "declarations the diff adds or changes; the rest is context. Read `/opt/rubrics/rubrics.md`, then each\n> "
            "changed file once in full: <paths>."
        ),
        (
            "A wait that only times out is not a failure: wait again, up to about 12 minutes, and do not\nedit while "
            "the reader is still running."
        ),
        "If there is nothing, answer `NO FINDINGS`.",
        "Do not start a second\nreader.",
        "go on at\nonce and take its place",
        "whether a second reader ran (if not, why)",
    )
    reader_order = (
        "- **`generality`**",
        "Then have the change read once by a reader who lacks your context",
        "has a `Quality pass:` block, run",
        "Make only fixes you can justify against a rubric.",
        "## Verify before pushing",
    )
    for helper in ("0", "1"):
        environment = {k: v for k, v in os.environ.items() if k != "TAUCETI_VERIFY_HELPER"}
        environment["TAUCETI_VERIFY_HELPER"] = helper
        with patch.dict(os.environ, environment, clear=True):
            text = fill_prompt(PROMPTS / "roadmap.md", **CALL_SITES["roadmap.md"])
        missing = [phrase for phrase in second_reader if phrase not in text]
        check(f"roadmap.md: a fresh subagent reads the change once (TAUCETI_VERIFY_HELPER={helper})", not missing)
        places = [text.find(phrase) for phrase in reader_order]
        check(
            f"roadmap.md: the second reader comes before the quality pass (TAUCETI_VERIFY_HELPER={helper})",
            -1 not in places and places == sorted(places),
        )

    # Nothing renews the claim an authoring agent takes itself, so the prompt asks for the lease the
    # worker computed (work_units.authoring_claim_lease; tests/roadmap_claim_namespace.py reads it
    # back from the stored claim), and an agent that gives its target up releases it (issue 1400),
    # in either variant.
    for helper in ("0", "1"):
        environment = {k: v for k, v in os.environ.items() if k != "TAUCETI_VERIFY_HELPER"}
        environment["TAUCETI_VERIFY_HELPER"] = helper
        with patch.dict(os.environ, environment, clear=True):
            text = fill_prompt(PROMPTS / "roadmap.md", **CALL_SITES["roadmap.md"])
        lease = re.search(r'^ *"/bin/claim\.sh" acquire "author/<target-roadmap>/<slug>" (\d+)$', text, re.M)
        check(
            f"roadmap.md: the authoring claim asks for the worker's lease (TAUCETI_VERIFY_HELPER={helper})",
            lease is not None and lease[1] == "28800" and "`28800` is the claim's lifetime in seconds" in text,
        )
        check(
            f"roadmap.md: a target given up is released (TAUCETI_VERIFY_HELPER={helper})",
            '"/bin/claim.sh" release "author/<target-roadmap>/<slug>"' in text,
        )

    # 8) Agents run every check by default (TAUCETI_FULL_QUALITY unset or 1), and only the duplicate and
    # proof-length checks, declining the others, when the operator chose --not-full-quality
    # (TAUCETI_FULL_QUALITY=0), in every quality-pass prompt of either variant.
    for full, reduced in ((None, False), ("1", False), ("", False), ("true", False), ("0", True), ("false", True)):
        environment = {k: v for k, v in os.environ.items() if k != "TAUCETI_FULL_QUALITY"}
        if full is not None:
            environment["TAUCETI_FULL_QUALITY"] = full
        for helper in ("0", "1"):
            environment["TAUCETI_VERIFY_HELPER"] = helper
            with patch.dict(os.environ, environment, clear=True):
                scope = tc.agents.quality_scope()
                for name in QUALITY_PASS:
                    text = fill_prompt(PROMPTS / name, **dict(CALL_SITES[name], QUALITY_SCOPE=scope))
                    if reduced:
                        ok = "Run only the Mathlib duplicates" in text and "`declined — not run`" in text
                    else:
                        ok = (
                            "Run every check." in text and "Run only" not in text and "`declined — not run`" not in text
                        )
                    check(f"{name}: quality scope (TAUCETI_FULL_QUALITY={full}, TAUCETI_VERIFY_HELPER={helper})", ok)

    # 8b) The flags reach the prompt through the environment the driver exports to its rounds: no flag
    # leaves the full default, --not-full-quality (or its older spelling --no-full-quality) exports 0,
    # --full-quality exports 1 and overrides an inherited 0, and the last of the flags given wins.
    for argv, exported, reduced in (
        ([], None, False),
        (["--not-full-quality"], "0", True),
        (["--no-full-quality"], "0", True),
        (["--full-quality"], "1", False),
        (["--not-full-quality", "--full-quality"], "1", False),
        (["--full-quality", "--not-full-quality"], "0", True),
    ):
        for inherited in (None, "0"):
            environment = {k: v for k, v in os.environ.items() if k != "TAUCETI_FULL_QUALITY"}
            if inherited is not None:
                environment["TAUCETI_FULL_QUALITY"] = inherited
            with patch.dict(os.environ, environment, clear=True):
                tc.apply_full_quality(tc.build_parser().parse_args(["work", *argv]))
                expect_env = exported if exported is not None else inherited
                expect_reduced = reduced if exported is not None else inherited == "0"
                check(
                    f"work {' '.join(argv) or '(no flag)'} with TAUCETI_FULL_QUALITY={inherited}: exports {expect_env}",
                    os.environ.get("TAUCETI_FULL_QUALITY") == expect_env
                    and tc.agents.quality_scope().startswith("Run only") == expect_reduced,
                )
        # A loop's _round children accept the same flags.
        check(
            f"_round {' '.join(argv) or '(no flag)'} parses",
            tc.build_parser().parse_args(["_round", *argv]).full_quality
            == {None: None, "0": False, "1": True}[exported],
        )

    # 9) The reduced scope picks its checks by their titles, and the numbers it gives agree with both
    # template shapes. A PR keeps the template its branch was cut with: five checks, with proof
    # length Q5, or the three of TauCeti#40207, with proof length Q3.
    shapes = {
        "five": (
            "Q1 Mathlib duplicates",
            "Q2 Tau Ceti duplicates, on main and in open PRs",
            "Q3 Hypotheses",
            "Q4 Section variables",
            "Q5 Proofs of at most 50 lines",
        ),
        "three": (
            "Q1 Mathlib duplicates",
            "Q2 Tau Ceti duplicates, on main and in open PRs",
            "Q3 Proofs of at most 50 lines",
        ),
    }
    expected = {
        "five": (["Q1", "Q2", "Q5"], "Q1, Q2 and Q5 when the template has five checks"),
        "three": (["Q1", "Q2", "Q3"], "Q1 to Q3 when it has three"),
    }
    with patch.dict(os.environ, {"TAUCETI_FULL_QUALITY": "0"}):
        scope = tc.agents.quality_scope()
    selected, _, rest = scope.partition(":")
    for shape, rows in shapes.items():
        run = [row.split(" ", 1)[0] for row in rows if row.split(" ", 1)[1].split(",")[0] in selected]
        numbers, stated = expected[shape]
        check(f"reduced scope runs {', '.join(numbers)} of the {shape}-check template", run == numbers)
        check(f"reduced scope numbers the {shape}-check template's checks the same way", stated in rest)
    check("reduced scope declines every other check", "Each other line" in rest and "`declined — not run`" in rest)

    # 10) A supersession closure names its replacement unambiguously and closes only after its
    # evidence comment is visible. A `#N` in a commit subject is usually a Forgejo PR number, and
    # a comment the gh wrapper retained was never posted.
    outcome = fill_prompt(PROMPTS / "pr-outcome.md", **CALL_SITES["pr-outcome.md"])
    head = CALL_SITES["pr-outcome.md"]["HEAD"]
    check(
        "pr-outcome.md: marker names the forge and replacement commit",
        f"tauceti-superseded:v2 head={head} main=<full-main-SHA> by=<forge>#<N>@<replacement-SHA>" in outcome
        and "by=#" not in outcome,
    )
    check(
        "pr-outcome.md: Forgejo replacements are verified through the Source-PR trailer",
        "`Source-PR: forgejo:...#N`" in outcome and "do not look it up with `gh pr view N`" in outcome,
    )
    order = [
        outcome.find("if gh pr comment 123 --repo TauCetiProject/TauCeti --body-file"),
        outcome.find(f'select(contains("tauceti-superseded:v2 head={head}"))'),
        outcome.find("gh pr close 123 --repo TauCetiProject/TauCeti"),
    ]
    check("pr-outcome.md: comment, re-read for the marker, then close", -1 not in order and order == sorted(order))
    check(
        "pr-outcome.md: a held or failed comment leaves the PR open",
        "exits 77 or prints `NOT confirmed as posted`" in outcome
        and "do not close" in outcome
        and "Leave the PR\nopen" in outcome,
    )
    # Run the example block with a stub `gh`: it closes only after a posted, visible comment.
    block = outcome.split("```")[1].replace("<evidence-file>", "/dev/null")
    for comment_exit, visible, closes in ((0, 1, True), (77, 1, False), (1, 1, False), (0, 0, False)):
        stub = (
            f'gh() {{ case "$2" in comment) return {comment_exit};; view) echo {visible};; '
            "close) echo CLOSED;; esac; }\n"
        )
        ran = subprocess.run(["bash", "--noprofile", "--norc", "-c", stub + block], capture_output=True, text=True)
        check(
            f"pr-outcome.md: comment exit {comment_exit}, {visible} visible marker(s) -> close={closes}",
            ran.returncode == 0 and ("CLOSED" in ran.stdout) == closes,
        )

    # 11) An agent whose `gh` cannot edit the description posts its quality-pass report in its thread
    # reply, which the rubric accepts; only GitHub rounds are told so.
    from types import SimpleNamespace
    from unittest import mock

    forge = lambda kind: SimpleNamespace(repository=SimpleNamespace(forge=SimpleNamespace(kind=kind)))  # noqa: E731
    with mock.patch("tauceti_worker.worker_sources.current", return_value=forge("github")):
        command = tc.agents.description_command(123)
    check(
        "description command: the whole quality-pass block in the thread reply, no maintainer",
        "put the whole updated `Quality pass:` block, every line, in your reply on the finding's thread" in command
        and "<!--tauceti-description" not in command
        and "do not ask a maintainer" in command,
    )
    with mock.patch("tauceti_worker.worker_sources.current", return_value=forge("forgejo")):
        check("description command: none on Forgejo", tc.agents.description_command(123) == "")
    filled = fill_prompt(PROMPTS / "pr-outcome.md", **{**CALL_SITES["pr-outcome.md"], "DESCRIPTION_COMMAND": command})
    check("pr-outcome.md: carries the description command", command in filled)

    print("FAIL" if fails else "PASS")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
