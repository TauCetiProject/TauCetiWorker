#!/usr/bin/env python3
"""Default Claude authoring falls back Opus 5.6 -> Sonnet 5.6 -> Opus 5.5 after 0-turn model rejections."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc
from tauceti_worker.transcript import AgentTranscriptRenderer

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
            "account": tc.quota.Quota(cfg).claude_account_fingerprint(),
            "rc": 1,
            "saw_work": False,
            "terminal_failure": MODEL_NOT_FOUND,
        }
        tc.agents.note_claude_round_rejection(cfg, profile, selected, tc.agents.take_last_agent_run())
        next_prof = tc.agents.resolve_claude_model_access(cfg, profile)
        check("Opus 5.6 rejection steps down to Sonnet 5.6", next_prof.model, SONNET_56)
        check("fallback model_source is recorded", next_prof.model_source, "subscription fallback")
        check("warning mentions Sonnet 5.6", any(SONNET_56 in w for w in warnings), True)

        # 0-turn model rejection on Sonnet 5.6 steps down to Opus 5.5.
        warnings.clear()
        tc.agents._LAST_AGENT_RUN = {
            "provider": "claude",
            "account": tc.quota.Quota(cfg).claude_account_fingerprint(),
            "rc": 1,
            "saw_work": False,
            "terminal_failure": "Your account does not have access to model claude-sonnet-5-6",
        }
        tc.agents.note_claude_round_rejection(cfg, profile, next_prof, tc.agents.take_last_agent_run())
        final_prof = tc.agents.resolve_claude_model_access(cfg, profile)
        check("Sonnet 5.6 rejection steps down to Opus 5.5", final_prof.model, OPUS_55)
        check("warning mentions Opus 5.5", any(OPUS_55 in w for w in warnings), True)

        # Rejection on terminal fallback Opus 5.5 warns without overwriting cache with anything else.
        warnings.clear()
        tc.agents._LAST_AGENT_RUN = {
            "provider": "claude",
            "account": tc.quota.Quota(cfg).claude_account_fingerprint(),
            "rc": 1,
            "saw_work": False,
            "terminal_failure": MODEL_NOT_FOUND,
        }
        tc.agents.note_claude_round_rejection(cfg, profile, final_prof, tc.agents.take_last_agent_run())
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
        tc.agents._LAST_AGENT_RUN = {**run_record, "account": tc.quota.Quota(cfg).claude_account_fingerprint()}
        tc.agents.note_claude_round_rejection(cfg, profile, selected, tc.agents.take_last_agent_run())
        check(f"{label} does not downgrade", tc.agents.resolve_claude_model_access(cfg, profile).model, OPUS_56)


def stream(text, **result):
    """A failed `claude -p --output-format stream-json` run that made no model call: the CLI reports the
    refusal as a synthetic assistant message, then as the error result."""
    usage = dict.fromkeys(
        ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"), 0
    )
    return [
        {"type": "system", "subtype": "init", "session_id": "s", "model": OPUS_56},
        {
            "type": "assistant",
            "message": {"model": "<synthetic>", "usage": usage, "content": [{"type": "text", "text": text}]},
            "is_api_error_message": True,
        },
        {"type": "result", "subtype": "success", "is_error": True, "num_turns": 1, "result": text, **result},
    ]


# What Claude Code prints, through the transcript renderer that feeds take_last_agent_run().
for label, events, want in (
    (
        "CLI: model not found or no access",
        stream(
            f"There's an issue with the selected model ({OPUS_56}). It may not exist or you may not have access to "
            "it. Run --model to pick a different model.",
            api_error_status=404,
        ),
        SONNET_56,
    ),
    (
        "CLI: plan without the model",
        stream(
            "Claude Opus is not available with the Claude Pro plan. If you have updated your subscription plan "
            "recently, run /logout and /login for the plan to take effect."
        ),
        SONNET_56,
    ),
    (
        "CLI: client too old for the model",
        stream(
            "API Error: 400 Claude Code 2.1.219 does not support this model; version 2.1.255 or newer is required. "
            "Run 'claude update', or update the Claude desktop app, then try again.",
            api_error_status=400,
        ),
        SONNET_56,
    ),
    ("CLI: usage limit", stream("You've hit your session limit · resets 3pm", api_error_status=429), OPUS_56),
    (
        "CLI: bad credentials",
        stream("Failed to authenticate. API Error: 401 Invalid authentication credentials", api_error_status=401),
        OPUS_56,
    ),
    ("CLI: overloaded", stream("API Error: 529 Overloaded", api_error_status=529), OPUS_56),
    ("CLI: network failure", stream("API Error: Connection error."), OPUS_56),
):
    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg(Path(td))
        profile = make_profile()
        renderer = AgentTranscriptRenderer("claude")
        for event in events:
            renderer.render_line(json.dumps(event) + "\n")
        tc.agents._LAST_AGENT_RUN = {
            "provider": "claude",
            "account": tc.quota.Quota(cfg).claude_account_fingerprint(),
            "rc": 1,
            "saw_work": renderer.saw_work,
            "terminal_failure": renderer.terminal_failure_text,
        }
        selected = tc.agents.resolve_claude_model_access(cfg, profile)
        tc.agents.note_claude_round_rejection(cfg, profile, selected, tc.agents.take_last_agent_run())
        check(label, tc.agents.resolve_claude_model_access(cfg, profile).model, want)

# The cached choice belongs to one account and one hour, and needs a readable login.
with tempfile.TemporaryDirectory() as td:
    cfg = make_cfg(Path(td))
    profile = make_profile()

    def next_model():
        return tc.agents.resolve_claude_model_access(cfg, profile).model

    def reject():
        tc.agents._LAST_AGENT_RUN = {
            "provider": "claude",
            "account": tc.quota.Quota(cfg).claude_account_fingerprint(),
            "rc": 1,
            "saw_work": False,
            "terminal_failure": MODEL_NOT_FOUND,
        }
        tc.agents.note_claude_round_rejection(cfg, profile, profile, tc.agents.take_last_agent_run())

    reject()
    cache = cfg.quota_cache / "claude-model-access.json"
    record = json.loads(cache.read_text())
    check("the choice is cached", next_model(), SONNET_56)
    cache.write_text(json.dumps({**record, "fetched_at": record["fetched_at"] - tc.agents.CLAUDE_MODEL_ACCESS_TTL - 1}))
    check("an expired choice tries Opus 5.6 again", next_model(), OPUS_56)
    cache.write_text(json.dumps(record))
    credentials = cfg.home / ".claude" / ".credentials.json"
    credentials.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok-2", "accountUuid": "acct-claude-2"}}))
    check("another account tries Opus 5.6", next_model(), OPUS_56)

    # An API-billed round spends under its key, so this host's login says nothing about its models.
    credentials.write_text(json.dumps({"claudeAiOauth": {"accessToken": "secret-tok", "accountUuid": "acct-claude-1"}}))
    with patch.dict(os.environ, {"TAUCETI_CLAUDE_BILLING": "api"}):
        check("an API-billed round ignores the login's choice", next_model(), OPUS_56)
        cache.unlink()
        reject()
        check("an API-billed refusal is not recorded for the login", cache.exists(), False)
        with patch.object(tc.quota.Quota, "_claude_agent_creds", return_value=(None, False)) as read:
            next_model()
            tc.agents.run_agent_proc(
                [sys.executable, "-c", "raise SystemExit(1)"],
                env=dict(os.environ),
                logdir=Path(td) / "logs",
                label="agent-claude",
                provider="claude",
                quota_cfg=cfg,
            )
            reject()
        check("an API-billed round does not read the login", read.call_count, 0)
    check("the login still tries Opus 5.6", next_model(), OPUS_56)

    # A login that names no account: only the token tells it from another one in the same file.
    credentials.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok-a", "refreshToken": "ref-a"}}))
    reject()
    check("a login that names no account is cached", next_model(), SONNET_56)
    check("the cache holds no token", "tok-a" in cache.read_text(), False)
    with patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "setup-tok"}):
        check("an agent token from another account tries Opus 5.6", next_model(), OPUS_56)
    credentials.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok-b", "refreshToken": "ref-b"}}))
    check("another login that names no account tries Opus 5.6", next_model(), OPUS_56)

    # Two people in one organisation, told apart by email or, without one, by token.
    def org_login(token, **who):
        credentials.write_text(
            json.dumps({"claudeAiOauth": {"accessToken": token, "organizationUuid": "org-1", **who}})
        )

    org_login("tok-d", emailAddress="d@example.org")
    reject()
    org_login("tok-d2", emailAddress="d@example.org")
    check("a renewed token keeps the same person's choice", next_model(), SONNET_56)
    org_login("tok-e", emailAddress="e@example.org")
    check("a colleague with another email tries Opus 5.6", next_model(), OPUS_56)
    org_login("tok-f")
    reject()
    org_login("tok-g")
    check("a colleague known only by token tries Opus 5.6", next_model(), OPUS_56)

    # A separate usage login only measures quota: the agents' own login decides.
    usage = Path(td) / "usage.json"
    usage.write_text(json.dumps({"claudeAiOauth": {"accessToken": "usage-tok"}}))
    with patch.dict(os.environ, {"TAUCETI_CLAUDE_USAGE_CREDENTIALS": str(usage)}):
        reject()
        check("with a usage login the choice is cached", next_model(), SONNET_56)
        credentials.write_text(json.dumps({"claudeAiOauth": {"accessToken": "tok-c", "refreshToken": "ref-c"}}))
        check("with a usage login another agent login tries Opus 5.6", next_model(), OPUS_56)

    credentials.unlink()
    cache.unlink()
    reject()
    check("without a login nothing is cached", (cache.exists(), next_model()), (False, OPUS_56))

# A loop child is handed the resolved model and the chain; the model alone is a pin.
handed = tc.resolve_authoring_profile(
    "claude", cli_model=OPUS_56, resolved_fallback_model=",".join((SONNET_56, OPUS_55))
)
check("a loop child keeps the chain", handed.fallback_models, (SONNET_56, OPUS_55))
check("--author-model has no chain", tc.resolve_authoring_profile("claude", cli_model=OPUS_56).fallback_models, ())


# A stand-in for the `claude` command: it notes the model it was given and the login it started with,
# optionally has the operator log in as somebody else, and refuses the model as Claude Code does.
FAKE_CLAUDE = """#!{python}
import json, sys
from pathlib import Path
login, seen, switch_to, events = Path({login!r}), Path({seen!r}), {switch_to!r}, {events!r}
model = sys.argv[sys.argv.index("--model") + 1]
seen.write_text(json.dumps([model, json.loads(login.read_text())["claudeAiOauth"]["accountUuid"]]))
if switch_to:
    login.write_text(switch_to)
