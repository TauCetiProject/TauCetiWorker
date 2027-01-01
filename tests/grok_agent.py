#!/usr/bin/env python3
"""Host-mode Grok Build CLI (--agent grok): profile, env/auth isolation, launch, transcript, preflight."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import io
import json
import os
import stat
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc
from tauceti_worker import agents, cli, loop, shared_mathlib, work_units
from tauceti_worker.transcript import AgentTranscriptRenderer

fails = 0


def check(name, got, want=True):
    global fails
    ok = got == want
    print(f"[{'OK ' if ok else 'XX '}] {name}: got={got!r} want={want!r}")
    fails += not ok


# 1. Profile resolution and validation
with patch.dict(os.environ, {}, clear=False):
    for k in ("TAUCETI_AUTHORING_GROK_MODEL", "TAUCETI_AUTHORING_GROK_EFFORT", "TAUCETI_GROK_CMD"):
        os.environ.pop(k, None)
    prof = tc.resolve_authoring_profile("grok")
    check("default grok profile", (prof.provider, prof.model, prof.effort), ("grok", "grok-4.7", "high"))

    override = tc.resolve_authoring_profile("grok", cli_model="grok-4.8", cli_effort="medium")
    check("grok CLI override", (override.model, override.effort), ("grok-4.8", "medium"))

    try:
        tc.resolve_authoring_profile("grok", cli_model="x-ai/grok-4.7")
        check("grok rejects OpenRouter slash id", False)
    except tc.Die as exc:
        check("grok rejects OpenRouter slash id", "OpenRouter" in str(exc))

# 2. Launch argv, env sanitization, and TAUCETI_GROK_CMD
with patch.dict(
    os.environ,
    {
        "ANTHROPIC_API_KEY": "sk-ant-leak",
        "OPENAI_API_KEY": "sk-openai-leak",
        "OPENROUTER_API_KEY": "leak",
        "OPENROUTER_MANAGEMENT_KEY": "leak",
        "KIRO_API_KEY": "leak",
        "XAI_API_KEY": "xai-key-ok",
        "TAUCETI_GROK_HOME": "/tmp/iso-grok",
    },
    clear=False,
):
    os.environ.pop("TAUCETI_GROK_CMD", None)
    argv, env = tc.host_agent_argv("DO WORK", "grok")
    check(
        "grok host argv",
        argv,
        [
            "grok",
            "-p",
            "DO WORK",
            "-m",
            "grok-4.7",
            "--output-format",
            "streaming-json",
            "--permission-mode",
            "bypassPermissions",
            "--sandbox",
            "off",
            "--no-memory",
            "--verbatim",
            "--reasoning-effort",
            "high",
        ],
    )
    check("grok env strips other providers' keys", [k for k, v in env.items() if "leak" in v], [])
    check("grok env preserves XAI_API_KEY when no auth.json", env.get("XAI_API_KEY"), "xai-key-ok")
    check("grok env sets GROK_HOME from TAUCETI_GROK_HOME", env.get("GROK_HOME"), "/tmp/iso-grok")
    check("grok env names the built-in no-sandbox profile", env.get("GROK_SANDBOX"), "off")
    check("grok env disables telemetry", env.get("GROK_TELEMETRY_ENABLED"), "0")
    check("grok env disables Claude compat loaders", env.get("GROK_CLAUDE_HOOKS_ENABLED"), "false")

    with tempfile.TemporaryDirectory() as td_auth:
        (Path(td_auth) / "auth.json").write_text('{"token":"sub"}')
        with patch.dict(os.environ, {"TAUCETI_GROK_HOME": td_auth, "XAI_API_KEY": "xai-stray"}, clear=False):
            os.environ.pop("TAUCETI_GROK_BILLING", None)
            _, sub_env = tc.host_agent_argv("DO WORK", "grok")
            check("grok env strips stray XAI_API_KEY when auth.json exists", "XAI_API_KEY" not in sub_env)
        with patch.dict(
            os.environ,
            {"TAUCETI_GROK_HOME": td_auth, "XAI_API_KEY": "xai-explicit", "TAUCETI_GROK_BILLING": "api"},
            clear=False,
        ):
            _, api_env = tc.host_agent_argv("DO WORK", "grok")
            check("TAUCETI_GROK_BILLING=api preserves XAI_API_KEY", api_env.get("XAI_API_KEY"), "xai-explicit")
            api_home = Path(api_env["GROK_HOME"])
            check("TAUCETI_GROK_BILLING=api hides the login", (api_home / "auth.json").exists(), False)
            check("the API home is private", stat.S_IMODE(api_home.stat().st_mode), 0o700)

    with patch.dict(os.environ, {"TAUCETI_GROK_CMD": "/custom/bin/grok --debug"}):
        custom_argv, _ = tc.host_agent_argv("DO WORK", "grok")
        check("TAUCETI_GROK_CMD overrides executable", custom_argv[:3], ["/custom/bin/grok", "--debug", "-p"])

# 3. Host binary preflight helper and unpaced loop selection
with (
    tempfile.TemporaryDirectory() as td,
    patch.dict(os.environ, {"HOME": td, "TAUCETI_GROK_HOME": td, "XAI_API_KEY": "xai-key"}),
):
    check("_host_agent_binary for grok fix", work_units._host_agent_binary("fix", "grok"), "grok")
check("_host_agent_binary for grok review", work_units._host_agent_binary("review", "grok"), "grok")
check(
    "grok is unpaced in resolve_work_model",
    loop.resolve_work_model(SimpleNamespace(), "grok", dry=False, ignore_quota=False),
    "grok",
)

# 4. Isolated HOME seeds only auth.json (0600), not personal config.toml
with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    real_home = root / "real"
    (real_home / ".grok").mkdir(parents=True)
    (real_home / ".grok" / "auth.json").write_text('{"token":"grok-secret"}')
    (real_home / ".grok" / "config.toml").write_text("personal = true\n")
    iso_root = root / "iso"
    with (
        patch.object(agents, "_worker_iso_home", return_value=iso_root),
        patch.dict(os.environ, {"HOME": str(real_home)}, clear=False),
    ):
        for k in ("TAUCETI_DATA_HOME", "TAUCETI_GROK_HOME", "GROK_HOME"):
            os.environ.pop(k, None)
        agents.isolate_home("w-grok-test")
        iso_auth = iso_root / ".grok" / "auth.json"
        check("isolate_home copies grok auth.json", iso_auth.is_file())
        check("iso grok auth.json mode is 0600", stat.S_IMODE(iso_auth.stat().st_mode), 0o600)
        check("isolate_home does not copy personal grok config.toml", not (iso_root / ".grok" / "config.toml").exists())
        check("isolate_home exports GROK_HOME", os.environ.get("GROK_HOME"), str(iso_root / ".grok"))


# A login that is there but cannot be copied stops Grok rounds, and only those, unless API billing was asked for.
def isolated_launch(login, provider="grok", billing=None):
    """(the launch env or the Die message, whether the worker has an auth.json, the source login's path)"""

    def failing_copy(src, dst, **_kwargs):
        if not Path(src).exists():
            raise FileNotFoundError(2, "No such file or directory", str(src))
        Path(dst).write_text("{partial")
        raise PermissionError(13, "Permission denied", str(src))

    with tempfile.TemporaryDirectory() as td:
        real, iso = Path(td) / "real", Path(td) / "iso"
        (real / ".grok").mkdir(parents=True)
        if login:
            (real / ".grok" / "auth.json").write_text('{"token":"grok-secret"}')
        with (
            patch.object(agents, "_worker_iso_home", return_value=iso),
            patch.object(agents.shutil, "copyfile", failing_copy),
            patch.dict(os.environ, {"HOME": str(real), "XAI_API_KEY": "xai-key"}, clear=False),
        ):
            for k in ("TAUCETI_DATA_HOME", "TAUCETI_GROK_HOME", "GROK_HOME", "TAUCETI_GROK_BILLING"):
                os.environ.pop(k, None)
            if billing:
                os.environ["TAUCETI_GROK_BILLING"] = billing
            agents.isolate_home("w-grok-test")
            agents.isolate_home("w-grok-test")  # as a round child of the loop does
            try:
                result = tc.host_agent_argv("DO WORK", provider)[1]
            except tc.Die as exc:
                result = str(exc)
            return result, (iso / ".grok" / "auth.json").exists(), str(real / ".grok" / "auth.json")


got, copied, source = isolated_launch(login=True)
check("an uncopyable grok login stops the launch", isinstance(got, str))
check("the error names the file and the API choice", source in got and "TAUCETI_GROK_BILLING=api" in got)
check("the error prints neither the login nor the key", "grok-secret" in got or "xai-key" in got, False)
check("a partial copy of the login is removed", copied, False)
got, _, _ = isolated_launch(login=False)
check("a worker with only an API key uses it", got["XAI_API_KEY"], "xai-key")
got, _, _ = isolated_launch(login=True, billing="api")
check("TAUCETI_GROK_BILLING=api uses the key despite an uncopyable login", got["XAI_API_KEY"], "xai-key")
got, _, _ = isolated_launch(login=True, provider="claude")
check("an uncopyable grok login does not stop another agent", isinstance(got, dict))

# The child uses the one selected credential whatever GROK_* the operator exported, isolated or not, and in a
# loop child, which runs isolate_home again.
with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    (root / "real" / ".grok").mkdir(parents=True)
    (root / "real" / ".grok" / "auth.json").write_text('{"token":"home"}')
    external = root / "external.json"
    external.write_text('{"token":"external"}')
    stray = {
        name: f"stray-{name}"
        for name in (
            *("GROK_AUTH", "GROK_AUTH_PROVIDER_COMMAND", "GROK_CODE_XAI_API_KEY", "GROK_DEPLOYMENT_KEY"),
            *("GROK_CONFIG", "GROK_CONFIG_PATH", "GROK_DEFAULT_MODEL", "GROK_AGENT", "GROK_LEADER_SOCKET"),
        )
    }
    gateway = {"GROK_CLI_CHAT_PROXY_BASE_URL": "https://gateway.example/v1", "GROK_OIDC_ISSUER": "https://idp.example"}
    operator = {"HOME": str(root / "real"), "XAI_API_KEY": "xai-key", "GROK_AUTH_PATH": str(external)}
    for isolated in (False, True):
        for billing in ("", "api"):
            iso = root / f"iso-{billing}"
            with (
                patch.object(agents, "_worker_iso_home", return_value=iso),
                patch.dict(os.environ, {**operator, **stray, **gateway, "TAUCETI_GROK_BILLING": billing}),
            ):
                for k in ("TAUCETI_DATA_HOME", "TAUCETI_GROK_HOME", "GROK_HOME"):
                    os.environ.pop(k, None)
                if isolated:
                    agents.isolate_home("w-grok-test")
                    agents.isolate_home("w-grok-test")
                _, env = tc.host_agent_argv("DO WORK", "grok")
            case = f"isolated={isolated} billing={billing or 'login'}"
            login = Path(env.get("GROK_AUTH_PATH") or Path(env["GROK_HOME"]) / "auth.json")  # as grok resolves it
            if billing:
                check(f"{case}: the key and no login", (env.get("XAI_API_KEY"), login.exists()), ("xai-key", False))
            else:
                check(f"{case}: no key", "XAI_API_KEY" in env, False)
                check(f"{case}: the login of GROK_AUTH_PATH", login.read_text(), '{"token":"external"}')
                check(f"{case}: a worker's own copy", login == iso / ".grok" / "auth.json", isolated)
            check(f"{case}: stray GROK_* dropped", [k for k in stray if k in env], [])
            check(f"{case}: gateway kept", {k: env.get(k) for k in gateway}, gateway)

    # A login that only $GROK_AUTH holds is not replaced by the key.
    lone = {"HOME": str(root), "XAI_API_KEY": "xai-key", "GROK_AUTH": '{"key":"grok-secret"}'}
    try:
        agents.grok_process_env(lone)
        check("a login in $GROK_AUTH alone stops the launch", False)
    except tc.Die as exc:
        check("a login in $GROK_AUTH alone stops the launch", "$GROK_AUTH" in str(exc) and "secret" not in str(exc))

# Which credential a round uses, or why it stops: the login's file name, "key", or part of the error.
SESSION, ONLY_KEY = '{"https://auth.x.ai::client": {"key": "s"}}', '{"xai::api_key": {"key": "k"}}'
KEY = {"XAI_API_KEY": "xai-key"}
with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"HOME": td}):
    home = Path(td)
    for name, text in (
        ("login", SESSION),
        ("empty", ""),
        ("cleared", "{}"),
        ("only-key", ONLY_KEY),
        ("torn", '{"a'),
        ("list", '["x"]'),
    ):
        (home / name).mkdir()
        (home / name / "auth.json").write_text(text)
    for label, env, want in (
        ("~ in TAUCETI_GROK_HOME", {**KEY, "TAUCETI_GROK_HOME": "~/login"}, "login"),
        ("~ in GROK_HOME", {**KEY, "GROK_HOME": " ~/login "}, "login"),
        ("~ in GROK_AUTH_PATH", {**KEY, "GROK_AUTH_PATH": "~/login/auth.json"}, "login"),
        (
            "blank paths are unset",
            {**KEY, "TAUCETI_GROK_HOME": " ", "GROK_AUTH_PATH": " ", "GROK_HOME": "~/login"},
            "login",
        ),
        ("an empty login file", {**KEY, "GROK_HOME": "~/empty"}, "key"),
        ("a cleared login file", {**KEY, "GROK_HOME": "~/cleared"}, "key"),
        ("only an API key in the login file", {**KEY, "GROK_HOME": "~/only-key"}, "key"),
        ("a torn login file", {**KEY, "GROK_HOME": "~/torn"}, "not a JSON object"),
        ("a login file with a list", {**KEY, "GROK_HOME": "~/list"}, "not a JSON object"),
        ("no login and no key", {}, "no Grok login"),
        ("no login and a blank key", {"XAI_API_KEY": " "}, "no Grok login"),
        ("only the legacy key name", {"GROK_CODE_XAI_API_KEY": "xai-key"}, "do not read $GROK_CODE_XAI_API_KEY"),
        ("API billing without a key", {"TAUCETI_GROK_BILLING": "api"}, "$XAI_API_KEY is not set"),
        ("a mistyped billing choice", {**KEY, "TAUCETI_GROK_BILLING": "API"}, "must be `api`"),
        (
            "a key that Grok may not use",
            {**KEY, "GROK_DISABLE_API_KEY_AUTH": "1"},
            "$GROK_DISABLE_API_KEY_AUTH forbids",
        ),
        ("a key beside a team pin", {**KEY, "GROK_FORCE_LOGIN_TEAM_ID": "t"}, "$GROK_FORCE_LOGIN_TEAM_ID forbids"),
        ("the restriction spelled as off", {**KEY, "GROK_DISABLE_API_KEY_AUTH": "false"}, "key"),
    ):
        try:
            child = agents.grok_process_env({"HOME": td, **env})
            got = "key" if "XAI_API_KEY" in child else Path(child.get("GROK_AUTH_PATH", "neither")).parent.name
            # A selected login is the only credential: Grok must not fall back to a stored or configured key.
            check(f"{label}: Grok's API-key switch", child.get("GROK_DISABLE_API_KEY_AUTH") == "1", got == "login")
        except tc.Die as exc:
            got = want if want in str(exc) and "xai-key" not in str(exc) else str(exc)
        check(f"credential with {label}", got, want)

