#!/usr/bin/env python3
"""Offline configuration, loop handoff, and launch checks for generic Pi."""

import _isolated_state

# isort: split
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tauceti_worker import agents, cli, fleet_capacity, loop, work_units
from tauceti_worker.config import Die, NoProgress
from tauceti_worker.constants import PI_TASKS, PI_THINKING_LEVELS
from tauceti_worker.worker_manager import WorkersError, WorkerSpec

PROFILE_ENV = {
    "TAUCETI_AUTHORING_PI_PROVIDER": "fixture-provider",
    "TAUCETI_AUTHORING_PI_MODEL": "fixture-model",
    "TAUCETI_AUTHORING_PI_EFFORT": "low",
}


def check_profile(*flags, command="work"):
    args = cli.build_parser().parse_args([command, *flags])
    only = cli.resolve_tasks(args.only, args.skip)
    return cli._pi_work_profile(args, cli.resolve_agent(args), only)


def rejected(call, expected):
    try:
        call()
    except (Die, SystemExit, WorkersError) as error:
        assert expected in str(error), (expected, error)
    else:
        raise AssertionError(f"expected {expected!r}")


def profiles():
    base = ["--agent", "pi", "--only", "roadmap"]
    explicit = ["--provider", "cli-provider", "--author-model", "cli-model"]
    with patch.dict(os.environ, {}, clear=True):
        legacy = {
            agent: agents.resolve_authoring_profile(agent) for agent in ("codex", "claude", "deepseek", "minimax")
        }
        profile = check_profile(*base, *explicit)
        assert (profile.provider, profile.inference_provider, profile.model, profile.effort) == (
            "pi",
            "cli-provider",
            "cli-model",
            "high",
        )
        assert (profile.model_source, profile.effort_source) == ("--author-model", "repository default")
        rejected(lambda: check_profile(*base, "--author-model", "m"), "--provider")
        rejected(lambda: check_profile(*base, "--provider", "p"), "--author-model")
        with patch.dict(os.environ, PROFILE_ENV):
            for command in ("work", "_round"):
                env_profile = check_profile(*base, command=command)
                assert (env_profile.inference_provider, env_profile.model, env_profile.effort) == (
                    "fixture-provider",
                    "fixture-model",
                    "low",
                )
                assert env_profile.model_source == "$TAUCETI_AUTHORING_PI_MODEL"
                assert env_profile.effort_source == "$TAUCETI_AUTHORING_PI_EFFORT"
            for flag, field in (("--provider", "inference_provider"), ("--author-model", "model")):
                mixed = check_profile(*base, flag, "cli-value")
                assert getattr(mixed, field) == "cli-value"
                other = "model" if field == "inference_provider" else "inference_provider"
                assert getattr(mixed, other) == getattr(env_profile, other)
                rejected(lambda flag=flag: check_profile(*base, flag, " "), flag)
            for effort in PI_THINKING_LEVELS:
                assert check_profile(*base, "--author-effort", effort).effort == effort
            rejected(lambda: check_profile(*base, "--author-effort", " "), "--author-effort")
            rejected(lambda: check_profile(*base, "--author-effort", "extreme"), "thinking level")
            with patch.dict(os.environ, {"TAUCETI_AUTHORING_PI_EFFORT": "extreme"}):
                rejected(lambda: check_profile(*base), "$TAUCETI_AUTHORING_PI_EFFORT")
            with patch.dict(os.environ, {"TAUCETI_AUTHORING_PI_EFFORT": " "}):
                assert check_profile(*base).effort == "high"
            for variable, flag in (
                ("TAUCETI_AUTHORING_PI_PROVIDER", "--provider"),
                ("TAUCETI_AUTHORING_PI_MODEL", "--author-model"),
            ):
                with patch.dict(os.environ, {variable: " "}):
                    rejected(lambda: check_profile(*base), flag)
            assert all(agents.resolve_authoring_profile(agent) == old for agent, old in legacy.items())
            assert cli.resolve_agent(SimpleNamespace()) == "auto"
            assert check_profile("--agent", "auto") is None
            with patch.object(loop.subprocess, "run", return_value=SimpleNamespace(stdout="pi", returncode=0)):
                assert loop.choose_model(None, "auto", "quota-fixture")[0] is None
            for agent in ("codex", "auto"):
                rejected(lambda agent=agent: check_profile("--agent", agent, "--provider", ""), "--provider requires")
            usage = cli.build_parser().parse_args(["usage", "--provider", "kiro"])
            assert usage.provider == ["kiro"]
            for task in ("review", "progress", "overlap-scan", "overlap-fix", "security-audit"):
                rejected(lambda task=task: check_profile("--agent", "pi", "--only", task), task)
            assert check_profile("--agent", "pi", "--only", ",".join(sorted(PI_TASKS)))
            assert check_profile(*base, "--only", "review", "--skip", "review")
            rejected(lambda: check_profile(*base, "--skip", "roadmap"), "no work units enabled")
            rejected(lambda: check_profile(*base, "--bubble"), "--bubble")
            rejected(lambda: check_profile("--agent", "pi"), "explicit nonempty --only")
            rejected(lambda: check_profile("--agent", "pi", "--skip", "review"), "explicit nonempty --only")
            rejected(lambda: check_profile("--agent", "pi", "--only", ", "), "explicit nonempty --only")
        rejected(lambda: WorkerSpec.from_dict({"id": "pi-test", "agent": "pi"}, 0), ".agent")
        assert (
            WorkerSpec.from_dict({"id": "test", "agent": "codex", "author_model": "pinned"}, 0).author_model == "pinned"
        )


