#!/usr/bin/env python3
"""Offline configuration, loop handoff, and launch checks for generic Pi."""

import _isolated_state

# isort: split
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tauceti_worker import agents, cli, loop, work_units
from tauceti_worker.config import Die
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
            assert agents.host_agent_argv("-prompt", profile)[0] == [*expected, "--", "-prompt"]
            assert work_units._host_agent_binary("roadmap", "pi") == "pi"  # no provider/model lookup
            assert shutil.which("node") is None
            if config:
                os.environ["PI_CODING_AGENT_DIR"] = config
            agents.pin_pi_installation()
            agents.isolate_home("pi-test")
            agents.pin_pi_installation()  # isolated loop child
            argv, launch_env, stdin = agents.host_agent_launch("prompt", profile)
            assert argv == [str(pi), *expected[1:], "--", "prompt"]
            assert work_units._host_agent_binary("roadmap", "pi") == str(pi)
            assert stdin is None
            assert launch_env["PATH"].split(os.pathsep).count(str(pi.parent)) == 1
            assert launch_env["PATH"].split(os.pathsep).count(str(node_bin)) == 1
            result = subprocess.run(argv, env=launch_env, capture_output=True, text=True, check=True, timeout=10)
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


if __name__ == "__main__":
    profiles()
    with tempfile.TemporaryDirectory() as tmp:
        launch_and_isolation(Path(tmp))
    loop_handoff()
    print("Pi configuration, launch, and loop checks passed")
