#!/usr/bin/env python3
"""Antigravity (--agent agy) integration: profile, launch, transcript, quota pacing, and guards.

Dependency-free; no network."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import io
import json
import os
import shutil
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc
from tauceti_worker import agents, agy_oauth_proxy, quota, quota_wait, work_units
from tauceti_worker.transcript import AgentTranscriptRenderer

fails = 0


def check(name, cond, detail=""):
    global fails
    print(f"[{'OK ' if cond else 'XX '}] {name}" + (f" ({detail})" if detail and not cond else ""))
    fails += not cond


def iso(delta_s: float) -> str:
    return datetime.fromtimestamp(time.time() + delta_s, tz=UTC).isoformat().replace("+00:00", "Z")


def sample_usage_payload(*, gemini_rem=(0.98, 0.98), claude_rem=(0.98, 0.98), age_session=1800, age_weekly=86400):
    return {
        "conversation_id": "",
        "status": "SUCCESS",
        "num_turns": 0,
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": gemini_rem[0],
                                "reset_time": iso(7 * 86400 - age_weekly),
                            },
                            {
                                "id": "gemini-5h",
                                "window": "5h",
                                "remaining_fraction": gemini_rem[1],
                                "reset_time": iso(5 * 3600 - age_session),
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "window": "weekly",
                                "remaining_fraction": claude_rem[0],
                                "reset_time": iso(7 * 86400 - age_weekly),
                            },
                            {
                                "id": "3p-5h",
                                "window": "5h",
                                "remaining_fraction": claude_rem[1],
                                "reset_time": iso(5 * 3600 - age_session),
                            },
                        ],
                    },
                ]
            },
        },
    }


# 1. Profile resolution and validation
p = tc.resolve_authoring_profile("agy")
check("default agy profile", (p.provider, p.model, p.effort) == ("agy", "gemini-pro-orchestrator-neon", None))
check("review agy model default", agents._agy_review_model("claude,agy") == "gemini-pro-orchestrator-neon")
check("review agy model omitted when unselected", agents._agy_review_model("claude,codex") is None)
with patch.dict(os.environ, {"TAUCETI_REVIEW_AGY_MODEL": "claude-opus-5-5-thinking"}):
    check("review agy model env override", agents._agy_review_model("agy") == "claude-opus-5-5-thinking")

for bad in ("auto", "Auto", "auto-fast", "claude-opus-4-8", "claude-opus-4.8"):
    try:
        tc.resolve_authoring_profile("agy", cli_model=bad)
        check(f"reject agy pin {bad!r}", False)
    except tc.Die:
        check(f"reject agy pin {bad!r}", True)


# 2. agy models parsing & validate_agy_model_access
sample_models = """\
ID                             NAME
gemini-pro-orchestrator-neon   Orchestrator (Neon)
gemini-4-pro-high              Gemini 4 Pro (High)
claude-opus-5-5-thinking       Claude Opus 5.5 (Thinking)
"""
parsed_ids = agents._agy_model_ids(sample_models)
check(
    "parses agy model ids",
    parsed_ids == {"gemini-pro-orchestrator-neon", "gemini-4-pro-high", "claude-opus-5-5-thinking"},
    str(parsed_ids),
)

with tempfile.TemporaryDirectory() as d:
    cfg = replace(tc.Config.resolve("w-agy-test"), state=Path(d) / "state")
    fake_agy = Path(d) / "agy"
    fake_agy.write_text(f"#!/bin/sh\ncat <<'EOF'\n{sample_models}EOF\n")
    fake_agy.chmod(0o755)
    with patch.dict(os.environ, {"TAUCETI_AGY_CMD": str(fake_agy)}):
        ok_prof = agents.validate_agy_model_access(cfg, p)
        check("validate_agy_model_access accepts listed model", ok_prof.model == "gemini-pro-orchestrator-neon")
        bad_prof = tc.resolve_authoring_profile("agy", cli_model="gemini-missing-model")
        try:
            agents.validate_agy_model_access(cfg, bad_prof)
            check("validate_agy_model_access rejects missing model", False)
        except tc.NoProgress as e:
            check("validate_agy_model_access rejects missing model", "gemini-missing-model" in str(e))


# 3. Process env & launch argv / resume / stream-json stdin
with tempfile.TemporaryDirectory() as d:
    real_h = Path(d) / "real"
    (real_h / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (real_h / ".gemini" / "antigravity-cli" / "jetski_state.pbtxt").write_text("auth")
    iso_h = Path(d) / "iso"
    iso_h.mkdir()
    pe = agents.agy_process_env(
        {
            "HOME": str(iso_h),
            "TAUCETI_AGY_HOME": str(real_h),
            "TAUCETI_CLAUDE_USAGE_CREDENTIALS": "/tmp/usage.json",
            "TAUCETI_CLAUDE_USAGE_OPERATOR_HOME": "/tmp/usage-home",
        }
    )
    check("agy_process_env restores real HOME when isolated HOME lacks state", pe["HOME"] == str(real_h))
    check(
        "agy_process_env strips Claude usage credentials",
        "TAUCETI_CLAUDE_USAGE_CREDENTIALS" not in pe and "TAUCETI_CLAUDE_USAGE_OPERATOR_HOME" not in pe,
    )

argv_short, _env, stdin_short = tc.host_agent_launch("SHORT PROMPT", p)
check(
    "short agy prompt uses -p without default --effort",
    "-p" in argv_short and "--input-format" not in argv_short and "--effort" not in argv_short and stdin_short is None,
)
p_effort = tc.resolve_authoring_profile("agy", cli_model="gemini-4-neon", cli_effort="high")
argv_effort, _env_effort = tc.host_agent_argv("SHORT PROMPT", p_effort)
check(
    "explicit agy effort forwards --effort",
    "--effort" in argv_effort and argv_effort[argv_effort.index("--effort") + 1] == "high",
)
long_prompt = "x" * (agents.PROMPT_ARGV_LIMIT + 10)
argv_long, _env2, stdin_long = tc.host_agent_launch(long_prompt, p)
check(
    "long agy prompt uses stream-json stdin",
    "--input-format" in argv_long
    and "-p" not in argv_long
    and json.loads(stdin_long)["message"]["content"] == long_prompt,
)


# 4. Transcript renderer for agy
r = AgentTranscriptRenderer("agy")
out_lines = [
    r.render_line(
        json.dumps({"event": "init", "conversation_id": "conv-9", "init": {"model": "gemini-pro-orchestrator-neon"}})
    ),
    r.render_line(
        json.dumps(
            {"event": "step_update", "step_update": {"step_index": 1, "state": "DONE", "step_type": "user_input"}}
        )
    ),
    r.render_line(
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 2,
                    "state": "ACTIVE",
                    "step_type": "agent_response",
                    "text_delta": "Hello ",
                },
            }
        )
    ),
    r.render_line(
        json.dumps(
            {
                "event": "step_update",
                "step_update": {"step_index": 2, "state": "DONE", "step_type": "agent_response", "text_delta": "world"},
            }
        )
    ),
    r.render_line(
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 3,
                    "state": "ACTIVE",
                    "step_type": "tool",
                    "tool_name": "write_file",
                    "tool_info": {
                        "name": "write_file",
                        "parameters": {"Path": "TauCeti/A.lean", "Content": "secret-big-body"},
                    },
                },
            }
        )
    ),
    r.render_line(
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_index": 3,
                    "state": "DONE",
                    "step_type": "tool",
                    "tool_name": "write_file",
                    "tool_info": {"name": "write_file", "parameters": {"Path": "TauCeti/A.lean"}},
                },
            }
        )
    ),
    r.render_line(
        json.dumps(
            {
                "event": "result",
                "conversation_id": "conv-9",
                "result": {
                    "status": "SUCCESS",
                    "response": "Hello world",
                    "duration_seconds": 1.2,
                    "num_turns": 2,
                    "usage": {"input_tokens": 50, "cache_read_tokens": 100, "output_tokens": 20, "thinking_tokens": 5},
                },
            }
        )
    ),
]
joined = "".join(out_lines)
check("transcript marks active and saw_work", r.active and r.saw_work)
check(
    "transcript captures final text & usage",
    r.final_text == "Hello world"
    and r.usage
    == {"input_tokens": 50, "output_tokens": 20, "cache_read_input_tokens": 100, "reasoning_output_tokens": 5},
)
check("transcript redacts write_file Content body", "Content_bytes" in joined and "secret-big-body" not in joined)

r_err = AgentTranscriptRenderer("agy")
r_err.render_line(
    json.dumps(
        {
            "event": "result",
            "conversation_id": "c",
            "result": {"status": "ERROR", "error": "API Error: 503 overloaded", "usage": {}},
        }
    )
)
check("transcript captures error state", r_err.terminal_failure_final and "503" in (r_err.terminal_failure_text or ""))


# 5. Quota parsing, caching, pacing, auto exclusion, and QuotaWait observe
check(
    "Gemini model maps to Gemini Models group",
    quota._agy_quota_group("gemini-pro-orchestrator-neon") == "Gemini Models",
)
check(
    "Claude model maps to Claude and GPT models group",
    quota._agy_quota_group("claude-opus-5-5-thinking") == "Claude and GPT models",
)
check(
    "GPT model maps to Claude and GPT models group",
    quota._agy_quota_group("gpt-oss-120b-medium") == "Claude and GPT models",
)

with tempfile.TemporaryDirectory() as d:
    base = Path(d)
    (base / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (base / ".gemini" / "antigravity-cli" / "installation_id").write_text("inst-abc")
    (base / ".gemini" / "antigravity-cli" / "jetski_state.pbtxt").write_text("state")
    cfg = replace(tc.Config.resolve("w-quota-agy"), quota_cache=base / "cache", state=base / "state", home=base)
    cfg.quota_cache.mkdir(parents=True)
    cfg.state.mkdir(parents=True)

    calls = 0
    payload_file = base / "payload.json"
    payload_file.write_text(json.dumps(sample_usage_payload()))
    fake_agy = base / "fake-agy"
    fake_agy.write_text(f"#!/bin/sh\ncat {payload_file}\n")
    fake_agy.chmod(0o755)

    with patch.dict(os.environ, {"HOME": str(base), "TAUCETI_AGY_CMD": str(fake_agy)}, clear=False):
        os.environ.pop("TAUCETI_PACE", None)
        os.environ.pop("TAUCETI_PACE_AGY", None)
        q = quota.Quota(cfg)
        prov = q.agy(refresh=True)
        check(
            "Quota.agy under-pace reads available=True", prov.available and prov.model == "gemini-pro-orchestrator-neon"
        )

        # Auto never picks agy; explicit forced="agy" does
        chosen_auto, snap_auto = q.choose("auto")
        check("Quota.choose('auto') never selects or polls agy", "agy" not in snap_auto and chosen_auto != "agy")

        chosen_agy, snap_agy = q.choose("agy")
        check("Quota.choose('agy') returns agy from cache", chosen_agy == "agy" and "agy" in snap_agy)
        check("quota_line includes agy", "agy ✓ gemini-pro-orchestrator-neon" in tc.quota_line(snap_agy, markup=False))

        # Tight TAUCETI_PACE_AGY blocks even when under identity curve (e.g. 50% used at ~10% elapsed -> > pace budget)
        payload_file.write_text(
            json.dumps(sample_usage_payload(gemini_rem=(0.50, 0.90), age_session=1800, age_weekly=86400))
        )
        with patch.dict(os.environ, {"TAUCETI_PACE_AGY": "0:0,50:5,100:100"}):
            over = q.agy(refresh=True)
            check(
                "TAUCETI_PACE_AGY blocks agy when over pace",
                not over.available and any(w.status == "over-pace" for w in over.windows),
            )

        # Exhausted when remaining_fraction == 0
        payload_file.write_text(json.dumps(sample_usage_payload(gemini_rem=(0.0, 0.90))))
        exh = q.agy(refresh=True)
        check(
            "0 remaining_fraction marks window exhausted",
            not exh.available and any(w.status == "exhausted" for w in exh.windows),
        )

        # Malformed payload fails closed
        payload_file.write_text('{"status":"SUCCESS","command":{"data":{"groups":[]}}}')
        malf = q.agy(refresh=True)
        check("missing group fails closed", not malf.available and malf.error)

        # QuotaWait observe works cleanly for agy
        payload_file.write_text(json.dumps(sample_usage_payload()))
        q.agy(refresh=True)
        obs = quota_wait.observe(cfg, "agy", {}, None)
        check(
            "quota_wait.observe('agy') reads cached headroom",
            obs is not None and obs.cached and obs.headroom,
            repr(obs),
        )


# 6. Bubble authoring/review, staging, ELF checks, and preflight
inner_default = tc.agent_inner_cmd("agy")
check(
    "agent_inner_cmd('agy') clears API keys and sets GEMINI_API_KEY=",
    "GEMINI_API_KEY=" in inner_default and "ANTHROPIC_API_KEY=" in inner_default,
)
check(
    "agent_inner_cmd('agy') runs stream-json without --print",
    "--input-format stream-json" in inner_default
    and "--output-format stream-json" in inner_default
    and "--print" not in inner_default
    and "--dangerously-skip-permissions" in inner_default,
)
check(
    "agent_inner_cmd('agy') copies /opt/agy-home with 0600 and adds /opt/agy-bin",
    "/opt/agy-home/antigravity-oauth-token" in inner_default
    and "chmod 600" in inner_default
    and "/opt/agy-bin:" in inner_default,
)
check(
    "agent_inner_cmd('agy') wraps prompt in stream-json event=user",
    '"event": "user"' in inner_default and "/opt/round/prompt.txt" in inner_default,
)
inner_effort = tc.agent_inner_cmd(tc.resolve_authoring_profile("agy", cli_model="gemini-4-neon", cli_effort="high"))
check("agent_inner_cmd('agy') forwards explicit --effort", "--effort high" in inner_effort)
check("agent_inner_cmd('agy') default omits --effort", "--effort" not in inner_default)

with tempfile.TemporaryDirectory() as d:
    base = Path(d)
    token_dir = base / "agy_home" / ".gemini" / "antigravity-cli"
    token_dir.mkdir(parents=True)
    # _read_agy_oauth_token prefers valid file token over keyring
    cfg_tok = replace(tc.Config.resolve("w-agy-tok"), state=base / "state", home=base / "worker_home")
    (token_dir / "antigravity-oauth-token").write_text('{"token":{"access_token":"file-tok"}}', encoding="utf-8")
    (token_dir / "jetski_state.pbtxt").write_text("state-meta", encoding="utf-8")
    with (
        patch.dict(os.environ, {"TAUCETI_AGY_HOME": str(base / "agy_home")}),
        patch.object(agents, "_agy_keyring_token", side_effect=AssertionError("should not touch keyring")),
    ):
        check(
            "_read_agy_oauth_token reads file first",
            agents._read_agy_oauth_token(cfg_tok) == '{"token":{"access_token":"file-tok"}}',
        )

    # agy_process_env keeps current HOME if antigravity-oauth-token is present
    cur_h = base / "cur_home"
    (cur_h / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (cur_h / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text('{"a":1}')
    pe_cur = agents.agy_process_env({"HOME": str(cur_h), "TAUCETI_AGY_HOME": str(base / "agy_home")})
    check("agy_process_env keeps cur HOME when antigravity-oauth-token exists", pe_cur["HOME"] == str(cur_h))

    # Invalid file token falls back to keyring; missing/bad keyring returns None
    (token_dir / "antigravity-oauth-token").write_text("not-json", encoding="utf-8")
    with (
        patch.dict(os.environ, {"TAUCETI_AGY_HOME": str(base / "agy_home")}),
        patch.object(agents, "_agy_keyring_token", return_value='{"token":{"access_token":"kr-tok"}}'),
    ):
        check(
            "_read_agy_oauth_token falls back when file invalid",
            agents._read_agy_oauth_token(cfg_tok) == '{"token":{"access_token":"kr-tok"}}',
        )
    with (
        patch.dict(os.environ, {"TAUCETI_AGY_HOME": str(base / "empty")}),
        patch.object(agents, "_agy_keyring_token", return_value=None),
    ):
        check("_read_agy_oauth_token returns None when absent", agents._read_agy_oauth_token(cfg_tok) is None)

    # _stage_agy_creds_for_bubble sets 0700 parent, 0755 agy-home, 0644 files, and prunes stale dirs
    (token_dir / "antigravity-oauth-token").write_text('{"token":{"access_token":"staged-tok"}}', encoding="utf-8")
    stale = cfg_tok.state / "bubble-agy-seed-stale"
    stale.mkdir(parents=True)
    (stale / "leftover").write_text("old")
    with patch.dict(os.environ, {"TAUCETI_AGY_HOME": str(base / "agy_home")}):
        seed_root = agents._stage_agy_creds_for_bubble(cfg_tok)
        try:
            check("_stage_agy_creds_for_bubble prunes stale dirs", not stale.exists())
            check("_stage_agy_creds_for_bubble parent mode is 0700", stat.S_IMODE(seed_root.stat().st_mode) == 0o700)
            staged_home = seed_root / "agy-home"
            check(
                "_stage_agy_creds_for_bubble agy-home mode is 0755", stat.S_IMODE(staged_home.stat().st_mode) == 0o755
            )
            check(
                "_stage_agy_creds_for_bubble writes 0644 token and meta",
                stat.S_IMODE((staged_home / "antigravity-oauth-token").stat().st_mode) == 0o644
                and stat.S_IMODE((staged_home / "jetski_state.pbtxt").stat().st_mode) == 0o644,
            )
        finally:
            shutil.rmtree(seed_root, ignore_errors=True)

    # _resolve_agy_bubble_binary validates ELF header and TAUCETI_AGY_LINUX_BIN
    elf_bin = base / "agy-elf"
    elf_bin.write_bytes(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 16)
    elf_bin.chmod(0o755)
    non_elf = base / "agy-script"
    non_elf.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    non_elf.chmod(0o755)
    with patch.dict(os.environ, {"TAUCETI_AGY_LINUX_BIN": str(elf_bin)}):
        check(
            "_resolve_agy_bubble_binary accepts valid ELF via override",
            agents._resolve_agy_bubble_binary() == elf_bin.resolve(),
        )
    with patch.dict(os.environ, {"TAUCETI_AGY_LINUX_BIN": "", "TAUCETI_AGY_CMD": str(non_elf)}):
        try:
            agents._resolve_agy_bubble_binary()
            check("_resolve_agy_bubble_binary rejects non-ELF", False)
        except tc.Die as e:
            check("_resolve_agy_bubble_binary rejects non-ELF", "Linux ELF" in str(e), str(e))

    # run_in_bubble echo mode for authoring and review (agy + kiro,agy)
    echo_cfg = replace(
        tc.Config.resolve("w-agy-echo"), state=base / "echo-state", home=base / "echo-home", logdir=base / "logs"
    )
    w_echo = SimpleNamespace(
        cfg=echo_cfg, rc=SimpleNamespace(add_cleanup=lambda _fn: None, deadline=time.time() + 3600)
    )
    out_author = io.StringIO()
    with (
        patch.dict(os.environ, {"TAUCETI_AGENT_ECHO": "1", "TAUCETI_AGY_LINUX_BIN": str(elf_bin)}),
        patch.object(agents, "ensure_bubble_home", lambda _c: dict(os.environ)),
        patch.object(agents, "_bubble_pop", lambda _c, _e: None),
        contextlib.redirect_stdout(out_author),
    ):
        rc_author = agents.run_in_bubble(w_echo, tc.TAUCETI, "PROMPT", SimpleNamespace(work_model="agy"))
    echo_author_line = out_author.getvalue()
    check("run_in_bubble echo succeeds for agy authoring", rc_author == 0)
    for dom in agents.AGY_BUBBLE_DOMAINS:
        check(f"run_in_bubble allows domain {dom}", f"--allow-domain {dom}" in echo_author_line)
    check(
        "run_in_bubble mounts agy-home, ELF binary, and disables claude/codex creds",
        ":/opt/agy-home:ro" in echo_author_line
        and f"{elf_bin.resolve()}:/opt/agy-bin/agy:ro" in echo_author_line
        and "--no-claude-credentials" in echo_author_line
        and "--no-codex-credentials" in echo_author_line,
    )

    # _review_in_bubble supports agy alone and kiro,agy together
    engine_dir = base / "engine"
    engine_dir.mkdir()
    roadmap_dir = echo_cfg.state / "refs" / "roadmap"
    roadmap_dir.mkdir(parents=True)
    echo_cfg.store_dir.mkdir(parents=True, exist_ok=True)
    w_rev = SimpleNamespace(
        cfg=echo_cfg,
        review_runtime=SimpleNamespace(directory=engine_dir),
        rc=SimpleNamespace(add_cleanup=lambda _fn: None, deadline=time.time() + 3600),
    )
    for rev_spec in ("agy", "kiro,agy"):
        captured = {}

        def fake_rib(
            worker, target, prompt, opts, mounts=None, *, inner_cmd=None, cred_model=None, _cap=captured, **_kw
        ):
            _cap["target"] = target
            _cap["inner"] = inner_cmd
            _cap["cred_model"] = cred_model
            return 0

        with (
            patch.object(agents, "fetch_ref", return_value=True),
            patch.object(agents, "_review_mathlib_source", return_value=contextlib.nullcontext(None)),
            patch.object(agents, "me", return_value="test-bot"),
            patch.object(agents, "run_in_bubble", fake_rib),
        ):
            rc_rev = agents._review_in_bubble(w_rev, 99, "deadbeef", rev_spec, SimpleNamespace(work_model=rev_spec))
        check(
            f"_review_in_bubble passes --agy-model and inner sandbox opt-out for {rev_spec}",
            rc_rev == 0
            and "--agy-model gemini-pro-orchestrator-neon" in captured["inner"]
            and "TAUCETI_AGY_DISABLE_INNER_SANDBOX=1" in captured["inner"]
            and "/opt/agy-home/antigravity-oauth-token" in captured["inner"]
            and captured["cred_model"] == rev_spec,
        )

    # preflight checks for --agent agy --bubble
    check("_host_agent_binary('review', 'agy') == 'agy'", work_units._host_agent_binary("review", "agy") == "agy")
    opts_bubble = tc.RoundOpts(only=["fix"], agent="agy", work_model="agy", sandbox_host=False, dry_run=False)
    base_preflight_patches = [
        patch.object(tc.cli, "_have", return_value=True),
        patch.object(tc.cli, "bubble_cmd_is_disposable", return_value=False),
        patch.object(tc.cli, "installed_bubble_version", return_value="0.7.31"),
        patch.object(tc.cli, "bubble_supports_allow_push", return_value=True),
        patch.object(tc.cli, "bubble_supports_lake_cache_service", return_value=True),
        patch.object(tc.cli, "tauceti_cache_unreachable_reason", return_value=None),
        patch.object(tc.cli, "ensure_fork_proxy_current", return_value=None),
    ]
    with (
        contextlib.ExitStack() as st,
        patch.object(tc.cli, "bubble_supports_allow_domain", return_value=True),
        patch.dict(os.environ, {"TAUCETI_AGY_LINUX_BIN": str(elf_bin), "TAUCETI_AGY_HOME": str(base / "agy_home")}),
    ):
        for p_obj in base_preflight_patches:
            st.enter_context(p_obj)
        tc.cli.preflight(cfg_tok, opts_bubble)
        check("preflight accepts valid --agent agy --bubble setup", True)

    with (
        contextlib.ExitStack() as st,
        patch.object(tc.cli, "bubble_supports_allow_domain", return_value=False),
    ):
        for p_obj in base_preflight_patches:
            st.enter_context(p_obj)
        try:
            tc.cli.preflight(cfg_tok, opts_bubble)
            check("preflight rejects Bubble without --allow-domain for agy", False)
        except tc.Die as e:
            check("preflight rejects Bubble without --allow-domain for agy", "--allow-domain" in str(e), str(e))

    with (
        contextlib.ExitStack() as st,
        patch.object(tc.cli, "bubble_supports_allow_domain", return_value=True),
        patch.dict(os.environ, {"TAUCETI_AGY_LINUX_BIN": str(elf_bin), "TAUCETI_AGY_HOME": str(base / "empty")}),
        patch.object(agents, "_agy_keyring_token", return_value=None),
    ):
        for p_obj in base_preflight_patches:
            st.enter_context(p_obj)
        try:
            tc.cli.preflight(cfg_tok, opts_bubble)
            check("preflight rejects --agent agy --bubble without OAuth token", False)
        except tc.Die as e:
            check("preflight rejects --agent agy --bubble without OAuth token", "OAuth" in str(e), str(e))

    # _agy_token_remaining_seconds parses RFC3339 nanosecond timestamps and Z
    nano_ts = datetime.fromtimestamp(time.time() + 1800, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.123456789+00:00")
    rem_nano = agents._agy_token_remaining_seconds(json.dumps({"token": {"expiry": nano_ts}}))
    rem_z = agents._agy_token_remaining_seconds(json.dumps({"token": {"expiry": iso(1200)}}))
    check(
        "_agy_token_remaining_seconds parses RFC3339 nanoseconds and Z",
        rem_nano is not None and 1700 < rem_nano < 1900 and rem_z is not None and 1100 < rem_z < 1300,
        f"rem_nano={rem_nano!r} rem_z={rem_z!r}",
    )

    # _refresh_agy_oauth_token_for_bubble skips subprocess when remaining >= 2700s
    fresh_raw = json.dumps({"token": {"access_token": "cur", "refresh_token": "ref", "expiry": iso(3500)}})
    with patch.object(agents.subprocess, "run", side_effect=AssertionError("unexpected refresh")):
        check(
            "_refresh_agy_oauth_token_for_bubble skips refresh when TTL >= 2700s",
            agents._refresh_agy_oauth_token_for_bubble(fresh_raw) == fresh_raw,
        )

    # _refresh_agy_oauth_token_for_bubble refreshes in an isolated HOME when remaining < 2700s
    aging_raw = json.dumps({"token": {"access_token": "old", "refresh_token": "ref", "expiry": iso(600)}})
    renewed_raw = json.dumps({"token": {"access_token": "new", "refresh_token": "ref2", "expiry": iso(3599)}})
    seen_refresh = {}

    def fake_refresh(cmd, *, env=None, **_kw):
        seen_refresh["cmd"] = cmd
        seen_refresh["env"] = dict(env or {})
        tf = Path(env["HOME"]) / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        seen_refresh["staged"] = json.loads(tf.read_text(encoding="utf-8"))
        tf.write_text(renewed_raw, encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch.object(agents.subprocess, "run", side_effect=fake_refresh):
        got_refreshed = agents._refresh_agy_oauth_token_for_bubble(aging_raw)
    check(
        "_refresh_agy_oauth_token_for_bubble refreshes aging token without host keyring",
        got_refreshed == renewed_raw
        and seen_refresh.get("env", {}).get("DBUS_SESSION_BUS_ADDRESS") == "unix:path=/nonexistent/dbus"
        and seen_refresh.get("staged", {}).get("token", {}).get("expiry") == "2020-01-01T00:00:00Z"
        and seen_refresh.get("staged", {}).get("token", {}).get("access_token") == "",
    )

    # _refresh_agy_oauth_token_for_bubble fails closed if expired and falls back if still valid
    expired_raw = json.dumps({"token": {"access_token": "exp", "refresh_token": "ref", "expiry": iso(-60)}})
    with patch.object(
        agents.subprocess, "run", return_value=SimpleNamespace(returncode=1, stdout="", stderr="refresh failed")
    ):
        try:
            agents._refresh_agy_oauth_token_for_bubble(expired_raw)
            check("_refresh_agy_oauth_token_for_bubble raises Die when expired and refresh fails", False)
        except tc.Die as e:
            check("_refresh_agy_oauth_token_for_bubble raises Die when expired and refresh fails", "expired" in str(e))
        check(
            "_refresh_agy_oauth_token_for_bubble keeps valid token on refresh error",
            agents._refresh_agy_oauth_token_for_bubble(aging_raw) == aging_raw,
        )

    # 7. AgyOAuthProxy allowlist, loopback forwarder, and Bubble command wiring
    class _EchoHandler(socketserver.BaseRequestHandler):
        def handle(self):
            while True:
                data = self.request.recv(4096)
                if not data:
                    break
                self.request.sendall(b"ECHO:" + data)

    class _EchoServer(socketserver.ThreadingTCPServer):
        daemon_threads = True
        allow_reuse_address = True

    with _EchoServer(("127.0.0.1", 0), _EchoHandler) as echo_srv:
        echo_port = echo_srv.server_address[1]
        threading.Thread(target=echo_srv.serve_forever, daemon=True).start()
        seen_connects = []

        def fake_connector(host, port):
            seen_connects.append((host, port))
            return socket.create_connection(("127.0.0.1", echo_port), timeout=5)

        proxy = agy_oauth_proxy.AgyOAuthProxy(connector=fake_connector)
        outer_dir = proxy.outer_dir
        try:
            # Allows CONNECT oauth2.googleapis.com:443
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as uc:
                uc.connect(str(proxy.sock_path))
                uc.sendall(b"CONNECT oauth2.googleapis.com:443 HTTP/1.1\r\nHost: oauth2.googleapis.com:443\r\n\r\n")
                resp = uc.recv(4096)
                uc.sendall(b"ping-token")
                uc.shutdown(socket.SHUT_WR)
                body = b""
                while chunk := uc.recv(4096):
                    body += chunk
            check(
                "AgyOAuthProxy allows oauth2.googleapis.com:443 CONNECT and relays bytes",
                resp.startswith(b"HTTP/1.1 200 Connection Established\r\n")
                and body == b"ECHO:ping-token"
                and seen_connects == [("oauth2.googleapis.com", 443)]
                and proxy.allowed_count == 1,
            )

            # Rejects non-allowlisted hosts, non-443 ports, and non-CONNECT requests
            rejected_statuses = []
            for req in (
                b"CONNECT example.com:443 HTTP/1.1\r\n\r\n",
                b"CONNECT daily-cloudcode-pa.googleapis.com:443 HTTP/1.1\r\n\r\n",
                b"CONNECT oauth2.googleapis.com:80 HTTP/1.1\r\n\r\n",
                b"GET http://oauth2.googleapis.com/ HTTP/1.1\r\n\r\n",
            ):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as uc:
                    uc.connect(str(proxy.sock_path))
                    uc.sendall(req)
                    rejected_statuses.append(uc.recv(4096))
            check(
                "AgyOAuthProxy rejects non-allowlisted CONNECT/method with 403",
                all(s.startswith(b"HTTP/1.1 403 Forbidden") for s in rejected_statuses) and proxy.rejected_count == 4,
            )

            # End-to-end loopback forwarder -> Unix socket proxy -> upstream mock
            fwd_stop = threading.Event()
            url_file = base / "agy-proxy.url"
            fwd_thread = threading.Thread(
                target=agy_oauth_proxy.run_loopback_forwarder,
                args=(str(proxy.sock_path), str(url_file)),
                kwargs={"stop_event": fwd_stop},
                daemon=True,
            )
            fwd_thread.start()
            deadline = time.time() + 5.0
            while not url_file.is_file() and time.time() < deadline:
                time.sleep(0.02)
            fwd_url = url_file.read_text(encoding="utf-8").strip() if url_file.is_file() else ""
            fwd_port = int(fwd_url.rsplit(":", 1)[1]) if fwd_url.startswith("http://127.0.0.1:") else 0
            fwd_body = b""
            fwd_resp = b""
            if fwd_port:
                with socket.create_connection(("127.0.0.1", fwd_port), timeout=5) as tc_sock:
                    tc_sock.sendall(b"CONNECT oauth2.googleapis.com:443 HTTP/1.1\r\n\r\n")
                    fwd_resp = tc_sock.recv(4096)
                    tc_sock.sendall(b"loopback-ok")
                    tc_sock.shutdown(socket.SHUT_WR)
                    while chunk := tc_sock.recv(4096):
                        fwd_body += chunk
            fwd_stop.set()
            fwd_thread.join(timeout=2.0)
            check(
                "run_loopback_forwarder relays CONNECT through Unix socket proxy",
                fwd_url.startswith("http://127.0.0.1:")
                and fwd_resp.startswith(b"HTTP/1.1 200 Connection Established\r\n")
                and fwd_body == b"ECHO:loopback-ok"
                and proxy.allowed_count == 2,
            )
        finally:
            proxy.stop()
            echo_srv.shutdown()
        check("AgyOAuthProxy.stop() removes temp directory", not outer_dir.exists())

    # Bubble command wiring & valid POSIX /bin/sh syntax
    shell_chk = subprocess.run(["/bin/sh", "-n", "-c", agents._agy_oauth_proxy_setup_shell()], capture_output=True)
    check("_agy_oauth_proxy_setup_shell passes /bin/sh -n", shell_chk.returncode == 0)
    inner_agy_proxy = tc.agent_inner_cmd("agy")
    check(
        "agent_inner_cmd('agy') starts OAuth loopback proxy and exports HTTPS_PROXY",
        "/opt/agy-oauth-proxy/p.sock" in inner_agy_proxy
        and "TAUCETI_AGY_OAUTH_PROXY" in inner_agy_proxy
        and "HTTPS_PROXY" in inner_agy_proxy,
    )
    check(
        "_review_in_bubble('agy') starts OAuth loopback proxy for TAUCETI_AGY_OAUTH_PROXY",
        "/opt/agy-oauth-proxy/p.sock" in captured["inner"] and "TAUCETI_AGY_OAUTH_PROXY" in captured["inner"],
    )


print(f"\n{'PASS' if not fails else 'FAIL'}: {fails} failure(s)")
sys.exit(1 if fails else 0)
