#!/usr/bin/env python3
"""GitHub rejects a push that changes .github/workflows/ unless the credential holds the `workflow`
OAuth scope, and merging main into a PR branch routinely carries such changes. Without the scope a
conflict round does all its inference and building, then cannot publish (issue #1144).

This pins: the X-OAuth-Scopes parse; that preflight refuses pushing rounds when the scope is
reported missing, but not review-only rounds and not when scopes are unknown (fine-grained or App
tokens); the doctor row; and git-safe-push's hint on GitHub's workflow-scope rejection.

Exit 0 = all agree; 1 = a mismatch."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import os
import shutil
import subprocess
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


# --- parsing the `gh api --include user` response -------------------------------------------------
RESPONSE = 'HTTP/2.0 200 OK\nContent-Type: application/json\nX-Oauth-Scopes: {}\n\n{{"login": "a"}}\n'
check(
    "scopes parsed", github.parse_oauth_scopes(RESPONSE.format("gist, read:org, repo")) == {"gist", "read:org", "repo"}
)
check("workflow parsed", "workflow" in github.parse_oauth_scopes(RESPONSE.format("repo, workflow")))
check("empty header is an empty scope set", github.parse_oauth_scopes(RESPONSE.format("")) == frozenset())
check(
    "absent header (fine-grained/App token) is unknown",
    github.parse_oauth_scopes('HTTP/2.0 200 OK\nContent-Type: application/json\n\n{"x-oauth-scopes: repo": 1}\n')
    is None,
)

REAL_TOKEN_SCOPES = github.token_scopes
scopes = {"value": None}
github.token_scopes = lambda: scopes["value"]
tc.cli.token_scopes = github.token_scopes
scopes["value"] = frozenset({"repo"})
check("missing when reported without workflow", github.workflow_scope_missing())
scopes["value"] = frozenset({"repo", "workflow"})
check("not missing when reported", not github.workflow_scope_missing())
scopes["value"] = None
check("unknown is never missing", not github.workflow_scope_missing())

# --- preflight ------------------------------------------------------------------------------------
tc.cli._have = lambda tool: True
tc.cli.gh_too_old = lambda: None  # the other host check; tests/gh_min_version.py pins it
CFG = object()


def opts(only):
    return tc.RoundOpts(only=only, agent="claude", work_model="claude", sandbox_host=True, dry_run=False)


def refused(only, missing):
    calls = []
    tc.cli.workflow_scope_missing = lambda: calls.append(1) or missing
    try:
        tc.cli.preflight(CFG, opts(only))
    except tc.Die as e:
        return "workflow" in str(e) and github.WORKFLOW_SCOPE_REFRESH in str(e), calls
    return False, calls


blocked, _ = refused(["fix"], True)
check("host fix round without the scope IS refused, with the refresh command", blocked)
blocked, _ = refused(["fix"], False)
check("host fix round with the scope (or unknown scopes) is not refused", not blocked)
blocked, calls = refused(["review"], True)
check("review-only round is never refused and never asks GitHub", not blocked and not calls)
os.environ["TAUCETI_WORKER_FORGES"] = "forgejo"
blocked, calls = refused(["fix"], True)
check("Forgejo-only fix round is never refused and never asks GitHub", not blocked and not calls)
os.environ["TAUCETI_WORKER_FORGES"] = "both"
blocked, _ = refused(["fix"], True)
check("a worker that also works on GitHub IS refused", blocked)
os.environ.pop("TAUCETI_WORKER_FORGES", None)

# --- an unexecutable gh is unknown, not a crash ----------------------------------------------------
saved_gh_run = github.gh_run


def missing_gh(argv, **kwargs):
    raise FileNotFoundError("gh")


github.gh_run = missing_gh
check("a missing gh reports unknown scopes", REAL_TOKEN_SCOPES() is None)
github.gh_run = saved_gh_run

# --- doctor row -----------------------------------------------------------------------------------
scopes["value"] = frozenset({"repo"})
name, ok, note = tc.cli._workflow_scope_row()
check(
    "doctor row fails without the scope", name == "workflow scope" and not ok and github.WORKFLOW_SCOPE_REFRESH in note
)
scopes["value"] = frozenset({"repo", "workflow"})
check("doctor row passes with the scope", tc.cli._workflow_scope_row()[1])
scopes["value"] = None
check("doctor row does not fail on unknown scopes", tc.cli._workflow_scope_row()[1])

# --- git-safe-push hint ---------------------------------------------------------------------------
REAL_GIT = shutil.which("git")


def push(reason):
    with tempfile.TemporaryDirectory() as tmp:
        work, shims = Path(tmp) / "work", Path(tmp) / "bin"
        shims.mkdir()
        # Every git command is real except the push, which reports GitHub's rejection.
        shim = shims / "git"
        shim.write_text(
            "#!/usr/bin/env bash\n"
            'for a in "$@"; do if [[ "$a" == push ]]; then\n'
            '  oid="$(' + REAL_GIT + ' rev-parse HEAD)"\n'
            "  printf 'To https://github.com/x/y\\n!\\t%s:refs/heads/b\\t[remote rejected] (%s)\\nDone\\n' "
            '"$oid" "$GIT_SHIM_REASON"\n'
            "  exit 1\nfi; done\n"
            f'exec {REAL_GIT} "$@"\n'
        )
        shim.chmod(0o755)
        env = {
            **os.environ,
            "PATH": f"{shims}{os.pathsep}{os.environ['PATH']}",
            "GIT_SHIM_REASON": reason,
            "TAUCETI_PUSH_REF": "b",
            "TAUCETI_PUSH_EXPECT": "",
            "TAUCETI_PUSH_REMOTE": "https://github.com/x/y",
            "TAUCETI_CLAIM_KEY": "",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        subprocess.run([REAL_GIT, "init", "-q", str(work)], check=True)
        subprocess.run([REAL_GIT, "-C", str(work), "commit", "-q", "--allow-empty", "-m", "x"], check=True, env=env)
        return subprocess.run(
            [str(REPO / "scripts/git-safe-push")], cwd=work, env=env, capture_output=True, text=True, timeout=60
        )


p = push("Unable to determine if workflow can be created or updated due to timeout; workflows scope may be required.")
check("workflow-scope rejection exits 79", p.returncode == 79)
check("workflow-scope rejection prints the refresh command", github.WORKFLOW_SCOPE_REFRESH in p.stderr)
p = push(
    "refusing to allow an OAuth App to create or update workflow `.github/workflows/ci.yml` without `workflow` scope"
)
check("OAuth App wording also gets the hint", p.returncode == 79 and github.WORKFLOW_SCOPE_REFRESH in p.stderr)
p = push("pre-receive hook declined")
check("other policy rejections exit 79 without the hint", p.returncode == 79 and "workflow" not in p.stderr)

sys.exit(1 if fails else 0)