def executable(path, script):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + script, encoding="utf-8")
    path.chmod(0o700)


def launch_and_isolation(root):
    home, isolated = root / "operator", root / "isolated"
    pi = home / ".local/bin/pi"
    node_bin = home / ".local/share/pi-node/current/bin"
    executable(
        pi,
        'managed="$HOME/.local/share/pi-node/current/bin"\n'
        'if [ -d "$managed" ]; then export PATH="$managed:$PATH"; fi\n'
        'exec node "$@"\n',
    )
    executable(node_bin / "node", 'printf "%s\\n" "$HOME" "${PI_CODING_AGENT_DIR-unset}" "$@"\n')
    env = {**_isolated_state.settings(root), **PROFILE_ENV, "HOME": str(home), "PATH": str(pi.parent)}
    profile = agents.resolve_authoring_profile("pi", cli_provider="p", cli_model="m", cli_effort="xhigh")
    expected = ["pi", "--mode", "json", "--provider", "p", "--model", "m", "--thinking", "xhigh"]
    for config in (None, "~/.pi/agent"):
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(agents, "_worker_iso_home", return_value=isolated),
            patch.object(agents, "share_build_caches", return_value={}),
            patch.object(agents.sys, "platform", "linux"),
            patch.object(agents, "PI_RUN", "/legacy/wrapper"),
        ):
            assert agents.host_agent_argv("-prompt", profile)[0] == expected
            assert work_units._host_agent_binary("roadmap", "pi") == "pi"  # no provider/model lookup
            assert shutil.which("node") is None
            if config:
                os.environ["PI_CODING_AGENT_DIR"] = config
            agents.pin_pi_installation()
            agents.isolate_home("pi-test")
            agents.pin_pi_installation()  # isolated loop child
            argv, launch_env, stdin = agents.host_agent_launch("prompt", profile)
            assert argv == [str(pi), *expected[1:]]
            assert work_units._host_agent_binary("roadmap", "pi") == str(pi)
            assert stdin == "prompt"
            assert launch_env["PATH"].split(os.pathsep).count(str(pi.parent)) == 1
            assert launch_env["PATH"].split(os.pathsep).count(str(node_bin)) == 1
            result = subprocess.run(
                argv, env=launch_env, input=stdin, capture_output=True, text=True, check=True, timeout=10
            )
            assert result.stdout.splitlines() == [
                str(isolated),
                str(home / ".pi/agent") if config else "unset",
                *argv[1:],
            ]
            assert not (isolated / ".pi").exists()
            prompt = "证明 π\n" * 20000
            argv, _, stdin = agents.host_agent_launch(prompt, profile)
            assert argv == [str(pi), *expected[1:]]
            assert stdin == prompt
            _, legacy_env = agents.host_agent_argv("prompt", "deepseek")
            assert node_bin not in map(Path, legacy_env["PATH"].split(os.pathsep))

    with patch.dict(os.environ, {**env, "HOME": str(root / "no-managed-install")}, clear=True):
        agents.pin_pi_installation()
        _, pi_env = agents.host_agent_argv("prompt", profile)
        _, old_env = agents.host_agent_argv("prompt", "deepseek")
        assert pi_env["PATH"] == old_env["PATH"]
    with patch.dict(os.environ, {"PATH": str(root / "missing")}, clear=True):
        opts = SimpleNamespace(only=["roadmap"], work_model="pi")
        rejected(lambda: cli.preflight(None, opts), "native Pi CLI on PATH")
    with patch.dict(os.environ, {**env, "XDG_DATA_HOME": str(root / "xdg")}, clear=True):
        xdg_bin = root / "xdg/pi-node/current/bin"
        executable(xdg_bin / "node", "exit 0\n")
        os.environ["PATH"] += os.pathsep + str(xdg_bin)
        agents.pin_pi_installation()
        _, pi_env = agents.host_agent_argv("prompt", profile)
        assert pi_env["PATH"].split(os.pathsep).count(str(xdg_bin)) == 1