# A reused worker keeps its first login, says so, and does not mistake a stored API key for a login.
with tempfile.TemporaryDirectory() as td:
    root, logged = Path(td), []
    for name, text in (("key", ONLY_KEY), ("a", SESSION), ("b", SESSION.replace('"s"', '"other"'))):
        (root / name).mkdir()
        (root / name / "auth.json").write_text(text)
    copy = root / "iso" / ".grok" / "auth.json"
    for name, want in (("key", None), ("a", SESSION), ("a", SESSION), ("b", SESSION)):
        logged.clear()
        with (
            patch.object(agents, "_worker_iso_home", return_value=root / "iso"),
            patch.object(agents, "log", logged.append),
            patch.dict(os.environ, {"HOME": td, "GROK_HOME": str(root / name)}),
        ):
            for k in ("TAUCETI_DATA_HOME", "TAUCETI_GROK_HOME", "GROK_AUTH_PATH"):
                os.environ.pop(k, None)
            agents.isolate_home("w-grok-test")
        check(f"the worker's login after a start with {name}", copy.read_text() if copy.exists() else None, want)
        check(f"a warning after a start with {name}", any("keeps the Grok login" in m for m in logged), name == "b")

# Doctor and preflight agree with the launch. A directory in the login's place is unreadable even to root.
with tempfile.TemporaryDirectory() as td:
    auth = Path(td) / "auth.json"
    auth.mkdir()
    with patch.dict(os.environ, {"TAUCETI_GROK_HOME": td, "XAI_API_KEY": "xai-key"}, clear=False):
        os.environ.pop("TAUCETI_GROK_BILLING", None)

        def grok_row():
            out = io.StringIO()
            failed = SimpleNamespace(returncode=1)
            with (
                patch.object(cli, "_have", return_value=False),
                patch.object(cli.subprocess, "run", return_value=failed),
                patch.object(shared_mathlib, "pool_capability", return_value=(False, "")),
                patch.object(cli, "_agy_keyring_lookup", return_value=None),
                redirect_stdout(out),
            ):
                cli.cmd_host_doctor(SimpleNamespace(worker_id="w-grok-test"))
            return next(line for line in out.getvalue().splitlines() if "grok auth" in line)

        row = grok_row()
        check(
            "doctor reports an unreadable grok login", "MISSING" in row and f"cannot read the Grok login {auth}" in row
        )
        with (
            patch.object(cli, "_have", return_value=True),
            patch.object(cli, "workflow_scope_missing", return_value=False),
        ):
            try:
                cli.preflight(
                    SimpleNamespace(wid="w-grok-test"),
                    tc.RoundOpts(only=["fix"], agent="grok", work_model="grok", sandbox_host=True, dry_run=False),
                )
                check("preflight stops on an unreadable grok login", False)
            except tc.Die as exc:
                check("preflight stops on an unreadable grok login", f"cannot read the Grok login {auth}" in str(exc))
        auth.rmdir()
        with patch.dict(os.environ, {"XAI_API_KEY": ""}):
            row = grok_row()
            check("doctor reports a missing grok credential", "MISSING" in row and "$XAI_API_KEY is not set" in row)
        row = grok_row()
        check("doctor reports the key when there is no grok login", "ok" in row and "$XAI_API_KEY" in row)
        external = Path(td) / "external.json"
        external.write_text(SESSION)
        with patch.dict(os.environ, {"TAUCETI_GROK_HOME": "", "GROK_AUTH_PATH": str(external)}):
            check("doctor reports the login of GROK_AUTH_PATH", str(external) in grok_row())
            os.environ["TAUCETI_GROK_BILLING"] = "api"
            check("doctor reports the key under API billing", "$XAI_API_KEY" in grok_row())