for event in events:
    print(json.dumps(event))
sys.exit(1)
"""


def login(account):
    return json.dumps({"claudeAiOauth": {"accessToken": f"tok-{account}", "accountUuid": account}})


def dispatched_round(*, switch_to=None, switch_before_launch=None, launch=True, stale=None):
    """A roadmap round through dispatch(), the host launcher and a real `claude` process that refuses the
    model: (model and account it started with, account the refusal is cached for, the next round's model)."""
    wu = tc.work_units
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cfg = make_cfg(root)
        cfg.wid, cfg.logdir = "test", root / "logs"
        credentials, seen, binary = cfg.home / ".claude/.credentials.json", root / "seen.json", root / "bin/claude"
        credentials.write_text(login("acct-a"))
        cfg.checkout.mkdir()
        binary.parent.mkdir()
        refusal = stream(f"There's an issue with the selected model ({OPUS_56}).", api_error_status=404)
        binary.write_text(
            FAKE_CLAUDE.format(
                python=sys.executable,
                login=str(credentials),
                seen=str(seen),
                switch_to=switch_to and login(switch_to),
                events=refusal,
            )
        )
        binary.chmod(0o755)
        w = SimpleNamespace(cfg=cfg, counters=SimpleNamespace(read=lambda key: 0, write=lambda *a: None))
        opts = tc.RoundOpts(only=[], agent="claude", work_model="claude", sandbox_host=True, dry_run=False)

        def author(*args):
            if not launch:
                return 1
            if switch_before_launch:
                credentials.write_text(login(switch_before_launch))
            profile = wu._effective_authoring_profile(opts)
            return wu.run_agent_host(cfg.checkout, "prompt", profile, cfg.logdir, quota_cfg=cfg, host_caches=False)

        tc.agents._LAST_AGENT_RUN = stale
        if switch_before_launch:  # the first login already has a fallback, which this round selects
            fp = tc.quota.Quota(cfg).claude_account_fingerprint()
            tc.agents._record_claude_model_access(cfg, fp, make_profile(), SONNET_56)
        with (
            patch.dict(os.environ, {"PATH": f"{binary.parent}:{os.environ['PATH']}"}),
            patch.object(wu, "do_roadmap", side_effect=author),
            patch.object(wu, "_bubble", return_value=False),
            patch.object(wu, "_still_actionable", return_value=True),
            patch.object(wu, "_check_stage_read_quota"),
            patch.object(wu, "_progress_snapshot", return_value=None),
            patch.object(wu, "_checkout_head", return_value=None),
            patch.object(wu, "log_round_file_changes"),
            patch.object(wu, "report_runtime"),
            patch("tauceti_worker.activity.select"),
        ):
            try:
                wu.dispatch("roadmap", w, SimpleNamespace(open_prs=[]), tc.Candidate(0, "", "any"), opts)
            except tc.NoProgress:
                pass
        started = json.loads(seen.read_text()) if seen.exists() else None
        cached = (tc.quota._read_json_file(cfg.quota_cache / "claude-model-access.json") or {}).get("fp")
        names = {tc.quota.Quota._fingerprint(name): name for name in ("acct-a", "acct-b")}
        return started, names.get(cached, cached), tc.agents.resolve_claude_model_access(cfg, make_profile()).model


check("dispatch records a refused round for its login", dispatched_round(), ([OPUS_56, "acct-a"], "acct-a", SONNET_56))
check(
    "a refusal is not charged to a login switched to during the round",
    dispatched_round(switch_to="acct-b"),
    ([OPUS_56, "acct-a"], None, OPUS_56),
)
check(
    "a refusal of a fallback selected for the previous login does not move the new one down",
    dispatched_round(switch_before_launch="acct-b"),
    ([SONNET_56, "acct-b"], "acct-a", OPUS_56),
)
stale = {
    "provider": "claude",
    "account": tc.quota.Quota._fingerprint("acct-a"),
    "rc": 1,
    "saw_work": False,
    "terminal_failure": MODEL_NOT_FOUND,
}
check(
    "a round that launches nothing does not use an earlier refusal",
    dispatched_round(launch=False, stale=stale),
    (None, None, OPUS_56),
)
real_fingerprint, reads = tc.quota.Quota.claude_account_fingerprint, []


def unreadable_at_launch(quota):
    reads.append(1)
    if len(reads) == 2:  # the first read selects the model, the second is the launch
        raise OSError("unreadable")
    return real_fingerprint(quota)


with patch.object(tc.quota.Quota, "claude_account_fingerprint", unreadable_at_launch):
    check(
        "a launch whose login cannot be read records nothing",
        dispatched_round(),
        ([OPUS_56, "acct-a"], None, OPUS_56),
    )

print(f"\n{'PASS' if not fails else 'FAIL'}: {fails} mismatch(es)")
sys.exit(1 if fails else 0)
