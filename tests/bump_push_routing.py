#!/usr/bin/env python3
"""Routed bump pushes on the worker side (tauceti_worker/bump_push.py, scripts/git-safe-push).

Covered: the survey tends automatic bumps for an account without push access only when
TAUCETI_BUMP_PUSH_SERVICE is set, and never other bot PRs; the branch claim's routing variables
are produced only for a bump branch of canonical that the account cannot push; and git-safe-push
stages the commit on the fork, sends the token outside argv, and maps the service's answers to its
exit codes and publication records.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import importlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
s = importlib.import_module("tauceti_worker.survey")
bp = importlib.import_module("tauceti_worker.bump_push")
HEAD = "a" * 40
SERVICE = "https://queue.example"


def raw(**changes):
    return (
        dict(
            number=1,
            headRefOid=HEAD,
            headRefName="bump-mathlib/" + "b" * 40,
            headRepositoryOwner={"login": "TauCetiProject"},
            headRepository={"name": "TauCeti"},
            author={"login": "tauceti-review-bot[bot]", "is_bot": True},
            mergeable="MERGEABLE",
            labels=[],
            statusCheckRollup=[{"context": "build", "state": "FAILURE"}],
        )
        | changes
    )


class Reviews:
    def observe(self, prs):
        pass

    def gh_meta(self, *args, **kwargs):
        return s.Meta({"head_sha": HEAD, "states": {}}, "fresh")

    def ledger_clean_head(self, pr):
        return ""

    def ledger_blocking(self, *args):
        return False

    def newest_contest_reply(self, *args, **kwargs):
        return None


def classify(record, stages, *, push, service):
    environment = {bp.ENV: service} if service else {}
    with (
        tempfile.TemporaryDirectory() as directory,
        patch.object(s, "me", return_value="fleet"),
        patch.object(s, "can_push", return_value=push),
        patch.dict(os.environ, environment),
    ):
        if not service:
            os.environ.pop(bp.ENV, None)
        (Path(directory) / "ledger.json").write_text(json.dumps({"prs": {}}))
        return s.survey(
            SimpleNamespace(wid="test", store_dir=Path(directory), state=Path(directory)),
            SimpleNamespace(open_prs=lambda: [record], fresh_claim_age=lambda _: None),
            Reviews(),
            SimpleNamespace(read=lambda _: 0),
            stages=stages,
        )


# Survey: no push access means no bump work, unless the service routes the pushes.
assert not classify(raw(), ["bump"], push=False, service="").bump.count
assert classify(raw(), ["bump"], push=False, service=SERVICE).bump.count == 1
assert classify(raw(), ["bump"], push=True, service="").bump.count == 1
assert classify(raw(mergeable="CONFLICTING"), ["rebase"], push=False, service=SERVICE).rebaseable.count == 1
# The service pushes only bump branches, so a lint repair still needs push access.
lint = raw(headRefName="lint-repair/x")
assert not classify(lint, ["lint-repair"], push=False, service=SERVICE).lint_repair.count
assert classify(lint, ["lint-repair"], push=True, service="").lint_repair.count == 1
# A malformed URL is no service.
assert not classify(raw(), ["bump"], push=False, service="http://queue.example").bump.count
print("[OK ] survey tends automatic bumps through the service only")

# Routing variables.
branch = "bump-mathlib/" + "b" * 40
with patch.dict(os.environ, {bp.ENV: SERVICE + "/"}):
    import tauceti_worker.github as gh

    with (
        patch.object(gh, "can_push", return_value=False),
        patch.object(gh, "ensure_fork", return_value="fleet/TauCeti"),
        patch.object(gh, "me", return_value="Fleet"),
    ):
        routed = bp.environment(9, branch, "TauCetiProject", "TauCeti")
        assert routed == {
            "TAUCETI_PUSH_SERVICE": SERVICE,
            "TAUCETI_PUSH_STAGING": "https://github.com/fleet/TauCeti",
            "TAUCETI_PUSH_STAGING_REPOSITORY": "fleet/TauCeti",
            "TAUCETI_PUSH_PR": "9",
            "TAUCETI_PUSH_REPOSITORY": "TauCetiProject/TauCeti",
        }, routed
        assert bp.environment(9, "lint-repair/x", "TauCetiProject", "TauCeti") == {}
        assert bp.environment(9, branch, "fleet", "TauCeti") == {}
    # The service fetches only from the caller's own repository, so an organisation's fork declines.
    with (
        patch.object(gh, "can_push", return_value=False),
        patch.object(gh, "ensure_fork", return_value="some-org/TauCeti"),
        patch.object(gh, "me", return_value="fleet"),
    ):
        try:
            bp.environment(9, branch, "TauCetiProject", "TauCeti")
            raise AssertionError("a fork owned by someone else must decline the branch")
        except bp.Unavailable:
            pass
    with patch.object(gh, "can_push", return_value=True):
        assert bp.environment(9, branch, "TauCetiProject", "TauCeti") == {}
    with (
        patch.object(gh, "can_push", return_value=None),
        patch.object(gh, "ensure_fork", side_effect=RuntimeError("x")),
    ):
        try:
            bp.environment(9, branch, "TauCetiProject", "TauCeti")
            raise AssertionError("a missing fork must decline the branch")
        except bp.Unavailable:
            pass
print("[OK ] the branch claim routes only bump branches the account cannot push")

# git-safe-push in service mode.
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}


def run_git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env={**os.environ, **GIT_ENV}
    ).stdout.strip()


with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    work, fork = tmp / "work", tmp / "fork.git"
    run_git(tmp, "init", "-q", "--bare", str(fork))
    run_git(tmp, "init", "-q", str(work))
    (work / "a").write_text("1\n")
    run_git(work, "add", "a")
    run_git(work, "commit", "-qm", "base")
    expected = run_git(work, "rev-parse", "HEAD")
    (work / "a").write_text("2\n")
    run_git(work, "commit", "-qam", "repair")
    tip = run_git(work, "rev-parse", "HEAD")
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$FAKE_CURL_ARGV"\n'
        'cat > "$FAKE_CURL_STDIN"\n'
        'while [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift ;; --data-binary) printf "%s" "$2" > "$FAKE_CURL_BODY"; shift ;; esac; shift; done\n'
        'printf "%s" "$FAKE_ANSWER" > "$out"\n'
        'printf "%s" "$FAKE_STATUS"\n'
    )
    (bin_dir / "curl").chmod(0o755)

    def safe_push(status, scope, answer='{"pushed": true}'):
        env = {
            **os.environ,
            **GIT_ENV,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GH_TOKEN": "ghp_secret_token",
            "FAKE_STATUS": status,
            "FAKE_ANSWER": answer,
            "FAKE_CURL_ARGV": str(tmp / "argv"),
            "FAKE_CURL_STDIN": str(tmp / "stdin"),
            "FAKE_CURL_BODY": str(tmp / "body"),
            "TAUCETI_PUSH_REF": branch,
            "TAUCETI_PUSH_EXPECT": expected,
            "TAUCETI_PUSH_REMOTE": "https://github.com/TauCetiProject/TauCeti",
            "TAUCETI_PUSH_SCOPE": scope,
            "TAUCETI_PUSH_SERVICE": SERVICE,
            "TAUCETI_PUSH_STAGING": str(fork),
            "TAUCETI_PUSH_STAGING_REPOSITORY": "fleet/TauCeti",
            "TAUCETI_PUSH_PR": "9",
            "TAUCETI_PUSH_REPOSITORY": "TauCetiProject/TauCeti",
        }
        env.pop("TAUCETI_CLAIM_KEY", None)
        return subprocess.run([REPO / "scripts" / "git-safe-push"], cwd=work, env=env, capture_output=True, text=True)

    def ref(name):
        result = subprocess.run(["git", "-C", str(work), "rev-parse", "--verify", "--quiet", name], capture_output=True)
        return result.returncode == 0

    for status, code, scope in [
        ("200", 0, "ok"),
        ("409", 78, "stale"),
        ("422", 79, "policy"),
        ("401", 77, "auth"),
        ("502", 1, "uncertain"),
        ("000", 1, "down"),
    ]:
        result = safe_push(status, scope)
        assert result.returncode == code, (status, result.returncode, result.stderr)
        assert ref(f"refs/tauceti/published/scope/{scope}/{branch}") == (code == 0), status
        assert ref(f"refs/tauceti/pending-push/{scope}/{branch}") == (code == 1), status
        assert ref(f"refs/tauceti/push-rejected-scope/{scope}/{branch}") == (code in (77, 78, 79)), status
    assert run_git(fork, "rev-parse", "refs/heads/tauceti-bump-push/9") == tip
    assert "ghp_secret_token" not in (tmp / "argv").read_text()
    assert "Bearer ghp_secret_token" in (tmp / "stdin").read_text()
    assert (tmp / "argv").read_text().split("\n")[0].endswith(SERVICE + "/bump-push")
    assert json.loads((tmp / "body").read_text()) == {
        "repository": "TauCetiProject/TauCeti",
        "pr": 9,
        "ref": branch,
        "expected": expected,
        "tip": tip,
        "source_repository": "fleet/TauCeti",
        "source_ref": "tauceti-bump-push/9",
    }
    # "already" may be someone else's push: it is published as before, but not this round's own.
    for scope, answer in (("already", '{"pushed": true, "already": true}'), ("garbled", "<html>")):
        assert safe_push("200", scope, answer).returncode == 0
        assert ref(f"refs/tauceti/published/scope/{scope}/{branch}"), scope
    # A later push of the same round asks to advance from the round's own first one; a round that
    # pushed nothing still asks from the head it started from.
    (work / "a").write_text("3\n")
    run_git(work, "commit", "-qam", "second repair")
    for scope, head in (
        ("stale", expected),
        ("uncertain", expected),
        ("already", expected),
        ("garbled", expected),
        ("ok", tip),
    ):
        assert safe_push("200", scope).returncode == 0
        body = json.loads((tmp / "body").read_text())
        assert (body["expected"], body["tip"]) == (head, run_git(work, "rev-parse", "HEAD")), scope
    # An incomplete routing never reaches the service.
    (tmp / "argv").unlink()
    result = subprocess.run(
        [REPO / "scripts" / "git-safe-push"],
        cwd=work,
        env={
            **os.environ,
            "TAUCETI_PUSH_REF": branch,
            "TAUCETI_PUSH_EXPECT": expected,
            "TAUCETI_PUSH_SERVICE": SERVICE,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_CURL_ARGV": str(tmp / "argv"),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 80, result.stderr
    assert not (tmp / "argv").exists()
print("[OK ] git-safe-push stages on the fork and maps the service's answers")