# 5. Oversized prompt uses --prompt-file and cleans up
with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    logdir = root / "logs"
    captured: dict = {}

    def fake_run_agent_proc(argv, **kwargs):
        captured["argv"] = list(argv)
        idx = argv.index("--prompt-file")
        pfile = Path(argv[idx + 1])
        captured["exists_during_run"] = pfile.is_file()
        captured["content_len"] = len(pfile.read_text(encoding="utf-8"))
        captured["pfile"] = pfile
        return 0

    long_prompt = "x" * (tc.PROMPT_ARGV_LIMIT + 100)
    os.environ.update(TAUCETI_GROK_HOME=td, XAI_API_KEY="xai-key")  # for the launches below
    with patch.object(agents, "run_agent_proc", side_effect=fake_run_agent_proc):
        rc = agents.run_agent_host(root, long_prompt, "grok", logdir, cache_note=False, host_caches=False)
    check("oversized grok prompt exits 0", rc, 0)
    check(
        "oversized grok prompt uses --prompt-file",
        "--prompt-file" in captured["argv"] and "-p" not in captured["argv"],
    )
    check("prompt file existed during run", captured["exists_during_run"], True)
    check("prompt file carried full prompt", captured["content_len"], len(long_prompt))
    check("prompt file is cleaned up after run", not captured["pfile"].exists())

    class CacheFails:
        def __enter__(self):
            raise tc.NoProgress("cache wait")

        def __exit__(self, *exc):
            return False

    with patch.object(agents, "host_build_cache_context", return_value=CacheFails()):
        try:
            agents.run_agent_host(root, long_prompt, "grok", logdir, cache_note=False)
            check("cache wait propagates", False)
        except tc.NoProgress:
            check("a cache wait leaves no prompt file", list(logdir.glob("grok-prompt-*")), [])

