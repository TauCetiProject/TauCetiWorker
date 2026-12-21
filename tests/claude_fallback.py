#!/usr/bin/env python3
"""Default Claude authoring falls back Opus 5.6 -> Sonnet 5.6 -> Opus 5.5 after 0-turn model rejections."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc

OPUS_56 = "claude-opus-5-6"
SONNET_56 = "claude-sonnet-5-6"
OPUS_55 = "claude-opus-5-5"
fails = 0


def check(name, got, want):
    global fails
    ok = got == want
    print(f"[{'OK ' if ok else 'XX '}] {name}: got={got!r} want={want!r}")
    fails += not ok


def make_cfg(root, *, account=True):
    home = root / "home"
    (home / ".claude").mkdir(parents=True)
    if account:
        (home / ".claude" / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": "secret-tok", "accountUuid": "acct-claude-1"}})
        )
    return SimpleNamespace(home=home, quota_cache=root / "cache", state=root / "state", checkout=root / "checkout")


def make_profile(explicit=False):
    return tc.AuthoringProfile(
        provider="claude",
        model=OPUS_56,
        effort="high",
        model_source="--author-model" if explicit else "repository default",
        effort_source="repository default",
        fallback_models=() if explicit else (SONNET_56, OPUS_55),
    )


MODEL_NOT_FOUND = '{"type":"error","error":{"type":"not_found_error","message":"model: claude-opus-5-6"}}'
RATE_LIMIT = '{"type":"error","error":{"type":"rate_limit_error","message":"rate limit exceeded"}}'

with tempfile.TemporaryDirectory() as td:
    cfg = make_cfg(Path(td))
    profile = make_profile()

    # No cached rejection -> runs Opus 5.6 directly with no preflight probe.
    selected = tc.agents.resolve_claude_model_access(cfg, profile)
    check("default without cached rejection uses Opus 5.6", selected.model, OPUS_56)
    check("resolved profile clears fallback_models", selected.fallback_models, ())

    # Explicit pin bypasses fallback even if a cache exists.
    explicit = make_profile(explicit=True)
    check("explicit pin stays untouched", tc.agents.resolve_claude_model_access(cfg, explicit).model, OPUS_56)

    # 0-turn model rejection on Opus 5.6 steps down to Sonnet 5.6.
    warnings = []
    saved_warn = tc.agents.warn_red
    tc.agents.warn_red = warnings.append
    try:
        tc.agents._LAST_AGENT_RUN = {
            "provider": "claude",
            "rc": 1,
            "saw_work": False,
            "terminal_failure": MODEL_NOT_FOUND,
        }
        tc.agents.note_claude_round_rejection(cfg, profile, selected)
        next_prof = tc.agents.resolve_claude_model_access(cfg, profile)
        check("Opus 5.6 rejection steps down to Sonnet 5.6", next_prof.model, SONNET_56)
        check("fallback model_source is recorded", next_prof.model_source, "subscription fallback")
        check("warning mentions Sonnet 5.6", any(SONNET_56 in w for w in warnings), True)

        # 0-turn model rejection on Sonnet 5.6 steps down to Opus 5.5.
        warnings.clear()
        tc.agents._LAST_AGENT_RUN = {
            "provider": "claude",
            "rc": 1,
            "saw_work": False,
            "terminal_failure": "Your account does not have access to model claude-sonnet-5-6",
        }
        tc.agents.note_claude_round_rejection(cfg, profile, next_prof)
        final_prof = tc.agents.resolve_claude_model_access(cfg, profile)
        check("Sonnet 5.6 rejection steps down to Opus 5.5", final_prof.model, OPUS_55)
        check("warning mentions Opus 5.5", any(OPUS_55 in w for w in warnings), True)

        # Rejection on terminal fallback Opus 5.5 warns without overwriting cache with anything else.
        warnings.clear()
        tc.agents._LAST_AGENT_RUN = {
            "provider": "claude",
            "rc": 1,
            "saw_work": False,
            "terminal_failure": MODEL_NOT_FOUND,
        }
        tc.agents.note_claude_round_rejection(cfg, profile, final_prof)
        check("terminal fallback rejection warns", any(OPUS_55 in w for w in warnings), True)
        check(
            "terminal fallback stays cached at Opus 5.5",
            tc.agents.resolve_claude_model_access(cfg, profile).model,
            OPUS_55,
        )
    finally:
        tc.agents.warn_red = saved_warn

# Non-model errors (rate limits) and rejections after work do not downgrade.
for label, run_record in (
    ("rate limit", {"provider": "claude", "rc": 1, "saw_work": False, "terminal_failure": RATE_LIMIT}),
    ("after work", {"provider": "claude", "rc": 1, "saw_work": True, "terminal_failure": MODEL_NOT_FOUND}),
):
    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg(Path(td))
        profile = make_profile()
        selected = tc.agents.resolve_claude_model_access(cfg, profile)
        tc.agents._LAST_AGENT_RUN = dict(run_record)
        tc.agents.note_claude_round_rejection(cfg, profile, selected)
        check(f"{label} does not downgrade", tc.agents.resolve_claude_model_access(cfg, profile).model, OPUS_56)

print(f"\n{'PASS' if not fails else 'FAIL'}: {fails} mismatch(es)")
sys.exit(1 if fails else 0)
