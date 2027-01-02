#!/usr/bin/env python3
"""Default Codex authoring probes Sol safely, caches access, and runs no authoring prompt itself."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import tauceti_worker as tc

SOL = "gpt-6.2-sol"
SOL_FALLBACK = "gpt-6.1-sol"
LUNA = "gpt-6-luna"
fails = 0


def check(name, got, want):
    global fails
    ok = got == want
    print(f"[{'OK ' if ok else 'XX '}] {name}: got={got!r} want={want!r}")
    fails += not ok


def unavailable(status=400, message=None):
    message = message or f"The '{SOL}' model is not supported when using Codex with a ChatGPT account."
    payload = {"status": status, "error": {"type": "invalid_request_error", "message": message}}
    return json.dumps({"type": "turn.failed", "error": {"message": json.dumps(payload)}})


OK = SimpleNamespace(returncode=0, stdout='{"type":"turn.completed","usage":{}}\n', stderr="")
UNAVAILABLE = SimpleNamespace(returncode=1, stdout=unavailable() + "\n", stderr="")
ORDINARY = SimpleNamespace(
    returncode=1,
    stdout=json.dumps({"type": "turn.failed", "error": {"message": "ordinary agent failure"}}) + "\n",
    stderr="",
)
CONTEXT = SimpleNamespace(
    returncode=1,
    stdout=unavailable(400, "This request exceeds the context window.") + "\n",
    stderr="",
)
TRANSIENT = SimpleNamespace(returncode=1, stdout=unavailable(500) + "\n", stderr="")
# An older Codex CLI that lacks metadata for the model warns, then the request fails by error code.
METADATA_MISS = "\n".join(
    [
        json.dumps({"type": "thread.started", "thread_id": "thread-test"}),
        json.dumps({"type": "turn.started"}),
        json.dumps(
            {
                "type": "item.completed",
                "item": {"id": "item_0", "type": "error", "message": f"Model metadata for `{SOL}` not found."},
            }
        ),
        json.dumps(
            {
                "type": "turn.failed",
                "error": {
                    "message": json.dumps(
                        {
                            "type": "error",
                            "status": 400,
                            "error": {
                                "type": "invalid_request_error",
                                "code": "model_not_found",
                                "message": f"The requested model '{SOL}' does not exist.",
                            },
                        }
                    )
                },
            }
        ),
    ]
)
# Codex 0.165.0 and later: a `model_not_found` rejection arrives as the provider's message alone.
PLAIN_UNSUPPORTED = f"The '{SOL}' model is not supported when using Codex with a ChatGPT account"
PLAIN_MISSING = f"The model `{SOL}` does not exist or you do not have access to it."


def live_rejection(model):
    """What Codex 0.169.1 printed for a ChatGPT login on the free plan, which has neither Sol version."""
    message = f"The '{model}' model is not supported when using Codex with a ChatGPT account."
    warning = (
        f"Model metadata for `{model}` not found. Defaulting to fallback metadata; "
        "this can degrade performance and cause issues."
    )
    events = (
        {"type": "thread.started", "thread_id": "01a2a13c-6b4f-7ea3-8154-ec1a87965025"},
        {"type": "item.completed", "item": {"id": "item_0", "type": "error", "message": warning}},
        {"type": "turn.started"},
        {"type": "error", "message": message},
        {"type": "turn.failed", "error": {"message": message}},
    )
    return "".join(json.dumps(event, separators=(",", ":")) + "\n" for event in events)


# The wording for an outdated CLI in https://github.com/openai/codex/issues/60686, there with HTTP 400.
OUTDATED_CLI = (
    f"The '{SOL}' model requires a newer version of Codex. Please upgrade to the latest app or CLI and try again."
)


def failed_turn(message):
    stdout = json.dumps({"type": "turn.failed", "error": {"message": message}}) + "\n"
    return SimpleNamespace(returncode=1, stdout=stdout, stderr="")


RAW_FALSE_POSITIVE = SimpleNamespace(returncode=1, stdout="error: model not found\n", stderr="")


def make_cfg(root, *, account=True, user_config=None, project_config=None):
    home = root / "home"
    (home / ".codex").mkdir(parents=True)
    if account:
        (home / ".codex" / "auth.json").write_text(
            json.dumps({"tokens": {"account_id": "acct-test", "access_token": "secret"}})
        )
    if user_config is not None:
        (home / ".codex" / "config.toml").write_text(user_config)
    cfg = SimpleNamespace(home=home, quota_cache=root / "cache", state=root / "state", checkout=root / "checkout")
    if project_config is not None:
        (cfg.checkout / ".codex").mkdir(parents=True)
        (cfg.checkout / ".codex" / "config.toml").write_text(project_config)
    return cfg


def make_profile(explicit=False):
    return tc.AuthoringProfile(
        provider="codex",
        model=SOL,
        effort="high",
        model_source="--author-model" if explicit else "repository default",
        effort_source="repository default",
        fallback_models=() if explicit else (SOL_FALLBACK, LUNA),
    )


def run(sequence, *, repeat=False, explicit=False, user_config=None, project_config=None):
    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg(Path(td), user_config=user_config, project_config=project_config)
        saved_codex_home = os.environ.pop("CODEX_HOME", None)
        profile = make_profile(explicit)
        calls = []
        outcomes = list(sequence)
        saved_run = tc.agents.run_process
        saved_key = os.environ.get("OPENAI_API_KEY")
        os.environ["OPENAI_API_KEY"] = "must-not-reach-subscription-probe"

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return outcomes.pop(0)

        tc.agents.run_process = fake_run
        try:
            try:
                selected = tc.resolve_codex_model_access(cfg, profile)
                error = None
            except tc.NoProgress as exc:
                selected, error = None, str(exc)
            if repeat and selected is not None:
                selected_again = tc.resolve_codex_model_access(cfg, profile)
            else:
                selected_again = None
        finally:
            tc.agents.run_process = saved_run
            if saved_codex_home is not None:
                os.environ["CODEX_HOME"] = saved_codex_home
            if saved_key is None:
                os.environ.pop("OPENAI_API_KEY", None)
            else:
                os.environ["OPENAI_API_KEY"] = saved_key
        return selected, selected_again, error, calls, outcomes


selected, again, error, calls, remaining = run([OK], repeat=True)
check("successful Sol probe selects Sol", (selected.model, error), (SOL, None))
check("successful Sol access is cached", (again.model, len(calls), len(remaining)), (SOL, 1, 0))
argv, kwargs = calls[0]
check("probe uses the requested Sol model", argv[argv.index("--model") + 1], SOL)
check("probe is JSON + read-only + ephemeral", all(x in argv for x in ("--json", "read-only", "--ephemeral")), True)
check("probe ignores user config and rules", all(x in argv for x in ("--ignore-user-config", "--ignore-rules")), True)
check("probe prompt is trivial, not an authoring prompt", argv[-1], "Reply with exactly OK. Do not use tools.")
check("probe closes stdin", kwargs.get("stdin"), subprocess.DEVNULL)
check("probe strips API-key billing", "OPENAI_API_KEY" in kwargs.get("env", {}), False)

# --ignore-user-config drops the user's credential-store setting with the rest of that file, so a
# system default would choose the probe's store. The probe carries an explicit `file` setting, and
# nothing else: a project layer can override any other user choice for authoring, but a -c override
# would outrank that project layer.
STORE = 'cli_auth_credentials_store="file"'
check("no user store setting adds no override", STORE in argv, False)
_, _, _, calls, _ = run([OK], user_config='cli_auth_credentials_store = "file"\n')
argv = calls[0][0]
check(
    "an explicit user file store reaches the probe",
    (STORE in argv, argv[argv.index(STORE) - 1] if STORE in argv else None),
    (True, "-c"),
)
_, _, _, calls, _ = run(
    [OK],
    user_config='cli_auth_credentials_store = "keyring"\n',
    project_config='cli_auth_credentials_store = "file"\n',
)
check(
    "a user keyring setting under a project file store adds no override",
    any("cli_auth_credentials_store" in a for a in calls[0][0]),
    False,
)
_, _, _, calls, _ = run(
    [OK],
    user_config='cli_auth_credentials_store = "file"\n',
    project_config='cli_auth_credentials_store = "keyring"\n',
)
check(
    "a user file setting under a project keyring store adds no override",
    any("cli_auth_credentials_store" in a for a in calls[0][0]),
    False,
)
_, _, _, calls, _ = run(
    [OK],
    user_config='cli_auth_credentials_store = "file"\n',
    project_config='cli_auth_credentials_store = "file"\n',
)
check("a user file setting under a project file store keeps the override", STORE in calls[0][0], True)
_, _, _, calls, _ = run([OK], user_config='cli_auth_credentials_store = "file; x"\n')
check("an unknown value adds no override", any("cli_auth_credentials_store" in a for a in calls[0][0]), False)

selected, again, error, calls, remaining = run([UNAVAILABLE, UNAVAILABLE, OK], repeat=True)
check("two confirmed Sol 6.2 misses fall back to Sol 6.1", (selected.model, error), (SOL_FALLBACK, None))
check(
    "Sol 6.1 decision is cached without another request",
    (again.model, len(calls), len(remaining)),
    (SOL_FALLBACK, 3, 0),
)
check(
    "chain probes Sol 6.2 twice then Sol 6.1",
    [c[0][c[0].index("--model") + 1] for c in calls],
    [SOL, SOL, SOL_FALLBACK],
)

selected, again, error, calls, remaining = run([UNAVAILABLE, UNAVAILABLE, UNAVAILABLE, UNAVAILABLE], repeat=True)
check("confirmed misses for both Sol versions select Luna", (selected.model, error), (LUNA, None))
check("Luna decision is cached without another request", (again.model, len(calls), len(remaining)), (LUNA, 4, 0))
check(
    "full chain probes Sol 6.2 twice then Sol 6.1 twice",
    [c[0][c[0].index("--model") + 1] for c in calls],
    [SOL, SOL, SOL_FALLBACK, SOL_FALLBACK],
)

selected, _, error, calls, _ = run([UNAVAILABLE, UNAVAILABLE, UNAVAILABLE, OK])
check(
    "a successful confirmation on Sol 6.1 keeps Sol 6.1",
    (selected.model, len(calls), error),
    (SOL_FALLBACK, 4, None),
)

selected, _, error, calls, _ = run([failed_turn(PLAIN_UNSUPPORTED), failed_turn(PLAIN_MISSING), OK])
check(
    "plain-text rejections from Codex 0.165.0 and later step down",
    (selected and selected.model, len(calls), error),
    (SOL_FALLBACK, 3, None),
)

for label, message in (
    ("a rate limit quoting the rejection", f"exceeded retry limit, last status: 429: {PLAIN_UNSUPPORTED}"),
    ("a server failure naming the model", f'stream disconnected before completion: The model "{SOL}" is overloaded'),
    ("a longer message quoting the outdated-CLI text", f"stream disconnected before completion: {OUTDATED_CLI}"),
    ("a message quoting the bare code", "request failed: model_not_found"),
    ("a rejection with trailing text", f"{PLAIN_UNSUPPORTED}. Reconnecting"),
    ("a plain model mention", "stream closed: model not found in cache"),
    ("a coded error without a status", json.dumps({"error": {"code": "model_not_found", "message": "try again"}})),
):
    selected, _, error, calls, _ = run([failed_turn(message)])
    check(f"{label} pauses without a downgrade", (selected, len(calls), error is not None), (None, 1, True))

selected, _, error, calls, _ = run([UNAVAILABLE, OK])
check("a successful confirmation keeps Sol", (selected.model, len(calls), error), (SOL, 2, None))

for name, outcome in (
    ("ordinary failure", ORDINARY),
    ("context 400", CONTEXT),
    ("model-looking 5xx", TRANSIENT),
    ("raw transcript false positive", RAW_FALSE_POSITIVE),
):
    selected, _, error, calls, _ = run([outcome])
    check(f"{name} does not downgrade", (selected, len(calls), error is not None), (None, 1, True))

selected, _, error, calls, remaining = run([], explicit=True)
check("explicit model bypasses probe and fallback", (selected.model, len(calls), error), (SOL, 0, None))

check(
    "model_not_found code after a metadata miss confirms unavailability",
    tc.agents._codex_model_unavailable(1, METADATA_MISS),
    True,
)


def codex_login(cfg, account):
    (cfg.home / ".codex" / "auth.json").write_text(
        json.dumps({"tokens": {"account_id": account, "access_token": f"secret-{account}"}})
    )


def login_changes_during_probes(served, switches, *, then=()):
    """Resolve while the login changes under the probes, then once more for each login in ``then``.

    ``served`` maps an account to the models it has. ``switches`` maps a probe's number to the login
    that replaces the current one while that probe runs. Returns (model, or None if the resolver
    paused, and number of probes) for each resolution, then the first resolution's cache entry as
    (account, model), or None."""
    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg(Path(td))
        fingerprint = tc.quota.Quota(cfg).codex_account_fingerprint
        accounts = {}
        for account in reversed(served):  # leaves the first one logged in
            codex_login(cfg, account)
            accounts[fingerprint()] = account
        probes = []

        def fake_run(argv, **kwargs):
            model = argv[argv.index("--model") + 1]
            refusal = SimpleNamespace(returncode=1, stdout=live_rejection(model), stderr="")
            result = OK if model in served[accounts[fingerprint()]] else refusal
            probes.append(model)
            if len(probes) in switches:
                codex_login(cfg, switches[len(probes)])
            return result

        def resolve():
            before = len(probes)
            try:
                model = tc.resolve_codex_model_access(cfg, make_profile()).model
            except tc.NoProgress:
                model = None
            return model, len(probes) - before

        saved_run, tc.agents.run_process = tc.agents.run_process, fake_run
        try:
            outcomes = [resolve()]
            path = cfg.quota_cache / "codex-model-access.json"
            entry = json.loads(path.read_text()) if path.exists() else None
            for account in then:
                codex_login(cfg, account)
                outcomes.append(resolve())
        finally:
            tc.agents.run_process = saved_run
        return outcomes, entry and (accounts[entry["fp"]], entry["selected_model"])


check(
    "a new login's refusals are not saved under the login the probes started with",
    login_changes_during_probes({"a": {SOL_FALLBACK, LUNA}, "b": {LUNA}}, {1: "b"}, then=("a",)),
    ([(LUNA, 8), (SOL_FALLBACK, 3)], ("b", LUNA)),
)
check(
    "a login that arrives during the probes gets its own model",
    login_changes_during_probes({"a": {LUNA}, "b": {SOL, SOL_FALLBACK, LUNA}}, {4: "b"}, then=("b",)),
    ([(SOL, 5), (SOL, 0)], ("b", SOL)),
)
check(
    "a login that keeps changing pauses after three attempts and saves nothing",
    login_changes_during_probes({"a": {LUNA}, "b": {LUNA}}, {4: "b", 8: "a", 12: "b", 16: "a"}),
    ([(None, 12)], None),
)


def round_outcome(
    transcript, *, rc=1, account=True, selected_model=SOL, switch_before_launch=None, switch_to=None, launch_known=True
):
    """Feed a round transcript through the renderer, note it, then resolve the next round's model.

    The login can change after the model is chosen (``switch_before_launch``) or while the agent runs
    (``switch_to``)."""
    renderer = tc.agents.AgentTranscriptRenderer("codex")
    for line in transcript.splitlines():
        renderer.render_line(line + "\n")
    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg(Path(td), account=account)
        profile = make_profile()
        fingerprint = tc.quota.Quota(cfg).codex_account_fingerprint
        if selected_model != SOL:  # a fallback was selected, and cached, for this login
            tc.agents._record_codex_model_access(cfg, fingerprint(), profile, selected_model)
        if switch_before_launch:
            codex_login(cfg, switch_before_launch)
        launched_as = fingerprint() if launch_known else None
        if switch_to:
            codex_login(cfg, switch_to)
        tc.agents._LAST_AGENT_RUN = {
            "provider": "codex",
            "account": launched_as,
            "rc": rc,
            "saw_work": renderer.saw_work,
            "terminal_failure": renderer.terminal_failure_text,
        }
        calls = []
        saved_run, saved_warn = tc.agents.run_process, tc.agents.warn_red
        tc.agents.run_process = lambda argv, **kwargs: calls.append(argv) or OK
        tc.agents.warn_red = lambda msg: calls.append(("warn", msg))
        try:
            tc.agents.note_codex_round_rejection(
                cfg,
                profile,
                tc.agents.replace(profile, model=selected_model, fallback_models=()),
                tc.agents.take_last_agent_run(),
            )
            following = tc.resolve_codex_model_access(cfg, profile)
        finally:
            tc.agents.run_process, tc.agents.warn_red = saved_run, saved_warn
        probes = sum(1 for call in calls if call[0] != "warn")
        warned = any(call[0] == "warn" for call in calls)
        return following.model, probes, warned, tc.agents._LAST_AGENT_RUN


following, probes, warned, record = round_outcome(METADATA_MISS)
check(
    "a round's Sol 6.2 rejection makes the next round take Sol 6.1",
    (following, probes, warned),
    (SOL_FALLBACK, 0, True),
)
check("the round record is consumed", record, None)

for label, refusal in (
    ("with status 400", SimpleNamespace(returncode=1, stdout=unavailable(400, OUTDATED_CLI) + "\n", stderr="")),
    ("as plain text", failed_turn(OUTDATED_CLI)),
):
    selected, _, error, calls, _ = run([refusal, refusal, OK])
    check(f"an outdated CLI {label} steps down", (selected and selected.model, error), (SOL_FALLBACK, None))
    following, probes, warned, _ = round_outcome(refusal.stdout)
    check(f"a round's outdated CLI {label} steps down", (following, probes, warned), (SOL_FALLBACK, 0, True))
overloaded = SimpleNamespace(returncode=1, stdout=unavailable(503, OUTDATED_CLI) + "\n", stderr="")
selected, _, error, calls, _ = run([overloaded])
check("a 503 with the outdated-CLI text pauses", (selected, len(calls), error is not None), (None, 1, True))

live = [SimpleNamespace(returncode=1, stdout=live_rejection(model), stderr="") for model in (SOL, SOL_FALLBACK)]
selected, _, error, calls, _ = run([live[0], live[0], OK])
check("a live rejection of Sol 6.2 steps down to Sol 6.1", (selected and selected.model, error), (SOL_FALLBACK, None))
selected, again, error, calls, remaining = run([live[0], live[0], live[1], live[1]], repeat=True)
check(
    "live rejections of both Sol versions select Luna, once per cache period",
    (selected and selected.model, again and again.model, len(calls), len(remaining), error),
    (LUNA, LUNA, 4, 0, None),
)
for model, following_model in ((SOL, SOL_FALLBACK), (SOL_FALLBACK, LUNA)):
    following, probes, warned, _ = round_outcome(live_rejection(model), selected_model=model)
    check(f"a round's live rejection of {model} steps down", (following, probes, warned), (following_model, 0, True))

following, probes, warned, _ = round_outcome(failed_turn(PLAIN_UNSUPPORTED).stdout)
check("a round's plain-text rejection steps down too", (following, probes, warned), (SOL_FALLBACK, 0, True))

following_61, probes_61, warned_61, _ = round_outcome(METADATA_MISS, selected_model=SOL_FALLBACK)
check(
    "a round's Sol 6.1 rejection makes the next round take Luna",
    (following_61, probes_61, warned_61),
    (LUNA, 0, True),
)

worked = METADATA_MISS.replace(
    json.dumps({"type": "turn.started"}),
    json.dumps({"type": "turn.started"})
    + "\n"
    + json.dumps({"type": "item.completed", "item": {"id": "m", "type": "agent_message", "text": "working"}}),
)
for name, outcome in (
    ("ordinary round failure", round_outcome(ORDINARY.stdout)),
    ("context-window round failure", round_outcome(CONTEXT.stdout)),
    ("model-looking 5xx round failure", round_outcome(TRANSIENT.stdout)),
    ("rejection after the agent worked", round_outcome(worked)),
):
    check(f"{name} is not cached as a miss", outcome[:3], (SOL, 1, False))

check(
    "a rejected last fallback is reported and stays selected",
    round_outcome(METADATA_MISS, selected_model=LUNA)[:3],
    (LUNA, 0, True),
)
check("no account fingerprint: reported, not cached", round_outcome(METADATA_MISS, account=False)[2], True)


def authoring_paused(cfg, profile):
    try:
        tc.agents.validate_codex_authoring_access(cfg, profile)
    except tc.config.NoProgress:
        return True
    return False


with tempfile.TemporaryDirectory() as td:
    cfg = make_cfg(Path(td))
    profile = tc.agents.replace(make_profile(), fallback_models=())
    refusal = {
        "provider": "codex",
        "account": tc.quota.Quota(cfg).codex_account_fingerprint(),
        "rc": 1,
        "saw_work": False,
        "terminal_failure": PLAIN_UNSUPPORTED,
    }
    tc.agents.note_codex_round_rejection(cfg, profile, profile, dict(refusal, saw_work=True))
    check("a rejection after work does not pause a pinned model", authoring_paused(cfg, profile), False)
    tc.agents.note_codex_round_rejection(cfg, profile, profile, refusal)
    check("a zero-work rejection pauses this pin", authoring_paused(cfg, profile), True)
    check("another model is not paused", authoring_paused(cfg, tc.agents.replace(profile, model=LUNA)), False)
    codex_login(cfg, "acct-replacement")
    check("a replacement login is not paused", authoring_paused(cfg, profile), False)


def same_account_access_recheck():
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg(Path(td))
        profile = make_profile()
        ttl = tc.agents.CODEX_MODEL_ACCESS_TTL
        now = 100_000
        with (
            patch.object(tc.agents.time, "time", side_effect=lambda: now),
            patch.object(tc.agents, "run_process", return_value=OK) as probe,
        ):
            selected = tc.resolve_codex_model_access(cfg, profile)
            now += ttl - 10
            login = tc.quota.Quota(cfg).codex_account_fingerprint()
            refusal = {
                "provider": "codex",
                "account": login,
                "rc": 1,
                "saw_work": False,
                "terminal_failure": json.dumps({"status": 401, "error": {"message": "expired access token"}}),
            }
            tc.agents.note_codex_round_rejection(cfg, profile, selected, refusal)
            cached = tc.resolve_codex_model_access(cfg, profile)
            check("cached Codex access leaves the later refusal in force", authoring_paused(cfg, cached), True)
            check("the valid cache did not probe again", probe.call_count, 1)
            auth = cfg.home / ".codex" / "auth.json"
            auth.write_text(json.dumps({"tokens": {"account_id": "acct-test", "access_token": "renewed"}}))
            check(
                "renewed credentials have the same account fingerprint",
                tc.quota.Quota(cfg).codex_account_fingerprint(),
                login,
            )
            check("renewed credentials end the login pause", authoring_paused(cfg, cached), False)
            # A later login refusal under the renewed credential lasts until a fresh probe succeeds.
            tc.agents.note_codex_round_rejection(cfg, profile, selected, refusal)
            check("the later refusal pauses the renewed credential", authoring_paused(cfg, cached), True)
            now += 11
            refreshed = tc.resolve_codex_model_access(cfg, profile)
            models = [call.args[0][call.args[0].index("--model") + 1] for call in probe.call_args_list]
            check("the expired cache triggers a fresh probe of the same model", models, [SOL, SOL])
            check("the successful fresh probe ends the older pause", authoring_paused(cfg, refreshed), False)


same_account_access_recheck()


check(
    "a refusal is not charged to a login switched to during the round",
    round_outcome(METADATA_MISS, switch_to="acct-other")[:3],
    (SOL, 1, True),
)
check(
    "a refusal of a fallback selected for the previous login does not move the new one down",
    round_outcome(METADATA_MISS, selected_model=SOL_FALLBACK, switch_before_launch="acct-other")[:3],
    (SOL, 1, True),
)
check(
    "a launch whose login could not be read records nothing",
    round_outcome(METADATA_MISS, launch_known=False)[:3],
    (SOL, 1, True),
)


def launched_login(switch_to):
    """The login run_agent_proc records for a real process that changes the login while it runs."""
    with tempfile.TemporaryDirectory() as td:
        cfg = make_cfg(Path(td))
        codex_login(cfg, "acct-a")
        fingerprint = tc.quota.Quota(cfg).codex_account_fingerprint
        before, auth = fingerprint(), cfg.home / ".codex" / "auth.json"
        changed = json.dumps({"tokens": {"account_id": switch_to, "access_token": "secret-new"}})
        tc.agents.run_agent_proc(
            [sys.executable, "-c", f"from pathlib import Path; Path({str(auth)!r}).write_text({changed!r}); exit(1)"],
            env=dict(os.environ),
            logdir=Path(td) / "logs",
            label="agent-codex",
            provider="codex",
            quota_cfg=cfg,
        )
        return tc.agents.take_last_agent_run()["account"] == before, fingerprint() == before


check("a Codex run records the login it was launched with", launched_login("acct-b"), (True, False))


@contextlib.contextmanager
def dispatching(do_roadmap, *, run_process=lambda argv, **kwargs: OK, account=None):
    """Yield a config and a function that dispatches (stage, path) with one run_round's opts; only the
    probe, the stages and the reads around them are faked."""
    from unittest.mock import patch

    wu = tc.work_units
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cfg = make_cfg(root)
        cfg.wid, cfg.checkout, cfg.logdir = "test", root / "checkout", root / "logs"
        w = SimpleNamespace(cfg=cfg, counters=SimpleNamespace(read=lambda key: 0, write=lambda *a: None))
        opts = tc.RoundOpts(
            only=[], agent="codex", work_model="codex", sandbox_host=True, dry_run=False, account=account
        )
        with (
            patch.object(tc.agents, "run_process", side_effect=run_process),
            patch.object(tc.agents, "warn_red"),
            patch.object(wu, "do_progress", return_value=None),
            patch.object(wu, "do_roadmap", side_effect=lambda *args: do_roadmap(cfg)),
            patch.object(wu, "_bubble", return_value=False),
            patch.object(wu.shutil, "which", return_value="/usr/bin/codex"),
            patch.object(wu, "_still_actionable", return_value=True),
            patch.object(wu, "_check_stage_read_quota"),
            patch.object(wu, "_progress_snapshot", return_value=None),
            patch.object(wu, "_checkout_head", return_value=None),
            patch.object(wu, "log_round_file_changes"),
            patch.object(wu, "report_runtime"),
            patch("tauceti_worker.activity.select"),
            patch("tauceti_worker.claude_api.api_mode", return_value=False),
        ):
            yield (
                cfg,
                lambda stage, path: wu.dispatch(
                    stage, w, SimpleNamespace(open_prs=[]), tc.Candidate(0, "", path), opts
                ),
            )


def consecutive_dispatches(*, decline_first):
    """One run_round's opts across a declined progress candidate and a roadmap round the model rejects."""
    renderer = tc.agents.AgentTranscriptRenderer("codex")
    for line in METADATA_MISS.splitlines():
        renderer.render_line(line + "\n")

    def rejected_round(cfg):
        tc.agents._LAST_AGENT_RUN = {
            "provider": "codex",
            "account": tc.quota.Quota(cfg).codex_account_fingerprint(),
            "rc": 1,
            "saw_work": renderer.saw_work,
            "terminal_failure": renderer.terminal_failure_text,
        }
        return 1

    with dispatching(rejected_round) as (cfg, dispatch):
        if decline_first:
            dispatch("progress", "report")
        try:
            dispatch("roadmap", "any")
        except tc.NoProgress:
            pass
        return tc.resolve_codex_model_access(cfg, make_profile()).model