def loop_handoff():
    with (
        patch.dict(os.environ, {**_isolated_state.settings(_isolated_state.ROOT), **PROFILE_ENV}, clear=True),
        patch.object(loop, "choose_model", side_effect=AssertionError("subscription quota consulted")),
        patch.object(loop, "github_budget", return_value={}),
        patch.object(loop, "fleet_admission_reason", return_value=None),
        patch.object(loop, "run_round_subprocess", side_effect=KeyboardInterrupt) as child,
    ):
        args = cli.build_parser().parse_args(["work", "--loop", "--agent", "pi", "--only", "fix,roadmap"])
        only = cli.resolve_tasks(args.only, args.skip)
        args.pi_profile = cli._pi_work_profile(args, "pi", only)
        assert loop.resolve_work_model(None, "pi", dry=False, ignore_quota=False) == "pi"
        os.environ.update({name: "changed" for name in PROFILE_ENV})
        loop.cmd_loop(args, SimpleNamespace(wid="pi-test"), only=only, agent="pi")
        tail = child.call_args.args[0]
        child_profile = check_profile(*tail, command="_round")
        assert (child_profile.inference_provider, child_profile.model, child_profile.effort) == (
            "fixture-provider",
            "fixture-model",
            "low",
        )
        assert tail[tail.index("--only") + 1] == "fix,roadmap"


