#!/usr/bin/env python3
"""Shared read-only snapshots retain old rounds and Git provenance inside sandbox mounts."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tauceti_worker import shared_repositories as shared

with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"TAUCETI_SHARED_REPOSITORIES_DIR": tmp + "/shared"}):
    source = Path(tmp) / "source"
    source.mkdir()

    def git(*args):
        return subprocess.run(["git", *map(str, args)], capture_output=True, text=True, check=True)

    git("init", "-b", "main", source)
    (source / "data").write_text("old")
    git("-C", source, "add", "data")
    git("-C", source, "-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-m", "initial")
    original = shared._git
    calls = []

    def local_git(*args):
        args = [source.as_uri() if str(a) == "https://github.com/org/roadmap" else a for a in args]
        calls.append(tuple(args))
        return original(*args)

    with patch.object(shared, "_git", side_effect=local_git):
        old = shared.snapshot("org/roadmap")
        assert old and (old / "data").read_text() == "old"
        assert old.parent.name == "snapshots-v3"
        legacy = old.parent.parent / "snapshots-v2" / ("e" * 40)
        legacy.mkdir(parents=True)
        (legacy / "old-consumer").write_text("legacy input")
        os.utime(legacy, (time.time() - 2 * 86400,) * 2)
        assert (old / ".git").is_dir() and git("-C", old, "rev-parse", "HEAD").stdout.strip() == old.name
        assert (old / "data").stat().st_mode & 0o222 == 0
        before = len(calls)
        assert shared.snapshot("org/roadmap") == old and len(calls) == before
        expired = time.time() - 2 * 86400
        os.utime(old, (expired, expired))
        garbage = old.parent / ("0" * 40)
        garbage.mkdir()
        (garbage / "unleased").write_text("disposable")
        os.utime(garbage, (expired, expired))
        # A review worker refreshes the roadmap every five minutes, so superseded snapshots are
        # collected within hours, not days; one just superseded is left for now.
        superseded, recent = old.parent / ("1" * 40), old.parent / ("2" * 40)
        for tree, age in ((superseded, 2 * 3600), (recent, 600)):
            tree.mkdir()
            (tree / "unleased").write_text("disposable")
            os.utime(tree, (time.time() - age,) * 2)
        (source / "data").write_text("new")
        git("-C", source, "add", "data")
        git("-C", source, "-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-m", "new")
        new = shared.snapshot("org/roadmap", ttl=0)
        assert new != old and (new / "data").read_text() == "new" and (old / "data").read_text() == "old"
        assert not garbage.exists(), "retaining earlier leases must not disable collection of unleased trees"
        assert not superseded.exists(), "an unleased snapshot must not be kept for a day"
        assert recent.exists(), "a snapshot superseded minutes ago is not collected yet"
        assert (legacy / "old-consumer").read_text() == "legacy input", "old consumers keep their separate namespace"
        destination = Path(tmp) / "worker/refs/roadmap"
        assert shared.attach("org/roadmap", destination, ttl=3600)
        assert destination.is_symlink() and destination.resolve() == new
        assert git("-C", destination, "config", "remote.origin.pushurl").stdout.strip() == "no_push"
        assert not (new / ".git/objects/info/alternates").exists()

        def failing_fetch(*args):
            if "fetch" in args:
                return subprocess.CompletedProcess(args, 1, "", "offline")
            return local_git(*args)

        with patch.object(shared, "_git", side_effect=failing_fetch):
            assert shared.snapshot("org/roadmap", ttl=0) == new, (
                "fetch failure must not revert to the bare mirror's original HEAD"
            )
        (source / "data").write_text("third")
        git("-C", source, "add", "data")
        git("-C", source, "-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-m", "third")
        third_sha = git("-C", source, "rev-parse", "HEAD").stdout.strip()

        def interrupted_clone(*args):
            if args[0] == "clone" and "--no-local" in args:
                Path(args[-1]).mkdir()
                (Path(args[-1]) / "partial").write_text("incomplete")
                raise subprocess.TimeoutExpired("git", 120)
            return local_git(*args)

        with patch.object(shared, "_git", side_effect=interrupted_clone):
            try:
                shared.snapshot("org/roadmap", ttl=0)
            except subprocess.TimeoutExpired:
                pass
            else:
                raise AssertionError("expected interrupted clone")
        assert not new.with_name(third_sha).exists(), "partial snapshots are never published"
        assert not list(new.parent.glob(".staging-*"))
        assert (shared.snapshot("org/roadmap", ttl=0) / "data").read_text() == "third"
        assert (old / "data").read_text() == "old", "a newer process lease must not replace an earlier one"
    # Attachments follow their destinations, while borrowed readers retain their
    # own versions only until the context exits.
    with (
        patch.dict(os.environ, TAUCETI_SHARED_REPOSITORIES_DIR=tmp + "/scoped"),
        patch.object(shared, "_git", side_effect=local_git),
    ):
        first_dest, second_dest = Path(tmp) / "first", Path(tmp) / "second"
        assert shared.attach("org/roadmap", first_dest, ttl=3600)
        first = first_dest.resolve()
        with shared.borrowed_snapshot("org/roadmap") as borrowed:
            assert borrowed == first
            os.utime(first, (expired, expired))
            (source / "data").write_text("fourth")
            git("-C", source, "add", "data")
            git("-C", source, "-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-m", "fourth")
            assert shared.attach("org/roadmap", second_dest, ttl=0)
            assert shared.attach("org/roadmap", first_dest, ttl=3600)
            assert first_dest.resolve() == second_dest.resolve() != first
            assert (borrowed / "data").read_text() == "third"
        with shared.borrowed_snapshot("org/roadmap"):
            assert not first.exists(), "released readers and superseded attachments must not pin old snapshots"
        # Releasing a borrowed reader after an exception does not keep its
        # version pinned. Other attachments continue to own their current input.
        try:
            with shared.borrowed_snapshot("org/roadmap") as failed:
                os.utime(failed, (expired, expired))
                raise RuntimeError("reader failed")
        except RuntimeError:
            pass
        (source / "data").write_text("fifth")
        git("-C", source, "add", "data")
        git("-C", source, "-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-m", "fifth")
        assert shared.attach("org/roadmap", first_dest, ttl=0)
        assert (failed / "data").read_text() == "fourth", "the other destination still owns this revision"
        assert shared.attach("org/roadmap", second_dest, ttl=3600)
        with shared.borrowed_snapshot("org/roadmap"):
            assert not failed.exists(), "failed readers and superseded destinations must release their version"
    with (
        patch.dict(os.environ, TAUCETI_SHARED_REPOSITORIES_DIR=tmp + "/process-lifetime"),
        patch.object(shared, "_git", side_effect=local_git),
    ):
        ready = Path(tmp) / "reader-ready"
        program = """import sys,time,os
