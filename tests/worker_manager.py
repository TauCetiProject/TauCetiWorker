#!/usr/bin/env python3
"""Integration checks for declarative configuration and portable worker reconciliation."""

from __future__ import annotations

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import dataclasses
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

root = Path(tempfile.mkdtemp(prefix="tauceti-workers-test-"))
for key in (
    "TAUCETI_CONFIG_HOME",
    "TAUCETI_WORKERS_CONFIG",
    "TAUCETI_WORKERS_STATE_DIR",
    "TAUCETI_RUNTIME_DIR",
    "TAUCETI_PACE",
    "TAUCETI_PACE_CLAUDE",
    "TAUCETI_PACE_CODEX",
    "TAUCETI_PACE_AGY",
):
    os.environ.pop(key, None)
os.environ["XDG_CONFIG_HOME"] = str(root / "config")
os.environ["XDG_STATE_HOME"] = str(root / "state")
os.environ["TAUCETI_RUNTIME_DIR"] = str(root / "run")
os.environ["TAUCETI_MANAGER_TEST_COMMAND"] = shlex.join(
    [sys.executable, "-c", "import os; os.read(int(os.environ['TAUCETI_PARENT_PIPE_FD']), 1)"]
)

import tauceti_worker.paths as worker_paths
import tauceti_worker.worker_manager as wm
from tauceti_worker.cli import build_parser
from tauceti_worker.runtime_status import report_failure, report_runtime

# A wrapper raises its own OOM score from the environment, but never lowers it.
score = root / "oom_score_adj"
for current, wanted, expected in (("0", "500", "500"), ("700", "500", "700"), ("0", "", "0"), ("0", "x", "0")):
    score.write_text(current + "\n")
    wm.raise_oom_score({"TAUCETI_WORKER_OOM_SCORE_ADJ": wanted}, score)
    assert score.read_text().strip() == expected, (current, wanted, score.read_text())


def wait_for(predicate, timeout=60):
    # Generous: on a loaded CI runner a wrapper's startup or a manager poll can take many seconds.
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("condition did not become true")


