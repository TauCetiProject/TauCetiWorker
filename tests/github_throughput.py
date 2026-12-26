#!/usr/bin/env python3
"""Cross-worker cache isolation, mutation pacing, throttle retention and stable state roots."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tauceti_worker import github_outbox as outbox
from tauceti_worker import github_transport as tr
from tauceti_worker.constants import EX_GITHUB_WAIT


def reserve(queue):
    queue.put(tr.mutation_slot(os.environ))


# A long publication backoff waits in place without another API call. The old
# 15-minute budget rejected this sleep before the completed work could publish.
with (
    tempfile.TemporaryDirectory() as tmp,
    patch.dict(os.environ, {"GH_TOKEN": "test", "TAUCETI_GITHUB_SHARED_DIR": tmp}),
    patch.object(tr, "mutation_slot", side_effect=[1800, 0]),
    patch.object(tr.time, "sleep") as sleep,
    patch.object(tr.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "{}", "")) as send,
):
    started = time.time()
    result = tr.execute(["gh", "pr", "create", "--repo", "org/repo", "--head", "author:branch"], wait=True)
    assert result.returncode == 0
    sleep.assert_called_once_with(1800)
    send.assert_called_once()
    assert not outbox.intent_paths() and tr.blocking_event_since(started) is None

# Even a caller with an explicitly exhausted wait budget pauses rather than
# charging a failed round, and the existing publication intent remains retryable.
with (
    tempfile.TemporaryDirectory() as tmp,
    patch.dict(os.environ, {"GH_TOKEN": "test", "TAUCETI_GITHUB_SHARED_DIR": tmp, "TAUCETI_GH_PROXY_WAIT": "1"}),
    patch.object(tr, "mutation_slot", return_value=2),
    patch.object(tr.time, "sleep") as sleep,
    patch.object(tr.subprocess, "run") as send,
):
    started = time.time()
    result = tr.execute(["gh", "pr", "create", "--repo", "org/repo", "--head", "author:branch"], wait=True)
    assert result.returncode == EX_GITHUB_WAIT and result.github_deferred
    assert tr.blocking_event_since(started)["resource"] == "publication"
    sleep.assert_not_called()
    send.assert_not_called()
    paths = outbox.intent_paths()
    assert len(paths) == 1 and json.loads(paths.pop().read_text())["status"] == "rejected"


with (
    tempfile.TemporaryDirectory() as tmp,
    patch.dict(os.environ, {"GH_TOKEN": "test", "TAUCETI_GITHUB_SHARED_DIR": tmp}),
):
    key = ["permissions", "org/repo"]
    assert tr.shared_read(key, lambda: True, ttl=300)
    tr.invalidate(["api", "repos/org/repo/issues/7/comments", "-f", "body=x"])
    assert tr.shared_read(key, lambda: False, ttl=300)
    tr.invalidate_permissions("org/repo")
    assert tr.shared_read(key, lambda: False, ttl=300) is False
    for k in (
        ["issue_comments", "org/repo", 7],
        ["issue_comments", "org/repo", 8],
        ["open_prs", "org/repo"],
        ["open_prs", "else/repo"],
    ):
        assert tr.shared_read(k, lambda: "old") == "old"
    tr.invalidate(["api", "repos/org/repo/issues/7/comments", "-f", "body=x"])
    assert tr.shared_read(["issue_comments", "org/repo", 7], lambda: "new") == "new"
    for k in (["issue_comments", "org/repo", 8], ["open_prs", "org/repo"], ["open_prs", "else/repo"]):
        assert tr.shared_read(k, lambda: "wrong") == "old"
    assert tr.shared_read(["open_prs", "org/repo", 100], lambda: "old page") == "old page"
    tr.invalidate(["pr", "close", "7", "--repo", "org/repo"])
    assert tr.shared_read(["open_prs", "org/repo"], lambda: "closed") == "closed"

    assert tr.shared_read(["open_prs", "org/repo", 100], lambda: "new page") == "new page"

    tr.invalidate(["api", "-X", "PATCH", "repos/org/repo/issues/comments/123", "-f", "body=scoreboard"])
    assert tr.shared_read(["open_prs", "org/repo", 100], lambda: "wrong") == "new page"
    assert tr.shared_read(["issue_comments", "org/repo", 8], lambda: "updated comments") == "updated comments"

    ctx = multiprocessing.get_context("fork")
    q = ctx.Queue()
    procs = [ctx.Process(target=reserve, args=(q,)) for _ in range(5)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(5)
        assert p.exitcode == 0
    assert sum(q.get(timeout=1) == 0 for _ in procs) == 1
    # Success does not erase a reserved pacing interval.
    tr.secondary_result(os.environ)
    assert tr.mutation_slot(os.environ) > 0
    base = time.time() + 10
    with patch.object(tr.time, "time", return_value=base):
        assert tr.secondary_result(os.environ, rejected=True) == 60
        for _ in range(5):
            assert tr.secondary_result(os.environ, rejected=True) == 60
    with patch.object(tr.time, "time", return_value=base + 61):
        assert tr.secondary_result(os.environ, rejected=True) == 120
    with patch.object(tr.time, "time", return_value=base + 182):
        assert tr.mutation_slot(os.environ) == 0
        assert tr.mutation_slot(os.environ) > 0  # exactly one recovery probe
        tr.secondary_result(os.environ)

for error in (
    {"resource": "PullRequestReview", "code": "abuse", "field": "base"},
    {"resource": "PullRequestReviewComment", "message": "was submitted too quickly"},
):
    body = json.dumps({"message": "Validation Failed", "errors": [error], "status": "422"})
    assert tr.content_throttle(body)
    assert tr.content_throttle("HTTP/2.0 422\nheader: value\n\n" + body)
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.dict(os.environ, {"GH_TOKEN": "test", "TAUCETI_GITHUB_SHARED_DIR": tmp}),
    ):
        trace = "* Request at now\n* Request to https://api.github.com/repos/org/repo/pulls/7/comments\n> POST /repos/org/repo/pulls/7/comments HTTP/1.1\n< HTTP/2.0 422 Unprocessable Entity\n* Request took 1ms\n"
        with patch.object(tr.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, body, trace)):
            result = tr.execute(["gh", "api", "repos/org/repo/pulls/7/comments", "-f", "body=hello"])
        assert result.github_retry_safe and result.github_content_throttle
        assert tr.cooldown() == 0  # Comment-specific spam throttling does not block reads.
        assert tr.mutation_slot(os.environ) > 0
        with patch.object(tr.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "{}", "")) as read:
            assert tr.execute(["gh", "api", "repos/org/repo"]).returncode == 0
            read.assert_called_once()
        paths = list(outbox.intent_paths())
        assert len(paths) == 1 and json.loads(paths[0].read_text())["status"] == "rejected"
        assert not list(Path(tmp).rglob("*.failed"))
assert not tr.content_throttle(
    json.dumps({"errors": [{"resource": "PullRequestReviewComment", "code": "invalid", "field": "line"}]})
)


REPLY = 'query=mutation{addPullRequestReviewThreadReply(input:{pullRequestReviewThreadId:"t",body:"hi"}){comment{id}}}'
# Anything that may write is held during a write hold, whatever form its arguments take.
for args in (
    ["api", "graphql", "-f", REPLY],
    ["api", "graphql", "--raw-field=" + REPLY],
    ["api", "graphql", "-F", "query=@reply.graphql"],
    ["api", "graphql", "--input", "reply.json"],
    ["api", "graphql", "-f", 'query=mutation{addDiscussionComment(input:{discussionId:"d",body:"hi"}){comment{id}}}'],
    ["api", "repos/org/repo/issues/7/comments", "--raw-field=body=hi"],
    ["api", "repos/org/repo/issues/7/comments", "-fbody=hi"],
    ["api", "-XPOST", "repos/org/repo/issues/7/comments"],
    ["api", "repos/org/repo/issues/comments/7/reactions", "-f", "content=eyes"],
    ["api", "-X", "PUT", "repos/org/repo/pulls/7/merge"],
    ["api", "repos/org/repo/pulls", "--input", "pr.json"],
    ["pr", "merge", "7"],
    ["api", "-X=POST", "repos/org/repo/issues/7/comments"],
    ["api", "-iXPOST", "repos/org/repo/issues/7/comments"],
    ["api", "-X", "GET", "-X", "POST", "repos/org/repo/issues/7/comments"],
    ["api", "repos/org/repo/issues/7/comments", "-ifbody=hi"],
    ["api", "repos/org/repo/issues/7/comments", "-iF", "body=hi"],
    ["api", "graphql", "--template", "query={viewer{login}}", "--input=-"],
    ["api", "graphql", "-f", "query={viewer{login}}", "-f", "query=mutation{x}"],
):
    assert tr.holds_for_writes(args), args
for args in (
    ["api", "repos/org/repo"],
    ["api", "-X", "GET", "repos/org/repo/issues", "-f", "state=open"],
    ["api", "-XGET", "repos/org/repo/issues"],
    ["api", "graphql", "-f", "query={viewer{login}}"],
    ["pr", "view", "7"],
    ["pr", "checkout", "7"],
    ["api", "-X", "POST", "-X", "GET", "repos/org/repo/issues"],
    ["api", "-X=GET", "repos/org/repo/issues"],
):
    assert not tr.holds_for_writes(args), args

# A held write rereads the hold after sleeping: a peer may have extended it meanwhile.
with (
    tempfile.TemporaryDirectory() as tmp,
    patch.dict(os.environ, {"GH_TOKEN": "test", "TAUCETI_GITHUB_SHARED_DIR": tmp}),
    patch.object(tr, "write_hold", side_effect=[5.0, 5.0, 0.0]) as hold,
    patch.object(tr.time, "sleep") as slept,
    patch.object(tr.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "{}", "")) as sent,
):
    assert tr.execute(["gh", "pr", "edit", "7", "--add-label", "x"], wait=True).returncode == 0
    assert hold.call_count == 3 and slept.call_count == 2 and sent.call_count == 1


def secondary_403(endpoint, message):
    body = json.dumps({"message": message, "documentation_url": "https://docs.github.com"})
    trace = (
        f"* Request at now\n* Request to https://api.github.com/{endpoint}\n> POST /{endpoint} HTTP/1.1\n"
        f"< HTTP/2.0 403 Forbidden\n* Request took 1ms\ngh: {message} (HTTP 403)\n"
    )
    return subprocess.CompletedProcess([], 1, body, trace)


# GitHub's content-creation limit (403) holds only writes: a following read is sent at once,
# a following comment waits. Any other secondary limit still holds every request.
for message, content in (
    (
        "You have exceeded a secondary rate limit and have been temporarily blocked from content creation. "
        "Please retry your request again later.",
        True,
    ),
    ("You have exceeded a secondary rate limit. Please wait a few minutes before you try again.", False),
):
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.dict(os.environ, {"GH_TOKEN": "test", "TAUCETI_GITHUB_SHARED_DIR": tmp}),
    ):
        endpoint = "repos/org/repo/issues/7/comments"
        with patch.object(tr.subprocess, "run", return_value=secondary_403(endpoint, message)):
            result = tr.execute(["gh", "api", endpoint, "-f", "body=hello"])
        assert result.returncode and result.github_retry_safe and result.github_content_throttle
        state = json.loads(next(Path(tmp).rglob("secondary.json")).read_text())
        assert (state.get("mutation_until", 0) > time.time()) == content
        assert (state.get("until", 0) > time.time()) != content
        assert tr.mutation_slot(os.environ) > 0  # either way, the next write waits
        with patch.object(tr.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "{}", "")) as sent:
            read = tr.execute(["gh", "api", "repos/org/repo"])
            assert (read.returncode == 0) == content
            assert sent.call_count == (1 if content else 0)
            with patch.dict(os.environ, {"TAUCETI_GH_PROXY_WAIT": "0"}):
                write = tr.execute(["gh", "api", endpoint, "-f", "body=again"])
            assert write.returncode and sent.call_count == (1 if content else 0)
            # Writes the pacer does not recognise as publications wait out the hold too.
            for unpaced in (
                ["api", "graphql", "-f", REPLY],
                ["api", "graphql", "--input", "reply.json"],
                ["api", "-X", "POST", "repos/org/repo/issues/comments/7/reactions", "-f", "content=eyes"],
                ["pr", "edit", "7", "--add-label", "x"],
            ):
                assert not tr.content_write(unpaced)
                blocked = tr.execute(["gh", *unpaced])
                assert blocked.returncode and blocked.github_before_request
            assert sent.call_count == (1 if content else 0)
            if content:
                assert tr.execute(["gh", "pr", "checkout", "7"]).returncode == 0
                assert tr.execute(["gh", "api", "graphql", "-f", "query={viewer{login}}"]).returncode == 0
                assert sent.call_count == 3

# A read that meets the content wording still holds every request, as before.
with (
    tempfile.TemporaryDirectory() as tmp,
    patch.dict(os.environ, {"GH_TOKEN": "test", "TAUCETI_GITHUB_SHARED_DIR": tmp}),
):
    message = "You have exceeded a secondary rate limit and have been temporarily blocked from content creation."
    rejected = secondary_403("repos/org/repo", message)
    rejected.stderr = rejected.stderr.replace("> POST", "> GET")
    with patch.object(tr.subprocess, "run", return_value=rejected):
        assert tr.execute(["gh", "api", "repos/org/repo"]).returncode
    assert tr.cooldown() > 0

# So does a write command whose own GraphQL lookup meets it (gh pr comment reads the PR first),
# while a rejected GraphQL mutation holds only writes.
for document, content in (
    ('query{repository(owner:"org",name:"repo"){id}}', False),
    ('mutation{addComment(input:{subjectId:"id",body:"hi"}){clientMutationId}}', True),
):
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.dict(os.environ, {"GH_TOKEN": "test", "TAUCETI_GITHUB_SHARED_DIR": tmp, "TAUCETI_GH_PROXY_WAIT": "0"}),
    ):
        rejected = secondary_403("graphql", message)
        rejected.stderr = rejected.stderr.replace("< HTTP", json.dumps({"query": document}) + "\n< HTTP")
        with patch.object(tr.subprocess, "run", return_value=rejected):
            assert tr.execute(["gh", "pr", "comment", "7", "--body", "hello"]).returncode
        assert (tr.cooldown() == 0) == content
with patch.dict(os.environ, {"XDG_STATE_HOME": "/tmp/user-state"}):
    os.environ.pop("TAUCETI_GITHUB_SHARED_DIR", None)
    assert tr.root() == Path("/tmp/user-state/tauceti/github-shared")
assert not tr.content_write(["api", "-X", "DELETE", "repos/org/repo/issues/comments/7"])
assert not tr.content_write(
    ["api", "graphql", "-f", 'query=mutation{resolveReviewThread(input:{threadId:"id"}){thread{id}}}']
)
assert tr.proxy_readonly(["api", "-X", "GET", "repos/org/repo/issues", "-f", "state=open"])
with (
    tempfile.TemporaryDirectory() as tmp,
    patch.dict(os.environ, {"GH_TOKEN": "test", "TAUCETI_GITHUB_SHARED_DIR": tmp}),
):
    old = outbox.prepare(["gh", "api", "-X", "PATCH", "repos/org/repo/issues/comments/7", "-f", "body=old"], os.environ)
    state = json.loads(old.read_text())
    state["status"] = "rejected"
    tr.atomic(old, state)
    with patch.dict(os.environ, {"TAUCETI_WORKER_ID": "another-worker"}):
        new = outbox.prepare(
            ["gh", "api", "-X", "PATCH", "repos/org/repo/issues/comments/7", "-f", "body=new"], os.environ
        )
    assert new.exists() and not old.exists()
    assert not list(Path(tmp).rglob("*.failed"))  # Superseded work is deleted, not archived.

# Recovery can keep an intent locked during a request or a long backoff. A
# different comment must remain publishable, even while the first edit's
# preparation guard is also held. Use real flock locks, with immediate failure
# if preparation accidentally tries to acquire either unrelated lock.
with (
    tempfile.TemporaryDirectory() as tmp,
    patch.dict(os.environ, {"GH_TOKEN": "test", "TAUCETI_GITHUB_SHARED_DIR": tmp}),
):
    real_locked = tr.locked
    with patch.object(tr, "locked", wraps=real_locked) as locks:
        old = outbox.prepare(
            ["gh", "api", "-X", "PATCH", "repos/org/repo/issues/comments/7", "-f", "body=old"], os.environ
        )
    comment_guard = locks.call_args_list[0].args[0]
    with (
        real_locked(comment_guard),
        real_locked(old.with_suffix(".lock")),
        patch.object(tr, "locked", side_effect=lambda path: real_locked(path, timeout=0)),
        patch.dict(os.environ, {"TAUCETI_WORKER_ID": "another-worker"}),
    ):
        new = outbox.prepare(
            ["gh", "api", "-X", "PATCH", "repos/org/repo/issues/comments/8", "-f", "body=new"], os.environ
        )
    assert old.exists() and new.exists(), "unrelated comment edits must not block or supersede one another"

from tauceti_worker import activity

with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"TAUCETI_ACTIVITY_DIR": tmp}):
    db = activity._connect()
    event = dict(
        version=1,
        kind="review_coordination",
        id="nonce",
        at=time.time(),
        worker="one",
        git_held=True,
    )
    activity._ingest(db, event)
    activity._ingest(db, event)
    buckets = json.loads(db.execute("SELECT value FROM meta WHERE key='local_coordination'").fetchone()[0])
    assert sum(b["started"] for b in buckets.values()) == 1
    db.close()
print("PASS: targeted cache invalidation, shared pacing, recovery probe, both throttles and stable state")

# Real journal import must retain coordination receipts, including those skipped by an older collector.
with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"TAUCETI_ACTIVITY_DIR": tmp}):
    journal = Path(tmp) / "worker-events.jsonl"
    with patch.dict(os.environ, {"TAUCETI_FLEET_EVENTS": str(journal)}):
        event = dict(
            version=1,
            kind="review_coordination",
            id="journal-review",
            at=time.time(),
            worker="one",
            git_held=True,
        )
        journal.write_text(json.dumps(event) + "\n")
        db = activity._connect()
        # An older collector advanced past this kind without ingesting it.
        db.execute(
            "INSERT OR REPLACE INTO cursors VALUES (?,?,?)",
            (str(journal), journal.stat().st_ino, journal.stat().st_size),
        )
        db.execute("DELETE FROM meta WHERE key='coordination_journal_schema'")
        db.commit()
        db.close()
        db = activity._connect()
        activity.backfill(db)
        activity.backfill(db)
        buckets = json.loads(db.execute("SELECT value FROM meta WHERE key='local_coordination'").fetchone()[0])
        assert sum(b["started"] for b in buckets.values()) == 1
        assert sum(b["git_held"] for b in buckets.values()) == 1
        db.close()
print("PASS: coordination journal import and one-time cursor replay are idempotent")