FAKE_PI = """\
import json
import os
import sys
import time
from pathlib import Path

assert sys.argv[1:9] == [
    "--mode", "json", "--provider", "fixture-provider", "--model", "fixture-model", "--thinking", "low",
]
mode = os.environ["PI_FIXTURE_MODE"]
assert sys.argv[9:] == []
if mode == "unknown-provider":
    print('Error: Unknown provider "mock"', file=sys.stderr)
    print("See the provider documentation", file=sys.stderr)
    sys.exit(1)
if mode == "startup-error":
    print("/usr/bin/env: node: No such file or directory", file=sys.stderr)
    sys.exit(127)

def emit(kind, **fields):
    print(json.dumps({"type": kind, **fields}, ensure_ascii=False), flush=True)

emit("session", id="fake-session")
if mode == "no-key":
    print("No API key found for mock", file=sys.stderr)
    print("/docs/providers.md", file=sys.stderr)
    sys.exit(1)
retry_errors = {
    "anthropic": '503 {"error":"unavailable"}',
    "responses": 'Mock API error (503): {"error":"unavailable"}',
    "azure": 'Azure OpenAI API error (429): {"error":"limited"}',
    "mistral": 'Mistral API error (529): {"error":"overloaded"}',
    "google": '{"error":{"code":503,"message":"unavailable"}}',
    "legacy": "503 Service Unavailable",
    "transport": "fetch failed",
}
if mode == "after-work":
    emit("tool_execution_start", toolName="bash")
    mode = "responses"
final_errors = {
    "retry-400": '400 {"error":"bad request"}',
    "retry-401": 'Mock API error (401): {"error":"unauthorized"}',
    "retry-403": '{"error":{"code":403,"message":"forbidden"}}',
}
if mode in retry_errors or mode in final_errors:
    first = retry_errors.get(mode, retry_errors["anthropic"])
    emit("message_end", message={"role": "assistant", "stopReason": "error", "errorMessage": first})
    emit("agent_end", willRetry=True)
    emit("auto_retry_start", attempt=1, maxAttempts=1)
    error = final_errors.get(mode, first)
    emit("message_end", message={"role": "assistant", "stopReason": "error", "errorMessage": error})
    emit("auto_retry_end", success=False, finalError=error)
    emit("agent_settled")
    sys.exit(0)
if mode == "no-retry":
    error = os.environ["PI_FINAL_ERROR"]
    emit("message_end", message={"role": "assistant", "stopReason": "error", "errorMessage": error})
    emit("agent_settled")
    sys.exit(0)
if mode in {"503", "429", "connection"}:
    error = "Connection error." if mode == "connection" else mode + ': {"error":"unavailable"}'
    emit("message_end", message={"role": "assistant", "stopReason": "error", "errorMessage": error})
    emit("agent_settled")
    sys.exit(0)
if mode in {"400", "401", "402", "404"}:
    error = "Mock API error (" + mode + '): {"error":"request rejected"}'
    emit("message_end", message={"role": "assistant", "stopReason": "error", "errorMessage": error})
    emit("agent_settled")
    sys.exit(0)
if mode == "length":
    emit("message_end", message={"role": "assistant", "stopReason": "length", "content": "Partial"})
    emit("agent_settled")
    sys.exit(0)
if mode in {"live", "cancel"}:
    Path("received-prompt").write_bytes(sys.stdin.buffer.read())
    Path("pid").write_text(str(os.getpid()))
    emit("tool_execution_start", toolCallId="bash1", toolName="bash", args={"command": "lake build"})
    deadline = time.monotonic() + 15
    while not Path("continue").exists():
        if time.monotonic() > deadline:
            sys.exit(99)
        time.sleep(0.01)
    emit("tool_execution_end", toolCallId="bash1", result={"content": [{"type": "text", "text": "Built π."}]})
else:
    assert sys.stdin.read() == "-short prompt"

if mode in {"error", "nonzero"}:
    emit("message_end", message={"role": "assistant", "stopReason": "error", "errorMessage": "401 Unauthorized"})
    emit("agent_end")
    sys.exit(17 if mode == "nonzero" else 0)
if mode == "retry":
    emit("message_end", message={"role": "assistant", "stopReason": "error", "errorMessage": "529 Overloaded"})
    emit("agent_end", willRetry=True)
    emit("auto_retry_start", attempt=1)
    emit("auto_retry_end", success=True)
emit("message_end", message={"role": "assistant", "content": "Finished.", "usage": {"output": 7}})
emit("agent_settled")
"""


