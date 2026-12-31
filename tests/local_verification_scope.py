#!/usr/bin/env python3
"""The local scope recipe every authoring/repair prompt embeds chooses the right audit scope.

The recipe is extracted from the RENDERED prompt (so this tests the words an agent is given) and run
against small Git fixtures standing in for a TauCeti checkout. It must:

  1. include committed, staged, unstaged and untracked changes, measured from the merge base with the
     canonical main's remote-tracking ref (never fetched);
  2. list only existing, representable changed modules, in an absolute file;
  3. report full CI requirements for a deleted module (including the old end of a rename), a pin, lakefile
     or toolchain change (also when only in the working tree), a Lean file outside the module
     inventory (root, Unicode, newline), and any broad worker policy;
  4. report `unknown` (no full local fallback) when the base or file list cannot be determined;
  5. accept an honestly empty documentation-only scope;
  6. drive only the cheap changed-file checker, never the whole-library audit;
  7. appear, with the foreground/exit-status rules, in every rendered authoring/repair prompt.

The worker passes the policy from surveyed labels/branch; `scope_policy` is checked here too.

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

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import tauceti_worker as tc

CANONICAL = "https://github.com/TauCetiProject/TauCeti.git"
fails = 0


def check(name, cond, detail=""):
    global fails
    fails += not cond
    print(f"[{'OK ' if cond else 'BAD'}] {name}" + (f"  ({detail})" if not cond and detail else ""))


def git(repo, *args, **kw):
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@t",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@t",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_CONFIG_NOSYSTEM="1",
    )
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env, **kw)


def write(repo, rel, text="x\n"):
    path = Path(repo) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def fixture(root, name, *, remote=CANONICAL, track_main=True):
    """A checkout on a feature branch whose canonical main is the initial commit."""
    repo = Path(root) / name
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    for rel in (
        "TauCeti.lean",
        "TauCeti/A.lean",
        "TauCeti/B.lean",
        "TauCeti/Old.lean",
        "README.md",
        "lake-manifest.json",
        "lean-toolchain",
        "lakefile.toml",
    ):
        write(repo, rel)
    write(repo, ".gitignore", "/.lake/\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    git(repo, "remote", "add", "origin", remote)
    if track_main:
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "-qb", "feature")
    return repo


def scope(repo, policy="ordinary", cwd=None, config=None):
    from unittest.mock import patch

    from tauceti_worker.verification_scope import local_main
    from tauceti_worker.verification_scope import scope as shared_scope

    with patch.dict(os.environ, GIT_CONFIG_GLOBAL=config or "/dev/null", GIT_CONFIG_NOSYSTEM="1"):
        try:
            selected = shared_scope(Path(repo), local_main(Path(repo)), policy)
        except ValueError as error:
            selected = dict(mode="unknown", reason=str(error), modules=[])
    return 0, selected["mode"] + ": " + selected["reason"], selected["modules"]


def expect(name, repo, kind, modules=None, reason="", policy="ordinary", **kw):
    rc, mode, listed = scope(repo, policy, **kw)
    from unittest.mock import patch

    from tauceti_worker.verification_scope import local_main
    from tauceti_worker.verification_scope import scope as helper_scope

    try:
        with patch.dict(os.environ, GIT_CONFIG_GLOBAL=kw.get("config") or "/dev/null", GIT_CONFIG_NOSYSTEM="1"):
            actual = helper_scope(Path(repo), local_main(Path(repo)), policy)
    except ValueError:
        actual = dict(mode="unknown", modules=[])
    check(
        f"{name}: shared scope matches expected modules",
        actual["mode"] == kind and actual["modules"] == (listed or []),
        str(actual),
    )
    check(f"{name}: recipe exits 0", rc == 0, mode)
    check(f"{name}: mode {kind}", mode.startswith(kind), mode)
    if reason:
        check(f"{name}: reason mentions {reason!r}", reason in mode, mode)
    if modules is not None:
        check(f"{name}: modules {modules}", listed == modules, str(listed))


def main():
    with tempfile.TemporaryDirectory() as root:
        r = fixture(root, "committed")
        write(r, "TauCeti/A.lean", "changed\n")
        git(r, "commit", "-qam", "edit A")
        expect("committed edit", r, "scoped", ["TauCeti.A"])

        r = fixture(root, "staged")
        write(r, "TauCeti/B.lean", "changed\n")
        git(r, "add", "TauCeti/B.lean")
        expect("staged edit", r, "scoped", ["TauCeti.B"])

        r = fixture(root, "unstaged")
        write(r, "TauCeti/A.lean", "changed\n")
        expect("unstaged edit", r, "scoped", ["TauCeti.A"])

        r = fixture(root, "untracked")
        write(r, "TauCeti/New/C'.lean")
        expect("untracked new module", r, "scoped", ["TauCeti.New.C'"])

        r = fixture(root, "subdirectory")
        write(r, "TauCeti/Sub/X.lean")
        write(r, "TauCeti/Y.lean")
        write(r, "TauCeti/B.lean", "changed\n")
        relative = Path(root) / "relative.gitconfig"
        relative.write_text("[diff]\n\trelative = true\n")
        expect(
            "run from a subdirectory with diff.relative",
            r,
            "scoped",
            ["TauCeti.B", "TauCeti.Sub.X", "TauCeti.Y"],
            cwd=r / "TauCeti" / "Sub",
            config=str(relative),
        )

        r = fixture(root, "ignored")
        write(r, ".gitignore", "/.lake/\nscratch/\n")
        git(r, "commit", "-qam", "ignore scratch")
        git(r, "update-ref", "refs/remotes/origin/main", "HEAD")
        write(r, "TauCeti/scratch/Hidden.lean")
        write(r, "scratch/notes.lean")
        expect("ignored untracked module under TauCeti/", r, "scoped", ["TauCeti.scratch.Hidden"])

        r = fixture(root, "mixed")
        write(r, "TauCeti/A.lean", "changed\n")
        git(r, "commit", "-qam", "edit A")
        write(r, "TauCeti/B.lean", "changed\n")
        git(r, "add", "-A")
        write(r, "TauCeti/Z.lean")
        expect("committed + staged + untracked", r, "scoped", ["TauCeti.A", "TauCeti.B", "TauCeti.Z"])

        r = fixture(root, "deleted")
        git(r, "rm", "-q", "TauCeti/Old.lean")
        expect("staged deletion", r, "full", [], "deleted module: TauCeti/Old.lean")

        r = fixture(root, "deleted-worktree")
        (r / "TauCeti/Old.lean").unlink()
        expect("working-tree deletion", r, "full", [], "deleted module")

        r = fixture(root, "renamed")
        git(r, "mv", "TauCeti/Old.lean", "TauCeti/New.lean")
        git(r, "commit", "-qm", "rename")
        expect("rename: both ends", r, "full", ["TauCeti.New"], "deleted module: TauCeti/Old.lean")

        for pin in ("lean-toolchain", "lake-manifest.json", "lakefile.toml"):
            r = fixture(root, f"pin-{pin}")
            write(r, pin, "dirty\n")
            write(r, "TauCeti/A.lean", "changed\n")
            expect(f"{pin} changed only in the working tree", r, "full", ["TauCeti.A"], pin)
        r = fixture(root, "pin-committed")
        write(r, "lean-toolchain", "bumped\n")
        git(r, "commit", "-qam", "bump")
        expect("committed pin change", r, "full", [], "lean-toolchain")
        r = fixture(root, "lakefile-lean")
        write(r, "lakefile.lean")
        expect("untracked lakefile.lean", r, "full", [], "lakefile.lean")

        r = fixture(root, "root")
        write(r, "TauCeti.lean", "changed\n")
        expect("root module", r, "full", [], "outside the module inventory: TauCeti.lean")

        r = fixture(root, "unicode")
        write(r, "TauCeti/Ünïcode.lean")
        write(r, "TauCeti/A.lean", "changed\n")
        expect("Unicode Lean path", r, "full", ["TauCeti.A"], "TauCeti/Ünïcode.lean")

        r = fixture(root, "newline")
        write(r, "TauCeti/a\nb.lean")
        expect("newline in a Lean path", r, "full", [], "outside the module inventory")

        r = fixture(root, "script-lean")
        write(r, "scripts/Axioms.lean")
        expect("Lean outside TauCeti/", r, "full", [], "scripts/Axioms.lean")

        r = fixture(root, "docs")
        write(r, "README.md", "changed\n")
        write(r, "docs/Ünïcode notes.md")
        expect("documentation only", r, "scoped", [])

        r = fixture(root, "nothing")
        expect("no change at all", r, "scoped", [])

        r = fixture(root, "main-advanced")
        write(r, "TauCeti/A.lean", "changed\n")
        git(r, "commit", "-qam", "edit A")
        git(r, "checkout", "-q", "-b", "upstream", "main")
        write(r, "TauCeti/B.lean", "upstream\n")
        write(r, "lean-toolchain", "upstream\n")
        git(r, "commit", "-qam", "main moves on")
        git(r, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(r, "checkout", "-q", "feature")
        expect("main advanced past the merge base", r, "scoped", ["TauCeti.A"])

        r = fixture(root, "full-lint")
        write(r, "TauCeti/A.lean", "changed\n")
        for policy in ("full-lint", "lint-repair", "bump"):
            expect(f"{policy} policy", r, "full", ["TauCeti.A"], f"{policy} policy", policy=policy)

        # Bubble sandboxes route https://github.com/ through a local proxy with url.insteadOf, and add
        # an untracked SSH-form `github` remote; the canonical origin must still be recognised.
        r = fixture(root, "insteadof")
        git(r, "remote", "add", "github", "git@github.com:TauCetiProject/TauCeti.git")
        write(r, "TauCeti/A.lean", "changed\n")
        proxied = Path(root) / "proxy.gitconfig"
        proxied.write_text('[url "http://127.0.0.1:7777/git/"]\n\tinsteadOf = https://github.com/\n')
        expect("sandbox insteadOf proxy", r, "scoped", ["TauCeti.A"], config=str(proxied))

        r = fixture(root, "ssh-remote", remote="git@github.com:TauCetiProject/TauCeti.git")
        write(r, "TauCeti/A.lean", "changed\n")
        expect("ssh canonical remote", r, "scoped", ["TauCeti.A"])

        r = fixture(root, "no-main", track_main=False)
        write(r, "TauCeti/A.lean", "changed\n")
        expect("missing canonical main ref", r, "unknown", [], "no local canonical")

        for bad in (
            "https://notgithub.com/TauCetiProject/TauCeti.git",
            "/tmp/github.com/TauCetiProject/TauCeti",
            "https://github.com/TauCetiProject/TauCetiWorker.git",
        ):
            r = fixture(root, "lookalike-" + re.sub(r"\W", "_", bad), remote=bad)
            write(r, "TauCeti/A.lean", "changed\n")
            expect(f"lookalike remote {bad}", r, "unknown", [], "no local canonical")

        r = fixture(root, "fork-only", remote="https://github.com/alice/TauCeti.git")
        write(r, "TauCeti/A.lean", "changed\n")
        expect("only a fork remote", r, "unknown", [], "no local canonical")

        r = fixture(root, "unrelated")
        git(r, "checkout", "-q", "--orphan", "orphan")
        git(r, "commit", "-qm", "unrelated")
        expect("merge-base", r, "unknown", [], "merge-base")

        src = fixture(root, "shallow-src")
        shallow = Path(root) / "shallow"
        subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{src}", str(shallow)], check=True)
        git(shallow, "remote", "set-url", "origin", CANONICAL)
        git(shallow, "update-ref", "refs/remotes/origin/main", "HEAD")
        expect("shallow history", shallow, "unknown", [], "shallow")

    # The canary helper path is explicitly opted in; V0 remains the dispatch default.
    os.environ["TAUCETI_VERIFY_HELPER"] = "1"
    # Every authoring/repair prompt, rendered as the worker renders it, carries the same rules.
    sys.path.insert(0, str(HERE))
    from prompt_wrapper_paths import CALL_SITES

    for name in ("roadmap.md", "fix.md", "fix-ci.md", "rebase.md", "bump.md", "lint-repair.md", "overlap-fix.md"):
        subs = dict(CALL_SITES[name])
        policy = subs.get("SCOPE_POLICY", "ordinary")
        subs["LOCAL_VERIFICATION"] = tc.agents.local_verification(policy)
        text = tc.agents.fill_prompt(tc.paths.HERE / "prompts" / name, **subs)
        check(f"{name}: dispatches to the absolute helper", '/tauceti-verify"' in text)
        check(f"{name}: names its policy", f"policy is `{policy}`" in text)
        check(f"{name}: forbids name-based waits", "`pgrep`" in text and "notify or resume you" in text)
        check(f"{name}: requires pipefail", "set -o pipefail" in text)
        check(f"{name}: avoids GitHub scope reads", "`scripts/lint-scope.sh` alongside the helper" in text)
        check(f"{name}: report separates local checks from CI", "not full CI" in text)
        check(f"{name}: no unscoped whole-suite rerun", "run the WHOLE suite" not in text)
        check(f"{name}: no bare unscoped audit command block", "\nlake exe axioms\n" not in text)
        check(f"{name}: no stale DuplicateDeclarations script", "DuplicateDeclarations.lean" not in text)

    # Both verifier paths add the same optional publication instruction.
    from unittest.mock import patch

    for helper in ("0", "1"):
        with patch.dict(os.environ, TAUCETI_VERIFY_HELPER=helper, TAUCETI_SELF_TESTED="1"):
            text = tc.agents.local_verification("ordinary")
            with patch.dict(os.environ, {"TAUCETI_ROUND_DEADLINE": "", "TAUCETI_SHELL_LIMIT_SECONDS": "1200"}):
                text = tc.agents.local_verification("ordinary")
            wait_ms = "1200000"
            check(
                f"Codex helper={helper}: long-poll the existing session within the command budget",
                f'`write_stdin` with `chars=""` and `yield_time_ms={wait_ms}`' in text,
            )
            check(
                f"Codex helper={helper}: wait on a yielded exec cell",
                f"If `exec` returns a cell ID, call `wait` with that `cell_id` and `yield_time_ms={wait_ms}`" in text,
            )
            check(
                f"self-tested helper={helper}: label the PR after verification",
                "Apply the `self-tested` label to the PR" in text
                and "gh-safe-pr-create" in text
                and "matching verification receipt" in text
                and "failed, incomplete, or outdated" in text,
            )
            check(
                f"self-tested helper={helper}: author-only comment fallback for missing label permissions",
                "lack label permissions" in text
                and ".permissions.triage" in text
                and "do not run `gh pr edit`" in text
                and "you are the PR author" in text
                and "gh pr comment <number> --repo TauCetiProject/TauCeti --body self-tested" in text
                and "do not post duplicate requests" in text,
            )
            check(
                f"self-tested helper={helper}: keep declaration across fix pushes",
                "Keep the label in place through fix/rebase pushes" in text
                and "--remove-label self-tested" in text
                and "A push clears" not in text,
            )
            check(
                f"self-tested helper={helper}: remove only on failed local verification, never for PR CI",
                "Remove it only when local verification of the current head actually fails" in text
                and "verification fails or is incomplete" not in text
                and "Never remove `self-tested` (or post `-self-tested`) to request or re-trigger PR CI" in text
                and "`awaiting-CI` or `ci-failed` labels" in text,
            )
            for policy in ("bump", "full-lint", "lint-repair"):
                check(
                    f"self-tested helper={helper}: excludes {policy}",
                    "Apply the self-tested label after verification" not in tc.agents.local_verification(policy),
                )
        with patch.dict(os.environ, TAUCETI_SELF_TESTED="0"):
            check(
                f"self-tested helper={helper}: off by default",
                "Apply the self-tested label after verification" not in tc.agents.local_verification("ordinary"),
            )

    with (
        patch.dict(os.environ, TAUCETI_SELF_TESTED="1"),
        patch(
            "tauceti_worker.worker_sources.repository_url",
            return_value="https://git.example.org/Other/Project",
        ),
    ):
        check("self-tested never labels a different source", tc.agents.self_tested_guidance("ordinary") == "")

    # Policy comes from surveyed labels and branch only.
    sp = tc.agents.scope_policy
    check("ordinary PR", sp(("roadmap/Foo",), "feature") == "ordinary")
    check("full-lint label", sp(("Full-Lint",), "feature") == "full-lint")
    check("comma-delimited full-lint label, as CI matches it", sp(("foo,full-lint",), "feature") == "full-lint")
    check("full-lint is not a substring match", sp(("not-full-lint",), "feature") == "ordinary")
    check("lint-repair branch", sp((), "lint-repair/main") == "lint-repair")
    check("bump", sp((), "bump/x", bump=True) == "bump")
    try:
        tc.agents.local_verification("whatever")
        check("unknown policy is rejected", False)
    except tc.config.Die:
        check("unknown policy is rejected", True)

    print("FAIL" if fails else "PASS")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