# 6. Streaming-JSON transcript rendering
r = AgentTranscriptRenderer("grok")
stream = [
    json.dumps({"type": "available_commands", "tools": ["read_file", "run_terminal_cmd"]}),
    json.dumps({"type": "thought", "data": "checking "}),
    json.dumps({"type": "thought", "data": "the build"}),
    json.dumps({"type": "tool_call", "toolName": "read_file", "toolCallId": "c1", "rawInput": {"path": "README.md"}}),
    json.dumps({"type": "tool_call_update", "toolCallId": "c1", "status": "in_progress"}),
    json.dumps({"type": "tool_call_update", "toolCallId": "c1", "status": "completed"}),
    json.dumps({"type": "text", "data": "Fixed "}),
    json.dumps({"type": "text", "data": "the proof."}),
    json.dumps({"type": "usage", "usage": {"input_tokens": 100, "output_tokens": 25, "cache_read_input_tokens": 50}}),
    json.dumps(
        {
            "type": "end",
            "stopReason": "end_turn",
            "sessionId": "sess-grok-1",
            "usage": {
                "input_tokens": 120,
                "output_tokens": 30,
                "cache_read_input_tokens": 60,
                "reasoning_tokens": 14,
            },
        }
    ),
]
rendered = "".join(r.render_line(line + "\n") for line in stream)
check("grok renderer activates", r.active, True)
check("grok renderer marks saw_work", r.saw_work, True)
check("grok renderer captures final_text", r.final_text, "Fixed the proof.")
check("grok renderer coalesces streamed thought chunks", rendered.count("[thinking]"), 1)
check("grok renderer coalesces streamed assistant chunks", rendered.count("[assistant]"), 1)
check("grok renderer preserves joined thought text", "checking the build" in rendered, True)
check(
    "grok renderer records usage",
    r.usage,
    {"input_tokens": 120, "output_tokens": 30, "cache_read_input_tokens": 60, "reasoning_output_tokens": 14},
)
check(
    "grok renderer formats tool call and terminal result without in_progress noise",
    "tool read_file" in rendered and "tool result read_file (completed)" in rendered and "in_progress" not in rendered,
)
check("grok renderer has no terminal error on end_turn", r.terminal_failure_text, None)