def supervised_pi(root):
    pi = root / "bin/pi"
    pi.parent.mkdir()
    pi.write_text(f"#!{sys.executable}\n" + FAKE_PI, encoding="utf-8")
    pi.chmod(0o700)
    env = {
        **_isolated_state.settings(root),
        **PROFILE_ENV,
        "HOME": str(root / "home"),
        "PATH": str(pi.parent),
        "TAUCETI_ROUND_PRIVATE_BYTES": "off",
    }
    profile = agents.resolve_authoring_profile(
        "pi", cli_provider="fixture-provider", cli_model="fixture-model", cli_effort="low"
    )
    prompt = "证明 π and 🦉\n" * 12000

    def run(mode, *, cancel_event=None, stream=False):
        work = root / mode
        with patch.dict(os.environ, {"PI_FIXTURE_MODE": mode, **({"TAUCETI_STREAM": "1"} if stream else {})}):
            return agents.run_agent_host(
                work,
                prompt if mode in {"live", "cancel"} else "-short prompt",
                profile,
                work,
                cancel_event=cancel_event,
                cache_note=False,
                host_caches=False,
            )

    def wait_for_tool(work, future):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            assert not future.done(), "agent exited before live tool output"
            for log in work.glob("agent-pi-*.log"):
                if "$ lake build" in log.read_text(encoding="utf-8"):
                    return log
            time.sleep(0.02)
        raise AssertionError("live Pi transcript did not appear")

    for mode in (
        "live",
        "cancel",
        "error",
        "nonzero",
        "startup-error",
        "retry",
        "unknown-provider",
        "no-key",
        "length",
    ):
        (root / mode).mkdir()
    with (
        patch.dict(os.environ, env, clear=True),
        patch.object(fleet_capacity, "check_launch_admission"),
        patch.object(agents, "report_failure") as report,
    ):
        agents.pin_pi_installation()
        with ThreadPoolExecutor(max_workers=1) as pool:
            live = root / "live"
            future = pool.submit(run, "live")
            try:
                log = wait_for_tool(live, future)
                assert (live / "received-prompt").read_bytes() == prompt.encode()
            finally:
                (live / "continue").touch()
            assert future.result(timeout=8) == 0
            transcript = log.read_text(encoding="utf-8")
            assert "$ lake build\n" in transcript and "Built π." in transcript and "Finished." in transcript
            telemetry = json.loads((live / "agent-pi-telemetry.json").read_text())
            assert telemetry["usage"] == {"output_tokens": 7}
            assert agents.take_last_agent_run()["saw_work"]

            cancelled = root / "cancel"
            cancel = threading.Event()
            future = pool.submit(run, "cancel", cancel_event=cancel)
            try:
                wait_for_tool(cancelled, future)
            finally:
                cancel.set()
            assert future.result(timeout=8) not in (0, 99)
            try:
                os.kill(int((cancelled / "pid").read_text()), 0)
            except ProcessLookupError:
                pass
            else:
                raise AssertionError("cancelled Pi still exists")

        assert run("error") == 1  # Process itself returned zero.
        record = agents.take_last_agent_run()
        assert record["terminal_failure"] == "401 Unauthorized" and not record["saw_work"] and record["usage"] == {}
        assert "401 Unauthorized" in report.call_args.args[0]
        assert agents.take_last_agent_infra_failure() is None
        with contextlib.redirect_stdout(io.StringIO()) as stream:
            assert run("nonzero", stream=True) == 17
        assert "[error]\n401 Unauthorized" in stream.getvalue()
        assert "PI_CODING_AGENT_DIR" in stream.getvalue()
        assert run("startup-error") == 127
        startup_log = next((root / "startup-error").glob("agent-pi-*.log")).read_text()
        assert "node: No such file" in startup_log and ".local/share/pi-node/current/bin" in startup_log
        assert report.call_args.args[0].endswith("node: No such file or directory")
        with contextlib.redirect_stdout(io.StringIO()) as stream:
            assert run("unknown-provider", stream=True) == 1
        assert report.call_args.args[0].endswith('Error: Unknown provider "mock"')
        assert run("no-key") == 1
        assert report.call_args.args[0].endswith("No API key found for mock")
        assert "PI_CODING_AGENT_DIR" in next((root / "no-key").glob("agent-pi-*.log")).read_text()
        assert run("length") == 1
        assert "output token limit" in report.call_args.args[0]
        assert agents.take_last_agent_infra_failure() is None
        assert run("retry") == 0
        assert agents.take_last_agent_run()["terminal_failure"] is None
        # Pi skips automatic retries for some quota and bodyless errors. Exercise all six
        # provider formats and older Pi without depending on a retry event.
        (root / "no-retry").mkdir()
        for error, status in (
            ('429: {"error":"insufficient_quota"}', 429),
            ('429 {"error":"insufficient_quota"}', 429),
            ('Mock API error (429): {"error":"insufficient_quota"}', 429),
            ("Azure OpenAI API error (529):", 529),
            ("Mistral API error (529):", 529),
            ('{"error":{"code":429,"message":"insufficient_quota"}}', 429),
            ("529", 529),
            ("503 Service Unavailable", 503),
            ("408 Request Timeout", 408),
        ):
            with patch.dict(os.environ, {"PI_FINAL_ERROR": error}):
                assert run("no-retry") == 1
                assert agents.take_last_agent_infra_failure() == f"provider returned {status}", error
        repair_attempts(root, profile)


