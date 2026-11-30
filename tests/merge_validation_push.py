"""End-to-end tests for git-safe-push merge-validation transplant."""
import os, subprocess, sys, tempfile
from pathlib import Path

SCRIPT = str(Path(__file__).resolve().parent.parent / "scripts" / "git-safe-push")

def git(repo, *args, env_extra=None):
    env = {**os.environ, "GIT_AUTHOR_NAME":"t","GIT_AUTHOR_EMAIL":"t@t","GIT_COMMITTER_NAME":"t","GIT_COMMITTER_EMAIL":"t@t"}
    if env_extra: env.update(env_extra)
    return subprocess.run(["git","-C",str(repo),*args], capture_output=True, text=True, timeout=60, env=env)

def setup(td):
    td = Path(td)
    bare = td/"remote.git"
    subprocess.run(["git","init","-q","--bare","-b","main",str(bare)], capture_output=True, timeout=20)
    seed = td/"seed"; seed.mkdir()
    git(seed,"init","-q","-b","main")
    (seed/"base.txt").write_text("base\n")
    git(seed,"add","."); git(seed,"commit","-qm","base")
    (seed/"base.txt").write_text("base\nmain-change\n")
    git(seed,"commit","-qam","main change")
    git(seed,"push","-q",str(bare),"main:main")
    work = td/"work"
    subprocess.run(["git","clone","-q",str(bare),str(work)], capture_output=True, timeout=20)
    return bare, work

def make_pr_branch(work, conflicting=False):
    git(work,"checkout","-qb","pr-branch","HEAD~1")
    (work/"pr.txt").write_text("pr work\n")
    git(work,"add","."); git(work,"commit","-qm","pr work")
    git(work,"fetch","-q","origin","main")
    bare_head = git(work,"rev-parse","HEAD").stdout.strip()
    r = git(work,"merge","--no-edit","origin/main")
    assert r.returncode == 0, r.stderr
    merge_oid = git(work,"rev-parse","HEAD").stdout.strip()
    return bare_head, merge_oid

def safe_push(work, extra_env):
    env = {**os.environ,
           "TAUCETI_PUSH_REF":"pr-branch","TAUCETI_PUSH_REMOTE":"origin",
           "GIT_AUTHOR_NAME":"t","GIT_AUTHOR_EMAIL":"t@t","GIT_COMMITTER_NAME":"t","GIT_COMMITTER_EMAIL":"t@t"}
    env.update(extra_env)
    return subprocess.run(["bash",SCRIPT], cwd=work, capture_output=True, text=True, timeout=120, env=env)

def main():
    # Case 1: clean transplant — agent commit on top of merge gets transplanted, merge excluded
    with tempfile.TemporaryDirectory() as td:
        bare, work = setup(td)
        bare_head, merge_oid = make_pr_branch(work)
        (work/"fix.txt").write_text("agent fix\n")
        git(work,"add","."); git(work,"commit","-qm","agent fix")
        r = safe_push(work, {"TAUCETI_MV_BASE":bare_head, "TAUCETI_MV_MERGE":merge_oid})
        assert r.returncode == 0, f"rc={r.returncode} err={r.stderr}"
        remote_tip = git(bare,"rev-parse","pr-branch").stdout.strip()
        # remote tip must not be descended from the merge commit
        anc = git(bare,"merge-base","--is-ancestor",merge_oid,remote_tip)
        assert anc.returncode != 0, "merge commit leaked into pushed history!"
        assert (git(bare,"show","pr-branch:fix.txt").stdout) == "agent fix\n"
        assert (git(bare,"show","pr-branch:pr.txt").stdout) == "pr work\n"
        assert "main-change" not in (git(bare,"show","pr-branch:base.txt").stdout), "main content leaked"
        print("case1 clean transplant: ok")

    # Case 2: conflict refusal — agent commit conflicts with bare head state
    with tempfile.TemporaryDirectory() as td:
        bare, work = setup(td)
        bare_head, merge_oid = make_pr_branch(work)
        # agent edits base.txt which only exists in merged form; bare head lacks main-change hunk
        (work/"base.txt").write_text("totally different\n")
        git(work,"commit","-qam","agent edits base")
        r = safe_push(work, {"TAUCETI_MV_BASE":bare_head, "TAUCETI_MV_MERGE":merge_oid})
        assert r.returncode == 77, f"expected refusal rc=77 got {r.returncode}: {r.stderr[-200:]}"
        assert "does not transplant" in r.stderr or "never pushed" in r.stderr or "refusing" in r.stderr
        # nothing pushed
        rc = git(bare,"rev-parse","--verify","pr-branch")
        assert rc.returncode != 0, "refused push still landed"
        print("case2 conflict refusal: ok")

    # Case 3: no agent commits — pushing the bare merge itself is refused
    with tempfile.TemporaryDirectory() as td:
        bare, work = setup(td)
        bare_head, merge_oid = make_pr_branch(work)
        r = safe_push(work, {"TAUCETI_MV_BASE":bare_head, "TAUCETI_MV_MERGE":merge_oid})
        assert r.returncode == 77, f"expected refusal got {r.returncode}: {r.stderr[-200:]}"
        print("case3 no-commit refusal: ok")

    # Case 4: mid-round push — same mechanism (agent pushes mid-round with commits present)
    with tempfile.TemporaryDirectory() as td:
        bare, work = setup(td)
        bare_head, merge_oid = make_pr_branch(work)
        (work/"mid.txt").write_text("mid-round commit\n")
        git(work,"add","."); git(work,"commit","-qm","mid round work")
        # first push mid-round
        r1 = safe_push(work, {"TAUCETI_MV_BASE":bare_head, "TAUCETI_MV_MERGE":merge_oid})
        assert r1.returncode == 0, r1.stderr
        # agent continues with another commit and pushes again (existing rules: EXPECT would update)
        (work/"mid2.txt").write_text("more\n")
        git(work,"add","."); git(work,"commit","-qm","second")
        tip1 = git(bare,"rev-parse","pr-branch").stdout.strip()
        r2 = safe_push(work, {"TAUCETI_MV_BASE":bare_head, "TAUCETI_MV_MERGE":merge_oid,
                              "TAUCETI_PUSH_EXPECT": tip1})
        assert r2.returncode == 0, r2.stderr[-200:]
        final = git(bare,"rev-parse","pr-branch").stdout.strip()
        anc = git(bare,"merge-base","--is-ancestor",merge_oid,final)
        assert anc.returncode != 0, "merge leaked on second push"
        assert git(bare,"show","pr-branch:mid2.txt").stdout == "more\n"
        print("case4 mid-round push: ok")

if __name__ == "__main__":
    main()
