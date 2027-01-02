#!/usr/bin/env python3
"""M8: verify the host agent argv is byte-for-byte what round.sh's run_agent builds."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import io
import json
import os
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc

P = "DO THE WORK"
# Every host Claude round's Bash starts from the worker's startup file, which closes stdin.
CLAUDE_SETTINGS = ["--settings", json.dumps({"env": {"CLAUDE_ENV_FILE": str(tc.agents.AGENT_BASH_ENV)}})]
fails = 0


def check(name, argv, expect):
    global fails
    ok = argv == expect
    print(f"[{'OK ' if ok else 'XX '}] {name}: {argv}")
    if not ok:
        print(f"      expected: {expect}")
        fails += 1


a, env = tc.host_agent_argv(P, "codex")
check(
    "codex",
    a,
    [
        "codex",
        "exec",
        "--json",
        "--model",
        "gpt-6.2-sol",
        "-c",
        'model_reasoning_effort="high"',
        "-c",
        'model_reasoning_summary="detailed"',
        "-c",
        "show_raw_agent_reasoning=false",
        "-c",
        "background_terminal_max_timeout=3600000",
        "--sandbox",
        "danger-full-access",
        "--skip-git-repo-check",
        P,
    ],
)
assert "OPENAI_API_KEY" not in env, "codex env must drop OPENAI_API_KEY (bills the ChatGPT plan)"
print("[OK ] codex env drops OPENAI_API_KEY")

# A resumed turn (the queue's follow-ups) gets the same configuration, for a prompt in argv and on stdin.
for name, prompt in (("argv", P), ("stdin", "x" * (tc.agents.PROMPT_ARGV_LIMIT + 1))):
    with tempfile.TemporaryDirectory() as td, patch.object(tc.agents, "run_agent_proc", return_value=0) as run:
        tc.agents.run_agent_host(
            Path(td), prompt, "codex", Path(td) / "logs", resume="thread-1", cache_note=False, host_caches=False
        )
    check(
        f"codex resume, prompt in {name}",
        run.call_args.args[0],
        [
            "codex",
            "exec",
            "resume",
            "--json",
            "--model",
            "gpt-6.2-sol",
            "--dangerously-bypass-approvals-and-sandbox",
            "-c",
            'model_reasoning_effort="high"',
            "-c",
            'model_reasoning_summary="detailed"',
            "-c",
            "show_raw_agent_reasoning=false",
            "-c",
            "background_terminal_max_timeout=3600000",
            "thread-1",
            P if name == "argv" else "-",
        ],
    )

# The wait follows the smaller of the command limit and the remaining round time.
for command_limit, remaining, expected in ((3600, 7200, 3600000), (3600, 1800, 1800000), (900, 7200, 900000)):
    with (
        patch.dict(
            os.environ,
            {"TAUCETI_ROUND_DEADLINE": str(1700000000 + remaining), "TAUCETI_SHELL_LIMIT_SECONDS": str(command_limit)},
        ),
        patch.object(tc.agents.time, "time", return_value=1700000000.0),
    ):
        a, budget_env = tc.host_agent_argv(P, "codex")
        texts = []
        for helper in ("0", "1"):
            with patch.dict(os.environ, {"TAUCETI_VERIFY_HELPER": helper}):
                texts.append(tc.agents.local_verification("ordinary"))
        inner = tc.agent_inner_cmd("codex")
    check(
        f"codex wait with limit={command_limit}, remaining={remaining}",
        next((arg for arg in a if arg.startswith("background_terminal_max_timeout=")), None),
        f"background_terminal_max_timeout={expected}",
    )
    check("codex environment has the same budget", budget_env["BASH_MAX_TIMEOUT_MS"], str(expected))
    assert f"background_terminal_max_timeout={expected}" in inner, inner
    for text in texts:
        assert f'`write_stdin` with `chars=""` and `yield_time_ms={expected}`' in text, text
        assert f"call `wait` with that `cell_id` and `yield_time_ms={expected}`" in text, text


a, env = tc.host_agent_argv(P, "claude")
check(
    "claude",
    a,
    [
        "claude",
        "-p",
        P,
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        "claude-opus-5-6",
        "--effort",
        "high",
        "--dangerously-skip-permissions",
        *CLAUDE_SETTINGS,
    ],
)
assert "ANTHROPIC_API_KEY" not in env, "claude env must drop ANTHROPIC_API_KEY (bills the Max plan)"
print("[OK ] claude env drops ANTHROPIC_API_KEY")

a, env = tc.host_agent_argv(P, "deepseek")
check("deepseek", a, [tc.PI_RUN, "openrouter", tc.OPENROUTER_MODELS["deepseek"], "--prompt", P])

# A prompt longer than one argv string may be (Linux: MAX_ARG_STRLEN, 128 KiB) leaves argv for stdin:
# `claude -p` with no prompt argument and `codex exec ... -` both read the whole of stdin.
LONG = "x" * (tc.PROMPT_ARGV_LIMIT + 1)
a, _, stdin = tc.host_agent_launch(P, "claude")
check("claude short prompt stays in argv", (a[1:3], stdin), (["-p", P], None))
a, _, stdin = tc.host_agent_launch(LONG, "claude")
check(
    "claude long prompt on stdin",
    (a, stdin == LONG),
    (
        [
            "claude",
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--model",
            "claude-opus-5-6",
            "--effort",
            "high",
            "--dangerously-skip-permissions",
            *CLAUDE_SETTINGS,
        ],
        True,
    ),
)
a, _, stdin = tc.host_agent_launch(LONG, "codex")
check("codex long prompt on stdin", (a[-2:], stdin == LONG), (["--skip-git-repo-check", "-"], True))
a, _, stdin = tc.host_agent_launch(LONG, "agy")
check(
    "agy long prompt uses stream-json stdin",
    (
        "--input-format" in a and "-p" not in a,
        json.loads(stdin)["message"]["content"] == LONG if stdin else False,
    ),
    (True, True),
)
a, _, stdin = tc.host_agent_launch(LONG, "deepseek")
check("pi takes the prompt in argv only", (a[-1] == LONG, stdin), (True, None))

a, env = tc.host_agent_argv(P, "agy")
check(
    "agy",
    a,
    [
        "agy",
        "-p",
        P,
        "--output-format",
        "stream-json",
        "--model",
        "gemini-pro-orchestrator-neon",
        "--dangerously-skip-permissions",
    ],
)

a, env = tc.host_agent_argv(P, "kiro")
check(
    "kiro",
    a,
    [
        "kiro-cli",
        "chat",
        "--no-interactive",
        "--trust-all-tools",
        "--model",
        "gpt-5.6-sol",
        "--effort",
        "high",
        P,
    ],
)
check("kiro model is explicit (never Auto)", "auto" in [arg.lower() for arg in a], False)

# PATH must prepend HERE so the agent resolves git-safe-push / gh-safe-pr-create / claim.sh
assert env["PATH"].startswith(str(tc.HERE / "scripts") + ":"), "PATH must prepend the repo dir"
print("[OK ] PATH prepends repo dir for the safe-push/claim wrappers")

# Agent prompts are always passed in argv. In Bubble, an inherited terminal crosses SSH as a non-TTY
# stream; Codex then waits for more prompt text until EOF. Both output modes must close stdin.
from tauceti_worker import processes as process_module

saved_sweep = process_module.reap_round_group
process_module.reap_round_group = lambda pid: None
saved_popen = tc.agents.subprocess.Popen
saved_stream = os.environ.get("TAUCETI_STREAM")
saved_runtime_status = os.environ.get(tc.runtime_status.STATUS_ENV)
calls = []


class FakeProc:
    def __init__(self, output="", returncode=0):
        self.pid = 12345  # synthetic; group cleanup is mocked above
        self.stdin = self.stderr = None
        self.stdout = io.StringIO(output)
        self.returncode = returncode

    def wait(self):
        return self.returncode

    def poll(self):
        return self.returncode

    def kill(self):
        pass


tc.agents.subprocess.Popen = lambda *a, **k: calls.append(k) or FakeProc()
try:
    with tempfile.TemporaryDirectory() as td:
        os.environ["TAUCETI_STREAM"] = "1"
        tc.run_agent_proc(["agent"], env={}, logdir=Path(td), label="test", provider="deepseek")
        check("streamed agent stdin is closed", calls[-1].get("stdin"), tc.agents.subprocess.DEVNULL)
        os.environ.pop("TAUCETI_STREAM")
        tc.run_agent_proc(["agent"], env={}, logdir=Path(td), label="test", provider="deepseek")
        check("logged agent stdin is closed", calls[-1].get("stdin"), tc.agents.subprocess.DEVNULL)

        transcript_events = (
            "\n".join(
                [
                    "bubble bootstrap complete",
                    tc.json.dumps(
                        {
                            "type": "system",
                            "subtype": "init",
                            "session_id": "parity-session",
                            "model": "opus",
                        }
                    ),
                    tc.json.dumps(
                        {
                            "type": "assistant",
                            "session_id": "parity-session",
                            "parent_tool_use_id": None,
                            "message": {"content": [{"type": "text", "text": "working"}]},
                        }
                    ),
                    tc.json.dumps(
                        {
                            "type": "result",
                            "subtype": "success",
                            "session_id": "parity-session",
                            "is_error": False,
                            "num_turns": 1,
                            "result": "working",
                        }
                    ),
                ]
            )
            + "\n"
        )
        tc.agents.subprocess.Popen = lambda *_a, **_k: FakeProc(transcript_events)
        parity_dir = Path(td) / "parity"
        tc.run_agent_proc(["claude"], env={}, logdir=parity_dir, label="agent-claude", provider="claude")
        logged_transcript = next(parity_dir.glob("agent-claude-*.log")).read_text()
        run = tc.agents.take_last_agent_run()
        check(
            "the run record keeps the final message and the transcript file",
            (run["final_text"], run["last_message"], run["transcript"]),
            ("working", "working", str(next(parity_dir.glob("agent-claude-*.log")))),
        )
        os.environ["TAUCETI_STREAM"] = "1"
        streamed = io.StringIO()
        with redirect_stdout(streamed):
            tc.run_agent_proc(["claude"], env={}, logdir=parity_dir, label="agent-claude", provider="claude")
        os.environ.pop("TAUCETI_STREAM")
        check("a streamed run names no transcript file", tc.agents.take_last_agent_run().get("transcript"), None)
        check("logfile and --stream transcripts match", streamed.getvalue(), logged_transcript)
        check(
            "Bubble prelude survives normalization", logged_transcript.startswith("bubble bootstrap complete\n"), True
        )

        status_file = Path(td) / "status.json"
        os.environ[tc.runtime_status.STATUS_ENV] = str(status_file)

        def fail_with_diagnostic(*_args, **_kwargs):
            events = [
                {
                    "type": "system",
                    "subtype": "init",
                    "session_id": "failure-session",
                    "model": "opus",
                },
                *[
                    {
                        "type": "system",
                        "subtype": "api_retry",
                        "session_id": "failure-session",
                        "attempt": attempt,
                        "max_retries": 5,
                        "retry_delay_ms": 10,
                        "error_status": 529,
                        "error": "overloaded",
                    }
                    for attempt in range(1, 6)
                ],
                {
                    "type": "result",
                    "subtype": "error_during_execution",
                    "session_id": "failure-session",
                    "is_error": True,
                    "num_turns": 0,
                    "errors": ["Overloaded"],
                    "api_error_status": 529,
                },
            ]
            return FakeProc("\n".join(tc.json.dumps(item) for item in events) + "\n", returncode=1)

        tc.agents.subprocess.Popen = fail_with_diagnostic
        tc.run_agent_proc(["claude"], env={}, logdir=Path(td), label="agent-claude", provider="claude")
        failure = tc.runtime_status.read_json(status_file)
        check(
            "agent failure publishes its diagnostic",
            failure.get("failure_reason"),
            "claude agent exited with status 1: API Error: 529",
        )
        check("agent failure publishes its exit code", failure.get("failure_code"), 1)
        assert Path(failure["failure_log"]).name.startswith("agent-claude-")
        check(
            "structured retry envelope does not hide an infrastructure outage",
            tc.take_last_agent_infra_failure(),
            "provider returned 529",
        )

        def recovered_retry_then_transport_failure(*_args, **_kwargs):
            events = [
                {
                    "type": "system",
                    "subtype": "init",
                    "session_id": "recovered-retry",
                    "model": "opus",
                },
                {
                    "type": "system",
                    "subtype": "api_retry",
                    "session_id": "recovered-retry",
                    "attempt": 1,
                    "max_retries": 5,
                    "error_status": 529,
                    "error": "overloaded",
                },
            ]
            return FakeProc("\n".join(tc.json.dumps(item) for item in events) + "\n", returncode=1)

        tc.agents.subprocess.Popen = recovered_retry_then_transport_failure
        os.environ["TAUCETI_STREAM"] = "1"
        with redirect_stdout(io.StringIO()):
            tc.run_agent_proc(["claude"], env={}, logdir=Path(td), label="agent-claude", provider="claude")
        os.environ.pop("TAUCETI_STREAM")
        check("a recovered retry is not the terminal failure", tc.take_last_agent_infra_failure(), None)

        def worked_then_provider_failure(*_args, **_kwargs):
            events = [
                {"type": "system", "subtype": "init", "session_id": "worked", "model": "opus"},
                {
                    "type": "assistant",
                    "session_id": "worked",
                    "parent_tool_use_id": None,
                    "message": {"content": [{"type": "text", "text": "work began"}]},
                },
                {
                    "type": "result",
                    "subtype": "error_during_execution",
                    "session_id": "worked",
                    "is_error": True,
                    "api_error_status": 529,
                    "errors": ["Overloaded"],
                },
            ]
            return FakeProc("\n".join(tc.json.dumps(item) for item in events) + "\n", returncode=1)

        tc.agents.subprocess.Popen = worked_then_provider_failure
        tc.run_agent_proc(["claude"], env={}, logdir=Path(td), label="agent-claude", provider="claude")
        check("structured work prevents a false attempt refund", tc.take_last_agent_infra_failure(), None)

        fixture = REPO / "tests/fixtures/claude_credit_refusal_2_1_316.jsonl"
        native_credit = [tc.json.loads(line) for line in fixture.read_text().splitlines()]

        def credit_process(events):
            return lambda *_args, **_kwargs: FakeProc(
                "\n".join(tc.json.dumps(item) for item in events) + "\n", returncode=1
            )

        for streaming in (False, True):
            tc.agents.subprocess.Popen = credit_process(native_credit)
            if streaming:
                os.environ["TAUCETI_STREAM"] = "1"
            with redirect_stdout(io.StringIO()):
                rc = tc.run_agent_proc(["claude"], env={}, logdir=Path(td), label="agent-claude", provider="claude")
            os.environ.pop("TAUCETI_STREAM", None)
            check(f"credit refusal exits failed (stream={streaming})", rc, 1)
            check(
                f"native zero-token credit refusal is infrastructure (stream={streaming})",
                tc.take_last_agent_infra_failure(),
                "provider credit balance exhausted",
            )

        credit_variants = []
        for name in (
            "missing synthetic flag",
            "real model",
            "paid tokens",
            "unknown usage",
            "synthetic message paid tokens",
            "synthetic message unknown usage",
            "ordinary 400",
        ):
            events = tc.json.loads(tc.json.dumps(native_credit))
            if name == "missing synthetic flag":
                events[0].pop("is_api_error_message")
            elif name == "real model":
                events[0]["message"]["model"] = "claude-opus-5-5"
            elif name == "paid tokens":
                events[-1]["usage"]["input_tokens"] = 1
            elif name == "unknown usage":
                events[-1].pop("usage")
            elif name == "synthetic message paid tokens":
                events[0]["message"]["usage"]["input_tokens"] = 1
            elif name == "synthetic message unknown usage":
                events[0]["message"].pop("usage")
            else:
                events[0]["message"]["content"][0]["text"] = "Bad Request"
                events[-1]["result"] = "Bad Request"
            credit_variants.append((name, events))
        for kind in ("text", "tool_use"):
            block = {"type": "text", "text": "work began"} if kind == "text" else {"type": "tool_use", "name": "Read"}
            credit_variants.append(
                (f"earlier {kind}", [{"type": "assistant", "message": {"content": [block]}}, *native_credit])
            )
        for name, events in credit_variants:
            tc.agents.subprocess.Popen = credit_process(events)
            with redirect_stdout(io.StringIO()):
                tc.run_agent_proc(["claude"], env={}, logdir=Path(td), label="agent-claude", provider="claude")
            check(f"credit refund rejected: {name}", tc.take_last_agent_infra_failure(), None)
finally:
    process_module.reap_round_group = saved_sweep
    tc.agents.subprocess.Popen = saved_popen
    if saved_stream is None:
        os.environ.pop("TAUCETI_STREAM", None)
    else:
        os.environ["TAUCETI_STREAM"] = saved_stream
    if saved_runtime_status is None:
        os.environ.pop(tc.runtime_status.STATUS_ENV, None)
    else:
        os.environ[tc.runtime_status.STATUS_ENV] = saved_runtime_status

# Host configuration must not change worker authoring. Both backends consume the
# committed/provider-specific profile instead.
saved_host_home = tc.agents._host_home
saved_model = os.environ.pop("TAUCETI_CODEX_MODEL", None)
try:
    with tempfile.TemporaryDirectory() as td:
        host_home = Path(td)
        (host_home / ".codex").mkdir()
        (host_home / ".codex" / "config.toml").write_text('model = "gpt-5.6-luna"\n')
        tc.agents._host_home = lambda: host_home
        check("Codex default ignores host model selection", tc.agents._codex_model(), "gpt-6.2-sol")
        (host_home / ".codex" / "config.toml").write_text("not valid [")
        check("invalid host model config is irrelevant", tc.agents._codex_model(), "gpt-6.2-sol")
        os.environ["TAUCETI_CODEX_MODEL"] = "operator-model"
        check("bubble Codex model operator override", tc.agents._codex_model(), "operator-model")
finally:
    tc.agents._host_home = saved_host_home
    if saved_model is None:
        os.environ.pop("TAUCETI_CODEX_MODEL", None)
    else:
        os.environ["TAUCETI_CODEX_MODEL"] = saved_model

# $TAUCETI_CLAUDE_CMD wraps/replaces the host claude executable; the standard flags are still appended,
# and an empty / whitespace-only value falls back to bare `claude` rather than a broken argv.
_saved = tc.agents.CLAUDE_CMD
tc.agents.CLAUDE_CMD = "my-wrapper --flag claude"
a, _ = tc.host_agent_argv(P, "claude")
check(
    "claude override",
    a,
    [
        "my-wrapper",
        "--flag",
        "claude",
        "-p",
        P,
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        "claude-opus-5-6",
        "--effort",
        "high",
        "--dangerously-skip-permissions",
        *CLAUDE_SETTINGS,
    ],
)
tc.agents.CLAUDE_CMD = "   "
a, _ = tc.host_agent_argv(P, "claude")
check(
    "claude override blank falls back",
    a,
    [
        "claude",
        "-p",
        P,
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        "claude-opus-5-6",
        "--effort",
        "high",
        "--dangerously-skip-permissions",
        *CLAUDE_SETTINGS,
    ],
)
tc.agents.CLAUDE_CMD = _saved
check(
    "Bubble Codex inner command",
    tc.agent_inner_cmd("codex"),
    "env OPENAI_API_KEY= ANTHROPIC_API_KEY= codex exec --json --model gpt-6.2-sol "
    "-c 'model_reasoning_effort=\"high\"' -c 'model_reasoning_summary=\"detailed\"' "
    "-c show_raw_agent_reasoning=false -c background_terminal_max_timeout=3600000 "
    "--sandbox danger-full-access --skip-git-repo-check "
    '"$(cat /opt/round/prompt.txt)"',
)
check(
    "Bubble Claude inner command",
    tc.agent_inner_cmd("claude"),
    'env ANTHROPIC_API_KEY= OPENAI_API_KEY= CLAUDECODE= claude -p "$(cat /opt/round/prompt.txt)" '
    "--output-format stream-json --verbose --model claude-opus-5-6 --effort high "
    "--dangerously-skip-permissions",
)

print(f"\n{'PASS' if not fails else 'FAIL'}: {fails} mismatch(es)")
sys.exit(1 if fails else 0)