def repair_attempts(root, profile):
    """Run do_fix against a local Pi stub and check the repair budget after each launch."""
    head = "a" * 40
    cfg = SimpleNamespace(checkout=root, logdir=root, state=root / "state", wid="worker1")
    worker = SimpleNamespace(
        cfg=cfg,
        gh=SimpleNamespace(pr_view=lambda *args: None),
        counters=work_units.Counters(cfg),
        claims=SimpleNamespace(begin_branch_work=lambda *args: True),
    )
    candidate = SimpleNamespace(pr=1434, head=head)
    pr = SimpleNamespace(number=1434, head_owner="fork", head_repo="TauCeti", head_ref="branch")
    survey = SimpleNamespace(open_prs=[pr])
    opts = SimpleNamespace(agent_name="Pi", authoring_profile=profile)
    key = f"fix-1434-{head[:12]}"
    checkout = SimpleNamespace(returncode=0, stdout=head, stderr="")
    with (
        patch.dict(os.environ),
        patch.object(work_units, "_progress_snapshot", return_value=None),
        patch.object(work_units, "gh_run", return_value=checkout),
        patch.object(work_units, "owns_pr", return_value=False),
        patch.object(work_units, "prepare_checkout", return_value=True),
        patch.object(work_units, "roadmap_snapshot", return_value=None),
        patch("tauceti_worker.build_resources.MaintenanceStop") as stop,
        patch("tauceti_worker.live_use.rev", return_value=None),
        patch.object(work_units, "subprocess", SimpleNamespace(run=lambda *args, **kwargs: checkout)),
    ):
        stop.return_value.__enter__.return_value = SimpleNamespace(outcome=None, is_set=lambda: False)
        failures = (
            "503",
            "429",
            "connection",
            "unknown-provider",
            "no-key",
            "startup-error",
            "anthropic",
            "responses",
            "azure",
            "mistral",
            "google",
            "legacy",
            "transport",
        )
        for count, mode in enumerate(failures, 1):
            os.environ["PI_FIXTURE_MODE"] = mode
            try:
                work_units.do_fix(worker, survey, candidate, opts, False)
            except NoProgress:
                pass
            else:
                raise AssertionError(f"{mode} should back off")
            assert worker.counters.read(key) == 0, mode
            assert worker.counters.read("infra-fix-1434") == count, mode
        # A failed retry can end in a permanent refusal even when the first error was a 503.
        charged = ("after-work", "400", "401", "402", "404", "retry-400", "retry-401", "retry-403")
        for charge, mode in enumerate(charged, 1):
            os.environ["PI_FIXTURE_MODE"] = mode
            assert work_units.do_fix(worker, survey, candidate, opts, False) == 1, mode
            assert worker.counters.read(key) == charge, mode
        assert worker.counters.read("infra-fix-1434") == len(failures)
        worker.counters.write("infra-fix-1434", work_units.MAX_INFRA_REFUNDS)
        os.environ["PI_FIXTURE_MODE"] = "google"
        assert work_units.do_fix(worker, survey, candidate, opts, False) == 1
        assert worker.counters.read(key) == len(charged) + 1


if __name__ == "__main__":
    profiles()
    with tempfile.TemporaryDirectory() as tmp:
        launch_and_isolation(Path(tmp))
    loop_handoff()
    with tempfile.TemporaryDirectory() as tmp:
        supervised_pi(Path(tmp))
    print("Pi configuration, launch, loop, and subprocess checks passed")