r_err = AgentTranscriptRenderer("grok")
r_err.render_line(json.dumps({"type": "error", "message": "model not found"}) + "\n")
check("grok renderer captures error event", r_err.terminal_failure_text, "model not found")

r_ws = AgentTranscriptRenderer("grok")
r_ws.render_line(json.dumps({"type": "text", "data": "\n"}) + "\n")
check("a whitespace-only chunk is not work", (r_ws.saw_work, r_ws.final_text), (False, None))

# Messages of grok 1.0.116 against a local server that answered with the status, or did not listen.
for label, message, want in (
    (
        "503",
        'Internal error: {\n  "message": "API error (status 503 Service Unavailable): x",\n  "http_status": 503\n}',
        "provider returned 503",
    ),
    (
        "404",
        'Internal error: {\n  "message": "API error (status 404 Not Found): x",\n  "http_status": 404\n}',
        None,
    ),
    (
        "refused connection",
        'Internal error: "reqwest error stream: error sending request for url (http://127.0.0.1:1/v1/chat/completions)"',
        "could not reach the provider",
    ),
    # The rest are the fixed texts in Grok's source (sampling/error.rs).
    ("overload", "Model is temporarily overloaded. Try again in a moment.", "provider rate limited or overloaded"),
    (
        "429 on a plan",
        "You\u2019ve hit the rate limit for your plan. Upgrade your account or try again later.",
        "provider rate limited or overloaded",
    ),
    (
        "429 on a team key",
        "You\u2019ve hit your team\u2019s API rate limit. Ask a team admin to purchase more credits for higher...",
        "provider rate limited or overloaded",
    ),
    (
        "used-up free allowance",
        "You\u2019ve reached your free Grok Build usage limit for now. Get SuperGrok for much higher limits...",
        "provider rate limited or overloaded",
    ),
    ("missing login", "Not signed in. To authenticate without a browser, run:\n  grok login --device-code", None),
):
    r_msg = AgentTranscriptRenderer("grok")
    r_msg.render_line(json.dumps({"type": "error", "message": message}) + "\n")
    check(f"grok {label} is classified", agents.classify_agent_failure(r_msg.terminal_failure_text), want)

