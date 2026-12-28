#!/usr/bin/env python3
"""Rounds in worktrees of one host clone: all-or-nothing, nothing unpushed is kept.

`main` runs the per-round scenario (`TAUCETI_PERSISTENT_WORKTREES=0`: a fresh worktree per round);
`persistent_rounds` the default, where each worker keeps and resets its worktree.

Local git fixtures only (no GitHub, no agents). Exit 0 = all assertions hold; 1 = a mismatch.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import fcntl
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc  # noqa: E402
from tauceti_worker import live_use  # noqa: E402
from tauceti_worker import round_worktrees as rw  # noqa: E402

fails = 0


def check(name, cond):
    global fails
    fails += not cond
    print(f"[{'OK ' if cond else 'BAD'}] {name}")


def git(repo, *args, check_rc=True):
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check_rc and p.returncode:
        raise RuntimeError(f"git {args}: {p.stderr}")
    return p.stdout


def identity(repo):
    for key, value in (("user.email", "t@example.com"), ("user.name", "t"), ("commit.gpgsign", "false")):
        git(repo, "config", key, value)


def worker(root, wid):
    state = root / "workers" / wid
    state.mkdir(parents=True, exist_ok=True)
    (state / "round.lock").touch()
    return SimpleNamespace(wid=wid, state=state, checkout=state / "checkout", data_home=root / "home" / wid)


def settled(tree, timeout=60):
    """Wait until no process uses ``tree``. A commit or fetch leaves git's detached auto-maintenance
    running in it for a moment, and a round end rightly defers removing a tree that is in use."""
    deadline = time.monotonic() + timeout
    while users := live_use.live_users(tree):
        if time.monotonic() >= deadline:
            raise RuntimeError(f"{tree} is still in use after {timeout}s: {', '.join(users)}")
        time.sleep(0.05)


def legacy_absent(cfg):
    """No recovery records, retained checkouts or cleanup queues are written."""
    return not any(
        (path).exists()
        for path in (
            cfg.state / "recovery",
            cfg.state / "recovery-cleanup",
            cfg.state / "retained-checkouts",
            cfg.checkout.parent / "retained-checkouts",
        )
    )


def main():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        os.environ["TAUCETI_ACTIVITY_DIR"] = str(root / "activity")
        os.environ["TAUCETI_HOST_REPOSITORIES"] = str(root / "host")
        seed = root / "seed"
        seed.mkdir()
        git(seed, "init", "-q", "-b", "main")
        identity(seed)
        (seed / ".gitignore").write_text(".lake/\n")
        (seed / "A.lean").write_text("theorem a : True := trivial\n")
        git(seed, "add", "-A")
        git(seed, "commit", "-qm", "seed")
        origin = root / "origin.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(origin)], check=True)
        agents = tc.agents
        agents.sync_mathlib_pool = lambda cfg: None
        agents.CHECKOUT_URL = str(origin)
        main_oid = git(origin, "rev-parse", "main").strip()

        # 0. Worktrees are the default; only an explicit opt-out turns them off.
        check("unset means worktrees", rw.enabled({}))
        check("empty means worktrees", rw.enabled({"TAUCETI_ROUND_WORKTREES": ""}))
        check("1 means worktrees", rw.enabled({"TAUCETI_ROUND_WORKTREES": "1"}))
        for off in ("0", "false", "No", " off "):
            check(f"{off!r} opts out", not rw.enabled({"TAUCETI_ROUND_WORKTREES": off}))

        # 1. An old permanent checkout is deleted with its unpushed work; its .lake survives.
        one = worker(root, "w1")
        subprocess.run(["git", "clone", "-q", str(origin), str(one.checkout)], check=True)
        identity(one.checkout)
        (one.checkout / "A.lean").write_text("theorem legacy : True := trivial\n")
        git(one.checkout, "commit", "-qam", "unpublished legacy work")
        (one.checkout / ".lake/build").mkdir(parents=True)
        (one.checkout / ".lake/build/A.olean").write_text("warm build")
        os.environ["TAUCETI_ROUND_WORKTREES"] = "1"
        os.environ["TAUCETI_PERSISTENT_WORKTREES"] = "0"
        settled(one.checkout)
        # A live round holds its worker's round lock, as RoundContext does.
        live = (one.state / "round.lock").open("a+")
        fcntl.flock(live, fcntl.LOCK_EX)
        check("first round prepares", agents.prepare_checkout(one, work="fix", pr=1))
        check("the checkout is now a worktree of the host clone", rw.owns(one.checkout))
        check("detached at origin/main", git(one.checkout, "rev-parse", "HEAD").strip() == main_oid)
        check("no branch is checked out", not git(one.checkout, "symbolic-ref", "-q", "HEAD", check_rc=False).strip())
        check("nothing of the old checkout was saved", legacy_absent(one))
        check("warm .lake came along", (one.checkout / ".lake/build/A.olean").read_text() == "warm build")

        # 2. Unpushed work is discarded at round end with the worktree.
        identity(one.checkout)
        (one.checkout / "A.lean").write_text("theorem lost : True := trivial\n")
        git(one.checkout, "commit", "-qam", "commit then reset away")
        (one.checkout / "Draft.lean").write_text("unpushed draft\n")
        settled(one.checkout)
        rw.release(one)
        check("round end removed the worktree", not one.checkout.exists())
        check("nothing unpushed was saved", legacy_absent(one))
        check(".lake waits between rounds", (rw.parked_lake(one) / "build/A.olean").is_file())
        check("the next round prepares again", agents.prepare_checkout(one, work="fix", pr=1))
        check(".lake is back in the new worktree", (one.checkout / ".lake/build/A.olean").is_file())

        # 3. Shared config that would act on every round is cleared; hooks point nowhere.
        clone = rw.host_clone()
        subprocess.run(["git", f"--git-dir={clone}", "config", "core.fsmonitor", "/tmp/evil"], check=True)
        (clone / "hooks").mkdir(exist_ok=True)
        (clone / "hooks/pre-commit").write_text("#!/bin/sh\nexit 1\n")
        subprocess.run(["git", f"--git-dir={clone}", "config", "remote.origin.url", "/tmp/a-fork"], check=True)
        subprocess.run(["git", f"--git-dir={clone}", "config", "gpg.program", "/tmp/evil"], check=True)
        planted = rw.root() / "no-hooks"
        planted.chmod(0o700)
        (planted / "post-checkout").write_text("#!/bin/sh\nexit 1\n")
        two = worker(root, "w2")
        crashed = (two.state / "round.lock").open("a+")
        fcntl.flock(crashed, fcntl.LOCK_EX)
        check("a second worker prepares its own worktree", agents.prepare_checkout(two, work="fix", pr=2))
        check("another live round's worktree is untouched", rw.owns(one.checkout))
        config = subprocess.run(["git", f"--git-dir={clone}", "config", "--list"], capture_output=True, text=True)
        check("fsmonitor was removed", "core.fsmonitor" not in config.stdout)
        check("hooks were removed", not (clone / "hooks/pre-commit").exists())
        check("the hooks target is empty again", not any(planted.iterdir()))
        check("gpg.program was removed", "gpg.program" not in config.stdout)
        check("origin is canonical again", f"remote.origin.url={origin}" in config.stdout)
        check("hooksPath points at an empty directory", "core.hookspath=" in config.stdout.lower())
        trees = [
            ln for ln in git(one.checkout, "worktree", "list", "--porcelain").splitlines() if ln.startswith("worktree ")
        ]
        check("one host clone, two worktrees", len(trees) == 3)

        # 4. A crashed round's worktree is removed once its round lock is free.
        identity(two.checkout)
        (two.checkout / "Crash.lean").write_text("unsaved work of a crashed round\n")
        if Path("/proc/locks").exists():
            rw.release(one)
            agents.prepare_checkout(one, work="fix", pr=1)
            check("a held round lock protects a live round's worktree", two.checkout.exists())
            crashed.close()  # the round dies without its cleanup
            settled(two.checkout)
            rw.release(one)
            check("the next round prepares", agents.prepare_checkout(one, work="fix", pr=1))
            check("a crashed round's worktree is removed", not two.checkout.exists())
            check("nothing of the crashed round was saved", legacy_absent(two))

        # 5. A leftover tree without git metadata is deleted, never moved aside.
        rw.release(one)
        one.checkout.mkdir()
        (one.checkout / "stray").write_text("no git metadata\n")
        check("prepare replaces a tree without git metadata", agents.prepare_checkout(one, work="fix", pr=1))
        check("the stray tree is gone", not (one.checkout / "stray").exists() and legacy_absent(one))
        rw.release(one)

        # 6. A source checkout is prepared while its source is active, from that source's host clone,
        # and the round ends after the source is no longer active. It is still removed: a leftover
        # one is swept by another worker's round, holding this worker's round lock as it starts.
        other = root / "other.git"
        subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(other)], check=True)
        source = SimpleNamespace(
            wid=one.wid,
            state=one.state / "sources/abc",
            checkout=one.state / "sources/abc/checkout",
            data_home=one.data_home,
        )
        agents.CHECKOUT_URL = str(other)
        check("a source checkout prepares", agents.prepare_checkout(source, work="fix", pr=3))
        source_clone = rw.host_clone()
        agents.CHECKOUT_URL = str(origin)
        check("the source checkout belongs to another host clone", source_clone != rw.host_clone())
        check("it is not a worktree of the default clone", not rw.owns(source.checkout))
        settled(source.checkout)
        rw.release(one)
        check("round end removed the source worktree", not source.checkout.exists())
        listed = subprocess.run(
            ["git", f"--git-dir={source_clone}", "worktree", "list", "--porcelain"], capture_output=True, text=True
        ).stdout
        check("its host clone no longer lists it", str(source.checkout) not in listed)

        # 7. Turning the flag off again returns to an ordinary checkout, keeping .lake.
        check("prepare again", agents.prepare_checkout(one, work="fix", pr=1))
        os.environ["TAUCETI_ROUND_WORKTREES"] = "0"
        check("flag off prepares", agents.prepare_checkout(one, work="fix", pr=1))
        check("an ordinary clone again", live_use.checkout_kind(one.checkout) == "standalone")
        check(".lake kept across the switch", (one.checkout / ".lake/build/A.olean").is_file())
        live.close()
        os.environ["TAUCETI_ROUND_WORKTREES"] = "1"
        del os.environ["TAUCETI_PERSISTENT_WORKTREES"]
        persistent_rounds(root, origin, seed)
    print("PASS" if not fails else f"FAIL ({fails})")
    return 1 if fails else 0


def persistent_rounds(root, origin, seed):
    import contextlib
    import io
    import json
    from unittest.mock import patch

    agents = tc.agents
    os.environ["TAUCETI_HOST_REPOSITORIES"] = str(root / "persistent-host")
    main_oid = git(origin, "rev-parse", "main").strip()
    check("persistent worktrees are the default", rw.persistent({}))
    check("0 opts out", not rw.persistent({"TAUCETI_PERSISTENT_WORKTREES": "0"}))
    one, two = worker(root, "p1"), worker(root, "p2")
    lock_one = (one.state / "round.lock").open("a+")
    fcntl.flock(lock_one, fcntl.LOCK_EX)
    log = io.StringIO()
    with contextlib.redirect_stderr(log), contextlib.redirect_stdout(log):
        check("a first round adds the worktree", agents.prepare_checkout(one, work="fix", pr=1))
    check("adding is logged with the lock wait", "worktrees: added checkout at" in log.getvalue())
    check("and the lock wait is measured", "host lock wait" in log.getvalue())
    (one.checkout / ".lake/build").mkdir(parents=True)
    (one.checkout / ".lake/build/A.olean").write_text("warm build")
    untouched = (one.checkout / ".gitignore").stat()

    # 1. Round end keeps the tree; the next round discards everything unpushed, keeping `.lake`.
    identity(one.checkout)
    git(one.checkout, "switch", "-q", "-c", "tauceti/p1/pr-1")
    (one.checkout / "A.lean").write_text("theorem lost : True := trivial\n")
    git(one.checkout, "commit", "-qam", "unpushed commit")
    (one.checkout / "A.lean").write_text("theorem dirty : True := trivial\n")
    (one.checkout / "Draft.lean").write_text("untracked draft\n")
    (one.checkout / "build").mkdir()
    (one.checkout / "build/ignored").write_text("x")
    settled(one.checkout)
    rw.release(one)
    check("round end keeps the worktree", rw.owns(one.checkout))
    check(".lake stays in place", (one.checkout / ".lake/build/A.olean").is_file())
    check("nothing is parked", not rw.parked_lake(one).exists())
    # The round's agent added a tree of its own beside the checkout. Another worker has its checkout,
    # a side tree of its own and a tree under the temporary directory, all registered long ago.
    clone = rw.host_clone()
    other = worker(root, "p3")
    with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
        check("another worker prepares", agents.prepare_checkout(other, work="fix", pr=3))
    (other.checkout / "Unsaved.lean").write_text("work of a round in flight\n")
    (other.checkout / ".lake/build").mkdir(parents=True)
    beside, theirs, elsewhere = one.checkout.parent / "47534-main-audit", other.checkout.parent / "audit", root / "side"
    for side in (beside, theirs, elsewhere):
        git(clone, "worktree", "add", "-q", "--detach", str(side), main_oid)
        (side / ".lake/build").mkdir(parents=True)
        (side / ".lake/build/A.olean").write_text("a second build of main")
    then = time.time() - 30 * 24 * 3600
    for tree in (other.checkout, theirs, elsewhere):
        os.utime(rw._admin(tree) / "gitdir", (then, then))
    # That worker's round holds its lock from outside its checkout, between two commands of its agent.
    holder = subprocess.Popen(
        [sys.executable, "-c", "import fcntl,sys,time; f=open(sys.argv[1],'a+'); fcntl.flock(f, fcntl.LOCK_EX); print('held', flush=True); time.sleep(600)",
         str(other.state / "round.lock")],
        cwd=root, stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    holder.stdout.readline()
    log = io.StringIO()
    with contextlib.redirect_stderr(log), contextlib.redirect_stdout(log):
        check("the next round resets it", agents.prepare_checkout(one, work="fix", pr=1))
    check("reset, not re-added", "worktrees: reset checkout at" in log.getvalue())
    check("an agent's tree beside the checkout is removed at the worker's next round", not beside.exists())
    check("the removal is logged", log.getvalue().count("worktrees: removed an agent's side tree") == 1)
    check("the checkout is not one of them", rw.owns(one.checkout))

    def theirs_intact():
        return (
            (other.checkout / "Unsaved.lean").is_file()
            and (other.checkout / ".lake/build").is_dir()
            and (theirs / ".lake/build/A.olean").is_file()
            and (elsewhere / ".lake/build/A.olean").is_file()
        )

    check("a live round's checkout and its trees are another worker's, however old", theirs_intact())
    holder.kill()
    holder.wait()
    settled(one.checkout)
    rw.release(one)
    with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
        check("and again", agents.prepare_checkout(one, work="fix", pr=1))
    check("an idle worker's too", theirs_intact())
    for tree in (theirs, elsewhere, other.checkout):
        rw._remove(tree)
    check("detached at origin/main", git(one.checkout, "rev-parse", "HEAD").strip() == main_oid)
    check("no branch is checked out", not git(one.checkout, "symbolic-ref", "-q", "HEAD", check_rc=False).strip())
    check("tracked files are main's", (one.checkout / "A.lean").read_text() == "theorem a : True := trivial\n")
    check("untracked and ignored files are gone", not (one.checkout / "Draft.lean").exists())
    check("build output outside .lake is gone", not (one.checkout / "build").exists())
    check("the tree is clean", not git(one.checkout, "status", "--porcelain"))
    check("warm .lake kept", (one.checkout / ".lake/build/A.olean").read_text() == "warm build")
    check("an unchanged file is not rewritten", (one.checkout / ".gitignore").stat().st_ino == untouched.st_ino)
    check("nothing of the round was saved", legacy_absent(one))

    # 2. A killed round's Git state (a stale index.lock, a rebase in progress) does not survive.
    git(one.checkout, "switch", "-q", "tauceti/p1/pr-1")
    git(one.checkout, "rebase", "-q", "--onto", main_oid, main_oid, "--exec", "false", check_rc=False)
    admin = rw._admin(one.checkout)
    (admin / "index.lock").write_text("")
    (admin / "MERGE_HEAD").write_text(main_oid + "\n")
    check("the fixture left a rebase in progress", (admin / "rebase-merge").is_dir())
    settled(one.checkout)
    check("a crashed round's worktree resets", agents.prepare_checkout(one, work="fix", pr=1))
    check("no rebase or merge is in progress", not any((admin / n).exists() for n in rw.STALE_STATE))
    check("and HEAD is main again", git(one.checkout, "rev-parse", "HEAD").strip() == main_oid)
    status = git(one.checkout, "status")
    check("git agrees", "rebase" not in status and "merging" not in status.lower())

    # 2b. Index flags a checkout would skip, a nested repository and a merge autostash do not survive.
    git(one.checkout, "update-index", "--skip-worktree", "A.lean")
    git(one.checkout, "update-index", "--assume-unchanged", ".gitignore")
    (one.checkout / "A.lean").write_text("theorem kept : True := trivial\n")
    (one.checkout / ".gitignore").write_text("*\n")
    git(one.checkout, "init", "-q", "nested")  # Untracked nested repository...
    (one.checkout / "sub").mkdir()
    git(one.checkout / "sub", "init", "-q")  # ...and one inside a directory.
    (admin / "MERGE_AUTOSTASH").write_text(main_oid + "\n")
    settled(one.checkout)
    check("a flagged index is rebuilt", agents.prepare_checkout(one, work="fix", pr=1))
    check("skip-worktree bytes are gone", (one.checkout / "A.lean").read_text() == "theorem a : True := trivial\n")
    check("assume-unchanged bytes are gone", (one.checkout / ".gitignore").read_text() == ".lake/\n")
    check("no index flags remain", not rw._flagged(one.checkout))
    check(
        "nested repositories are gone", not (one.checkout / "nested").exists() and not (one.checkout / "sub").exists()
    )
    check("no autostash reaches the shared stash", not git(one.checkout, "stash", "list"))
    check("still clean", not git(one.checkout, "status", "--porcelain"))
    check("warm .lake kept through a rebuild", (one.checkout / ".lake/build/A.olean").read_text() == "warm build")

    # 2c. A file changed after the last reset is deleted before the checkout, whatever the index says.
    planted = one.checkout / "Planted.lean"
    rw._record_reset(one.checkout, one.state / rw.RESETS)
    time.sleep(0.05)
    planted.write_text("x")
    rw._scrub(one.checkout, json.loads((one.state / rw.RESETS).read_text())[str(one.checkout)])
    check("a file changed since the reset is deleted", not planted.exists())
    check("unchanged files are kept", (one.checkout / "A.lean").exists())

    # 2d. A `.git` repointed at another registration is refused, and the tree is replaced.
    with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
        check("p2 prepares", agents.prepare_checkout(two, work="fix", pr=2))
    two_admin = rw._admin(two.checkout)
    (one.checkout / ".git").write_text(f"gitdir: {two_admin}\n")
    try:
        rw._admin(one.checkout)
        refused = False
    except OSError:
        refused = True
    check("a .git naming another worker's registration is refused", refused)
    (two_admin / "index.lock").write_text("")  # p2's state, which p1's reset must not touch.
    settled(one.checkout)
    log = io.StringIO()
    with contextlib.redirect_stderr(log), contextlib.redirect_stdout(log):
        check("the repointed tree is replaced", agents.prepare_checkout(one, work="fix", pr=1))
    check("p2's registration is untouched", (two_admin / "index.lock").exists())
    (two_admin / "index.lock").unlink()
    check("p1 has its own registration again", rw._admin(one.checkout) != two_admin)

    # 2e. A registration `worktree remove` cannot find (no gitdir) is still replaced.
    (rw._admin(one.checkout) / "gitdir").unlink()
    (rw._admin(two.checkout) / "index").write_bytes(b"corrupt")
    settled(one.checkout)
    with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
        check("a damaged registration is replaced", agents.prepare_checkout(one, work="fix", pr=1))
    check("and the tree works", git(one.checkout, "rev-parse", "HEAD").strip() == main_oid)

    # 3. Another worker's round never removes an idle worker's worktree.
    rw.release(one)
    lock_one.close()  # between rounds: the round lock is free
    settled(one.checkout)
    lock_two = (two.state / "round.lock").open("a+")
    fcntl.flock(lock_two, fcntl.LOCK_EX)
    check("a second worker prepares", agents.prepare_checkout(two, work="fix", pr=2))
    check("the idle worker's worktree is kept", rw.owns(one.checkout))
    check("with its .lake", (one.checkout / ".lake/build/A.olean").is_file())

    # 4. Main moves: the reset follows it; a replaced `.lake` link is removed, never followed.
    identity(seed)
    (seed / "B.lean").write_text("theorem b : True := trivial\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-qm", "advance")
    git(seed, "push", "-q", str(origin), "main")
    advanced = git(origin, "rev-parse", "main").strip()
    outside = root / "outside-lake"
    outside.mkdir()
    (outside / "keep").write_text("not the worker's")
    os.symlink(outside, two.checkout / ".lake")
    os.utime(rw.host_clone() / "FETCH_HEAD", (0, 0))  # The fetch interval has passed.
    settled(two.checkout)
    check("the next round prepares", agents.prepare_checkout(two, work="fix", pr=2))
    check("it is at the new main", git(two.checkout, "rev-parse", "HEAD").strip() == advanced)
    check("with main's new file", (two.checkout / "B.lean").is_file())
    check("the .lake link is gone", not (two.checkout / ".lake").is_symlink())
    check("its target is untouched", (outside / "keep").read_text() == "not the worker's")

    # 4b. The full fetch fails (a forge's proxy cuts the pack): the round fetches main alone.
    (seed / "C.lean").write_text("theorem c : True := trivial\n")
    git(seed, "add", "-A")
    git(seed, "commit", "-qm", "advance again")
    git(seed, "push", "-q", str(origin), "main")
    git(seed, "push", "-q", str(origin), "main:side")  # another branch the full fetch would bring
    advanced = git(origin, "rev-parse", "main").strip()
    real_git = rw._git
    fetches = []

    def cut(args):
        return subprocess.CalledProcessError(128, ["git", *args], "", f"cut {' '.join(args)}")

    def full_fetch_cut(*args, **kwargs):
        if args[:1] == ("fetch",):
            fetches.append(args)
        if args == ("fetch", "--quiet", "--prune", "origin"):
            raise cut(args)
        return real_git(*args, **kwargs)

    def every_fetch_cut(*args, **kwargs):
        if args[:1] == ("fetch",):
            raise cut(args)
        return real_git(*args, **kwargs)

    clone = rw.host_clone()
    os.utime(clone / "FETCH_HEAD", (0, 0))
    settled(two.checkout)
    with patch.object(rw, "_git", side_effect=every_fetch_cut):
        log = io.StringIO()
        with contextlib.redirect_stderr(log), contextlib.redirect_stdout(log):
            check("with every fetch cut, preparation fails", not agents.prepare_checkout(two, work="fix", pr=2))
    check("and reports the full fetch's error", "cut fetch --quiet --prune origin" in log.getvalue())
    check("and the main-only fetch's error", "origin/main alone also failed" in log.getvalue())
    check("FETCH_HEAD does not look fresh", (clone / "FETCH_HEAD").stat().st_mtime == 0)
    settled(two.checkout)
    with patch.object(rw, "_git", side_effect=full_fetch_cut):
        log = io.StringIO()
        with contextlib.redirect_stderr(log), contextlib.redirect_stdout(log):
            check("with the full fetch cut, the round prepares", agents.prepare_checkout(two, work="fix", pr=2))
    check("the main-only fetch is logged", "fetched origin/main alone" in log.getvalue())
    check("and the tree is at the new main", git(two.checkout, "rev-parse", "HEAD").strip() == advanced)
    check(
        "only main was fetched",
        fetches[-1] == ("fetch", "--quiet", "origin", "+refs/heads/main:refs/remotes/origin/main")
        and not git(clone, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/side", check_rc=False).strip(),
    )
    check("the partial fetch is recorded", (clone / rw.PARTIAL_FETCH).read_text().strip() == "main")
    # Within the fetch interval, a round on main trusts it; a round on another base does not.
    fetches.clear()
    with patch.object(rw, "_git", side_effect=full_fetch_cut), patch.dict(os.environ, {"TAUCETI_BASE_BRANCH": "main"}):
        rw._fetch()
    check("a round on main skips the fresh fetch", fetches == [])
    with patch.dict(os.environ, {"TAUCETI_BASE_BRANCH": "side"}):
        rw._fetch()
    check("a round on another base fetches", git(clone, "rev-parse", "refs/remotes/origin/side").strip() == advanced)
    check("and a full fetch clears the record", not (clone / rw.PARTIAL_FETCH).exists())

    # 5. A worktree that cannot be reset is replaced by a fresh one.
    settled(two.checkout)
    with patch.object(rw, "_reset", side_effect=subprocess.CalledProcessError(128, ["git"], "", "index corrupt")):
        log = io.StringIO()
        with contextlib.redirect_stderr(log), contextlib.redirect_stdout(log):
            check("a broken worktree is re-added", agents.prepare_checkout(two, work="fix", pr=2))
    check("the fallback is logged", "adding a fresh worktree" in log.getvalue())
    check("and the new tree is at main", git(two.checkout, "rev-parse", "HEAD").strip() == advanced)

    # 5b. A process that only walks the tree, such as an agent's `find /` walking every worker's
    # tree, does not block preparation; one with a file open in it does.
    def holder(code, *paths):
        child = subprocess.Popen(
            [sys.executable, "-c", code, *map(str, paths)], cwd="/", stdout=subprocess.PIPE, text=True
        )
        child.stdout.readline()
        return child

    walk = "import os, sys, time; d = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY); print(1, flush=True); time.sleep(60)"
    read = "import sys, time; f = open(sys.argv[1]); print(1, flush=True); time.sleep(60)"
    edit = "import sys, time; f = open(sys.argv[1], 'a'); print(1, flush=True); time.sleep(60)"
    settled(two.checkout)
    for what, code, path, prepared in (
        ("a walker's", walk, two.checkout, True),
        ("a file reader's", read, two.checkout / "B.lean", False),
        ("a writer's", edit, two.checkout / "B.lean", False),
    ):
        child = holder(code, path)
        try:
            log = io.StringIO()
            with contextlib.redirect_stderr(log), contextlib.redirect_stdout(log):
                ok = agents.prepare_checkout(two, work="fix", pr=2)
            check(f"{what} open descriptor {'does not block' if prepared else 'blocks'} preparation", ok == prepared)
            check(
                f"and {what} process is {'not ' if prepared else ''}named",
                (str(child.pid) in log.getvalue()) != prepared,
            )
        finally:
            child.terminate()
            child.wait(timeout=5)
    check("the tree is still the worker's", rw.owns(two.checkout))
    # A tree that must be deleted (no Git metadata) is deleted under a walker too.
    (two.checkout / ".git").unlink()
    child = holder(walk, two.checkout)
    try:
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            replaced = agents.prepare_checkout(two, work="fix", pr=2)
        check("a broken tree a walker holds is replaced", replaced)
    finally:
        child.terminate()
        child.wait(timeout=5)
    check("by a worktree of the clone", rw.owns(two.checkout))

    # 6. A tree something still uses is never reset or removed.
    with patch.object(rw, "_check_unused", side_effect=rw.InUse("in use")):
        check("an in-use worktree is refused", not agents.prepare_checkout(two, work="fix", pr=2))
    check("and kept", rw.owns(two.checkout))
    lock_two.close()


if __name__ == "__main__":
    sys.exit(main())