check("a rejected round records its miss", consecutive_dispatches(decline_first=False), SOL_FALLBACK)
check(
    "a rejected round after a declined candidate records its miss",
    consecutive_dispatches(decline_first=True),
    SOL_FALLBACK,
)


def switch_during_probe(number, *, refused, account):
    """Dispatch a round whose login changes from acct-test to acct-other during probe ``number``, or after
    dispatch's own --account check for 0. The first ``refused`` probes refuse their model, later ones succeed.

    Returns the logins that probed, the logins that reached authoring, the login the cache entry is for,
    and whether --account stopped the round."""
    from unittest.mock import patch

    probed, authored = [], []

    def login():
        return tc.quota.Quota(cfg).codex_account().account_id

    def switch(*args, **kwargs):
        if len(probed) == number:
            codex_login(cfg, "acct-other")
        return True

    def probe(argv, **kwargs):
        probed.append(login())
        switch()
        model = argv[argv.index("--model") + 1]
        return SimpleNamespace(returncode=1, stdout=live_rejection(model), stderr="") if len(probed) <= refused else OK

    with dispatching(lambda cfg: authored.append(login()), run_process=probe, account=account) as (cfg, dispatch):
        stopped = False
        with patch.object(tc.work_units, "_still_actionable", side_effect=switch):
            try:
                dispatch("roadmap", "any")
            except tc.config.Die as error:
                stopped = "--account acct-test, but" in str(error)
        cached = (tc.quota._read_json_file(cfg.quota_cache / "codex-model-access.json") or {}).get("fp")
        if cached == tc.quota.Quota(cfg).codex_account_fingerprint():
            cached = login()
    return probed, authored, cached, stopped


for moment, number, refused, probes_after in (
    ("before the first probe", 0, 0, 1),
    ("during a successful probe", 1, 0, 1),
    ("during a refused probe", 1, 1, 2),
    ("during the confirmation of a refusal", 2, 2, 2),
    ("during a successful fallback probe", 3, 2, 1),
    ("during a refused fallback probe", 3, 3, 2),
    ("during the last fallback probe", 4, 4, 1),
):
    check(
        f"--account stops a round whose login changes {moment}",
        switch_during_probe(number, refused=refused, account="acct-test"),
        (["acct-test"] * number, [], None, True),
    )
    check(
        f"without --account a login that changes {moment} is probed and authors",
        switch_during_probe(number, refused=refused, account=None),
        (["acct-test"] * number + ["acct-other"] * probes_after, ["acct-other"], "acct-other", False),
    )

print(f"\n{'PASS' if not fails else 'FAIL'}: {fails} mismatch(es)")
sys.exit(1 if fails else 0)