r_hook = AgentTranscriptRenderer("grok")
r_hook.render_line(json.dumps({"type": "end", "stopReason": "hook_stopped", "error": "blocked by policy"}) + "\n")
check(
    "grok renderer reports a non-end_turn stop with its error",
    r_hook.terminal_failure_text,
    "grok stopped with stopReason 'hook_stopped': blocked by policy",
)


# The same events through run_agent_proc, from a real subprocess that prints them and exits with a status.
def run_events(events, status):
    return run_output("\n".join(json.dumps(e) for e in events) + "\n", status)[:3]


def run_output(output, status):
    child = f"import sys; sys.stdout.write({output!r}); sys.exit({status})"
    with tempfile.TemporaryDirectory() as td:
        rc = agents.run_agent_proc(
            [sys.executable, "-c", child], env=dict(os.environ), logdir=Path(td), label="agent-grok", provider="grok"
        )
        shown = "".join(p.read_text() for p in Path(td).glob("*.log"))
    return rc, agents.take_last_agent_run(), agents.take_last_agent_infra_failure(), shown


TEXT = {"type": "text", "data": "pushed the fix"}
for stop, status, want in (
    ("end_turn", 0, 0),
    ("cancelled", 0, 1),
    ("refusal", 0, 1),
    ("max_tokens", 0, 1),
    ("cancelled", 143, 143),  # grok's own nonzero status is kept
):
    rc, run, _ = run_events([TEXT, {"type": "end", "stopReason": stop}], status)
    check(f"grok stopReason {stop} with exit {status}: returned and recorded status", (rc, run["rc"]), (want, want))