from pathlib import Path
from tauceti_worker import shared_repositories as s
original=s._git
def local(*args):
    return original(*[sys.argv[1] if str(a)=='https://github.com/org/roadmap' else a for a in args])
s._git=local
with s.borrowed_snapshot('org/roadmap') as source:
    temporary=Path(sys.argv[2]+'.tmp');temporary.write_text(str(source));temporary.replace(sys.argv[2])
    time.sleep(60)
"""
        child = subprocess.Popen(
            [sys.executable, "-c", program, source.as_uri(), str(ready)],
            env={**os.environ, "PYTHONPATH": str(Path(shared.__file__).resolve().parents[1])},
        )
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists(), "reader failed to acquire its snapshot"
            pinned = Path(ready.read_text())
            os.utime(pinned, (expired, expired))
            (source / "data").write_text("sixth")
            git("-C", source, "add", "data")
            git("-C", source, "-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-m", "sixth")
            with shared.borrowed_snapshot("org/roadmap", ttl=0):
                assert (pinned / "data").read_text() == "fifth"
            child.kill()
            child.wait(timeout=5)
            with shared.borrowed_snapshot("org/roadmap"):
                assert not pinned.exists(), "owner death must release its version without a stale-PID policy"
                assert not (pinned.parent.parent / "locks-v3" / (pinned.name + ".lock")).exists()
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
    with (
        patch.dict(os.environ, TAUCETI_SHARED_REPOSITORIES_DIR=tmp + "/attach-failure"),
        patch.object(shared, "_git", side_effect=local_git),
    ):
        destination = Path(tmp) / "failure-destination"
        assert shared.attach("org/roadmap", destination, ttl=3600)
        retained = destination.resolve()
        os.utime(retained, (expired, expired))
        (source / "data").write_text("seventh")
        area = source / "areas/Algebra/Groups"
        area.mkdir(parents=True)
        (area / "Suggested.lean").write_text("-- group roadmap")
        git("-C", source, "add", ".")
        git("-C", source, "-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-m", "seventh")
        replace = Path.replace

        def fail_destination(path, target):
            if target == destination:
                raise OSError("link replacement failed")
            return replace(path, target)

        with patch.object(Path, "replace", fail_destination):
            assert not shared.attach("org/roadmap", destination, ttl=0)
        with shared.borrowed_snapshot("org/roadmap"):
            assert destination.resolve() == retained and (retained / "data").read_text() == "sixth"
        assert shared.attach("org/roadmap", destination, ttl=3600)
        with shared.borrowed_snapshot("org/roadmap"):
            assert not retained.exists()

    from tauceti_worker import config

    with (
        patch.dict(os.environ, TAUCETI_SHARED_REPOSITORIES_DIR=tmp + "/config-readers"),
        patch.object(shared, "_git", side_effect=local_git),
        patch.object(config, "ROADMAP", "org/roadmap"),
        patch.object(config, "ROADMAP_DIR", "areas"),
    ):

        class NoAPI:
            def api_jq(self, *args):
                raise AssertionError("local source listing fell back to the network")

        assert config.roadmap_areas(NoAPI()) == ["Algebra"]
        assert config.roadmap_subareas(NoAPI(), "Algebra") == ["Groups"]
    with (
        patch.dict(os.environ, TAUCETI_SHARED_REPOSITORIES_DIR=tmp + "/optional-cleanup"),
        patch.object(shared, "_git", side_effect=local_git),
    ):
        with shared.borrowed_snapshot("org/roadmap") as current:
            garbage = current.parent / ("0" * 40)
            garbage.mkdir()
            os.utime(garbage, (expired, expired))
        remove = shared.shutil.rmtree

        def failed_cleanup(path, *args, **kwargs):
            if path == garbage:
                raise OSError("temporary old snapshot deletion failure")
            return remove(path, *args, **kwargs)

        with patch.object(shared.shutil, "rmtree", side_effect=failed_cleanup):
            with shared.borrowed_snapshot("org/roadmap") as current:
                assert (current / "data").read_text() == "seventh"
                assert garbage.is_dir()
        with shared.borrowed_snapshot("org/roadmap"):
            assert not garbage.exists(), "optional cleanup failures must be retried without failing readers"
print("PASS: shared snapshot TTL, immutability, old-round retention and self-contained Git metadata")

# Reviews read the roadmap from the host snapshot instead of cloning it per review; without one,
# the engine's own clone is the fallback.
from types import SimpleNamespace  # noqa: E402

from tauceti_worker import agents  # noqa: E402

with tempfile.TemporaryDirectory() as scratch:
    state = Path(scratch)
    attached = []

    def fake_attach(repo, destination, *, ttl):
        attached.append((repo, destination, ttl))
        return True

    with patch.object(shared, "attach", fake_attach):
        flags = agents.review_roadmap(SimpleNamespace(state=state))
    assert flags == ["--roadmap-dir", str(state / "refs/review-roadmap")], flags
    assert attached == [(agents.ROADMAP, state / "refs/review-roadmap", 300)], attached
    with patch.object(shared, "attach", lambda *a, **k: False):
        assert agents.review_roadmap(SimpleNamespace(state=state)) == []
print("PASS: reviews use the shared roadmap snapshot, refreshed every 5 minutes")

# TAUCETI_ROADMAP_LISTS_REF takes the roadmap snapshot from that branch, falls back to the default
# branch when the remote has none, and keeps the two branches' snapshots apart.
from tauceti_worker import constants  # noqa: E402
from tauceti_worker import work_units as work  # noqa: E402

with tempfile.TemporaryDirectory() as tmp:
    remote = Path(tmp) / "remote"

    def git(*args):
        return subprocess.run(["git", *map(str, args)], capture_output=True, text=True, check=True)

    commit = ["-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-qm"]
    git("init", "-q", "-b", "main", remote)
    (remote / "data").write_text("main")
    git("-C", remote, "add", "data")
    git("-C", remote, *commit, "main")
    main_sha = git("-C", remote, "rev-parse", "HEAD").stdout.strip()
    original = shared._git
    urls = {"https://github.com/org/roadmap": remote.as_uri(), "https://github.com/org/review": remote.as_uri()}

    def local_git(*args):
        return original(*[urls.get(str(a), a) for a in args])

    logged = []
    with (
        patch.dict(os.environ, TAUCETI_SHARED_REPOSITORIES_DIR=tmp + "/shared"),
        patch.object(shared, "_git", side_effect=local_git),
        patch.object(constants, "ROADMAP", "org/roadmap"),
        patch.object(agents, "ROADMAP", "org/roadmap"),
        patch("tauceti_worker.config.log", logged.append),
    ):
        os.environ.pop("TAUCETI_ROADMAP_LISTS_REF", None)
        default = shared.snapshot("org/roadmap", ttl=0)
        assert (default / "data").read_text() == "main" and default.name == main_sha

        # A missing branch: the round's checkout is the default branch, and the log says why once.
        round_checkout = Path(tmp) / "worker/refs/roadmap"
        with patch.dict(os.environ, TAUCETI_ROADMAP_LISTS_REF="lists"):
            assert agents.fetch_ref("org/roadmap", round_checkout)
        assert round_checkout.resolve().name == main_sha and (round_checkout / "data").read_text() == "main"
        assert len(logged) == 1 and "lists" in logged[0] and "default branch" in logged[0], logged
        assert agents.fetch_ref("org/roadmap", round_checkout) and len(logged) == 1

        # The branch is published: a commit that is not a descendant of main, with a .lists-source.
        git("-C", remote, "checkout", "-q", "--orphan", "lists")
        (remote / "data").write_text("lists")
        (remote / ".lists-source").write_text(main_sha + "\n")
        git("-C", remote, "add", "data", ".lists-source")
        git("-C", remote, *commit, "lists")
        lists_sha = git("-C", remote, "rev-parse", "HEAD").stdout.strip()
        git("-C", remote, "checkout", "-q", "main")
        with patch.dict(os.environ, TAUCETI_ROADMAP_LISTS_REF="lists"):
            within_ttl = shared.snapshot("org/roadmap", ttl=3600)
            assert within_ttl.name == main_sha, "a fallback holds for its refresh, like any other snapshot"
            lists = shared.snapshot("org/roadmap", ttl=0)
            assert lists.name == lists_sha and (lists / "data").read_text() == "lists"
            assert shared.attach("org/roadmap", round_checkout, ttl=0)
            assert round_checkout.resolve() == lists
            assert git("-C", round_checkout, "config", "remote.origin.pushurl").stdout.strip() == "no_push"
            assert work.roadmap_head(round_checkout) == main_sha
            assert shared.snapshot("org/review", ttl=0).name == main_sha, "other repositories ignore the setting"

        # Switching the setting either way never serves the other branch's recorded snapshot, even
        # within its TTL.
        assert shared.snapshot("org/roadmap", ttl=3600) == default
        with patch.dict(os.environ, TAUCETI_ROADMAP_LISTS_REF="lists"):
            assert shared.snapshot("org/roadmap", ttl=3600) == lists
        with patch.dict(os.environ, TAUCETI_ROADMAP_LISTS_REF=""):
            assert shared.snapshot("org/roadmap", ttl=3600) == default
        with patch.dict(os.environ, TAUCETI_ROADMAP_LISTS_REF="-lists"):
            assert shared.snapshot("org/roadmap", ttl=3600) == default

    from tauceti_worker import config as worker_config

    for raw, expected in {
        "": None,
        " lists ": "lists",
        "lists/v2": "lists/v2",
        "-lists": None,
        "li sts": None,
        "a..b": None,
        "a:b": None,
        "a^b": None,
        "a~1": None,
        "a\\b": None,
        "lists/": None,
        "lists.lock": None,
    }.items():
        with patch.dict(os.environ, TAUCETI_ROADMAP_LISTS_REF=raw):
            assert worker_config.roadmap_lists_ref() == expected, (raw, worker_config.roadmap_lists_ref())
print("PASS: the roadmap snapshot follows TAUCETI_ROADMAP_LISTS_REF, falls back, and never mixes branches")

# A failed refresh of the lists branch keeps its last snapshot; with none kept, the default branch is
# served but refused to goal rounds; a branch the remote does not list is the documented fallback.
with tempfile.TemporaryDirectory() as tmp:
    remote = Path(tmp) / "remote"

    def git(*args):
        return subprocess.run(["git", *map(str, args)], capture_output=True, text=True, check=True)

    commit = ["-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit", "-qm"]
    git("init", "-q", "-b", "main", remote)
    (remote / "README").write_text("1.1")
    git("-C", remote, "add", "README")
    git("-C", remote, *commit, "main")
    git("-C", remote, "checkout", "-q", "-b", "lists")
    (remote / "items").write_text("1.1 needs nothing")
    git("-C", remote, "add", "items")
    git("-C", remote, *commit, "lists")
    lists_sha = git("-C", remote, "rev-parse", "HEAD").stdout.strip()
    git("-C", remote, "checkout", "-q", "main")
    original = shared._git
    offline = {"on": False}

    def flaky_git(*args):
        args = [remote.as_uri() if str(a) == "https://github.com/org/roadmap" else a for a in args]
        if offline["on"] and ("ls-remote" in args or "refs/heads/lists" in args):
            return subprocess.CompletedProcess(args, 128, "", "connection reset")
        return original(*args)

    logged = []
    with (
        patch.dict(os.environ, TAUCETI_SHARED_REPOSITORIES_DIR=tmp + "/shared", TAUCETI_ROADMAP_LISTS_REF="lists"),
        patch.object(shared, "_git", side_effect=flaky_git),
        patch.object(constants, "ROADMAP", "org/roadmap"),
        patch.object(agents, "ROADMAP", "org/roadmap"),
        patch("tauceti_worker.config.log", logged.append),
    ):
        round_checkout = Path(tmp) / "worker/refs/roadmap"
        assert shared.attach("org/roadmap", round_checkout, ttl=0)
        assert round_checkout.resolve().name == lists_sha and shared.lists_unavailable(round_checkout) is None
        assert logged == [], logged

        # main gains a prerequisite its lists branch has not caught up with, and the refresh fails.
        (remote / "README").write_text("1.1 needs 1.2")
        git("-C", remote, "add", "README")
        git("-C", remote, *commit, "needs")
        offline["on"] = True
        assert shared.attach("org/roadmap", round_checkout, ttl=0) and shared.attach(
            "org/roadmap", round_checkout, ttl=0
        )
        assert round_checkout.resolve().name == lists_sha, "a failed refresh keeps the lists snapshot"
        assert shared.lists_unavailable(round_checkout) is None
        assert len(logged) == 1 and "keeping the snapshot" in logged[0], logged
        offline["on"] = False
        assert shared.attach("org/roadmap", round_checkout, ttl=0) and round_checkout.resolve().name == lists_sha

    # No snapshot of the branch yet, and its fetch fails: the default branch is served, refused to goals.
    logged.clear()
    offline["on"] = True
    main_sha = git("-C", remote, "rev-parse", "main").stdout.strip()
    with (
        patch.dict(os.environ, TAUCETI_SHARED_REPOSITORIES_DIR=tmp + "/cold", TAUCETI_ROADMAP_LISTS_REF="lists"),
        patch.object(shared, "_git", side_effect=flaky_git),
        patch.object(constants, "ROADMAP", "org/roadmap"),
        patch.object(agents, "ROADMAP", "org/roadmap"),
        patch("tauceti_worker.config.log", logged.append),
    ):
        cold = Path(tmp) / "cold-worker/refs/roadmap"
        assert shared.attach("org/roadmap", cold, ttl=0) and shared.attach("org/roadmap", cold, ttl=0)
        assert cold.resolve().name == main_sha
        assert "could not be fetched" in (shared.lists_unavailable(cold) or "")
        assert len(logged) == 1 and "no goal item is assigned" in logged[0], logged
        offline["on"] = False
        assert shared.attach("org/roadmap", cold, ttl=0) and cold.resolve().name == lists_sha
        assert shared.lists_unavailable(cold) is None

        # A remote that answers and lists no such branch: the default branch, usable by goals.
        logged.clear()
        with patch.dict(os.environ, TAUCETI_ROADMAP_LISTS_REF="unpublished"):
            absent = Path(tmp) / "absent-worker/refs/roadmap"
            assert shared.attach("org/roadmap", absent, ttl=0) and shared.attach("org/roadmap", absent, ttl=0)
            assert absent.resolve().name == main_sha and shared.lists_unavailable(absent) is None
            assert len(logged) == 1 and "has no branch unpublished" in logged[0], logged
            assert shared.lists_unavailable(cold) == "the roadmap checkout was not taken from the branch unpublished"
print("PASS: a failed lists refresh keeps its snapshot, and goals never assign from an unfetched branch")