def keeps_wrapper(worker_id, pid):
    """The worker still runs under wrapper ``pid``: it was not restarted.

    A status read can fall back to the status file, which lags a wrapper whose first update lost
    the file lock to its child, so the reported pid is awaited; the process itself must be alive."""
    wait_for(lambda: wm.runner_status(worker_id).get("wrapper_pid") == pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def replacement_wrapper(worker_id, old_pid):
    """Wait for a wrapper other than ``old_pid`` to run ``worker_id``, and return its pid.

    The pid must come from the read that saw the change: a later read can fall back to a status
    file that still names the old wrapper (see keeps_wrapper)."""
    return wait_for(lambda: (pid := wm.runner_status(worker_id).get("wrapper_pid")) not in (None, old_pid) and pid)


def start_manager(config):
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "tauceti_worker",
            "workers",
            "--config",
            str(config),
            "manager",
            "--interval",
            "0.05",
        ],
        cwd=REPO,
        env=os.environ.copy(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


config = wm.default_workers_config()
assert config.is_relative_to(root), f"test configuration escaped its temporary root: {config}"
specs = [
    wm.WorkerSpec(id="worker1"),
    wm.WorkerSpec(id="worker2", agent="codex", only=("review",)),
    wm.WorkerSpec(id="worker3", only=("roadmap",), roadmap_only="RepresentationTheory"),
]

# Source selection survives declarative storage and reaches the ordinary work parser.
from tauceti_worker.worker_sources import resolve_selection

assert specs[0].as_dict() == {"id": "worker1", "enabled": True}
for github, forgejo, destination in ((True, False, None), (False, True, "forgejo"), (True, True, "forgejo")):
    spec = wm.WorkerSpec.from_dict(
        dict(id="source-worker", github=github, forgejo=forgejo, new_pr_forge=destination), 0
    )
    assert wm.WorkerSpec.from_dict(spec.as_dict(), 0) == spec
    argv = spec.work_argv()
    args = build_parser().parse_args(argv[argv.index("work") :])
    assert resolve_selection(
        getattr(args, "github", True), getattr(args, "forgejo", False), getattr(args, "new_pr_forge", None)
    ) == resolve_selection(github, forgejo, destination)
for changes in (
    dict(github=False, forgejo=False),
    dict(forgejo="true"),
    dict(github=1),
    dict(new_pr_forge="other"),
    dict(new_pr_forge="forgejo"),
):
    try:
        wm.WorkerSpec.from_dict(dict(id="invalid-source", **changes), 0)
    except wm.WorkersError:
        pass
    else:
        raise AssertionError(f"accepted invalid source selection: {changes}")
preferring = wm.WorkerSpec.from_dict(dict(id="preferring", forgejo=True, prefer_forge="github"), 0)
assert preferring.as_dict()["prefer_forge"] == "github"
assert wm.WorkerSpec.from_dict(preferring.as_dict(), 0) == preferring
argv = preferring.work_argv()
assert argv[argv.index("--prefer-forge") + 1] == "github"
assert build_parser().parse_args(argv[argv.index("work") :]).prefer_forge == "github"
reviewing = wm.WorkerSpec.from_dict(dict(id="reviewing", forgejo=True, review_first=True), 0)
assert reviewing.as_dict()["review_first"] is True
assert "review_first" not in wm.WorkerSpec.from_dict(dict(id="plain", forgejo=True), 0).as_dict()
assert wm.WorkerSpec.from_dict(reviewing.as_dict(), 0) == reviewing
assert build_parser().parse_args(reviewing.work_argv()[reviewing.work_argv().index("work") :]).review_first is True
assert not wm._defer_read_policy_reload(
    reviewing,
    dict(applied_spec=wm.WorkerSpec.from_dict(dict(id="reviewing", forgejo=True), 0).as_dict(), state="running"),
)
for changes in (dict(prefer_forge="forgejo"), dict(forgejo=True, prefer_forge="other")):
    try:
        wm.WorkerSpec.from_dict(dict(id="invalid-preference", **changes), 0)
    except wm.WorkersError:
        pass
    else:
        raise AssertionError(f"accepted invalid forge preference: {changes}")
# A preference change takes the graceful-drain path (which waits for the round) rather than the
# read-policy deferral, which waits for a long enough pause and can wait forever on a busy worker.
both = wm.WorkerSpec.from_dict(dict(id="preferring", forgejo=True), 0)
assert not wm._defer_read_policy_reload(preferring, dict(applied_spec=both.as_dict(), state="running"))
old_source = wm.WorkerSpec("source-worker")
new_source = dataclasses.replace(old_source, github=False, forgejo=True, new_pr_forge="forgejo")
live_source = dict(applied_spec=old_source.as_dict(), state="running")
assert wm._defer_read_policy_reload(new_source, live_source), "source changes must preserve a paid round"
with patch.object(wm, "_between_rounds", return_value=True):
    assert not wm._defer_read_policy_reload(new_source, live_source)

manager = None
try:
    if sys.platform == "linux":
        supervisor_dir = root / "supervisor-budget"
        supervisor_dir.mkdir()
        supervisor = subprocess.Popen(
            [sys.executable, "-m", "tauceti_worker.usage_supervisor", str(supervisor_dir)],
            cwd=REPO,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        round_process = None
        try:
            ready = supervisor_dir / "usage-supervisor.json"
            wait_for(lambda: wm.read_json(ready).get("owner", {}).get("pid") == supervisor.pid)
            old_policy = wm.WorkerSpec("policy-reload", max_open_prs=512)
            new_policy = dataclasses.replace(old_policy, max_open_prs=1024)
            idle = dict(
                applied_spec=old_policy.as_dict(),
                state="idle",
                child_pid=os.getpid(),
                next_action_at=time.time() + 60,
            )
            assert wm._detached_usage_supervisor(supervisor.pid)
            assert not wm._defer_read_policy_reload(new_policy, idle), "the supervisor must not strand a reload"
            assert wm._defer_read_policy_reload(new_policy, dict(idle, state="running"))
            assert wm._defer_read_policy_reload(new_policy, dict(idle, next_action_at=time.time() + 1))
            registered = wm.read_json(ready)
            stale = {**registered, "owner": {**registered["owner"], "start": "stale"}}
            with patch.object(wm, "read_json", return_value=stale):
                assert wm._defer_read_policy_reload(new_policy, idle), "the registered birth identity must match"
            with patch.object(wm.os, "getsid", return_value=os.getsid(0)):
                assert wm._defer_read_policy_reload(new_policy, idle), "the supervisor must have its own session"
            round_process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            assert wm._defer_read_policy_reload(new_policy, idle), "an ordinary child must still block the reload"
        finally:
            if round_process is not None:
                round_process.terminate()
                round_process.wait(5)
            supervisor.terminate()
            supervisor.wait(5)

    wm.save_worker_specs(config, specs)
    assert wm.load_worker_specs(config) == specs

    # Bare `tauceti workers` is the documented shorthand for `workers status`.
    bare_workers = build_parser().parse_args(["workers"])
    assert bare_workers.workers_action is None
    assert bare_workers.json is False and bare_workers.watch is False

    runtime_probe = root / "runtime-probe.json"
    os.environ["TAUCETI_RUNTIME_STATUS"] = str(runtime_probe)
    report_runtime("waiting-quota", detail="test", next_action_at=123)
    assert wm.read_json(runtime_probe)["state"] == "waiting-quota"
    report_failure("claude agent: API Error 529 Overloaded", code=1, log_file="/tmp/agent.log")
    failure = wm.read_json(runtime_probe)
    assert failure["failure_reason"] == "claude agent: API Error 529 Overloaded"
    assert failure["failure_code"] == 1 and failure["failure_log"] == "/tmp/agent.log"
    os.environ.pop("TAUCETI_RUNTIME_STATUS")

    # Legacy command import produces the same semantic settings without retaining shell syntax.
    legacy = root / "workers.conf"
    legacy.write_text(
        "./tauceti work --loop --worker-id worker2 --agent codex --only rebase,review --ignore-quota --auto-refresh\n"
        "./tauceti work --loop --worker-id worker3 --full-quality --all-roadmaps\n"
        "./tauceti work --loop --worker-id worker4 --not-full-quality\n"
        "./tauceti work --loop --worker-id worker5 --no-full-quality\n"
    )
    imported = wm.parse_legacy_config(legacy)
    assert imported[0].id == "worker2"
    assert imported[0].only == ("rebase", "review")
    assert imported[0].ignore_quota is True
    assert imported[0].auto_refresh is True
    # No flag inherits the environment; an explicit --full-quality stays explicit.
    assert imported[0].full_quality is None and imported[1].full_quality is True
    assert imported[1] == wm.WorkerSpec(id="worker3", all_roadmaps=True, full_quality=True)
    assert imported[2].full_quality is False and imported[3].full_quality is False
    assert imported[0].all_roadmaps is None and imported[1].all_roadmaps is True

    # The full semantic model must remain parseable by the real work CLI.
    maximal = wm.WorkerSpec(
        id="maximal",
        agent="codex",
        only=("roadmap", "review"),
        sandbox="bubble",
        ignore_quota=True,
        auto_refresh=True,
        roadmap_only="RepresentationTheory",
        roadmap_skip=("Algebra",),
        all_roadmaps=True,
        roadmap_extra_identities=("Maintainer",),
        respect_claims=False,
        own_branches="-(alpha|beta)$",
        progress_strategy="threshold",
        progress_max_open=1,
        progress_skip=("-Alpha", "Beta"),
        reactions=False,
        extra_roadmap_prompt="Work on the material relevant to Higher Topos Theory",
        self_tested=True,
        full_quality=False,
        source="https://example.invalid/source",
        author_model="gpt-5",
        author_effort="high",
        pace="50%@1h",
        stream=True,
        isolate_home=True,
    )
    parsed = build_parser().parse_args(maximal.work_argv()[3:])
    assert parsed.cmd == "work" and parsed.worker_id == "maximal"
    assert parsed.auto_refresh is True
    assert parsed.reactions is False
    quiet = wm.WorkerSpec.from_dict({"id": "quiet", "reactions": False}, 0)
    assert quiet.as_dict() == {"id": "quiet", "enabled": True, "reactions": False}
    assert "--no-reactions" in quiet.work_argv()
    plain = wm.WorkerSpec.from_dict({"id": "plain", "reactions": True}, 0)
    assert plain == wm.WorkerSpec(id="plain") and not any(a.startswith("--no-") for a in plain.work_argv())
    assert build_parser().parse_args(plain.work_argv()[3:]).reactions is None
    try:
        wm.WorkerSpec.from_dict({"id": "typo", "reactions": "0"}, 0)
    except wm.WorkersError as error:
        assert "workers[0].reactions must be true or false" in str(error)
    else:
        raise AssertionError("reactions accepted a string")
    assert parsed.self_tested is True
    assert wm.WorkerSpec.from_dict({"id": "attest", "self_tested": True}, 0).as_dict()["self_tested"] is True
    before = wm.WorkerSpec(id="attest").as_dict()
    desired = wm.WorkerSpec(id="attest", self_tested=True)
    assert wm._defer_read_policy_reload(desired, {"applied_spec": before, "state": "running"})
    assert not wm._defer_read_policy_reload(
        desired,
        {
            "applied_spec": before,
            "state": "idle",
            "next_action_at": time.time() + 30,
        },
    )
    assert "--self-tested" not in wm.WorkerSpec(id="plain").work_argv()
    assert build_parser().parse_args(["work", "--no-self-tested"]).self_tested is False
    # The quality pass is full by default; full_quality = false (--not-full-quality) runs only Q1, Q2 and
    # Q5. Like --self-tested it only changes prompts, so a change waits for a round boundary.
    assert parsed.full_quality is False
    assert wm.WorkerSpec(id="plain").full_quality is None
    for raw, expected in (({}, None), ({"full_quality": True}, True), ({"full_quality": False}, False)):
        spec = wm.WorkerSpec.from_dict({"id": "q", **raw}, 0)
        assert spec.full_quality is expected, raw
        # Serialisation keeps an explicit choice and omits an absent one, and round-trips.
        assert spec.as_dict() == {"id": "q", "enabled": True, **raw}
        assert wm.WorkerSpec.from_dict(spec.as_dict(), 0) == spec
        # An explicit choice reaches the command line, so it wins over an inherited
        # $TAUCETI_FULL_QUALITY; an absent one adds no flag and inherits it.
        argv = spec.work_argv()
        assert ("--full-quality" in argv) is (expected is True), argv
        assert ("--not-full-quality" in argv) is (expected is False), argv
        assert build_parser().parse_args(argv[3:]).full_quality is expected
    # Upgrading the manager changes no existing definition's fingerprint: an entry with
    # full_quality = true serialises as it did before the default flipped (so a worker stopped under
    # restart = "never" or "on-failure" stays stopped), and so does an entry without the field.
    assert wm.WorkerSpec.from_dict({"id": "q", "full_quality": True}, 0).as_dict() == {
        "id": "q",
        "enabled": True,
        "full_quality": True,
    }
    assert wm.WorkerSpec.from_dict({"id": "q"}, 0).as_dict() == {"id": "q", "enabled": True}
    assert wm.WorkerSpec.from_dict({"id": "q", "full_quality": True}, 0).fingerprint() != (
        wm.WorkerSpec.from_dict({"id": "q"}, 0).fingerprint()
    )
    # An explicit true overrides an inherited TAUCETI_FULL_QUALITY=0 through the work CLI.
    with patch.dict(os.environ, {"TAUCETI_FULL_QUALITY": "0"}):
        from tauceti_worker import cli as _cli

        _cli.apply_full_quality(build_parser().parse_args(wm.WorkerSpec(id="q", full_quality=True).work_argv()[3:]))
        assert os.environ["TAUCETI_FULL_QUALITY"] == "1"
    # A definition without the field adds no flag, so the inherited value stands.
    with patch.dict(os.environ, {"TAUCETI_FULL_QUALITY": "0"}):
        _cli.apply_full_quality(build_parser().parse_args(wm.WorkerSpec(id="q").work_argv()[3:]))
        assert os.environ["TAUCETI_FULL_QUALITY"] == "0"
    try:
        wm.WorkerSpec.from_dict({"id": "typo", "full_quality": "false"}, 0)
    except wm.WorkersError as error:
        assert "workers[0].full_quality must be true or false" in str(error)
    else:
        raise AssertionError("full_quality accepted a string")
    assert wm._defer_read_policy_reload(
        wm.WorkerSpec(id="attest", full_quality=False), {"applied_spec": before, "state": "running"}
    )
    # Removing an explicit full_quality = true from a running worker's definition also defers.
    assert wm._defer_read_policy_reload(
        wm.WorkerSpec(id="attest"), {"applied_spec": {**before, "full_quality": True}, "state": "running"}
    )
    assert build_parser().parse_args(["work"]).full_quality is None
    assert build_parser().parse_args(["work", "--full-quality"]).full_quality is True
    assert build_parser().parse_args(["work", "--not-full-quality"]).full_quality is False
    assert build_parser().parse_args(["work", "--not-full-quality", "--full-quality"]).full_quality is True
    assert build_parser().parse_args(["work", "--full-quality", "--not-full-quality"]).full_quality is False
    # `workers add`: neither flag leaves the field unset; each flag writes its explicit value.
    assert build_parser().parse_args(["workers", "add"]).full_quality is None
    assert build_parser().parse_args(["workers", "add", "--full-quality"]).full_quality is True
    assert build_parser().parse_args(["workers", "add", "--not-full-quality"]).full_quality is False
    # Existing files keep loading, and rewriting the file keeps each explicit value and adds none.
    quality_config = root / "quality-workers.toml"
    quality_config.write_text(
        'version = 1\n\n[[workers]]\nid = "absent"\n\n[[workers]]\nid = "on"\nfull_quality = true\n\n'
        '[[workers]]\nid = "off"\nfull_quality = false\n'
    )
    loaded = wm.load_worker_specs(quality_config)
    assert [spec.full_quality for spec in loaded] == [None, True, False]
    wm._write_worker_specs(quality_config, loaded)
    assert quality_config.read_text().count("full_quality = false") == 1
    assert quality_config.read_text().count("full_quality = true") == 1
    assert quality_config.read_text().count("full_quality") == 2
    assert wm.load_worker_specs(quality_config) == loaded
    # --all-roadmaps: rounds that choose their own area choose among every roadmap, not only the core ones.
    assert parsed.all_roadmaps is True
    assert wm.WorkerSpec.from_dict({"id": "all", "all_roadmaps": True}, 0).as_dict()["all_roadmaps"] is True
    assert "all_roadmaps" not in wm.WorkerSpec(id="plain").as_dict()
    assert "--all-roadmaps" not in wm.WorkerSpec(id="plain").work_argv()
    assert wm.WorkerSpec(id="core", all_roadmaps=False).as_dict()["all_roadmaps"] is False
    assert "--no-all-roadmaps" in wm.WorkerSpec(id="core", all_roadmaps=False).work_argv()
    assert not {"--all-roadmaps", "--no-all-roadmaps"} & set(wm.WorkerSpec(id="plain").work_argv())
    assert wm._defer_read_policy_reload(
        wm.WorkerSpec(id="attest", all_roadmaps=True), {"applied_spec": before, "state": "running"}
    )
    assert build_parser().parse_args(["work", "--no-full-quality"]).full_quality is False
    # A worker that has NOT opted in must not emit the flag: the default is to leave the operator's
    # single-use refresh token alone.
    assert "--auto-refresh" not in wm.WorkerSpec(id="plain").work_argv()
    assert wm.WorkerSpec.from_dict({"id": "plain"}, 0).auto_refresh is False
    assert wm.WorkerSpec.from_dict({"id": "opted", "auto_refresh": True}, 0).as_dict()["auto_refresh"] is True
    assert parsed.own_branches == "-(alpha|beta)$", "a pattern beginning with `-` survives argparse"
    assert "own_branches" not in wm.WorkerSpec(id="plain").as_dict()
    try:
        wm.WorkerSpec.from_dict({"id": "scoped", "own_branches": "-(alpha"}, 0)
    except wm.WorkersError as error:
        assert "workers[0].own_branches: not a regular expression" in str(error)
    else:
        raise AssertionError("a malformed own_branches pattern must fail at the configuration boundary")
    assert (parsed.progress_strategy, parsed.progress_max_open, parsed.progress_skip) == ("threshold", 1, "-Alpha,Beta")
    assert not [arg for arg in wm.WorkerSpec(id="plain").work_argv() if arg.startswith("--progress")]
    assert not [key for key in wm.WorkerSpec(id="plain").as_dict() if key.startswith("progress")]
    reporting = {"id": "reports", "progress_strategy": "threshold", "progress_max_open": 3, "progress_skip": ["Beta"]}
    assert wm.WorkerSpec.from_dict(reporting, 0).as_dict() == {**reporting, "enabled": True}
    # An explicit default must still reach the worker over an inherited TAUCETI_PROGRESS_MAX_OPEN.
    default_cap = wm.WorkerSpec.from_dict({"id": "reports", "progress_max_open": 2}, 0)
    assert default_cap.work_argv()[-2:] == ["--progress-max-open", "2"], default_cap.work_argv()
    assert default_cap.fingerprint() != wm.WorkerSpec.from_dict({"id": "reports"}, 0).fingerprint()
    for field, bad in (("progress_strategy", "busiest"), ("progress_max_open", 0), ("progress_max_open", "2")):
        try:
            wm.WorkerSpec.from_dict({"id": "reports", field: bad}, 0)
        except wm.WorkersError as error:
            assert f"workers[0].{field} must be" in str(error), error
        else:
            raise AssertionError(f"{field} = {bad!r} must fail at the configuration boundary")

    # --- per-worker environment ---------------------------------------------------------------
    # It reaches the worker's process tree (so a build setting can be A/B'd on one worker), survives
    # the encode/decode the manager uses to hand a spec to its runner, and is part of the fingerprint
    # so editing it restarts that worker and nothing else.
    envd = wm.WorkerSpec.from_dict({"id": "exp", "env": {"LAKE_ARTIFACT_CACHE": "1", "A": "b"}}, 0)
    assert envd.env == (("A", "b"), ("LAKE_ARTIFACT_CACHE", "1")), "normalized to sorted pairs"
    assert envd.as_dict()["env"] == {"A": "b", "LAKE_ARTIFACT_CACHE": "1"}
    assert wm._decode_spec(wm._encode_spec(envd)) == envd, "env survives the runner handoff"
    assert wm.WorkerSpec(id="plain").as_dict().get("env") is None, "absent unless configured"
    # Order in the file must not restart a worker; a changed value must.
    assert (
        envd.fingerprint()
        == wm.WorkerSpec.from_dict({"id": "exp", "env": {"A": "b", "LAKE_ARTIFACT_CACHE": "1"}}, 0).fingerprint()
    )
    assert (
        envd.fingerprint()
        != wm.WorkerSpec.from_dict({"id": "exp", "env": {"A": "c", "LAKE_ARTIFACT_CACHE": "1"}}, 0).fingerprint()
    )
    assert envd.fingerprint() != wm.WorkerSpec(id="exp").fingerprint()
    # Rejections: a non-string value (TOML's `1` where the consumer wants `"1"`), an unrepresentable
    # name, and any variable the manager sets itself.
    for bad, why in (
        ({"env": {"LAKE_ARTIFACT_CACHE": 1}}, "non-string value"),
        ({"env": {"": "x"}}, "empty name"),
        ({"env": {"A=B": "x"}}, "name containing ="),
        ({"env": {" A": "x"}}, "name with whitespace"),
        ({"env": {"1A": "x"}}, "name starting with a digit"),
        ({"env": {"TAUCETI_MANAGED": "0"}}, "manager-owned variable"),
        ({"env": {"TAUCETI_PARENT_PIPE_FD": "3"}}, "manager-owned variable"),
        # Presetting the isolation sentinel would make isolate_home() return early and leave the
        # worker on the operator's own credentials.
        ({"env": {"TAUCETI_DATA_HOME": "/tmp/whatever"}}, "credential-isolation sentinel"),
        # TOML accepts a literal NUL escape; execve does not, so a NUL must fail as configuration rather than as an
        # unexplained restart loop at launch.
        ({"env": {"LAKE_ARTIFACT_CACHE": "1\0"}}, "NUL in a value"),
        # The whole spec travels as one command-line argument, so an unbounded table becomes E2BIG.
        ({"env": {"BIG": "x" * (16 * 1024 + 1)}}, "oversized table"),
        ({"env": ["A=b"]}, "array instead of a table"),
        # `apply --check` must reject what `tauceti work` would refuse at launch.
        ({"only": ["security-audit"], "agent": "kiro"}, "security-audit on an unsupported agent"),
        (
            {"only": ["security-audit"], "agent": "codex", "author_model": "gpt"},
            "security-audit with an authoring override",
        ),
        ({"only": ["bump", "security-audit"], "agent": "claude", "claude_billing": "api"}, "security-audit on API"),
    ):
        try:
            wm.WorkerSpec.from_dict({"id": "exp", **bad}, 0)
            raise AssertionError(f"{why} should have been rejected: {bad}")
        except wm.WorkersError:
            pass

    # security-audit may accompany any other phases.
    mixed = ["bump", "progress", "security-audit", "overlap-scan", "overlap-fix", "review"]
    assert wm.WorkerSpec.from_dict({"id": "audit", "agent": "codex", "only": mixed}, 0).only == tuple(mixed)

    # Desired fields win over a stale actual status generation in CLI/TUI snapshots.
    wm.update_status(
        wm.status_path("snapshot"),
        managed=True,
        agent="codex",
        only=["review"],
        sandbox="bubble",
        spec_hash="old",
    )
    desired_spec = wm.WorkerSpec(id="snapshot", agent="claude")
    desired_snapshot = wm.worker_snapshots([desired_spec])[0]
    assert desired_snapshot["agent"] == "claude"
    assert desired_snapshot["actual_spec_hash"] == "old"
    assert desired_snapshot["spec"] == desired_spec.as_dict()

    # Host policy files share the state directory but are not workers, and their names are reserved.
    from tauceti_worker import retention, round_storage

    assert {Path(retention.LAKE_STORE_POLICY).stem, round_storage.policy_path().stem} == wm.HOST_POLICY_IDS
    (wm.workers_state_dir() / retention.LAKE_STORE_POLICY).write_text('{"cap_gib": 12}')
    round_storage.policy_path().write_text('{"mode": "off"}')
    assert "snapshot" in wm.status_ids() and not wm.HOST_POLICY_IDS & wm.status_ids()
    assert not wm.HOST_POLICY_IDS & {row["id"] for row in wm.worker_snapshots([desired_spec])}
    for name in wm.HOST_POLICY_IDS:
        try:
            wm.WorkerSpec.from_dict({"id": name}, 0)
            raise AssertionError(f"{name}, a host policy file name, should be rejected as a worker id")
        except wm.WorkersError:
            pass
    for name in wm.HOST_POLICY_IDS:
        (wm.workers_state_dir() / f"{name}.json").unlink()

    # Human status is a scan-friendly block, with URLs and provider quota details on separate lines.
    legacy_log = root / "legacy-worker.log"
    legacy_log.write_text(
        "2026-07-30 06:24:55 tauceti: agent-claude: exited 1; last lines of agent.log:\n"
        "    API Error: 529 Overloaded. This is a temporary server-side issue.\n"
        "2026-07-30 06:24:56 tauceti: round rc=1; no-progress streak=5 — backing off 900s\n"
    )
    human_status = "\n".join(
        wm._worker_status_lines(
            Path("/tmp/workers.toml"),
            [
                {
                    "id": "worker1",
                    "desired": "running",
                    "actual": "waiting-quota",
                    "only": [],
                    "spec": {"id": "worker1", "enabled": True},
                    "detail": "codex ~ (weekly ahead, 84% left)   claude ~ (weekly ahead, 56% left)",
                },
                {
                    "id": "worker2",
                    "desired": "running",
                    "actual": "running",
                    "agent": "codex",
                    "phase": "review",
                    "target": "PR #1441  https://github.com/TauCetiProject/TauCeti/pull/1441",
                    "spec": {
                        "id": "worker2",
                        "enabled": True,
                        "agent": "codex",
                        "only": ["rebase", "review"],
                        "ignore_quota": True,
                    },
                    "detail": "provider=codex, sandbox=host",
                },
                {
                    "id": "worker3",
                    "desired": "running",
                    "actual": "backoff",
                    "only": ["roadmap", "fix", "fix-ci"],
                    "spec": {
                        "id": "worker3",
                        "enabled": True,
                        "agent": "claude",
                        "only": ["roadmap", "fix", "fix-ci"],
                        "sandbox": "bubble",
                        "roadmap_only": "RepresentationTheory",
                        "roadmap_skip": ["Algebra"],
                        "roadmap_extra_identities": ["maintainer"],
                        "respect_claims": False,
                        "own_branches": "-(alpha|beta)$",
                        "progress_strategy": "threshold",
                        "progress_skip": ["Algebra"],
                        "extra_roadmap_prompt": "Work on the material relevant to Higher Topos Theory",
                        "source": "https://example.invalid/source",
                        "author_model": "claude-opus-5",
                        "author_effort": "high",
                        "pace": "50%@1h",
                        "pace_claude": "0:100",
                        "stream": True,
                        "isolate_home": True,
                        "restart": "on-failure",
                        "reactions": False,
                    },
                    "detail": "rc=1",
                    "log_file": str(legacy_log),
                },
            ],
            True,
            width=80,
        )
    )
    assert (
        human_status
        == """manager: running
config:  /tmp/workers.toml

worker1 — waiting for quota
  phases:   rebase, review, fix-ci, fix, bump, progress, roadmap, lint-repair,
            overlap-scan, overlap-fix
  agent:    auto · host sandbox
  pacing:   normal · configured curves: claude 60:40, codex 60:40, agy 60:40
  roadmap:  auto (random each round)
  activity: —
  quota:    codex ~ (weekly ahead, 84% left)
            claude ~ (weekly ahead, 56% left)

worker2 — running
  phases:   rebase, review
  agent:    codex · host sandbox
  pacing:   ignored (--ignore-quota; hard limits still apply)
  work:     review
            PR #1441
            https://github.com/TauCetiProject/TauCeti/pull/1441
  activity: —
  runtime:  codex

worker3 — backing off
  phases:   roadmap, fix, fix-ci
  agent:    claude · bubble sandbox
  pacing:   normal · configured curves: claude 0:100, codex 50%@1h, agy 50%@1h
  roadmap:  RepresentationTheory
            skip: Algebra
            also treat as self: maintainer
            claims: ignored
  guidance: Work on the material relevant to Higher Topos Theory
  branches: only those matching -(alpha|beta)$
  reports:  threshold strategy
            at most 2 open
            skip: Algebra
  source:   https://example.invalid/source
  author:   model claude-opus-5 · high effort
  options:  stream output
            isolated home
            restart: on-failure
            no reactions
  activity: —
  reason:   claude agent: API Error: 529 Overloaded. This is a temporary
            server-side issue.
  logs:     tauceti workers logs worker3"""
    ), human_status
    assert max(map(len, human_status.splitlines())) <= 80

    if sys.platform != "darwin":
        assert wm._service_path() == root / "config" / "systemd" / "user" / "tauceti-workers.service"
        ca_bundle = root / "ca-bundle.pem"
        ca_bundle.write_text("test CA bundle")
        saved_candidates = worker_paths._ssl_cert_candidates
        worker_paths._ssl_cert_candidates = lambda _env: (str(ca_bundle),)
        try:
            clean_env = worker_paths.self_env({})
            assert clean_env["SSL_CERT_FILE"] == str(ca_bundle)
            saved_ssl_cert = os.environ.pop("SSL_CERT_FILE", None)
            try:
                # cli_main discovers the bundle before dispatching `workers service install`;
                # the generator must not mistake its own value for an operator override.
                os.environ["SSL_CERT_FILE"] = str(ca_bundle)
                unit = wm._systemd_unit(config)
                assert 'Environment="PATH=' in unit and 'Environment="PYTHONPATH=' in unit
                # A bundle discoverable at runtime is deliberately not frozen into a persistent unit.
                assert "SSL_CERT_FILE" not in unit and "NIX_SSL_CERT_FILE" not in unit
                assert "ExecStart=" in unit and str(config.resolve()) in unit
                # Workers move into scopes under the unit's slice, so a manager restart adopts them.
                assert f"Slice={wm.WORKER_SLICE}" in unit
                assert f'Environment="{wm.worker_scopes.SLICE_ENV}={wm.WORKER_SLICE}"' in unit

                os.environ.pop("SSL_CERT_FILE", None)
                worker_paths._ssl_cert_candidates = lambda env: (env.get("NIX_SSL_CERT_FILE"),)
                saved_nix_cert = os.environ.get("NIX_SSL_CERT_FILE")
                os.environ["NIX_SSL_CERT_FILE"] = str(ca_bundle)
                try:
                    unit = wm._systemd_unit(config)
                finally:
                    if saved_nix_cert is None:
                        os.environ.pop("NIX_SSL_CERT_FILE", None)
                    else:
                        os.environ["NIX_SSL_CERT_FILE"] = saved_nix_cert
                assert f'Environment="NIX_SSL_CERT_FILE={ca_bundle}"' in unit
                assert 'Environment="SSL_CERT_FILE=' not in unit
            finally:
                if saved_ssl_cert is None:
                    os.environ.pop("SSL_CERT_FILE", None)
                else:
                    os.environ["SSL_CERT_FILE"] = saved_ssl_cert
        finally:
            worker_paths._ssl_cert_candidates = saved_candidates

    manager = start_manager(config)
    wait_for(lambda: wm.manager_request("ping"))

    def healthy_rows():
        rows = wm.worker_snapshots(specs)
        return rows if len(rows) == 3 and all(row.get("alive") and row.get("wrapper_pid") for row in rows) else None

    first = wait_for(healthy_rows)
    pids = {row["id"]: row["wrapper_pid"] for row in first}

    # A hard-killed wrapper cannot strand its child: pipe EOF stops it and the manager repairs the slot.
    # The wrapper publishes its pid before it starts its child: wait for both, from one read.
    worker3 = wait_for(
        lambda: (
            (row := wm.runner_status("worker3")).get("wrapper_pid") == pids["worker3"] and row.get("child_pid") and row
        )
    )
    old_worker3_child = worker3["child_pid"]
    os.kill(worker3["wrapper_pid"], 9)
    wait_for(lambda: wm.runner_status("worker3").get("wrapper_pid") not in (None, pids["worker3"]))

    def old_child_gone():
        try:
            os.kill(old_worker3_child, 0)
        except ProcessLookupError:
            return True
        return False

    wait_for(old_child_gone)

    # An explicit restart replaces exactly one managed wrapper.
    assert wm.manager_request("restart", id="worker2")
    worker2_pid = replacement_wrapper("worker2", pids["worker2"])
    assert keeps_wrapper("worker1", pids["worker1"])

    # Disabling is persistent desired state and stops that worker without disturbing peers.
    wm.set_worker_enabled(config, "worker3", False)
    wait_for(lambda: not wm.runner_status("worker3").get("alive"))
    assert wm.load_worker_specs(config)[2].enabled is False
    assert keeps_wrapper("worker1", pids["worker1"])

    # A changed definition restarts only the changed worker.
    current = wm.load_worker_specs(config)
    wm.save_worker_specs(
        config,
        [dataclasses.replace(spec, agent="claude") if spec.id == "worker1" else spec for spec in current],
    )
    assert wm.manager_request("apply")
    worker1_pid = replacement_wrapper("worker1", pids["worker1"])

    # A malformed generation is rejected wholesale; the last good fleet remains alive.
    # Replace the file atomically, as real writers do: a truncate-then-write lets a manager poll
    # read the valid prefix "version = 1", an empty fleet, and stop every worker.
    malformed = config.with_name(config.name + ".tmp")
    malformed.write_text("version = 1\n[[workers]]\nid = 42\n")
    os.replace(malformed, config)
    # The manager reports the error once a poll has read the file; the sleep then gives the
    # following polls the chance to (wrongly) stop worker1.
    wait_for(lambda: (reply := wm.manager_request("ping")) and reply.get("error"))
    time.sleep(0.3)
    assert keeps_wrapper("worker1", worker1_pid)

    # Even after a manager restart, an initially malformed file must not stop surviving workers.
    survivors = {"worker1": worker1_pid, "worker2": worker2_pid}
    assert wm.manager_request("shutdown", stop_workers=False)
    manager.wait(10)
    manager = start_manager(config)
    wait_for(lambda: (reply := wm.manager_request("ping")) and reply.get("error"))
    assert all(keeps_wrapper(wid, pid) for wid, pid in survivors.items())

    # Shutdown against an initially malformed config stops surviving wrappers without iterating None.
    assert wm.manager_request("shutdown", stop_workers=True)
    manager.wait(15)
    assert manager.returncode == 0
    manager = None
    wait_for(lambda: not any(wm.runner_status(wid).get("alive") for wid in survivors))

    # Explicit restart revives a terminal restart="never" worker without changing its policy.
    never = wm.WorkerSpec(id="never", restart="never")
    wm.save_worker_specs(config, [never])
    manager = start_manager(config)
    wait_for(lambda: wm.runner_status("never").get("alive"))
    assert wm.manager_request("shutdown", stop_workers=True)
    manager.wait(15)
    manager = start_manager(config)
    wait_for(lambda: wm.manager_request("ping"))
    time.sleep(0.3)
    assert not wm.runner_status("never").get("alive")
    wm.restart_worker(config, "never")
    wait_for(lambda: wm.runner_status("never").get("alive"))

    # Manager shutdown can stop the complete fleet, leaving readable terminal status records.
    assert wm.manager_request("shutdown", stop_workers=True)
    manager.wait(15)
    assert manager.returncode == 0
    manager = None
    wait_for(lambda: not wm.runner_status("never").get("alive"))
    assert wm.cmd_workers(bare_workers) == 1  # the shorthand runs status against the stopped manager
    # End to end through the real runner: the configured variable must be in the environment of the
    # process the runner spawns, which is the only place it does any good. `restart = "never"` lets the
    # runner exit once its one child has finished.
    # Its own state and runtime directories: a status file for this probe left in the shared ones
    # would shift the index-based snapshot assertions above the next time someone adds a case there.
    probe_state, probe_runtime = root / "probe-state", root / "probe-run"
    probe_state.mkdir(parents=True, exist_ok=True)
    probe_runtime.mkdir(parents=True, exist_ok=True, mode=0o700)
    probe = root / "env-probe.txt"
    probe_spec = wm.WorkerSpec(id="envprobe", restart="never", env=(("LAKE_ARTIFACT_CACHE", "1"),))
    runner_env = worker_paths.self_env()
    # Write the value to a temporary file and rename it into place: `probe.exists()` must not become
    # true between creating the file and writing its contents, or this reads an empty string.
    runner_env["TAUCETI_MANAGER_TEST_COMMAND"] = shlex.join(
        [
            sys.executable,
            "-c",
            "import os, pathlib, sys; tmp = pathlib.Path(sys.argv[1] + '.tmp'); "
            "tmp.write_text(os.environ.get('LAKE_ARTIFACT_CACHE', '<unset>')); "
            "os.replace(tmp, sys.argv[1])",
            str(probe),
        ]
    )
    runner = subprocess.Popen(
        worker_paths.self_argv(
            "_managed-run",
            "--spec",
            wm._encode_spec(probe_spec),
            "--state-dir",
            str(probe_state),
            "--runtime-dir",
            str(probe_runtime),
        ),
        env=runner_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not probe.exists():
            time.sleep(0.1)
        assert probe.exists(), "the runner never started its worker child"
        seen = probe.read_text()
        assert seen == "1", f"worker child saw LAKE_ARTIFACT_CACHE={seen!r}"
    finally:
        runner.terminate()
        try:
            runner.wait(timeout=30)
        except subprocess.TimeoutExpired:
            runner.kill()
            runner.wait(timeout=10)

    # Twenty slow status reads must not keep control requests queued until the
    # whole reconciliation finishes. This uses disabled fixture workers only.
    latency_config = root / "latency-workers.toml"
    wm.save_worker_specs(latency_config, [wm.WorkerSpec(id=f"slow{n}", enabled=False) for n in range(20)])
    latency_run, latency_state = root / "latency-run", root / "latency-state"
    entered = root / "latency-entered"
    code = """
import sys,time
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from tauceti_worker import worker_manager as w
def slow(*args,**kwargs):
    Path(sys.argv[3]).touch()
    time.sleep(.08)
    return {}
w.runner_status=slow
raise SystemExit(w.run_manager(Path(sys.argv[2]),interval=.05))
"""
    probe = subprocess.Popen(
        [sys.executable, "-c", code, str(REPO), str(latency_config), str(entered)],
        env=dict(os.environ, TAUCETI_RUNTIME_DIR=str(latency_run), TAUCETI_WORKERS_STATE_DIR=str(latency_state)),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_for(entered.exists)
        reply = wm._socket_request(latency_run / "manager.sock", {"action": "ping"}, timeout=0.5)
        assert reply and reply.get("ok"), "control request waited behind a fleet-wide status scan"
        assert wm._socket_request(latency_run / "manager.sock", {"action": "shutdown"}, timeout=2)
        probe.wait(5)
    finally:
        if probe.poll() is None:
            probe.terminate()
            probe.wait(5)

    # Upgrade with stopped workers, from a literal TOML file (saving it with the older manager would
    # erase `full_quality = false`). The older manager left `false` out of the serialised definition,
    # so its stopped records carry the hash without the field. One reconciliation of the unchanged
    # file must launch only what the older manager would have launched: the `always` worker. A
    # `never` worker and a cleanly exited `on-failure` worker stay stopped whatever `full_quality`
    # says, a halted one waits for a person, and a definition that really changed still launches.
    #
    # The older hash of `full_quality = false` is also the current hash of the same definition with
    # the field unset, so the tolerance must not reach three further cases, each run through the
    # manager's own drain and the reconciliation after it:
    # - `live-*-off`: a worker still running under the older record. The manager drains it to apply
    #   the opt-out; the record it leaves is not a terminal decision, and the replacement launches.
    # - `edit-live-cur`: a worker running under a current record whose definition is edited from
    #   unset to false. The same, on the new release alone.
    # - `edit-stopped-cur`: the same edit for a worker that had exited cleanly. A real edit launches.
    import hashlib
    import json

    upgrade_config = root / "upgrade-workers.toml"
    upgrade_ids = [
        f"{policy}-{quality}" for policy in ("never", "onfailure", "always") for quality in ("off", "on", "unset")
    ]
    upgrade_config.write_text(
        "version = 1\n"
        + "".join(
            f'\n[[workers]]\nid = "{wid}"\nrestart = "{ {"onfailure": "on-failure"}.get(wid.split("-")[0], wid.split("-")[0]) }"\n'
            + {"off": "full_quality = false\n", "on": "full_quality = true\n", "unset": ""}[wid.split("-")[1]]
            for wid in upgrade_ids
        )
        + '\n[[workers]]\nid = "halted-off"\nrestart = "always"\nfull_quality = false\n'
        + '\n[[workers]]\nid = "edited-off"\nrestart = "never"\nfull_quality = false\nagent = "codex"\n'
        + "".join(
            f'\n[[workers]]\nid = "{wid}"\nrestart = "{policy}"\nfull_quality = false\n'
            for wid, policy in (
                ("live-never-off", "never"),
                ("live-onfailure-off", "on-failure"),
                ("edit-live-cur", "never"),
                ("edit-stopped-cur", "on-failure"),
            )
        )
    )
    running = {"live-never-off", "live-onfailure-off", "edit-live-cur"}
    current_records = {"edit-live-cur", "edit-stopped-cur"}
    upgrade_run, upgrade_state = root / "upgrade-run", root / "upgrade-state"
    upgrade_state.mkdir(parents=True, exist_ok=True)
    launched = root / "upgrade-launched"

    def older_hash(spec):
        # What the manager on main wrote: `true` kept, `false` and absent both left out.
        older = {key: value for key, value in spec.as_dict().items() if key != "full_quality" or value is True}
        payload = json.dumps(older, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()[:16]

    for spec in wm.load_worker_specs(upgrade_config):
        if spec.id == "edited-off":
            spec = dataclasses.replace(spec, agent="claude")  # the record is for the definition before the edit
        (upgrade_state / f"{spec.id}.json").write_text(
            json.dumps(
                {
                    "id": spec.id,
                    "managed": True,
                    "spec_hash": older_hash(spec),
                    "restart_count": 0,
                    # `edit-*-cur` were written by this release for the definition before the edit
                    # (field unset); every other record predates the version field.
                    **({"spec_record_version": wm.SPEC_RECORD_VERSION} if spec.id in current_records else {}),
                    **(
                        {"state": "idle", "next_action_at": time.time() + 3600, "started_at": time.time() - 60}
                        if spec.id in running
                        else {
                            "state": "stopped",
                            "exit_code": wm.EX_HALTED if spec.id == "halted-off" else 0,
                            "stopped_at": time.time() - 3600,
                        }
                    ),
                }
            )
        )
    # Launches are recorded and refused. A running wrapper is simulated from its status file: it is
    # alive until the manager drains it, and then leaves the record a real wrapper leaves after a
    # clean drain (same hash and version, exit 0, a stop time).
    code = """
import json,sys,time
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from tauceti_worker import worker_manager as w
alive=set(sys.argv[4].split(","))
def record(spec,*args,**kwargs):
    with open(sys.argv[3],"a") as handle:
        handle.write(spec.id+"\\n")
    raise OSError("launches are mocked")
def status(wid,state_dir=None,runtime_dir=None):
    value=w.read_json(w.status_path(wid,state_dir))
    value["alive"]=wid in alive
    return value
def drain(wid,runtime_dir=None):
    alive.discard(wid)
    path=w.status_path(wid)
    value=json.loads(path.read_text())
    value.update(state="stopped",exit_code=0,stopped_at=time.time())
    path.write_text(json.dumps(value))
    with open(sys.argv[3]+".drained","a") as handle:
        handle.write(wid+"\\n")
    return True
w._launch_runner=record
w.runner_status=status
w._drain_runner=drain
raise SystemExit(w.run_manager(Path(sys.argv[2]),interval=.05))
"""
    drained = Path(str(launched) + ".drained")
    probe = subprocess.Popen(
        [sys.executable, "-c", code, str(REPO), str(upgrade_config), str(launched), ",".join(sorted(running))],
        env=dict(os.environ, TAUCETI_RUNTIME_DIR=str(upgrade_run), TAUCETI_WORKERS_STATE_DIR=str(upgrade_state)),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        expected = {"always-off", "always-on", "always-unset", "edited-off", "edit-stopped-cur"} | running
        wait_for(lambda: launched.exists() and set(launched.read_text().split()) >= expected)
        time.sleep(1)  # several further reconciliations: nothing else may follow
        assert set(launched.read_text().split()) == expected, launched.read_text()
        # Each running worker was drained once by the manager, and nothing else was.
        assert sorted(drained.read_text().split()) == sorted(running), drained.read_text()
        # An explicit restart is still honoured for a legacy stopped record.
        assert wm._socket_request(upgrade_run / "manager.sock", {"action": "restart", "id": "never-off"}, timeout=2)
        wait_for(lambda: "never-off" in launched.read_text().split())
        assert set(launched.read_text().split()) == expected | {"never-off"}, launched.read_text()
        assert wm._socket_request(upgrade_run / "manager.sock", {"action": "shutdown"}, timeout=2)
        probe.wait(5)
    finally:
        if probe.poll() is None:
            probe.terminate()
            probe.wait(5)
    # The hashes behind the cases above.
    off = wm.WorkerSpec.from_dict({"id": "live", "full_quality": False}, 0)
    assert older_hash(off) != off.fingerprint() and older_hash(off) in off.recorded_fingerprints()
    for raw in ({}, {"full_quality": True}):
        same = wm.WorkerSpec.from_dict({"id": "live", **raw}, 0)
        assert same.recorded_fingerprints() == {same.fingerprint()} == {older_hash(same)}

    print("worker manager: OK")
finally:
    if manager is not None and manager.poll() is None:
        wm.manager_request("shutdown", stop_workers=True)
        try:
            manager.wait(10)
        except subprocess.TimeoutExpired:
            manager.terminate()
            manager.wait(5)
    for state_file in (root / "state" / "tauceti" / "workers").glob("*.json"):
        wm._stop_runner(state_file.stem)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        ids = [path.stem for path in (root / "state" / "tauceti" / "workers").glob("*.json")]
        if not any(wm.runner_status(wid).get("alive") for wid in ids):
            break
        time.sleep(0.05)
    shutil.rmtree(root, ignore_errors=True)