rc, run, _ = run_events([TEXT, {"type": "max_turns_reached"}, {"type": "end", "stopReason": "cancelled"}], 1)
check("grok max turns stays a failure", (rc, run["rc"]), (1, 1))

# Only a complete `end` line makes exit 0 a success, and what Grok said before a cut is still shown.
END = json.dumps({"type": "end", "stopReason": "end_turn"})
SAID = json.dumps({"type": "thought", "data": "checking"}) + "\n" + json.dumps(TEXT) + "\n"
for label, output, status, want in (
    ("no end", SAID, 0, 1),
    ("a truncated end", SAID + END[:20], 0, 1),
    ("an end glued behind other output", SAID + "warning: " + END, 0, 1),
    ("a kill", SAID, 143, 143),
):
    rc, run, infra, shown = run_output(output, status)
    check(f"grok with {label}: returned and recorded status", (rc, run["rc"], infra), (want, want, None))
    check(f"grok with {label}: the text is shown", "checking" in shown and "pushed the fix" in shown)
    check(f"grok with {label}: the reason", "no final `end` event" in (run["terminal_failure"] or ""), status == 0)
check("grok without any output fails", run_output("", 0)[0], 1)
rc, run, _ = run_events([{"type": "error", "message": "retrying"}, TEXT, json.loads(END)], 0)
check("an error that did not end the turn is no failure", (rc, run["terminal_failure"]), (0, None))
r_compact = AgentTranscriptRenderer("grok")
r_compact.render_line(json.dumps({"type": "auto_compact_completed"}))
check("grok compactions are counted", r_compact.compactions, 1)

ERROR_503 = {"type": "error", "message": "API error (status 503 Service Unavailable): x"}
for label, thought, want in (
    ("a thought then a 503 is an attempt, not an outage", "checking the build", (True, None)),
    ("a whitespace-only thought then a 503 is an outage", " \n", (False, "provider returned 503")),
):
    _, run, infra = run_events([{"type": "thought", "data": thought}, ERROR_503], 1)
    check(f"grok {label}", (run["saw_work"], infra), want)

# 7. Preflight rejects --bubble and review mode for --agent grok
cfg_stub = SimpleNamespace(
    wid="w-test",
    home=Path(tempfile.gettempdir()),
    state=Path(tempfile.gettempdir()),
    checkout=Path(tempfile.gettempdir()),
    logdir=Path(tempfile.gettempdir()),
    quota_cache=Path(tempfile.gettempdir()),
)
for label, opts, needle in (
    (
        "preflight rejects --agent grok --bubble",
        tc.RoundOpts(only=["fix"], agent="grok", work_model="grok", sandbox_host=False, dry_run=False),
        "host mode only",
    ),
    (
        "preflight rejects --agent grok review",
        tc.RoundOpts(only=["review"], agent="grok", work_model="grok", sandbox_host=True, dry_run=False),
        "authoring tasks only",
    ),
):
    with (
        patch.object(cli, "_have", return_value=True),
        patch.object(cli, "workflow_scope_missing", return_value=False),
        patch.object(cli, "tauceti_cache_unreachable_reason", return_value=None),
    ):
        try:
            cli.preflight(cfg_stub, opts)
            check(label, False)
        except tc.Die as exc:
            check(label, needle in str(exc))

print(f"\n{'PASS' if not fails else 'FAIL'}: {fails} mismatch(es)")
sys.exit(1 if fails else 0)
