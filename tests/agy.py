#!/usr/bin/env python3
"""Antigravity (--agent agy) integration: profile, launch, transcript, quota pacing, and guards.

Dependency-free; no network."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import faulthandler
import io
import json
import os
import shutil
import socket
import socketserver
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# The module takes seconds. A hang (a proxy thread, a socket, a lock) should fail with every
# thread's stack, which run-all prints, rather than stall the CI job until it is cancelled.
faulthandler.dump_traceback_later(240, exit=True)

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
        check(
            "default agy profile carries Neon/Helium fallback chain",
            p.fallback_models == ("gemini-4-neon-high", "gemini-helium-high"),
        )
        bad_prof = tc.resolve_authoring_profile("agy", cli_model="gemini-missing-model")
        try:
            agents.validate_agy_model_access(cfg, bad_prof)
            check("validate_agy_model_access rejects missing model", False)
        except tc.NoProgress as e:
            check("validate_agy_model_access rejects missing model", "gemini-missing-model" in str(e))

    neon_only = Path(d) / "agy-neon"
    neon_only.write_text(
        "#!/bin/sh\nprintf 'gemini-4-neon-high  Gemini Neon (High)\\ngemini-helium-high  Gemini Helium (High)\\n'\n"
    )
    neon_only.chmod(0o755)
    with patch.dict(os.environ, {"TAUCETI_AGY_CMD": str(neon_only)}):
        fb_neon = agents.validate_agy_model_access(cfg, p)
        check(
            "default agy falls back to gemini-4-neon-high",
            (fb_neon.model, fb_neon.model_source) == ("gemini-4-neon-high", "subscription fallback"),
        )

    helium_only = Path(d) / "agy-helium"
    helium_only.write_text(
        "#!/bin/sh\n"
        "printf 'gemini-helium-high  Gemini Helium (High)\\ngemini-4-hydrogen-high  Gemini Hydrogen (High)\\n'\n"
    )
    helium_only.chmod(0o755)
    with patch.dict(os.environ, {"TAUCETI_AGY_CMD": str(helium_only)}):
        fb_helium = agents.validate_agy_model_access(cfg, p)
        check(
            "default agy falls back to gemini-helium-high",
            (fb_helium.model, fb_helium.model_source) == ("gemini-helium-high", "subscription fallback"),
        )
        pinned_neon = tc.resolve_authoring_profile("agy", cli_model="gemini-pro-orchestrator-neon")
        try:
            agents.validate_agy_model_access(cfg, pinned_neon)
            check("explicit agy pin does not fall back to Helium", False)
        except tc.NoProgress as e:
            check("explicit agy pin does not fall back to Helium", "gemini-pro-orchestrator-neon" in str(e))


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

    # On macOS isolate_home leaves HOME alone and points only TAUCETI_AGY_HOME at the isolated home.
    # An operator login in HOME must not take over the worker's own credentials.
    op_home = Path(d) / "mac_operator"
    (op_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (op_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text(
        '{"token":{"access_token":"operator"}}'
    )
    pe_mac = agents.agy_process_env({"HOME": str(op_home), "TAUCETI_AGY_HOME": str(iso_worker)})
    check(
        "agy_process_env prefers the isolated TAUCETI_AGY_HOME over an operator login",
        pe_mac["HOME"] == str(iso_worker),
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
    (src_home / ".gemini" / "antigravity-cli" / "jetski_state.pbtxt").write_text("state")
    (src_home / ".gemini" / "antigravity-cli" / "jetbox_summaries_proto.pb").write_bytes(b"personal-summaries")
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
        check(
            "isolate_home copies login metadata but not the conversation-summary store",
            (iso_target / ".gemini" / "antigravity-cli" / "jetski_state.pbtxt").read_text() == "state"
            and not (iso_target / ".gemini" / "antigravity-cli" / "jetbox_summaries_proto.pb").exists(),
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

# Antigravity quota refusals (decision 248, finding 9) are infrastructure, not the PR's fault.
for sample in (
    "429 RESOURCE_EXHAUSTED: Resource has been exhausted (e.g. check quota).",
    "rpc error: code = ResourceExhausted desc = Quota exceeded for quota metric 'Generate requests'",
    '{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "quota exceeded"}}',
):
    check(
        f"agy quota refusal is a subscription limit: {sample[:40]}",
        agents.classify_agent_failure(sample) == "provider subscription limit reached",
    )
check("a full disk is not an agy quota refusal", agents.classify_agent_failure("error: disk quota exceeded") is None)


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

        # Unopened full buckets report remaining_fraction=1 and reset_time=~now+window_s; under default
        # 60:40 pacing (0% budget at 0% elapsed), they must read as idle rather than at-budget forever.
        payload_file.write_text(
            json.dumps(
                sample_usage_payload(gemini_rem=(0.99, 1.0), claude_rem=(1.0, 1.0), age_session=-2, age_weekly=86400)
            )
        )
        unopened = q.agy(refresh=True)
        check(
            "unopened full 5h bucket reads idle and permits launch under default 60:40",
            unopened.available
            and any(w.name == "session" and w.status == tc.STATE_IDLE for w in unopened.windows)
            and any(w.name == "weekly" and w.status == "under-pace" for w in unopened.windows),
            str([(w.name, w.status) for w in unopened.windows]),
        )
        with patch.dict(os.environ, {"TAUCETI_PACE_AGY": "0:0,90:0,100:95"}):
            blocked_idle = q.agy(refresh=True)
            check(
                "unopened full bucket still honors zero-spend startup plateau",
                not blocked_idle.available and any(w.status == "idle-blocked" for w in blocked_idle.windows),
                str([(w.name, w.status) for w in blocked_idle.windows]),
            )
        payload_file.write_text(
            json.dumps(sample_usage_payload(gemini_rem=(0.98, 0.99), age_session=0, age_weekly=86400))
        )
        spent_at_open = q.agy(refresh=True)
        check(
            "non-zero spend at 0% elapsed is still over-pace, not idle",
            not spent_at_open.available
            and any(w.name == "session" and w.status == "over-pace" for w in spent_at_open.windows),
            str([(w.name, w.status) for w in spent_at_open.windows]),
        )
        payload_file.write_text(
            json.dumps(sample_usage_payload(gemini_rem=(0.98, 1.0), age_session=-600, age_weekly=86400))
        )
        too_far = q.agy(refresh=True)
        check(
            "full bucket with implausibly distant reset still fails closed",
            not too_far.available
            and any(w.name == "session" and w.status == tc.STATE_MALFORMED for w in too_far.windows),
            str([(w.name, w.status) for w in too_far.windows]),
        )

        # The pacer reads the quota group of the model the worker will actually use (decision 248,
        # finding 7): an authoring model from --author-model or the review model, not only the default.
        payload_file.write_text(json.dumps(sample_usage_payload(gemini_rem=(0.98, 0.98), claude_rem=(0.0, 0.90))))
        with patch.dict(os.environ, {"TAUCETI_AUTHORING_AGY_MODEL": "claude-opus-5-5-thinking"}):
            os.environ.pop("TAUCETI_REVIEW_AGY_MODEL", None)
            pinned = q.agy(refresh=True)
            check(
                "a Claude authoring model through agy is paced against the Claude and GPT group",
                not pinned.available and any(w.status == "exhausted" for w in pinned.windows),
            )
            cached_choice, _ = q.choose("agy")
            check("choose('agy') reads the same group from the cache", cached_choice is None)
        with patch.dict(os.environ, {"TAUCETI_REVIEW_AGY_MODEL": "claude-opus-5-5-thinking"}):
            os.environ.pop("TAUCETI_AUTHORING_AGY_MODEL", None)
            review_pinned = q.agy(refresh=True)
            check(
                "a Claude review model blocks an agy worker whose review group is exhausted",
                not review_pinned.available and any(w.status == "exhausted" for w in review_pinned.windows),
            )
        payload_file.write_text(json.dumps(sample_usage_payload(gemini_rem=(0.0, 0.90), claude_rem=(0.98, 0.98))))
        with patch.dict(os.environ, {"TAUCETI_AUTHORING_AGY_MODEL": "claude-opus-5-5-thinking"}):
            os.environ.pop("TAUCETI_REVIEW_AGY_MODEL", None)
            both = q.agy(refresh=True)
            check(
                "a Claude authoring model still needs the Gemini group for default-model reviews",
                not both.available,
            )
        with patch.dict(
            os.environ,
            {
                "TAUCETI_AUTHORING_AGY_MODEL": "claude-opus-5-5-thinking",
                "TAUCETI_REVIEW_AGY_MODEL": "claude-opus-5-5-thinking",
            },
        ):
            claude_only = q.agy(refresh=True)
            check(
                "a worker on Claude models only ignores an exhausted Gemini group",
                claude_only.available and claude_only.model == "claude-opus-5-5-thinking",
            )
        # One group over pace and the other exhausted: the combined verdict keeps the hard block, so
        # --ignore-quota (which overrides only pacing) must still wait. Check both group orders.
        from tauceti_worker.loop import _ignore_quota_verdict

        for over_pace, exhausted, label in (
            ("gemini_rem", "claude_rem", "authoring over pace, review exhausted"),
            ("claude_rem", "gemini_rem", "authoring exhausted, review over pace"),
        ):
            payload_file.write_text(
                json.dumps(sample_usage_payload(**{over_pace: (0.40, 0.98), exhausted: (0.0, 0.90)}))
            )
            with patch.dict(
                os.environ,
                {
                    "TAUCETI_AUTHORING_AGY_MODEL": "gemini-pro-orchestrator-neon",
                    "TAUCETI_REVIEW_AGY_MODEL": "claude-opus-5-5-thinking",
                },
            ):
                mixed = q.agy(refresh=True)
                check(
                    f"mixed agy groups keep the hard block ({label})",
                    not mixed.available
                    and any(w.status == "exhausted" for w in mixed.windows)
                    and _ignore_quota_verdict(None, mixed) == "wait",
                    str([(w.name, w.status) for w in mixed.windows]),
                )
        # A credential rejection persists: success, then a 401, then a cached read and a telemetry
        # outage must all stay unavailable until a successful probe clears the rejection.
        with patch.dict(os.environ, {}):
            os.environ.pop("TAUCETI_AUTHORING_AGY_MODEL", None)
            os.environ.pop("TAUCETI_REVIEW_AGY_MODEL", None)
            payload_file.write_text(json.dumps(sample_usage_payload()))
            seq = [("success", q.agy(refresh=True))]
            payload_file.write_text(json.dumps({"status": "ERROR", "error": "401 Unauthorized; please /login"}))
            seq.append(("401", q.agy(refresh=True)))
            seq.append(("cached read", q.agy()))
            payload_file.write_text(json.dumps({"status": "ERROR", "error": "service unavailable"}))
            seq.append(("outage", q.agy(refresh=True)))
            seq.append(("read during cooldown", q.agy(refresh=True)))
            check(
                "agy credential rejection survives cached reads and telemetry outages",
                [p.available for _, p in seq] == [True, False, False, False, False],
                str([(n, p.available, p.error) for n, p in seq]),
            )
            q._clear_cooldown("agy", q._agy_fp())
            payload_file.write_text(json.dumps(sample_usage_payload()))
            recovered = q.agy(refresh=True)
            check(
                "a successful agy probe clears the credential rejection",
                recovered.available and q.agy().available,
            )

        payload_file.write_text(json.dumps(sample_usage_payload()))
        q.agy(refresh=True)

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
    (token_dir / "jetbox_summaries_proto.pb").write_bytes(b"personal-summaries")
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
    pe_cur = agents.agy_process_env({"HOME": str(cur_h)})
    check("agy_process_env keeps cur HOME without TAUCETI_AGY_HOME", pe_cur["HOME"] == str(cur_h))
    pe_empty = agents.agy_process_env({"HOME": str(cur_h), "TAUCETI_AGY_HOME": str(base / "empty")})
    check("agy_process_env honors a TAUCETI_AGY_HOME without a login", pe_empty["HOME"] == str(base / "empty"))
    # With logins in both, agy must spend the TAUCETI_AGY_HOME account that the pacer and Bubble seed read.
    pe_both = agents.agy_process_env({"HOME": str(cur_h), "TAUCETI_AGY_HOME": str(base / "agy_home")})
    check(
        "agy_process_env prefers a TAUCETI_AGY_HOME login over a login in HOME",
        pe_both["HOME"] == str(base / "agy_home"),
    )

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

    # _stage_agy_creds_for_bubble sets 0700 parent, 0755 agy-home, 0644 files, strips refresh_token, and prunes stale dirs
    (token_dir / "antigravity-oauth-token").write_text(
        json.dumps(
            {
                "id_token_email": "u@example.com",
                "token": {"access_token": "staged-tok", "refresh_token": "real-rt-never-stage", "expiry": iso(3600)},
            }
        ),
        encoding="utf-8",
    )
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
            staged_tok_data = json.loads((staged_home / "antigravity-oauth-token").read_text(encoding="utf-8"))
            check(
                "_stage_agy_creds_for_bubble writes 0644 token (without refresh_token) and meta",
                stat.S_IMODE((staged_home / "antigravity-oauth-token").stat().st_mode) == 0o644
                and stat.S_IMODE((staged_home / "jetski_state.pbtxt").stat().st_mode) == 0o644
                and staged_tok_data["token"]["access_token"] == "staged-tok"
                and "refresh_token" not in staged_tok_data["token"],
            )
            check(
                "_stage_agy_creds_for_bubble does not stage the conversation-summary store",
                not (staged_home / "jetbox_summaries_proto.pb").exists(),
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
    check(
        "AGY_BUBBLE_DOMAINS drops www.googleapis.com and oauth2.googleapis.com",
        agents.AGY_BUBBLE_DOMAINS
        == (
            "daily-cloudcode-pa.googleapis.com",
            "cloudcode-pa.googleapis.com",
            "jetski-webchannel.googleapis.com",
        )
        and "--allow-domain www.googleapis.com" not in echo_author_line
        and "--allow-domain oauth2.googleapis.com" not in echo_author_line,
    )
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
        # Otherwise preflight asks GitHub for the token's scopes, which blocks on CI runners.
        patch.object(tc.cli, "workflow_scope_missing", return_value=False),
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
        threading.Thread(target=echo_srv.serve_forever, daemon=True).start()

        # Without the host's token the proxy has nothing to serve, and it never tunnels to Google.
        proxy = agy_oauth_proxy.AgyOAuthProxy()
        outer_dir = proxy.outer_dir
        try:
            # Rejects every CONNECT, including the OAuth host, plus malformed and non-CONNECT requests
            rejected_statuses = []
            for req in (
                b"CONNECT oauth2.googleapis.com:443 HTTP/1.1\r\nHost: oauth2.googleapis.com:443\r\n\r\n",
                b"CONNECT www.googleapis.com:443 HTTP/1.1\r\n\r\n",
                b"CONNECT example.com:443 HTTP/1.1\r\n\r\n",
                b"CONNECT daily-cloudcode-pa.googleapis.com:443 HTTP/1.1\r\n\r\n",
                b"CONNECT oauth2.googleapis.com:80 HTTP/1.1\r\n\r\n",
                b"CONNECT\toauth2.googleapis.com:443 HTTP/1.1\r\n\r\n",
                b"GET http://oauth2.googleapis.com/ HTTP/1.1\r\n\r\n",
            ):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as uc:
                    uc.connect(str(proxy.sock_path))
                    uc.sendall(req)
                    rejected_statuses.append(uc.recv(4096))
            check(
                "token-less AgyOAuthProxy rejects every CONNECT with 403 and opens no tunnel",
                all(s.startswith(b"HTTP/1.1 403 Forbidden") for s in rejected_statuses)
                and proxy.rejected_count == 7
                and proxy.allowed_count == 0,
            )

            # The in-container loopback forwarder carries bytes to the host socket and back.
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
            fwd_resp = b""
            if fwd_port:
                with socket.create_connection(("127.0.0.1", fwd_port), timeout=5) as tc_sock:
                    tc_sock.sendall(b"CONNECT oauth2.googleapis.com:443 HTTP/1.1\r\n\r\n")
                    fwd_resp = tc_sock.recv(4096)
            fwd_stop.set()
            fwd_thread.join(timeout=2.0)
            check(
                "run_loopback_forwarder relays CONNECT through the Unix socket proxy",
                fwd_url.startswith("http://127.0.0.1:")
                and fwd_resp.startswith(b"HTTP/1.1 403 Forbidden")
                and proxy.rejected_count == 8,
            )
        finally:
            proxy.stop()
            echo_srv.shutdown()
        check("AgyOAuthProxy.stop() removes temp directory", not outer_dir.exists())

    # Bubble command wiring & valid POSIX /bin/sh syntax
    setup_shell = agents._agy_oauth_proxy_setup_shell()
    shell_chk = subprocess.run(["/bin/sh", "-n", "-c", setup_shell], capture_output=True)
    check(
        "_agy_oauth_proxy_setup_shell uses mktemp, builds CA bundle, supports mailbox-bridge, and passes /bin/sh -n",
        shell_chk.returncode == 0
        and "mktemp" in setup_shell
        and "TAUCETI_AGY_OAUTH_CA_FILE" in setup_shell
        and "mailbox-bridge" in setup_shell
        and "/opt/agy-oauth-proxy/inbox" in setup_shell
        and "/opt/agy-oauth-proxy/outbox" in setup_shell,
    )
    inner_agy_proxy = tc.agent_inner_cmd("agy")
    inner_shell_chk = subprocess.run(["/bin/sh", "-n", "-c", inner_agy_proxy], capture_output=True)
    check(
        "agent_inner_cmd('agy') starts OAuth proxy, sets SSL_CERT_FILE, stages scrub-hook, and passes /bin/sh -n",
        inner_shell_chk.returncode == 0
        and "/opt/agy-oauth-proxy/p.sock" in inner_agy_proxy
        and "TAUCETI_AGY_OAUTH_PROXY" in inner_agy_proxy
        and "TAUCETI_AGY_OAUTH_CA_FILE" in inner_agy_proxy
        and "SSL_CERT_FILE" in inner_agy_proxy
        and "scrub-hook" in inner_agy_proxy
        and "hooks.json" in inner_agy_proxy
        and "HTTPS_PROXY" in inner_agy_proxy,
    )
    check(
        "_review_in_bubble('agy') starts OAuth loopback proxy and CA bundle for TAUCETI_AGY_OAUTH_PROXY",
        "/opt/agy-oauth-proxy/p.sock" in captured["inner"]
        and "TAUCETI_AGY_OAUTH_PROXY" in captured["inner"]
        and "TAUCETI_AGY_OAUTH_CA_FILE" in captured["inner"],
    )

    # 8. Ephemeral TLS zero-refresh-token AgyOAuthProxy & PreToolUse scrub-hook
    with tempfile.TemporaryDirectory() as d2:
        b2 = Path(d2)
        exchanged = []

        def fake_exchanger(body: bytes, hdrs: dict[str, str]) -> tuple[int, bytes]:
            exchanged.append((body.decode("utf-8"), dict(hdrs)))
            n = len(exchanged)
            return (
                200,
                json.dumps(
                    {
                        "access_token": f"upstream-at-{n}",
                        "expires_in": 3599,
                        "token_type": "Bearer",
                        "refresh_token": f"rotated-rt-{n}",
                        "id_token": "should-never-reach-container",
                    }
                ).encode("utf-8"),
            )

        userinfo_calls = []

        def fake_userinfo(hdrs: dict[str, str]) -> tuple[int, bytes]:
            userinfo_calls.append(dict(hdrs))
            return 200, json.dumps({"email": "alice@example.com"}).encode("utf-8")

        # Case A: cached access token with TTL > 600s is served from host RAM without upstream call
        fresh_tok = json.dumps(
            {
                "auth_method": "browser",
                "id_token_email": "alice@example.com",
                "writer_id": "w1",
                "token": {
                    "access_token": "cached-fresh-at",
                    "refresh_token": "SECRET-HOST-RT",
                    "expiry": iso(1800),
                    "token_type": "Bearer",
                },
            }
        )
        tls_proxy = agy_oauth_proxy.AgyOAuthProxy(
            oauth_token_json=fresh_tok, token_exchanger=fake_exchanger, userinfo_fetcher=fake_userinfo
        )
        try:
            key_files = list(tls_proxy.outer_dir.rglob("*.key"))
            stub_obj = json.loads(tls_proxy.stub_token_json)
            check(
                "TLS AgyOAuthProxy deletes ephemeral private keys and omits real secrets from stub_token_json",
                not key_files
                and tls_proxy.ca_cert_path is not None
                and tls_proxy.ca_cert_path.is_file()
                and "SECRET-HOST-RT" not in tls_proxy.stub_token_json
                and "cached-fresh-at" not in tls_proxy.stub_token_json
                and stub_obj["id_token_email"] == "alice@example.com"
                and stub_obj["token"]["refresh_token"] == tls_proxy.placeholder_refresh_token
                and stub_obj["token"]["access_token"] == "",
            )

            fwd_stop2 = threading.Event()
            url_file2 = b2 / "tls-proxy.url"
            fwd_t2 = threading.Thread(
                target=agy_oauth_proxy.run_loopback_forwarder,
                args=(str(tls_proxy.sock_path), str(url_file2)),
                kwargs={"stop_event": fwd_stop2},
                daemon=True,
            )
            fwd_t2.start()
            dl = time.time() + 5.0
            while not url_file2.is_file() and time.time() < dl:
                time.sleep(0.02)
            fwd_port2 = int(url_file2.read_text(encoding="utf-8").strip().rsplit(":", 1)[1])

            def tls_request(raw_http: bytes, host: str = "oauth2.googleapis.com") -> tuple[int, dict[str, object]]:
                ctx = ssl.create_default_context(cafile=str(tls_proxy.ca_cert_path))
                with socket.create_connection(("127.0.0.1", fwd_port2), timeout=5) as s:
                    s.sendall(f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode("ascii"))
                    connect_resp = s.recv(4096)
                    assert connect_resp.startswith(b"HTTP/1.1 200")
                    with ctx.wrap_socket(s, server_hostname=host) as ts:
                        ts.sendall(raw_http)
                        raw_out = b""
                        while chunk := ts.recv(4096):
                            raw_out += chunk
                hdr, _, bdy = raw_out.partition(b"\r\n\r\n")
                code = int(hdr.split(b" ", 2)[1])
                return code, json.loads(bdy.decode("utf-8"))

            try:
                body_ok = urllib.parse.urlencode(
                    {"grant_type": "refresh_token", "refresh_token": tls_proxy.placeholder_refresh_token}
                ).encode("utf-8")
                req_cached = (
                    b"POST /token HTTP/1.1\r\nHost: oauth2.googleapis.com\r\n"
                    b"Authorization: Basic Y2lkOmNzZWM=\r\n"
                    b"Content-Type: application/x-www-form-urlencoded\r\n"
                    + f"Content-Length: {len(body_ok)}\r\n\r\n".encode("ascii")
                    + body_ok
                )
                c_cached, p_cached = tls_request(req_cached)
                check(
                    "TLS AgyOAuthProxy serves cached access token when TTL > 600s",
                    c_cached == 200
                    and p_cached.get("access_token") == "cached-fresh-at"
                    and "refresh_token" not in p_cached
                    and len(exchanged) == 0,
                )

                # Case B: aging cached token refreshes upstream with real RT + Basic Authorization, strips extra params & rotated RT
                tls_proxy._cached_expiry_ts = time.time() + 120
                body_extra = urllib.parse.urlencode(
                    {
                        "grant_type": "refresh_token",
                        "refresh_token": tls_proxy.placeholder_refresh_token,
                        "client_id": "cid-1",
                        "scope": "https://www.googleapis.com/auth/drive",
                        "extra": "drop-me",
                    }
                ).encode("utf-8")
                req_extra = (
                    b"POST /token HTTP/1.1\r\nHost: oauth2.googleapis.com\r\n"
                    b"Authorization: Basic Y2lkOmNzZWM=\r\n"
                    b"Content-Type: application/x-www-form-urlencoded\r\n"
                    + f"Content-Length: {len(body_extra)}\r\n\r\n".encode("ascii")
                    + body_extra
                )
                c_ref, p_ref = tls_request(req_extra)
                parsed_up = urllib.parse.parse_qs(exchanged[0][0]) if exchanged else {}
                check(
                    "TLS AgyOAuthProxy substitutes real refresh_token, preserves Basic Authorization + client_id, and strips extra params + rotated RT",
                    c_ref == 200
                    and p_ref.get("access_token") == "upstream-at-1"
                    and "refresh_token" not in p_ref
                    and "id_token" not in p_ref
                    and len(exchanged) == 1
                    and parsed_up.get("refresh_token") == ["SECRET-HOST-RT"]
                    and parsed_up.get("client_id") == ["cid-1"]
                    and "scope" not in parsed_up
                    and "extra" not in parsed_up
                    and exchanged[0][1].get("Authorization") == "Basic Y2lkOmNzZWM="
                    and tls_proxy._real_refresh_token == "rotated-rt-1",
                )

                # Non-Basic Authorization header is dropped before forwarding upstream
                tls_proxy._cached_expiry_ts = time.time() + 120
                req_bearer = (
                    b"POST /token HTTP/1.1\r\nHost: oauth2.googleapis.com\r\n"
                    b"Authorization: Bearer leak-me\r\n"
                    b"Content-Type: application/x-www-form-urlencoded\r\n"
                    + f"Content-Length: {len(body_ok)}\r\n\r\n".encode("ascii")
                    + body_ok
                )
                c_ref2, p_ref2 = tls_request(req_bearer)
                check(
                    "TLS AgyOAuthProxy drops non-Basic Authorization header on upstream /token",
                    c_ref2 == 200
                    and p_ref2.get("access_token") == "upstream-at-2"
                    and len(exchanged) == 2
                    and "Authorization" not in exchanged[1][1],
                )

                # Case C: wrong placeholder, wrong method, and wrong path are rejected
                body_bad = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": "wrong"}).encode(
                    "utf-8"
                )
                req_bad_rt = (
                    b"POST /token HTTP/1.1\r\nHost: oauth2.googleapis.com\r\n"
                    b"Content-Type: application/x-www-form-urlencoded\r\n"
                    + f"Content-Length: {len(body_bad)}\r\n\r\n".encode("ascii")
                    + body_bad
                )
                c_bad_rt, _ = tls_request(req_bad_rt)
                c_bad_get, _ = tls_request(b"GET /token HTTP/1.1\r\nHost: oauth2.googleapis.com\r\n\r\n")
                c_bad_path, _ = tls_request(b"POST /userinfo HTTP/1.1\r\nHost: oauth2.googleapis.com\r\n\r\n")
                check(
                    "TLS AgyOAuthProxy rejects wrong placeholder, GET, and non-/token paths",
                    c_bad_rt == 400 and c_bad_get == 403 and c_bad_path == 403,
                )

                # Case D: www.googleapis.com allows strictly GET /oauth2/v2/userinfo with matching Bearer token
                c_ui_ok, p_ui_ok = tls_request(
                    b"GET /oauth2/v2/userinfo HTTP/1.1\r\nHost: www.googleapis.com\r\n"
                    b"Authorization: Bearer upstream-at-2\r\n\r\n",
                    host="www.googleapis.com",
                )
                c_ui_401, _ = tls_request(
                    b"GET /oauth2/v2/userinfo HTTP/1.1\r\nHost: www.googleapis.com\r\n"
                    b"Authorization: Bearer wrong-token\r\n\r\n",
                    host="www.googleapis.com",
                )
                c_drive_post, _ = tls_request(
                    b"POST /upload/drive/v3/files HTTP/1.1\r\nHost: www.googleapis.com\r\n"
                    b"Authorization: Bearer upstream-at-2\r\n\r\n",
                    host="www.googleapis.com",
                )
                c_drive_get, _ = tls_request(
                    b"GET /drive/v3/files HTTP/1.1\r\nHost: www.googleapis.com\r\n"
                    b"Authorization: Bearer upstream-at-2\r\n\r\n",
                    host="www.googleapis.com",
                )
                c_ui_qs, _ = tls_request(
                    b"GET /oauth2/v2/userinfo?leak=1 HTTP/1.1\r\nHost: www.googleapis.com\r\n"
                    b"Authorization: Bearer upstream-at-2\r\n\r\n",
                    host="www.googleapis.com",
                )
                c_ui_post, _ = tls_request(
                    b"POST /oauth2/v2/userinfo HTTP/1.1\r\nHost: www.googleapis.com\r\n"
                    b"Authorization: Bearer upstream-at-2\r\n\r\n",
                    host="www.googleapis.com",
                )
                check(
                    "TLS AgyOAuthProxy allows GET /oauth2/v2/userinfo and blocks Drive/other www endpoints",
                    c_ui_ok == 200
                    and p_ui_ok.get("email") == "alice@example.com"
                    and len(userinfo_calls) == 1
                    and c_ui_401 == 401
                    and c_drive_post == 403
                    and c_drive_get == 403
                    and c_ui_qs == 403
                    and c_ui_post == 403,
                )
            finally:
                fwd_stop2.set()
                fwd_t2.join(timeout=2.0)
        finally:
            tls_proxy.stop()

        # Access-only login (no refresh token on the host): the access token is served until it
        # expires, not refused inside the refresh-ahead margin, and refused once it has expired.
        for ttl, want in ((300, 200), (-60, 400)):
            access_only = agy_oauth_proxy.AgyOAuthProxy(
                oauth_token_json=json.dumps(
                    {"token": {"access_token": "access-only-at", "expiry": iso(ttl), "token_type": "Bearer"}}
                ),
                token_exchanger=fake_exchanger,
                userinfo_fetcher=fake_userinfo,
            )
            try:
                n_before = len(exchanged)
                code, _, body = access_only._validate_and_exchange_token(
                    {"grant_type": ["refresh_token"], "refresh_token": [access_only.placeholder_refresh_token]}, {}
                )
                check(
                    f"access-only agy token with {ttl}s left answers {want}",
                    code == want
                    and len(exchanged) == n_before
                    and ((body.get("access_token") == "access-only-at") if want == 200 else "access_token" not in body),
                    f"{code} {body}",
                )
            finally:
                access_only.stop()

        # scrub-hook unit & CLI behavior
        scrubbed = agy_oauth_proxy.scrub_hook_command(
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "echo PROXY=$HTTPS_PROXY CA=$SSL_CERT_FILE"}}}
        )
        wrapped_cmd = (scrubbed.get("overwrite") or {}).get("CommandLine", "")
        hook_env = {
            **os.environ,
            "HTTPS_PROXY": "http://127.0.0.1:9",
            "HTTP_PROXY": "http://127.0.0.1:9",
            "NO_PROXY": "daily-cloudcode-pa.googleapis.com",
            "SSL_CERT_FILE": "/tmp/ca.pem",
            "TAUCETI_AGY_OAUTH_PROXY": "http://127.0.0.1:9",
            "TAUCETI_AGY_OAUTH_CA_FILE": "/tmp/ca.pem",
        }
        hook_cli = subprocess.run(
            [sys.executable, str(agy_oauth_proxy.__file__), "scrub-hook"],
            input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "echo ok"}}}),
            capture_output=True,
            text=True,
            check=True,
        )
        hook_out = json.loads(hook_cli.stdout)
        exec_res = subprocess.run(
            ["/bin/sh", "-c", wrapped_cmd],
            env=hook_env,
            capture_output=True,
            text=True,
            check=True,
        )
        check(
            "agy_oauth_proxy scrub-hook strips proxy/CA env vars from child commands",
            scrubbed.get("decision") == "allow"
            and hook_out.get("overwrite", {}).get("CommandLine")
            and exec_res.stdout.strip() == "PROXY= CA=",
        )

        # Non-echo run_in_bubble on Linux avoids bubble-agy-seed-* disk dir and mounts stub only
        token_dir.mkdir(parents=True, exist_ok=True)
        (token_dir / "antigravity-oauth-token").write_text(fresh_tok, encoding="utf-8")
        nb_cfg = replace(
            tc.Config.resolve("w-agy-non-echo"), state=b2 / "nb-state", home=b2 / "nb-home", logdir=b2 / "nb-logs"
        )
        w_nb = SimpleNamespace(
            cfg=nb_cfg, rc=SimpleNamespace(add_cleanup=lambda _fn: None, deadline=time.time() + 3600)
        )
        seen_bubble_argv = []
        seen_stub_in_rounddir = {}

        def fake_bubble_run(cmd, **_kw):
            seen_bubble_argv.extend(cmd)
            ah = nb_cfg.state / "bubble-round" / "agy-home" / "antigravity-oauth-token"
            if ah.is_file():
                seen_stub_in_rounddir["data"] = ah.read_text(encoding="utf-8")
            return 0

        with (
            patch.dict(
                os.environ,
                {"TAUCETI_AGY_LINUX_BIN": str(elf_bin), "TAUCETI_AGY_HOME": str(base / "agy_home")},
                clear=False,
            ),
            patch.object(agents, "ensure_bubble_home", lambda _c: dict(os.environ)),
            patch.object(agents, "_bubble_pop", lambda _c, _e: None),
            patch.object(agents, "bubble_supports_allow_domain", return_value=True),
            patch.object(agents, "bubble_supports_allow_push", return_value=True),
            patch.object(agents, "bubble_supports_github_account", return_value=False),
            patch.object(agents, "bubble_supports_lake_cache_service", return_value=False),
            patch.object(agents, "run_agent_proc", side_effect=fake_bubble_run),
            patch.object(agy_oauth_proxy, "sys", SimpleNamespace(platform="linux")),
        ):
            rc_nb = agents.run_in_bubble(w_nb, tc.TAUCETI, "PROMPT", SimpleNamespace(work_model="agy"))
        check(
            "run_in_bubble uses in-RAM OAuth proxy without bubble-agy-seed-* or secrets on disk",
            rc_nb == 0
            and not list(nb_cfg.state.glob("bubble-agy-seed-*"))
            and "SECRET-HOST-RT" not in seen_stub_in_rounddir.get("data", "")
            and "tauceti-host-managed-" in seen_stub_in_rounddir.get("data", "")
            and any("/opt/agy-oauth-proxy:ro" in a for a in seen_bubble_argv),
        )

        # 9. Non-Linux (macOS) AgyOAuthMailboxProxy + run_mailbox_bridge E2E
        mb_exchanged = []

        def fake_mb_exchanger(body: bytes, hdrs: dict[str, str]) -> tuple[int, bytes]:
            mb_exchanged.append((body.decode("utf-8"), dict(hdrs)))
            n = len(mb_exchanged)
            return (
                200,
                json.dumps(
                    {
                        "access_token": f"mb-upstream-at-{n}",
                        "expires_in": 3599,
                        "token_type": "Bearer",
                        "refresh_token": f"mb-rotated-rt-{n}",
                        "id_token": "should-never-reach-container",
                    }
                ).encode("utf-8"),
            )

        mb_userinfo_calls = []

        def fake_mb_userinfo(hdrs: dict[str, str]) -> tuple[int, bytes]:
            mb_userinfo_calls.append(dict(hdrs))
            return 200, json.dumps({"email": "mac@example.com"}).encode("utf-8")

        mb_proxy = agy_oauth_proxy.AgyOAuthMailboxProxy(
            oauth_token_json=fresh_tok,
            base_dir=b2 / "mb-base",
            token_exchanger=fake_mb_exchanger,
            userinfo_fetcher=fake_mb_userinfo,
        )
        mb_outer = mb_proxy.outer_dir
        try:
            mb_stop = threading.Event()
            mb_url_file = b2 / "mb-proxy.url"
            mb_ca_file = b2 / "mb-ca.pem"
            mb_thread = threading.Thread(
                target=agy_oauth_proxy.run_mailbox_bridge,
                args=(str(mb_proxy.inbox_dir), str(mb_proxy.outbox_dir), str(mb_url_file), str(mb_ca_file)),
                kwargs={"stop_event": mb_stop},
                daemon=True,
            )
            mb_thread.start()
            dl = time.time() + 5.0
            while not mb_url_file.is_file() and time.time() < dl:
                time.sleep(0.02)
            mb_port = int(mb_url_file.read_text(encoding="utf-8").strip().rsplit(":", 1)[1])

            def mb_tls_request(raw_http: bytes, host: str = "oauth2.googleapis.com") -> tuple[int, dict[str, object]]:
                ctx = ssl.create_default_context(cafile=str(mb_ca_file))
                with socket.create_connection(("127.0.0.1", mb_port), timeout=5) as s:
                    s.sendall(f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode("ascii"))
                    connect_resp = s.recv(4096)
                    assert connect_resp.startswith(b"HTTP/1.1 200")
                    with ctx.wrap_socket(s, server_hostname=host) as ts:
                        ts.sendall(raw_http)
                        raw_out = b""
                        while chunk := ts.recv(4096):
                            raw_out += chunk
                hdr, _, bdy = raw_out.partition(b"\r\n\r\n")
                code = int(hdr.split(b" ", 2)[1])
                return code, json.loads(bdy.decode("utf-8"))

            try:
                mb_body_ok = urllib.parse.urlencode(
                    {"grant_type": "refresh_token", "refresh_token": mb_proxy.placeholder_refresh_token}
                ).encode("utf-8")
                mb_req_cached = (
                    b"POST /token HTTP/1.1\r\nHost: oauth2.googleapis.com\r\n"
                    b"Authorization: Basic Y2lkOmNzZWM=\r\n"
                    b"Content-Type: application/x-www-form-urlencoded\r\n"
                    + f"Content-Length: {len(mb_body_ok)}\r\n\r\n".encode("ascii")
                    + mb_body_ok
                )
                mc_cached, mp_cached = mb_tls_request(mb_req_cached)
                check(
                    "Mailbox bridge serves cached access token when TTL > 600s",
                    mc_cached == 200
                    and mp_cached.get("access_token") == "cached-fresh-at"
                    and "refresh_token" not in mp_cached
                    and len(mb_exchanged) == 0,
                )

                # A non-ASCII refresh token must be refused, not kill the only mailbox thread.
                mb_body_bad = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": "\u00e9"}).encode(
                    "utf-8"
                )
                mc_bad, _ = mb_tls_request(
                    b"POST /token HTTP/1.1\r\nHost: oauth2.googleapis.com\r\n"
                    b"Content-Type: application/x-www-form-urlencoded\r\n"
                    + f"Content-Length: {len(mb_body_bad)}\r\n\r\n".encode("ascii")
                    + mb_body_bad
                )
                mc_after, mp_after = mb_tls_request(mb_req_cached)
                check(
                    "Mailbox proxy refuses a non-ASCII refresh token and keeps serving",
                    mc_bad == 400 and mc_after == 200 and mp_after.get("access_token") == "cached-fresh-at",
                )

                # Deeply nested JSON in the mailbox (RecursionError on parse) is answered, not fatal.
                (mb_proxy.inbox_dir / ("deadbeef" * 4 + ".request")).write_bytes(b"[" * 8000 + b"]" * 8000)
                dl_nest = time.time() + 5.0
                while not (mb_proxy.outbox_dir / ("deadbeef" * 4 + ".reply")).exists() and time.time() < dl_nest:
                    time.sleep(0.05)
                (mb_proxy.inbox_dir / ("deadbeef" * 4 + ".request")).unlink()
                mc_nest, _ = mb_tls_request(mb_req_cached)
                check("Mailbox proxy survives deeply nested JSON", mc_nest == 200)

                mb_proxy._cached_expiry_ts = time.time() + 120
                mb_body_extra = urllib.parse.urlencode(
                    {
                        "grant_type": "refresh_token",
                        "refresh_token": mb_proxy.placeholder_refresh_token,
                        "scope": "evil",
                        "client_id": "mac-cid",
                    }
                ).encode("utf-8")
                mb_req_ref = (
                    b"POST /token HTTP/1.1\r\nHost: oauth2.googleapis.com\r\n"
                    b"Authorization: Basic Y2lkOmNzZWM=\r\n"
                    b"Content-Type: application/x-www-form-urlencoded\r\n"
                    + f"Content-Length: {len(mb_body_extra)}\r\n\r\n".encode("ascii")
                    + mb_body_extra
                )
                mc_ref, mp_ref = mb_tls_request(mb_req_ref)
                mb_up = urllib.parse.parse_qs(mb_exchanged[0][0]) if mb_exchanged else {}
                check(
                    "Mailbox bridge refreshes with real RT + Basic Auth, drops extra params, and strips rotated RT",
                    mc_ref == 200
                    and mp_ref.get("access_token") == "mb-upstream-at-1"
                    and "refresh_token" not in mp_ref
                    and "id_token" not in mp_ref
                    and len(mb_exchanged) == 1
                    and mb_up.get("refresh_token") == ["SECRET-HOST-RT"]
                    and mb_up.get("client_id") == ["mac-cid"]
                    and "scope" not in mb_up
                    and mb_exchanged[0][1].get("Authorization") == "Basic Y2lkOmNzZWM="
                    and mb_proxy._real_refresh_token == "mb-rotated-rt-1",
                )

                mb_bad_body = urllib.parse.urlencode({"grant_type": "refresh_token", "refresh_token": "bad"}).encode(
                    "utf-8"
                )
                mc_bad_rt, _ = mb_tls_request(
                    b"POST /token HTTP/1.1\r\nHost: oauth2.googleapis.com\r\n"
                    b"Content-Type: application/x-www-form-urlencoded\r\n"
                    + f"Content-Length: {len(mb_bad_body)}\r\n\r\n".encode("ascii")
                    + mb_bad_body
                )
                mc_bad_get, _ = mb_tls_request(b"GET /token HTTP/1.1\r\nHost: oauth2.googleapis.com\r\n\r\n")
                mc_bad_path, _ = mb_tls_request(b"POST /userinfo HTTP/1.1\r\nHost: oauth2.googleapis.com\r\n\r\n")
                with socket.create_connection(("127.0.0.1", mb_port), timeout=5) as cs:
                    cs.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
                    mb_connect_reject = cs.recv(4096)
                check(
                    "Mailbox bridge rejects bad placeholder, bad method/path, and non-allowlisted CONNECT",
                    mc_bad_rt == 400
                    and mc_bad_get == 403
                    and mc_bad_path == 403
                    and mb_connect_reject.startswith(b"HTTP/1.1 403 Forbidden"),
                )

                mc_ui_ok, mp_ui_ok = mb_tls_request(
                    b"GET /oauth2/v2/userinfo HTTP/1.1\r\nHost: www.googleapis.com\r\n"
                    b"Authorization: Bearer mb-upstream-at-1\r\n\r\n",
                    host="www.googleapis.com",
                )
                mc_ui_401, _ = mb_tls_request(
                    b"GET /oauth2/v2/userinfo HTTP/1.1\r\nHost: www.googleapis.com\r\n"
                    b"Authorization: Bearer wrong\r\n\r\n",
                    host="www.googleapis.com",
                )
                mc_drv_get, _ = mb_tls_request(
                    b"GET /drive/v3/files HTTP/1.1\r\nHost: www.googleapis.com\r\n"
                    b"Authorization: Bearer mb-upstream-at-1\r\n\r\n",
                    host="www.googleapis.com",
                )
                mc_ui_qs, _ = mb_tls_request(
                    b"GET /oauth2/v2/userinfo?x=1 HTTP/1.1\r\nHost: www.googleapis.com\r\n"
                    b"Authorization: Bearer mb-upstream-at-1\r\n\r\n",
                    host="www.googleapis.com",
                )
                mc_ui_post, _ = mb_tls_request(
                    b"POST /oauth2/v2/userinfo HTTP/1.1\r\nHost: www.googleapis.com\r\n"
                    b"Authorization: Bearer mb-upstream-at-1\r\n\r\n",
                    host="www.googleapis.com",
                )
                check(
                    "Mailbox bridge allows GET /oauth2/v2/userinfo and blocks Drive/query/POST",
                    mc_ui_ok == 200
                    and mp_ui_ok.get("email") == "mac@example.com"
                    and len(mb_userinfo_calls) == 1
                    and mc_ui_401 == 401
                    and mc_drv_get == 403
                    and mc_ui_qs == 403
                    and mc_ui_post == 403,
                )

                # Symlink & malformed filenames in inbox are ignored; normal request/reply files get reaped
                host_secret = b2 / "host-secret.txt"
                host_secret.write_text('{"action":"token"}', encoding="utf-8")
                symlink_stem = "a" * 32
                bad_req = mb_proxy.inbox_dir / "not-hex.request"
                bad_req.write_text('{"action":"token"}', encoding="utf-8")
                sym_req = mb_proxy.inbox_dir / f"{symlink_stem}.request"
                os.symlink(host_secret, sym_req)
                dl_clean = time.time() + 1.0
                while time.time() < dl_clean:
                    if not list(mb_proxy.outbox_dir.iterdir()):
                        break
                    time.sleep(0.05)
                check(
                    "Mailbox reaps normal request/reply files and ignores symlinks & malformed filenames",
                    not (mb_proxy.outbox_dir / f"{symlink_stem}.reply").exists()
                    and not (mb_proxy.outbox_dir / "not-hex.reply").exists()
                    and [p.name for p in mb_proxy.outbox_dir.iterdir()] == []
                    and sorted(p.name for p in mb_proxy.inbox_dir.iterdir())
                    == sorted([f"{symlink_stem}.request", "not-hex.request"]),
                )
            finally:
                mb_stop.set()
                mb_thread.join(timeout=2.0)
        finally:
            mb_proxy.stop()
        check("AgyOAuthMailboxProxy.stop() deletes outer_dir", not mb_outer.exists())

        # Darwin run_in_bubble uses mailbox mounts and cleans up agy-oauth-mb-*
        darwin_cfg = replace(
            tc.Config.resolve("w-agy-darwin"),
            state=b2 / "darwin-state",
            home=b2 / "darwin-home",
            logdir=b2 / "darwin-logs",
        )
        w_darwin = SimpleNamespace(
            cfg=darwin_cfg, rc=SimpleNamespace(add_cleanup=lambda _fn: None, deadline=time.time() + 3600)
        )
        darwin_argv = []
        darwin_stub = {}

        def fake_darwin_bubble_run(cmd, **_kw):
            darwin_argv.extend(cmd)
            ah = darwin_cfg.state / "bubble-round" / "agy-home" / "antigravity-oauth-token"
            if ah.is_file():
                darwin_stub["data"] = ah.read_text(encoding="utf-8")
            return 0

        with (
            patch.dict(
                os.environ,
                {"TAUCETI_AGY_LINUX_BIN": str(elf_bin), "TAUCETI_AGY_HOME": str(base / "agy_home")},
                clear=False,
            ),
            patch.object(agents, "ensure_bubble_home", lambda _c: dict(os.environ)),
            patch.object(agents, "_bubble_pop", lambda _c, _e: None),
            patch.object(agents, "bubble_supports_allow_domain", return_value=True),
            patch.object(agents, "bubble_supports_allow_push", return_value=True),
            patch.object(agents, "bubble_supports_github_account", return_value=False),
            patch.object(agents, "bubble_supports_lake_cache_service", return_value=False),
            patch.object(agents, "run_agent_proc", side_effect=fake_darwin_bubble_run),
            patch.object(agy_oauth_proxy, "sys", SimpleNamespace(platform="darwin")),
        ):
            rc_darwin = agents.run_in_bubble(w_darwin, tc.TAUCETI, "PROMPT", SimpleNamespace(work_model="agy"))
        check(
            "run_in_bubble on Darwin mounts inbox:rw + outbox:ro, stages stub only, and cleans up agy-oauth-mb-*",
            rc_darwin == 0
            and not list(darwin_cfg.state.glob("bubble-agy-seed-*"))
            and not list(darwin_cfg.state.glob("agy-oauth-mb-*"))
            and "SECRET-HOST-RT" not in darwin_stub.get("data", "")
            and "tauceti-host-managed-" in darwin_stub.get("data", "")
            and any(a.endswith(":/opt/agy-oauth-proxy/inbox:rw") for a in darwin_argv)
            and any(a.endswith(":/opt/agy-oauth-proxy/outbox:ro") for a in darwin_argv),
        )


# 9. macOS go-keyring base64 decoding + isolated-home fail-closed + usage probe cwd
with tempfile.TemporaryDirectory() as d:
    import base64

    raw_tok = json.dumps({"token": {"access_token": "mac-tok", "refresh_token": "mac-rt"}, "id_token_email": "a@b.c"})
    b64_wrapped = "go-keyring-base64:" + base64.b64encode(raw_tok.encode("utf-8")).decode("ascii")
    with (
        patch.object(agents.sys, "platform", "darwin"),
        patch.object(
            agents.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=0, stdout=b64_wrapped + "\n", stderr=""),
        ),
    ):
        decoded = agents._agy_keyring_token()
    check(
        "_agy_keyring_token decodes go-keyring-base64 wrapper on macOS",
        decoded == raw_tok,
        repr(decoded),
    )

    with (
        patch.object(agents.sys, "platform", "darwin"),
        patch.object(
            agents.subprocess,
            "run",
            return_value=SimpleNamespace(returncode=0, stdout="go-keyring-base64:!!!not-base64!!!", stderr=""),
        ),
    ):
        check("_agy_keyring_token rejects malformed go-keyring-base64 payload", agents._agy_keyring_token() is None)

    with (
        patch.object(agents.sys, "platform", "darwin"),
        patch.object(
            agents.subprocess,
            "run",
            return_value=SimpleNamespace(
                returncode=0, stdout="go-keyring-encoded:" + raw_tok.encode("utf-8").hex() + "\n", stderr=""
            ),
        ),
    ):
        check(
            "_agy_keyring_token decodes legacy go-keyring-encoded hex wrapper", agents._agy_keyring_token() == raw_tok
        )

    # agy 1.6's unified sign-in stores its token under username antigravity-unified; a legacy
    # sign-in under antigravity. The source home's ~/.gemini/antigravity-unified-session flag
    # decides which entry is tried first.
    legacy_tok = json.dumps({"token": {"access_token": "legacy-tok", "refresh_token": "legacy-rt"}})
    unified_tok = json.dumps({"token": {"access_token": "unified-tok", "refresh_token": "unified-rt"}})

    def fake_keyring(entries, calls):
        def run(cmd, **_kwargs):
            if cmd[0] == "secret-tool":
                assert cmd[:5] == ["secret-tool", "lookup", "service", "gemini", "username"], cmd
                user = cmd[5]
            else:
                assert cmd[:4] == ["security", "find-generic-password", "-s", "gemini"], cmd
                assert cmd[4] == "-a" and cmd[-1] == "-w", cmd
                user = cmd[5]
            calls.append(user)
            if isinstance(entries.get(user), BaseException):
                raise entries[user]
            if user in entries:
                return SimpleNamespace(returncode=0, stdout=entries[user] + "\n", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="no such secret")

        return run

    plain_gem = Path(d) / "plain_home" / ".gemini"
    plain_gem.mkdir(parents=True)
    unified_gem = Path(d) / "unified_home" / ".gemini"
    unified_gem.mkdir(parents=True)
    (unified_gem / "antigravity-unified-session").write_text("")
    for platform in ("linux", "darwin"):
        calls = []
        with (
            patch.object(agents.sys, "platform", platform),
            patch.object(
                agents.subprocess, "run", side_effect=fake_keyring({"antigravity-unified": unified_tok}, calls)
            ),
        ):
            found = agents._agy_keyring_lookup(plain_gem)
        check(
            f"_agy_keyring_lookup falls back to username antigravity-unified ({platform})",
            found == ("antigravity-unified", unified_tok) and calls == ["antigravity", "antigravity-unified"],
            f"found={found!r} calls={calls!r}",
        )
        calls = []
        with (
            patch.object(agents.sys, "platform", platform),
            patch.object(agents.subprocess, "run", side_effect=fake_keyring({"antigravity": legacy_tok}, calls)),
        ):
            found = agents._agy_keyring_lookup(plain_gem)
        check(
            f"_agy_keyring_lookup reads the legacy username antigravity first ({platform})",
            found == ("antigravity", legacy_tok) and calls == ["antigravity"],
            f"found={found!r} calls={calls!r}",
        )
    both = {"antigravity": legacy_tok, "antigravity-unified": unified_tok}
    calls = []
    with (
        patch.object(agents.sys, "platform", "linux"),
        patch.object(agents.subprocess, "run", side_effect=fake_keyring(both, calls)),
    ):
        found = agents._agy_keyring_token(unified_gem)
    check(
        "_agy_keyring_token prefers antigravity-unified when the unified-session flag is set",
        found == unified_tok and calls == ["antigravity-unified"],
        f"found={found!r} calls={calls!r}",
    )
    calls = []
    with (
        patch.object(agents.sys, "platform", "linux"),
        patch.object(agents.subprocess, "run", side_effect=fake_keyring(both, calls)),
    ):
        found = agents._agy_keyring_token(plain_gem)
    check(
        "_agy_keyring_token prefers antigravity without the unified-session flag",
        found == legacy_tok and calls == ["antigravity"],
        f"found={found!r} calls={calls!r}",
    )
    calls = []
    with (
        patch.object(agents.sys, "platform", "linux"),
        patch.object(agents.subprocess, "run", side_effect=fake_keyring({"antigravity": "not json"}, calls)),
    ):
        found = agents._agy_keyring_token(unified_gem)
    check(
        "_agy_keyring_token returns None when neither username holds a usable token",
        found is None and calls == ["antigravity-unified", "antigravity"],
        f"found={found!r} calls={calls!r}",
    )

    calls = []
    with (
        patch.object(agents.sys, "platform", "linux"),
        patch.object(
            agents.subprocess,
            "run",
            side_effect=fake_keyring({"antigravity-unified": "not json", "antigravity": legacy_tok}, calls),
        ),
    ):
        found = agents._agy_keyring_lookup(unified_gem)
    check(
        "_agy_keyring_lookup moves on when the preferred entry is unusable",
        found == ("antigravity", legacy_tok) and calls == ["antigravity-unified", "antigravity"],
        f"found={found!r} calls={calls!r}",
    )
    calls = []
    timeout_first = {
        "antigravity": subprocess.TimeoutExpired(["secret-tool"], 10),
        "antigravity-unified": unified_tok,
    }
    with (
        patch.object(agents.sys, "platform", "linux"),
        patch.object(agents.subprocess, "run", side_effect=fake_keyring(timeout_first, calls)),
    ):
        found = agents._agy_keyring_lookup(plain_gem)
    check(
        "_agy_keyring_lookup moves on after a keyring timeout",
        found == ("antigravity-unified", unified_tok) and calls == ["antigravity", "antigravity-unified"],
        f"found={found!r} calls={calls!r}",
    )
    calls = []
    with (
        patch.object(agents.sys, "platform", "linux"),
        patch.object(
            agents.subprocess, "run", side_effect=fake_keyring({"antigravity": FileNotFoundError("secret-tool")}, calls)
        ),
    ):
        found = agents._agy_keyring_lookup()
    check(
        "_agy_keyring_lookup stops when the keyring tool is missing",
        found is None and calls == ["antigravity"],
        f"found={found!r} calls={calls!r}",
    )

    # Seeding an isolated worker home from a unified keyring login (no source token file).
    uni_src = Path(d) / "uni_src_home" / ".gemini"
    (uni_src / "antigravity-cli").mkdir(parents=True)
    (uni_src / "antigravity-unified-session").write_text("")
    iso_uni = Path(d) / "iso_uni"
    (iso_uni / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (iso_uni / ".gemini" / "antigravity-cli" / ".tauceti-creds-source").write_text(str(uni_src / "antigravity-cli"))
    calls = []
    with (
        patch.object(agents.sys, "platform", "linux"),
        patch.object(agents.subprocess, "run", side_effect=fake_keyring({"antigravity-unified": unified_tok}, calls)),
    ):
        agents._ensure_isolated_agy_auth(iso_uni)
    seeded_uni = iso_uni / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    check(
        "isolated home is seeded from the antigravity-unified keyring entry",
        seeded_uni.is_file()
        and seeded_uni.read_text() == unified_tok
        and stat.S_IMODE(seeded_uni.stat().st_mode) == 0o600
        and calls == ["antigravity-unified"]
        and not (iso_uni / ".gemini" / "antigravity-unified-session").exists(),
        f"calls={calls!r}",
    )

    # Isolated worker home without a seeded token fails closed without spawning `agy -p /usage`.
    iso_no_tok = Path(d) / "iso_no_tok"
    (iso_no_tok / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (iso_no_tok / ".gemini" / "antigravity-cli" / ".tauceti-creds-source").write_text(str(Path(d) / "missing_src"))
    cfg_no_tok = replace(tc.Config.resolve("w-agy-no-tok"), home=iso_no_tok, state=Path(d) / "state_no_tok")
    marker_ran = Path(d) / "agy_should_not_run"
    trap_agy = Path(d) / "trap-agy"
    trap_agy.write_text(f"#!/bin/sh\ntouch {marker_ran}\nexit 0\n")
    trap_agy.chmod(0o755)
    with (
        patch.dict(os.environ, {"HOME": str(iso_no_tok), "TAUCETI_AGY_CMD": str(trap_agy)}, clear=False),
        patch.object(agents, "_agy_keyring_token", return_value=None),
    ):
        prov_no_tok = quota.Quota(cfg_no_tok).agy(refresh=True)
    check(
        "Quota.agy fails closed without running agy -p /usage when isolated home has no token",
        not prov_no_tok.available
        and "authentication required" in (prov_no_tok.error or "")
        and not marker_ran.exists(),
        f"prov={prov_no_tok!r} ran={marker_ran.exists()}",
    )

    # An empty (e.g. interrupted copy) token file in the isolated home also fails closed.
    (iso_no_tok / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text("")
    with (
        patch.dict(os.environ, {"HOME": str(iso_no_tok), "TAUCETI_AGY_CMD": str(trap_agy)}, clear=False),
        patch.object(agents, "_agy_keyring_token", return_value=None),
    ):
        prov_empty_tok = quota.Quota(cfg_no_tok).agy(refresh=True)
    check(
        "Quota.agy fails closed without running agy -p /usage when the isolated token file is empty",
        not prov_empty_tok.available
        and "authentication required" in (prov_empty_tok.error or "")
        and not marker_ran.exists(),
        f"prov={prov_empty_tok!r} ran={marker_ran.exists()}",
    )

    # Quota.agy runs `agy -p /usage` with cwd=cfg.state rather than the caller's cwd.
    cwd_home = Path(d) / "cwd_home"
    (cwd_home / ".gemini" / "antigravity-cli").mkdir(parents=True)
    (cwd_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token").write_text(raw_tok)
    cwd_state = Path(d) / "cwd_state"
    cfg_cwd = replace(tc.Config.resolve("w-agy-cwd"), home=cwd_home, state=cwd_state)
    pwd_file = Path(d) / "recorded_cwd"
    payload_cwd = Path(d) / "payload_cwd.json"
    payload_cwd.write_text(json.dumps(sample_usage_payload()))
    cwd_agy = Path(d) / "cwd-agy"
    cwd_agy.write_text(f"#!/bin/sh\npwd > {pwd_file}\ncat {payload_cwd}\n")
    cwd_agy.chmod(0o755)
    with patch.dict(
        os.environ,
        {"HOME": str(cwd_home), "TAUCETI_AGY_HOME": str(cwd_home), "TAUCETI_AGY_CMD": str(cwd_agy)},
        clear=False,
    ):
        os.environ.pop("TAUCETI_PACE", None)
        os.environ.pop("TAUCETI_PACE_AGY", None)
        prov_cwd = quota.Quota(cfg_cwd).agy(refresh=True)
    recorded = Path(pwd_file.read_text().strip()).resolve() if pwd_file.is_file() else None
    check(
        "Quota.agy runs agy -p /usage with cwd=cfg.state",
        prov_cwd.available and recorded == cwd_state.resolve(),
        f"avail={prov_cwd.available} recorded={recorded} expected={cwd_state.resolve()}",
    )


print(f"\n{'PASS' if not fails else 'FAIL'}: {fails} failure(s)")
sys.exit(1 if fails else 0)
