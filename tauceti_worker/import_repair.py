"""Fresh, fail-closed authorization for clean-merge import repairs on an author's own fork."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO = "TauCetiProject/TauCeti"
CLAIMS = "TauCetiProject/tauceti-claims"
BLOCK = {
    "hold",
    "keep",
    "wip",
    "on-hold",
    "blocked",
    "do-not-close",
    "human",
    "ready-to-merge",
    "bors-staging",
    "merge-conflict",
    "dont-repair-in-queue",
    "self-tested",
}


def _api(path, *args):
    raw = subprocess.check_output(
        ["gh", "api", "--hostname", "github.com", path, *args], timeout=30, stderr=subprocess.DEVNULL
    )
    return json.loads(raw)


def request_body(comments, head):
    """Only updated Tools recognizes this protocol. Older agents see no generic rebase marker."""
    try:
        from tauceti_tools.survey_facts import latest_import_request
    except ImportError:
        return ""
    if latest_import_request(comments) != head:
        return ""
    for row in reversed(comments or []):
        if latest_import_request([row]) == head:
            body = row["body"]
            return body if len(body) <= 32768 and "<!--tauceti-rebase:" not in body else ""
    return ""


def authorized(pr, head, branch, fork, base):
    """Use the same direct reads in the worker and the isolated push helper."""
    try:
        from tauceti_tools.queue_guard import available, owns_label

        if (
            not re.fullmatch(r"[a-f0-9]{40}", head)
            or not re.fullmatch(r"[a-f0-9]{40}", base)
            or not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", fork)
            or branch.startswith("refs/")
            or not branch
            or type(pr) is not int
            or pr <= 0
        ):
            return False
        actor = _api("user")
        if actor["login"].casefold() != fork.split("/")[0].casefold():
            return False
        if _api("repos/" + fork)["permissions"]["push"] is not True:
            return False
        pages = _api(f"repos/{REPO}/issues/{pr}/comments?per_page=100", "--paginate", "--slurp")
        rows = [c for page in pages for c in page]
        if f"<!--tauceti-import-base:v1 {base}-->" not in request_body(rows, head).splitlines():
            return False
        live = _api(f"repos/{REPO}/pulls/{pr}")
        src, dst = live["head"], live["base"]
        labels = {item["name"].casefold() for item in live["labels"]}
        return (
            live["number"] == pr
            and live["state"] == "open"
            and live["draft"] is False
            and live["mergeable"] is True
            and live["user"]["id"] == actor["id"] == src["repo"]["owner"]["id"]
            and src["repo"]["fork"] is True
            and src["repo"]["full_name"].casefold() == fork.casefold()
            and src["ref"] == branch
            and src["sha"] == head
            and dst["ref"] == "main"
            and dst["sha"] == base
            and dst["repo"]["full_name"] == REPO
            and len(live["labels"]) < 100
            and "needs-rebase" in labels
            and not labels & BLOCK
            and owns_label(pr, head, base) is True
            and available(pr, head) is True
        )
    except (
        ImportError,
        OSError,
        subprocess.SubprocessError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        StopIteration,
    ):
        return False


def push_environment(scope, owner):
    return {
        "TAUCETI_IMPORT_REPAIR": json.dumps(scope),
        "TAUCETI_IMPORT_PYTHON": sys.executable,
        "TAUCETI_IMPORT_CHECK": str(Path(__file__).resolve()),
        "TAUCETI_CLAIM_OWNER": owner,
    }


def before_push(ref, expect, remote, oid):
    pr, head, branch, fork, base = json.loads(os.environ["TAUCETI_IMPORT_REPAIR"])
    if (
        ref not in (branch, "refs/heads/" + branch)
        or expect != head
        or remote != f"https://github.com/{fork}"
        or os.environ.get("TAUCETI_CLAIM_KEY") != f"branch/{pr}"
        or os.environ.get("TAUCETI_CLAIM_REPO") != CLAIMS
        or not re.fullmatch(r"import-[0-9a-f]{32}", os.environ.get("TAUCETI_CLAIM_OWNER", ""))
        or os.environ.get("TAUCETI_PUSH_SERVICE")
    ):
        return False
    # Require a non-destructive integration of the exact PR head and main that were inspected.
    for commit in (head, base):
        if subprocess.run(["git", "merge-base", "--is-ancestor", commit, oid], timeout=20).returncode:
            return False
    return authorized(pr, head, branch, fork, base)


if __name__ == "__main__":
    sys.exit(0 if before_push(*sys.argv[1:]) else 77)
