#!/usr/bin/env python3
"""Antigravity (--agent agy) integration: profile, launch, transcript, quota pacing, and guards.

Dependency-free; no network."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import json
import os
import stat
import sys
import tempfile
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc
from tauceti_worker import agents, quota, quota_wait, work_units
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


# 3. Process env, isolate_home, mirror_creds, & launch argv / resume / stream-json stdin
with tempfile.TemporaryDirectory() as d:
    real_h = Path(d) / "real"
    (real_h / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (real_h / ".gemini" / "antigravity-cli" / "jetski_state.pbtxt").write_text("auth")
    ext_h = Path(d) / "ext"
    (ext_h / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (ext_h / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text('{"token":{"access_token":"ext"}}')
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
    check("agy_process_env honors TAUCETI_AGY_HOME override when non-isolated", pe["HOME"] == str(real_h))
    check(
        "agy_process_env strips Claude usage credentials",
        "TAUCETI_CLAUDE_USAGE_CREDENTIALS" not in pe and "TAUCETI_CLAUDE_USAGE_OPERATOR_HOME" not in pe,
    )

    # Isolated HOME (.tauceti-creds-source present) never falls back to real HOME and lazy-seeds keyring token.
    iso_worker = Path(d) / "worker_iso"
    (iso_worker / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (iso_worker / ".gemini" / "antigravity-cli" / ".tauceti-creds-source").write_text(
        str(ext_h / ".gemini" / "antigravity-cli")
    )
    with patch.object(agents, "_agy_keyring_token", side_effect=AssertionError("should read source file first")):
        pe_iso = agents.agy_process_env({"HOME": str(iso_worker), "TAUCETI_AGY_HOME": str(real_h)})
    tok_copied = iso_worker / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    check(
        "agy_process_env never restores real HOME for isolated worker",
        pe_iso["HOME"] == str(iso_worker) and tok_copied.is_file() and stat.S_IMODE(tok_copied.stat().st_mode) == 0o600,
    )

    iso_kr = Path(d) / "worker_iso_kr"
    (iso_kr / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (iso_kr / ".gemini" / "antigravity-cli" / ".tauceti-creds-source").write_text(str(Path(d) / "missing_src"))
    with patch.object(agents, "_agy_keyring_token", return_value='{"token":{"access_token":"kr-iso"}}'):
        pe_kr = agents.agy_process_env({"HOME": str(iso_kr), "TAUCETI_AGY_HOME": str(real_h)})
    kr_tok_file = iso_kr / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    check(
        "agy_process_env lazy-snapshots keyring token into isolated HOME",
        pe_kr["HOME"] == str(iso_kr)
        and kr_tok_file.read_text(encoding="utf-8") == '{"token":{"access_token":"kr-iso"}}'
        and stat.S_IMODE(kr_tok_file.stat().st_mode) == 0o600,
    )

    # isolate_home seeds iso_agy file-first without touching OS keyring and points TAUCETI_AGY_HOME at iso_home.
    iso_target = Path(d) / "isolated_home"
    src_home = Path(d) / "op_real"
    (src_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (src_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text(
        '{"id_token_email":"op@example.com","token":{"access_token":"t1","refresh_token":"rt1"}}'
    )
    iso_env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            "TAUCETI_DATA_HOME",
            "TAUCETI_AGY_HOME",
            "CLAUDE_CONFIG_DIR",
            "CODEX_HOME",
            "GH_CONFIG_DIR",
            "GIT_CONFIG_GLOBAL",
        )
    }
    iso_env["HOME"] = str(src_home)
    with (
        patch.dict(os.environ, iso_env, clear=True),
        patch.object(agents, "_worker_iso_home", return_value=iso_target),
        patch.object(agents, "_agy_keyring_token", side_effect=AssertionError("isolate_home must not call keyring")),
        patch.object(quota, "normalize_claude_usage_credentials", return_value=None),
        patch.object(agents, "share_build_caches", return_value={}),
        patch.object(agents, "seed_worker_claude_config", return_value=None),
    ):
        agents.isolate_home("w-test")
        check(
            "isolate_home seeds iso_agy and sets TAUCETI_AGY_HOME to isolated home",
            os.environ.get("TAUCETI_AGY_HOME") == str(iso_target)
            and (iso_target / ".gemini" / "antigravity-cli" / ".tauceti-creds-source").read_text().strip()
            == str(src_home / ".gemini" / "antigravity-cli")
            and stat.S_IMODE((iso_target / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").stat().st_mode)
            == 0o600,
        )
        # mirror_creds updates iso_agy antigravity-oauth-token when source rotates
        (src_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text(
            '{"id_token_email":"op2@example.com","token":{"access_token":"t2","refresh_token":"rt2"}}'
        )
        cfg_mir = replace(tc.Config.resolve("w-test"), home=iso_target)
        quota.mirror_creds(cfg_mir)
        mirrored = json.loads((iso_target / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").read_text())
        check(
            "mirror_creds syncs updated agy oauth token into isolated home",
            mirrored.get("token", {}).get("access_token") == "t2"
            and mirrored.get("id_token_email") == "op2@example.com",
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

    # File-only antigravity-oauth-token (without jetski_state.pbtxt / installation_id) fingerprinting & _agy_pass
    tok_only_home = base / "tok_only_home"
    (tok_only_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    tok_only_home_file = tok_only_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    tok_only_home_file.write_text('{"id_token_email":"a@example.com","token":{"access_token":"secret-a"}}')
    cfg_tok_only = replace(
        tc.Config.resolve("w-quota-tok-only"),
        quota_cache=base / "cache2",
        state=base / "state2",
        home=base / "tok_only_worker",
    )
    cfg_tok_only.quota_cache.mkdir(parents=True)
    cfg_tok_only.state.mkdir(parents=True)
    iso_tok_only = cfg_tok_only.home / ".gemini" / "antigravity-cli"
    iso_tok_only.mkdir(parents=True)
    (iso_tok_only / ".tauceti-creds-source").write_text(str(tok_only_home / ".gemini" / "antigravity-cli"))
    seen_quota_home = {}

    def cap_agy_usage(cmd, *, env=None, **_kw):
        seen_quota_home["HOME"] = (env or {}).get("HOME")
        return SimpleNamespace(returncode=0, stdout=json.dumps(sample_usage_payload()), stderr="")

    with (
        patch.dict(
            os.environ,
            {
                "HOME": str(cfg_tok_only.home),
                "TAUCETI_AGY_HOME": str(cfg_tok_only.home),
                "TAUCETI_AGY_CMD": str(fake_agy),
            },
            clear=False,
        ),
        patch.object(quota.subprocess, "run", side_effect=cap_agy_usage),
    ):
        os.environ.pop("TAUCETI_PACE", None)
        os.environ.pop("TAUCETI_PACE_AGY", None)
        q2 = quota.Quota(cfg_tok_only)
        prov2 = q2.agy(refresh=True)
        fp_a = q2._agy_fp()
        _src, snap_val = q2.local_credentials("agy", quota._read_json_file, {})
        tok_only_home_file.write_text('{"id_token_email":"b@example.com","token":{"access_token":"secret-b"}}')
        (iso_tok_only / "antigravity-oauth-token").write_text(
            '{"id_token_email":"b@example.com","token":{"access_token":"secret-b"}}'
        )
        fp_b = q2._agy_fp()
        check(
            "Quota._agy_fp and local_credentials track file-only oauth accounts without leaking tokens",
            fp_a is not None
            and fp_b is not None
            and fp_a != fp_b
            and snap_val.get("has_oauth_token") is True
            and snap_val.get("id_token_email") == "a@example.com"
            and "secret-a" not in json.dumps(snap_val)
            and prov2.available
            and seen_quota_home.get("HOME") == str(cfg_tok_only.home),
        )


# 6. Host auth resolution and Bubble host-only refusal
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

    # preflight rejects --agent agy --bubble in host-only mode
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
    with contextlib.ExitStack() as st:
        for p_obj in base_preflight_patches:
            st.enter_context(p_obj)
        try:
            tc.cli.preflight(cfg_tok, opts_bubble)
            check("preflight rejects --agent agy --bubble in host-only mode", False)
        except tc.Die as e:
            check("preflight rejects --agent agy --bubble in host-only mode", "host mode only" in str(e), str(e))


print(f"\n{'PASS' if not fails else 'FAIL'}: {fails} failure(s)")
sys.exit(1 if fails else 0)
