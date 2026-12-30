#!/usr/bin/env python3
"""Retained progress resumes apply with identical bodies/window and original actor."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tauceti_worker import agents
from tauceti_worker import progress_publication as publication
from tauceti_worker import work_units as wu
from tauceti_worker.config import Die, NoProgress, ProgressPreparationUnavailable
from tauceti_worker.constants import EX_NOPROGRESS, PROGRESS_REF, ROADMAP
from tauceti_worker.github_outbox import directory
from tauceti_worker.github_transport import atomic, register_principal
from tauceti_worker.survey import progress_due

with (
    tempfile.TemporaryDirectory() as tmp,
    patch.dict(
        os.environ,
        {
            "TAUCETI_GITHUB_SHARED_DIR": tmp + "/shared",
            "TAUCETI_WORKER_ID": "worker",
            "TAUCETI_GITHUB_ACCOUNT": "author",
            "GH_TOKEN": "fixture",
        },
    ),
):
    state = Path(tmp)
    cfg = SimpleNamespace(state=state, logdir=state / "logs", quota_cache=state / "cache", wid="worker")
    work = state / "progress/work"
    work.mkdir(parents=True)
    roadmap = state / "progress/roadmap"
    roadmap.mkdir(parents=True)
    real_run = subprocess.run

    def git(*args):
        return real_run(["git", "-C", str(roadmap), *args], capture_output=True, text=True, check=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "user.name", "Fixture")
    git("commit", "--allow-empty", "-qm", "base")
    plan = {
        "roadmap": "Area",
        "from_sha": "a" * 40,
        "to_sha": "b" * 40,
        "status_path": "Area/STATUS.md",
        "progress_path": "Area/PROGRESS.md",
        "prs": [3, 1, 2],
    }
    (work / "plan.json").write_text(json.dumps(plan))
    (work / "status-body.md").write_text("Prepared status prose\n")
    (work / "section-body.md").write_text("Prepared section prose\n")
    original = publication.fingerprints(work)
    branch = "progress/aaaaaaa-bbbbbbb/Area"
    git("checkout", "-qb", branch)
    (roadmap / "Area").mkdir()
    # This fixture is produced by Progress files.render_section with newest-first [3, 1, 2].
    fixture = Path(__file__).parent / "fixtures/progress-retained-section.md"
    (roadmap / plan["progress_path"]).write_text(fixture.read_text())
    git("add", ".")
    git("commit", "-qm", "prepared report")
    # Upgrade from a legacy retained fork, already reconciled before the survey.
    intent = directory() / "fork.complete"
    atomic(
        intent,
        {
            "argv": ["repo", "fork", ROADMAP, "--clone=false", "--remote=false"],
            "cwd": str(state / "worker-process-directory"),
            "created": time.time() - 1000,
            "updated": time.time() - 500,
            "context": {"actor": "author"},
        },
    )
    # Completed legacy receipts remain discoverable after quota/principal migration.
    register_principal(123, "author")
    assert directory() != intent.parent
    # A malformed unrelated intent cannot hide valid recovery evidence.
    atomic(directory() / "broken.json", ["invalid"])
    assert publication.retained(cfg)["legacy"]
    # A fresh writer attempt must not acquire authority from this old fork intent and branch,
    # including after a failure between installing the two new bodies or saving the receipt.
    publication.begin_writing(cfg)
    assert publication.retained(cfg) is None
    (work / "writing.json").unlink()
    assert publication.retained(cfg)["legacy"]
    writes, calls = [], []
    worker = SimpleNamespace(
        cfg=cfg,
        counters=SimpleNamespace(
            write=lambda *a: writes.append(a), incr=lambda *a: writes.append(a), read=lambda _: 999
        ),
    )

    def publication_run(args, **kwargs):
        calls.append(args)
        assert not (args[:1] == ["git"] and ("checkout" in args or "clean" in args)), (
            "resume must not reset/clean retained source"
        )
        if args[:1] == ["git"] and "show" in args:
            return real_run(args, **kwargs)
        assert "plan" not in args and "facts" not in args and "prompt" not in args
        if "apply" in args:
            assert publication.fingerprints(work) == original
            assert args[args.index("--plan") + 1] == str(work / "plan.json")
            assert args[args.index("--status-body") + 1] == str(work / "status-body.md")
            assert args[args.index("--section-body") + 1] == str(work / "section-body.md")
            return subprocess.CompletedProcess(args, 1, "", "fork visibility uncertain")
        return subprocess.CompletedProcess(args, 0, "", "")

    # The legacy report bypasses authoring access, the prose error breaker and the attempt gap.
    assert progress_due(cfg, worker.counters)[0]
    profile = agents.resolve_authoring_profile("codex", cli_model="gpt-6.2-sol")
    cfg.quota_cache.mkdir()
    atomic(
        cfg.quota_cache / "codex-authoring-refusal.json",
        {"fp": "fixture-login", "model": profile.model, "until": time.time() + 300},
    )
    opts = wu.RoundOpts(["progress"], "codex", "codex", True, False, authoring_profile=profile)
    candidate = wu.Candidate(0, "", "retained report")
    with (
        patch.object(wu, "me", return_value="author"),
        patch.object(wu.subprocess, "run", side_effect=publication_run),
        patch.object(wu, "prepare_checkout") as checkout,
        patch.object(wu, "run_agent_host") as model,
        patch.object(agents, "_codex_model_probe") as probe,
        patch.object(agents.Quota, "codex_account_fingerprint", return_value="fixture-login"),
        patch.object(wu, "_still_actionable", return_value=True),
        patch.object(wu, "_check_stage_read_quota"),
        patch.object(wu.shutil, "which", return_value="/usr/bin/codex"),
        patch.object(wu, "_do_progress_claimed", side_effect=lambda w, opts, _lock: wu._do_progress_inner(w, opts)),
        patch.dict(os.environ, TAUCETI_PROGRESS_HOST_DIR=str(state / "progress-host")),
        patch("tauceti_worker.activity.select"),
        patch("tauceti_worker.claude_api.api_mode", return_value=False),
    ):
        try:
            wu.dispatch("progress", worker, wu.Survey(worker_id="worker"), candidate, opts)
        except Die:
            pass
        else:
            raise AssertionError("failed apply must retain report")
        assert sum("apply" in args for args in calls) == 1
        before = (list(calls), list(writes))
        fresh = SimpleNamespace(
            cfg=SimpleNamespace(**{**vars(cfg), "state": state / "fresh"}), counters=worker.counters
        )
        try:
            wu.dispatch("progress", fresh, wu.Survey(worker_id="worker"), candidate, opts)
        except NoProgress as error:
            assert "authoring paused" in str(error)
        else:
            raise AssertionError("fresh progress must stop during the authoring pause")
        assert (calls, writes) == before
        probe.assert_not_called()
        model.assert_not_called()
        checkout.assert_not_called()
    assert publication.retained(cfg)["files"] == original
    assert publication.retained(cfg)["version"] == PROGRESS_REF, "first legacy resume pins its version label"
    assert progress_due(cfg, worker.counters)[0] is False, "publication backoff, without paying for prose"

    # Repeated recovery sees the existing PR and retires only the receipt.
    def resumed(args, **kwargs):
        if "apply" in args:
            return subprocess.CompletedProcess(args, EX_NOPROGRESS, "already open, in flight", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    with (
        patch.object(wu, "me", return_value="author"),
        patch.object(wu.subprocess, "run", side_effect=resumed),
        patch.object(wu, "run_agent_host") as model,
    ):
        try:
            wu._do_progress_inner(worker, None)
        except NoProgress:
            pass
        model.assert_not_called()
    assert publication.retained(cfg) is None
    assert publication.fingerprints(work) == original and intent.exists()
    # A strong receipt remains authoritative even while the fresh-writing fence persists.
    publication.save(cfg, "author", PROGRESS_REF)
    publication.begin_writing(cfg)
    assert publication.retained(cfg)["files"] == original
    # A changed author cannot publish the same saved report.
    with patch.object(wu, "me", return_value="another"), patch.object(wu.subprocess, "run") as run:
        assert wu._do_progress_inner(worker, None) is None
        run.assert_not_called()
    with patch.dict(os.environ):
        os.environ.pop("TAUCETI_GITHUB_ACCOUNT", None)
        with patch("tauceti_worker.github_outbox.actor", return_value="another"):
            assert progress_due(cfg, worker.counters)[0] is False
    # Infrastructure waits outlast quota resets without spending report attempts.
    for count in range(1, 8):
        receipt = publication.defer(cfg, publication.retained(cfg))
        assert (
            wu._apply_prepared_progress(
                worker, lambda *a, **kw: subprocess.CompletedProcess([], 77, "", "quota wait"), roadmap, work, receipt
            )
            is None
        )
        pending = publication.retained(cfg)
        assert pending["attempts"] == 0 and pending["waits"] == count
        assert publication.fingerprints(work) == original
    assert pending["retry_at"] >= time.time() + 14390
    # The full stage also refunds Git fetch/clone waits after many temporary attempts.
    for operation in ("fetch", "clone"):

        def unavailable(args, operation=operation, **kwargs):
            assert args[:1] == ["git"] and operation in args
            return subprocess.CompletedProcess(args, 1, "", "network unavailable")

        saved_tree = roadmap.parent / "roadmap-saved"
        if operation == "clone":
            shutil.copytree(roadmap, saved_tree, symlinks=True)
            shutil.rmtree(roadmap / ".git")
        try:
            with (
                patch.object(wu, "me", return_value="author"),
                patch.object(wu.subprocess, "run", side_effect=unavailable),
            ):
                assert wu._do_progress_inner(worker, None) is None
        finally:
            if operation == "clone":
                # Without .git the directory is deleted before the clone attempt.
                assert not roadmap.exists()
                saved_tree.rename(roadmap)
        assert publication.retained(cfg)["attempts"] == 0
        assert publication.fingerprints(work) == original
    assert (
        wu._apply_prepared_progress(
            worker, lambda *a, **kw: subprocess.CompletedProcess([], 0, "published", ""), roadmap, work, pending
        )
        == 0
    )
    assert publication.retained(cfg) is None
    publication.save(cfg, "author", PROGRESS_REF)
    # Exhausted recovery parks all artifacts and releases future rounds.
    receipt = publication.retained(cfg)
    atomic(work / "publication.json", {**receipt, "attempts": publication.MAX_ATTEMPTS - 1})
    with (
        patch.object(wu, "me", return_value="author"),
        patch.object(wu.subprocess, "run", side_effect=publication_run),
        patch.object(wu, "run_agent_host") as model,
    ):
        assert wu._do_progress_inner(worker, None) is None
        model.assert_not_called()
    assert publication.retained(cfg) is None and not (work / "publication.json").exists()
    bundles = list((state / "progress/retained").iterdir())
    assert len(bundles) == 1 and publication.fingerprints(bundles[0]) == original
    assert intent.exists()
    assert publication.parked_window(cfg, plan) == bundles[0]
    assert (
        publication.parked_window(cfg, {**plan, "history_migration_sha256": publication.EMPTY_HISTORY_POLICY})
        == bundles[0]
    )
    assert publication.parked_window(cfg, {**plan, "history_migration_sha256": "e" * 64}) == bundles[0]
    assert publication.parked_window(cfg, {**plan, "to_sha": "c" * 40}) is None
    # Deterministic/stale reports are parked immediately.
    receipt = publication.save(cfg, "author", PROGRESS_REF)
    assert (
        wu._apply_prepared_progress(
            worker, lambda *a, **kw: subprocess.CompletedProcess([], 78, "stale", ""), roadmap, work, receipt
        )
        is None
    )
    assert not (work / "publication.json").exists()
    receipt = publication.save(cfg, "author", PROGRESS_REF)
    aged = {**receipt, "started": time.time() - publication.MAX_WAIT_AGE - 1, "attempts": 1}
    assert (
        wu._apply_prepared_progress(
            worker, lambda *a, **kw: subprocess.CompletedProcess([], 77, "", "outage"), roadmap, work, aged
        )
        is None
    )
    assert not (work / "publication.json").exists()
    publication.save(cfg, "author", PROGRESS_REF)
    # Malformed receipt fields never wedge survey selection or delete prose.
    marker = work / "publication.json"
    saved = marker.read_text()
    for malformed in ({"files": original}, {"files": original, "actor": "author", "retry_at": "later"}):
        marker.write_text(json.dumps(malformed))
        assert publication.retained(cfg) is None
        assert progress_due(cfg, worker.counters)[0] is False
    marker.write_text(saved)
    plan_bytes = (work / "plan.json").read_bytes()
    (work / "plan.json").write_text("[]")
    assert publication.retained(cfg) is None
    assert progress_due(cfg, worker.counters)[0] is False
    (work / "plan.json").write_bytes(plan_bytes)
    # Pages inputs travel with parked reports. Auxiliary loss never invalidates paid prose:
    # apply uses the receipted plan and bodies and does not need live documentation or facts.
    bundle = b"retained compressed facts"
    digest = hashlib.sha256(bundle).hexdigest()
    name = f"plan.json.facts-{digest}.json.gz"
    pages = {**plan, "documentation": {"mode": "pages", "facts_sha256": digest, "bundle_file": name}}
    (work / "plan.json").write_text(json.dumps(pages))
    (work / name).write_bytes(bundle)
    assert publication.facts_bundle(work / "plan.json", verify=True).read_bytes() == bundle
    del pages["documentation"]["mode"]  # Current Progress pins identify the bundle without a reader-mode field.
    (work / "plan.json").write_text(json.dumps(pages))
    assert publication.facts_bundle(work / "plan.json", verify=True).read_bytes() == bundle
    value = publication.save(cfg, "author", PROGRESS_REF)
    before = set((state / "progress/retained").iterdir())
    with patch.object(publication, "retain_facts_bundle", side_effect=OSError(errno.ENOSPC, "disk full")):
        try:
            publication.park(cfg, value, "fixture")
        except ProgressPreparationUnavailable:
            pass
        else:
            raise AssertionError("storage failure must request a retry")
    assert set((state / "progress/retained").iterdir()) == before
    assert publication.retained(cfg)["files"] == value["files"]
    assert publication.retained(cfg)["retry_at"] > time.time() + 290
    assert progress_due(cfg, worker.counters)[0] is False
    assert publication.parked_window(cfg, pages) in before
    incomplete = state / "progress/retained/incomplete"
    incomplete.mkdir()
    (incomplete / "plan.json").write_text(json.dumps({**pages, "to_sha": "d" * 40}))
    assert publication.parked_window(cfg, {**pages, "to_sha": "d" * 40}) is None
    parked = publication.park(cfg, value, "fixture")
    assert (parked / name).read_bytes() == bundle
    assert (parked / name).stat().st_ino == (work / name).stat().st_ino
    with patch.object(publication.os, "link", side_effect=OSError(errno.EXDEV, "cross-device")):
        publication.retain_facts_bundle(work / name, parked / "fallback.json.gz")
    assert (parked / "fallback.json.gz").read_bytes() == bundle
    assert publication.fingerprints(parked) == value["files"]
    value = publication.save(cfg, "author", PROGRESS_REF)
    (work / name).unlink()
    assert publication.retained(cfg)["files"] == value["files"]
    with (
        patch.object(wu, "me", return_value="author"),
        patch.object(wu.subprocess, "run", side_effect=resumed),
        patch.object(wu, "run_agent_host") as model,
    ):
        try:
            wu._do_progress_inner(worker, None)
        except NoProgress:
            pass
        else:
            raise AssertionError("lost auxiliary bundle must still reach apply")
        model.assert_not_called()
    assert json.loads((work / "publication-done.json").read_text())["files"] == value["files"]
    for unsafe in ("../outside.json.gz", "/outside.json.gz", "status-body.md"):
        pages["documentation"]["bundle_file"] = unsafe
        (work / "plan.json").write_text(json.dumps(pages))
        try:
            publication.facts_bundle(work / "plan.json")
        except ValueError:
            pass
        else:
            raise AssertionError("unsafe bundle path accepted")
    pages["documentation"]["bundle_file"] = name
    (work / "plan.json").write_text(json.dumps(pages))
    (work / name).symlink_to(state / "outside")
    try:
        publication.facts_bundle(work / "plan.json")
    except ValueError:
        pass
    else:
        raise AssertionError("bundle symlink accepted")
    (work / name).unlink()
    (work / "plan.json").write_bytes(plan_bytes)
    publication.save(cfg, "author", PROGRESS_REF)
    for malformed in (None, 1, True, []):
        (work / "plan.json").write_text(json.dumps(malformed))
        try:
            publication.history_policy(work / "plan.json")
        except ValueError:
            pass
        else:
            raise AssertionError("malformed saved policy plan accepted")
    # Empty policies do not need a sibling, including plans with obsolete redundant metadata.
    (work / "plan.json").write_text(
        json.dumps(
            {
                **plan,
                "history_migration_sha256": publication.EMPTY_HISTORY_POLICY,
                "history_migration_file": "missing-empty-policy.json",
            }
        )
    )
    assert publication.history_policy(work / "plan.json", verify=True) is None
    # History configuration travels through the same parking path without changing receipts.
    policy_raw = b'{"commits":{"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa":null},"mappings":[],"schema":"tauceti-progress.migration/v1"}'
    policy_digest = hashlib.sha256(policy_raw).hexdigest()
    policy_name = f"plan.json.history-{policy_digest}.json"
    policy_plan = {**plan, "history_migration_sha256": policy_digest, "history_migration_file": policy_name}
    (work / "plan.json").write_text(json.dumps(policy_plan))
    (work / policy_name).write_bytes(policy_raw)
    assert publication.history_policy(work / "plan.json", verify=True).read_bytes() == policy_raw
    value = publication.save(cfg, "author", PROGRESS_REF)
    parked = publication.park(cfg, value, "policy fixture")
    assert (parked / policy_name).read_bytes() == policy_raw
    assert publication.parked_window(cfg, policy_plan) is not None
    assert publication.parked_window(cfg, {**policy_plan, "history_migration_sha256": "f" * 64}) is not None
    assert git("show-ref", "--verify", "refs/heads/" + branch).returncode == 0
    assert publication.fingerprints(parked) == value["files"]
    assert publication.fingerprints(parked) == value["files"]
    for unsafe in ("../outside.json", "/outside.json", "status-body.md"):
        (work / "plan.json").write_text(json.dumps({**policy_plan, "history_migration_file": unsafe}))
        try:
            publication.history_policy(work / "plan.json")
        except ValueError:
            pass
        else:
            raise AssertionError("unsafe policy path accepted")
    (work / "plan.json").write_text(json.dumps(policy_plan))
    (work / policy_name).unlink()
    (work / policy_name).symlink_to(state / "outside")
    try:
        publication.history_policy(work / "plan.json")
    except ValueError:
        pass
    else:
        raise AssertionError("policy symlink accepted")
    (work / policy_name).unlink()
    # Loss of this auxiliary file keeps publication authority and all paid prose for recovery.
    value = publication.save(cfg, "author", PROGRESS_REF)
    assert publication.retained(cfg)["files"] == value["files"]
    before = set((state / "progress/retained").iterdir())
    assert (
        wu._apply_prepared_progress(
            worker,
            lambda *args, **kwargs: subprocess.CompletedProcess([], 78, "", "saved history migration missing"),
            roadmap,
            work,
            value,
        )
        is None
    )
    (parked,) = set((state / "progress/retained").iterdir()) - before
    assert publication.parked_window(cfg, {**policy_plan, "history_migration_sha256": "f" * 64}) is not None
    assert not (parked / policy_name).exists()
    assert publication.fingerprints(parked) == value["files"]
    (work / "plan.json").write_bytes(plan_bytes)
    publication.save(cfg, "author", PROGRESS_REF)
    # Receipt corruption or edited bodies preserve everything for recovery.
    (work / "status-body.md").write_text("changed")
    with patch.object(wu.subprocess, "run") as run:
        assert wu._do_progress_inner(worker, None) is None
        run.assert_not_called()
    assert (work / "publication.json").exists()
print("PASS: saved progress resumes publication without model calls, author changes or duplicate reports")
