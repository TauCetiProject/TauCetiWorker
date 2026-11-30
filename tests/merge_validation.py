"""Regression test: merge-validation git semantics — merge onto main, conflict fallback.

The worker's TAUCETI_MERGE_VALIDATION=1 path validates the PR head merged onto origin/main
(the tree GitHub pull_request CI builds) and falls back to the bare head when the merge
conflicts. This tests the exact git command sequence on scratch repos.
"""
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import _isolated_state  # noqa: F401


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=30)


def init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "t@t")
    git(path, "config", "user.name", "t")
    (path / "base.txt").write_text("base\n")
    git(path, "add", ".")
    git(path, "commit", "-qm", "base")


def main():
    with tempfile.TemporaryDirectory() as td:
        origin = Path(td) / "origin"
        init_repo(origin)
        # main moves forward
        (origin / "base.txt").write_text("base\nmain-change\n")
        git(origin, "commit", "-qam", "main change")

        work = Path(td) / "work"
        subprocess.run(["git", "clone", "-q", str(origin), str(work)], capture_output=True, timeout=30)
        git(work, "config", "user.email", "t@t")
        git(work, "config", "user.name", "t")
        # PR branch from before main's change
        first = git(work, "rev-list", "--max-parents=0", "HEAD").stdout.strip()
        git(work, "checkout", "-qb", "pr-branch", first)
        (work / "pr.txt").write_text("pr work\n")
        git(work, "add", ".")
        git(work, "commit", "-qm", "pr work")

        # Case 1: clean merge — merged tree contains both main and PR content
        r = git(work, "merge", "--no-edit", "origin/main")
        assert r.returncode == 0, f"clean merge failed: {r.stderr}"
        assert (work / "pr.txt").read_text() == "pr work\n"
        assert "main-change" in (work / "base.txt").read_text()
        head_subject = git(work, "log", "-1", "--format=%s").stdout.strip()
        assert "Merge" in head_subject, head_subject

        # Case 2: conflicting merge — abort leaves tree at bare head
        (work / "base.txt").write_text("conflicting pr edit\n")
        git(work, "commit", "-qam", "conflicting pr edit")
        (origin / "base.txt").write_text("conflicting main edit\n")
        git(origin, "commit", "-qam", "conflicting main edit")
        git(work, "fetch", "-q", "origin", "main")
        bare = git(work, "rev-parse", "HEAD").stdout.strip()
        r = git(work, "merge", "--no-edit", "origin/main")
        assert r.returncode != 0, "expected conflict"
        git(work, "merge", "--abort")
        after = git(work, "rev-parse", "HEAD").stdout.strip()
        assert after == bare, "abort did not restore bare head"
        assert (work / "base.txt").read_text() == "conflicting pr edit\n"
    print("merge_validation: ok")


if __name__ == "__main__":
    main()
