"""tauceti_worker.agents — prompt filling, the host/bubble checkout, and the agent launch: the host
argv path and the repo-scoped bubble sandbox path (plus per-worker $HOME isolation)."""

from __future__ import annotations

import base64
import contextlib
import errno
import fcntl
import functools
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # annotations only; importing at runtime would invert the layer order
    from .work_units import RoundOpts, Worker

from . import build_caches, claim_outage
from .agy_oauth_proxy import AGY_OAUTH_NO_PROXY, AgyOAuthMailboxProxy, AgyOAuthProxy, start_agy_oauth_proxy
from .config import Config, Die, GitHubUnavailable, NoProgress, full_quality, log, warn_red
from .constants import (
    AGY_AUTHORING_FALLBACK_MODELS,
    AGY_CMD,
    AUTHORING_DEFAULTS,
    CLAUDE_AUTHORING_FALLBACK_MODELS,
    CLAUDE_CMD,
    CLAUDE_MODEL_ACCESS_TTL,
    CODEX_AUTHORING_FALLBACK_MODELS,
    CODEX_DEFAULT_MODEL_MIN_CLI,
    CODEX_MODEL_ACCESS_TTL,
    EX_CLAIM_COLLISION,
    GROK_CMD,
    OPENROUTER_MODELS,
    PI_RUN,
    PI_THINKING_LEVELS,
    REVIEW,
    REVIEW_HEAD_CHANGED_EXIT,
    ROADMAP,
    TAUCETI,
)
from .excerpt import ends
from .github import me
from .paths import HERE, legacy_data_root
from .processes import PARENT_BOUND_AGENT as _PARENT_BOUND_AGENT
from .processes import owned_process
from .processes import run as run_process
from .quota import (
    Quota,
    _claude_keychain_creds_interactive,
    _codex_store_setting,
    _read_json_file,
    _safe_exists,
    _write_json_atomic,
    claude_dir,
    claude_usage_credentials,
    codex_dir,
    mirror_creds,
)
from .review_diagnostics import failure_summary
from .runtime_status import report_failure, report_runtime
from .transcript import AgentTranscriptRenderer
from .usage import UsageError, kiro_data_dir, kiro_process_env, snapshot_kiro_auth_db

# ============================================================================


@dataclass(frozen=True)
class AuthoringProfile:
    """Exact provider configuration consumed by both execution backends."""

    provider: str
    model: str
    effort: str | None
    model_source: str
    effort_source: str
    fallback_models: tuple[str, ...] = ()
    inference_provider: str | None = None

    @property
    def fallback_model(self) -> str | None:
        return self.fallback_models[0] if self.fallback_models else None


def _validate_kiro_model_pin(model: str, source: str) -> str:
    """Reject Kiro's router anywhere an exact model id is required."""
    if model.lower().startswith("auto"):
        raise Die(f"Kiro model from {source} must be an exact model id, not the Auto router: {model!r}")
    _reject_retired_opus(model, source)
    return model


def _validate_agy_model_pin(model: str, source: str) -> str:
    """Reject Antigravity's auto router or retired Opus models anywhere an exact id is required."""
    if model.lower().startswith("auto"):
        raise Die(f"Antigravity model from {source} must be an exact model id, not Auto: {model!r}")
    _reject_retired_opus(model, source)
    return model


def _validate_grok_model_pin(model: str, source: str) -> str:
    """Reject empty or OpenRouter-scoped ids for native Grok Build CLI."""
    if "/" in model:
        raise Die(f"Grok model from {source} must be a native Grok Build model id, not an OpenRouter id: {model!r}")
    return model


def _reject_retired_opus(model: str, source: str) -> None:
    """Keep direct Claude and Kiro dispatches off the replaced Opus generation."""
    if model.lower() in {"claude-opus-4.8", "claude-opus-4-8"}:
        raise Die(
            f"Claude Opus 4.8 from {source} is retired; use a current exact Opus model "
            "(claude-opus-5-6 for Claude, claude-opus-5 on Kiro)"
        )


def resolve_authoring_profile(
    provider: str,
    *,
    cli_model: str | None = None,
    cli_effort: str | None = None,
    cli_provider: str | None = None,
    resolved_fallback_model: str | None = None,
) -> AuthoringProfile:
    """Resolve CLI > provider environment > committed default, without user CLI config.

    `TAUCETI_CODEX_MODEL` remains a deprecated authoring-only fallback. Reviews
    deliberately use `TAUCETI_REVIEW_CODEX_MODEL` instead.
    """

    inference_provider = None
    if provider == "pi":
        inference_provider = (
            cli_provider if cli_provider is not None else os.environ.get("TAUCETI_AUTHORING_PI_PROVIDER", "")
        ).strip()
        if not inference_provider:
            raise Die("Pi requires a nonempty --provider or TAUCETI_AUTHORING_PI_PROVIDER")
        if cli_model is not None and not cli_model.strip():
            raise Die("Pi requires a nonempty --author-model or TAUCETI_AUTHORING_PI_MODEL")
        if cli_effort is not None and not cli_effort.strip():
            raise Die("Pi --author-effort must not be empty")
    elif cli_provider is not None:
        raise Die("--provider requires --agent pi")

    cli_model = cli_model.strip() if cli_model else None
    cli_effort = cli_effort.strip() if cli_effort else None
    resolved_fallbacks = (
        tuple(part.strip() for part in resolved_fallback_model.split(",") if part.strip())
        if resolved_fallback_model
        else ()
    )
    key = provider.upper()
    model_env = f"TAUCETI_AUTHORING_{key}_MODEL"
    effort_env = f"TAUCETI_AUTHORING_{key}_EFFORT"

    if provider in AUTHORING_DEFAULTS:
        default_model, default_effort = AUTHORING_DEFAULTS[provider]
    elif provider in OPENROUTER_MODELS:
        default_model, default_effort = OPENROUTER_MODELS[provider], None
    else:
        raise Die(f"no authoring profile for provider {provider!r}")

    legacy = ((os.environ.get("TAUCETI_CODEX_MODEL") or "").strip() or None) if provider == "codex" else None
    env_model = (os.environ.get(model_env) or "").strip() or None
    if cli_model:
        model, model_source = cli_model, "--author-model"
    elif env_model:
        model, model_source = env_model, f"${model_env}"
    elif legacy:
        model, model_source = legacy, "$TAUCETI_CODEX_MODEL (deprecated; authoring only)"
    else:
        model, model_source = default_model, "repository default"

    env_effort = (os.environ.get(effort_env) or "").strip() or None
    if provider in OPENROUTER_MODELS and (cli_effort or env_effort):
        raise Die(f"authoring effort is not supported for OpenRouter agent {provider}")
    if cli_effort:
        effort, effort_source = cli_effort, "--author-effort"
    elif env_effort:
        effort, effort_source = env_effort, f"${effort_env}"
    else:
        effort, effort_source = default_effort, "repository default"

    if not model:
        if provider == "pi":
            raise Die("Pi requires a nonempty --author-model or TAUCETI_AUTHORING_PI_MODEL")
        raise Die(f"authoring model for {provider} must not be empty")
    if provider == "kiro":
        _validate_kiro_model_pin(model, model_source)
    elif provider == "agy":
        _validate_agy_model_pin(model, model_source)
    elif provider == "grok":
        _validate_grok_model_pin(model, model_source)
    elif provider == "claude":
        _reject_retired_opus(model, model_source)
    elif provider == "pi" and effort not in PI_THINKING_LEVELS:
        raise Die(f"Pi thinking level from {effort_source} must be one of: {', '.join(PI_THINKING_LEVELS)}")
    if effort and not re.fullmatch(r"[A-Za-z0-9._-]+", effort):
        raise Die(f"authoring effort for {provider} contains unsupported characters: {effort!r}")
    fallback_models: tuple[str, ...] = ()
    if provider in ("codex", "claude", "agy"):
        if resolved_fallbacks:
            # Internal loop-child handoff: the parent already resolved whether its model was a default
            # (eligible for fallback) or an operator pin. Without this provenance, pinning the resolved
            # model into the child would accidentally turn the default into an explicit override.
            fallback_models = resolved_fallbacks
        elif model_source == "repository default" and model == AUTHORING_DEFAULTS[provider][0]:
            fallback_models = {
                "codex": CODEX_AUTHORING_FALLBACK_MODELS,
                "claude": CLAUDE_AUTHORING_FALLBACK_MODELS,
                "agy": AGY_AUTHORING_FALLBACK_MODELS,
            }[provider]
    return AuthoringProfile(
        provider,
        model,
        effort,
        model_source,
        effort_source,
        fallback_models=fallback_models,
        inference_provider=inference_provider,
    )


def _authoring_profile(value: AuthoringProfile | str) -> AuthoringProfile:
    return value if isinstance(value, AuthoringProfile) else resolve_authoring_profile(value)


_CODEX_MODEL_ERROR_STATUSES = {400, 403, 404}
_CODEX_MODEL_ERROR_MESSAGE = re.compile(
    r"not supported when using codex"
    r"|model requires a newer version of codex"  # reported in openai/codex#60686
    r"|does not exist or you do not have access"
    r"|(?:no|(?:do|does) not have) access to (?:this )?model"
    r"|model[_ ]not[_ ]found|model metadata for .*? not found"
    r"|unsupported model|invalid model|unknown model"
    r"|model .*?not entitled|not entitled to (?:this |use )?model",
    re.I,
)
# Since 0.165.0 Codex reports a `model_not_found` rejection as the provider's bare message, without the
# status and code. Match those sentences whole, so other plain-text failures stay unclassified.
_CODEX_PLAIN_MODEL_ERROR = re.compile(
    r"The ['`][^'`]+['`] model is not supported when using Codex with a ChatGPT account\.?"
    r"|The ['`][^'`]+['`] model requires a newer version of Codex\."
    r" Please upgrade to the latest app or CLI and try again\.?"
    r"|The (?:requested )?model ['`][^'`]+['`] does not exist(?: or you do not have access to it)?\.?"
)
_CODEX_MODEL_ACCESS_PROMPT = "Reply with exactly OK. Do not use tools."


def _codex_error_details(transcript: str) -> tuple[int | None, str | None, str | None]:
    """Parse Codex JSONL's terminal HTTP status/message/code; never classify raw transcript text."""
    failed_payload = error_payload = None
    for line in transcript.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except (TypeError, ValueError):
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "turn.failed":
            error = event.get("error")
            if isinstance(error, dict) and isinstance(error.get("message"), str):
                failed_payload = error["message"]
        elif kind and ("error" in kind or "failed" in kind):
            if error_payload is None and isinstance(event.get("message"), str):
                error_payload = event["message"]

    for payload in (failed_payload, error_payload):
        if details := _codex_payload_details(payload):
            return details
    return None, None, None


def _codex_payload_details(payload) -> tuple[int | None, str | None, str | None] | None:
    """Decode one Codex error payload into its HTTP status, message and error code."""
    if not isinstance(payload, str):
        return None
    if _CODEX_PLAIN_MODEL_ERROR.fullmatch(payload.strip()):
        return None, payload.strip(), "model_not_found"
    try:
        decoded = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if not isinstance(decoded, dict):
        return None
    error = decoded.get("error")
    error = error if isinstance(error, dict) else {}
    status = decoded.get("status", error.get("status"))
    if isinstance(status, bool):
        status = None
    elif isinstance(status, str) and status.lstrip("-").isdigit():
        status = int(status)
    if not isinstance(status, int):
        status = None
    message = error.get("message") or decoded.get("message")
    code = error.get("code") or decoded.get("code")
    return status, message if isinstance(message, str) else None, code if isinstance(code, str) else None


def _codex_model_rejected(status: int | None, message: str | None, code: str | None) -> bool:
    if status is None:
        return isinstance(message, str) and _CODEX_PLAIN_MODEL_ERROR.fullmatch(message) is not None
    return bool(
        status in _CODEX_MODEL_ERROR_STATUSES
        and (code == "model_not_found" or isinstance(message, str) and _CODEX_MODEL_ERROR_MESSAGE.search(message))
    )


def _codex_model_unavailable(returncode: int, transcript: str) -> bool:
    """Only a client rejection that Codex reports for the model itself confirms an entitlement miss."""
    return returncode != 0 and _codex_model_rejected(*_codex_error_details(transcript))


def _without_usage_credentials(env: dict) -> dict:
    """Keep usage-login configuration inside worker orchestration, away from agent processes."""
    return {
        k: v
        for k, v in env.items()
        if k not in ("TAUCETI_CLAUDE_USAGE_CREDENTIALS", "TAUCETI_CLAUDE_USAGE_OPERATOR_HOME")
    }


def _codex_model_probe(cfg: Config, model: str, *, account: str | None = None) -> subprocess.CompletedProcess[str]:
    """Make one read-only, ephemeral request that cannot mutate the authoring checkout.

    Raises Die instead when the login is not the ``account`` requested with --account."""
    cfg.state.mkdir(parents=True, exist_ok=True)
    env = _without_usage_credentials(dict(os.environ))
    env.pop("OPENAI_API_KEY", None)  # authoring is subscription-paced; probe that same account
    env.pop("ANTHROPIC_API_KEY", None)
    command = [
        "codex",
        "exec",
        "--json",
        "--model",
        model,
        "--sandbox",
        "read-only",
        "--skip-git-repo-check",
        "--ephemeral",
        "--ignore-user-config",
        "--ignore-rules",
    ]
    # --ignore-user-config also drops the user's credential store, leaving the system or workspace
    # default to choose it. Repeat an explicit `file` only when no project layer above a launch
    # directory sets the store: a -c override outranks project layers, which authoring honours.
    quota = Quota(cfg)
    if _codex_store_setting(codex_dir(cfg.home) / "config.toml") == "file" and quota._codex_project_store() is None:
        command += ["-c", 'cli_auth_credentials_store="file"']
    command.append(_CODEX_MODEL_ACCESS_PROMPT)
    # The login can change between any two probes, so --account is checked right before each one.
    if account and (problem := quota.codex_account_problem(account)):
        raise Die(f"codex model-access probe: {problem}")
    try:
        return run_process(
            command,
            cwd=cfg.state,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=120,
        )
    except OSError as error:
        raise NoProgress(f"codex model-access probe could not launch: {error}") from error
    except subprocess.TimeoutExpired as error:
        raise NoProgress("codex model-access probe timed out after 120s; not launching authoring") from error


def _codex_probe_failure(model: str, result: subprocess.CompletedProcess[str]) -> NoProgress:
    status, message, _ = _codex_error_details(result.stdout or "")
    detail = message or ends(result.stderr, 1000) or f"exit {result.returncode}"
    status_text = f"HTTP {status}: " if status is not None else ""
    return NoProgress(
        f"codex model-access probe for {model} failed without confirming subscription unavailability "
        f"({status_text}{detail}); not launching authoring"
    )


def codex_model_accessible(cfg: Config, model: str, *, account: str | None = None) -> bool:
    """Whether Codex serves `model` to this account and CLI; NoProgress when the probe cannot tell."""
    # Reconfirm a rejection before reporting it. Both probes are trivial, read-only, and
    # checkout-independent; the real authoring prompt is still executed exactly once.
    for _ in range(2):
        result = _codex_model_probe(cfg, model, account=account)
        if result.returncode == 0:
            return True
        if not _codex_model_unavailable(result.returncode, result.stdout or ""):
            raise _codex_probe_failure(model, result)
    # Codex's own words can say which cause it is, such as an outdated CLI.
    log(f"codex: {model} refused: {_codex_error_details(result.stdout or '')[1] or 'model_not_found'}")
    return False


def codex_default_unavailable(model: str) -> str:
    """The two causes of a rejected default model, which Codex can report alike."""
    return (
        f"{model} is unavailable to this subscription or to this Codex CLI "
        f"(it needs Codex {CODEX_DEFAULT_MODEL_MIN_CLI} or later)"
    )


def resolve_codex_model_access(
    cfg: Config, profile: AuthoringProfile, *, account: str | None = None
) -> AuthoringProfile:
    """Resolve a default Codex profile along its fallback chain before the real task runs.

    Explicit model pins have no fallback and bypass this probe. A confirmed result is cached per worker
    and account; failures that might be transient are never cached and never cause a downgrade.
    Raises NoProgress when the login changes during each of three rounds of probes, and Die when a probe
    would run under a login that is not the ``account`` requested with --account.
    """
    fallbacks = profile.fallback_models
    if profile.provider != "codex" or not fallbacks:
        return profile

    chain = (profile.model, *fallbacks)
    fp = Quota(cfg).codex_account_fingerprint()
    cache_path = cfg.quota_cache / "codex-model-access.json"
    cached = _read_json_file(cache_path) or {}
    fetched_at = cached.get("fetched_at")
    age_ok = (
        isinstance(fetched_at, (int, float))
        and not isinstance(fetched_at, bool)
        and time.time() - fetched_at <= CODEX_MODEL_ACCESS_TTL
    )
    cached_selected = cached.get("selected_model")
    if (
        fp is not None
        and cached.get("fp") == fp
        and cached.get("primary_model") == profile.model
        and cached.get("fallback_models") == list(fallbacks)
        and age_ok
        and isinstance(cached_selected, str)
        and cached_selected in chain
    ):
        selected_model = cached_selected
    else:
        # If the login changed during the probes, we cannot tell which login each answer is from, so the
        # answers are dropped and the current login is probed.
        for _ in range(3):
            selected_model = next(
                (model for model in chain[:-1] if codex_model_accessible(cfg, model, account=account)), chain[-1]
            )
            probed_fp, fp = fp, Quota(cfg).codex_account_fingerprint()
            if fp == probed_fp:
                break
            log("codex: the login changed during the model-access probes")
        else:
            raise NoProgress("the Codex login kept changing during the model-access probes; not launching authoring")

        if fp is not None:
            _record_codex_model_access(cfg, fp, profile, selected_model)

    if selected_model == profile.model:
        return replace(profile, fallback_models=())
    log(f"codex: {codex_default_unavailable(profile.model)}; using {selected_model}")
    return replace(profile, model=selected_model, model_source="subscription fallback", fallback_models=())


def _record_codex_model_access(cfg: Config, fp: str, profile: AuthoringProfile, selected_model: str) -> None:
    cfg.quota_cache.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(
        cfg.quota_cache / "codex-model-access.json",
        {
            "fetched_at": int(time.time()),
            "fp": fp,
            "primary_model": profile.model,
            "fallback_models": list(profile.fallback_models),
            "selected_model": selected_model,
        },
    )


def _refused_login(run: dict, current: str | None, cache_path: Path, *, fallback: bool) -> str | None:
    """The login to charge a round's model refusal to, or None when that is in doubt."""
    # The refusal belongs to the login the agent launched with. A login changed since then, by the
    # operator or by a token renewal, leaves that in doubt, so the refusal is dropped.
    fp = run.get("account")
    if fp is None or fp != current:
        return None
    # A fallback's selection is in the cache; a login that entry is not for has not refused the models above.
    if fallback and (_read_json_file(cache_path) or {}).get("fp") != fp:
        return None
    return fp


def note_codex_round_rejection(
    cfg: Config, profile: AuthoringProfile, selected: AuthoringProfile, run: dict | None
) -> None:
    """Cache a model miss that the authoring round itself hit, so the next round takes the next fallback.

    The probe runs the host's `codex`; a Bubble round runs the sandbox image's, which can reject a
    model the host CLI accepts. ``profile`` is the unresolved default, ``selected`` what the round ran,
    and ``run`` the round's ``take_last_agent_run()`` record.
    """
    if not run or run.get("provider") != "codex" or not run.get("rc") or run.get("saw_work"):
        return
    details = _codex_payload_details(run.get("terminal_failure"))
    if not details or not _codex_model_rejected(*details):
        return
    detail = details[1] or details[2] or f"HTTP {details[0]}"
    chain = (profile.model, *profile.fallback_models)
    try:
        idx = chain.index(selected.model)
    except ValueError:
        idx = len(chain) - 1
    if idx >= len(chain) - 1:
        warn_red(f"codex: the authoring round rejected the fallback model {selected.model} ({detail})")
        return
    next_model = chain[idx + 1]
    fp = _refused_login(
        run, Quota(cfg).codex_account_fingerprint(), cfg.quota_cache / "codex-model-access.json", fallback=idx > 0
    )
    if fp is not None:
        _record_codex_model_access(cfg, fp, profile, next_model)
    warn_red(
        f"codex: the authoring round rejected {selected.model} ({detail}) although it was the "
        f"selected model; the sandbox Codex CLI may be older than the host's. "
        + (
            f"Later rounds use {next_model} until the cached result expires."
            if fp is not None
            else "The login it ran under is unknown or has changed, so the miss is not cached."
        )
    )


# Claude Code prints its own wording, not the API's, for a model the account cannot use (404), a plan
# without the model, and a client older than the model's minimum version (400).
_CLAUDE_MODEL_ERROR_MESSAGE = re.compile(
    r"issue with the selected model"
    r"|not available with the Claude \w+ plan"
    r"|does not support this model"
    r"|not_found_error"
    r"|model:\s*\S+\s*(?:not found|does not exist)"
    r"|does not exist or you do not have access"
    r"|(?:no|(?:do|does) not have) access to (?:this )?model"
    r"|model[_ ]not[_ ]found"
    r"|unsupported model|invalid model|unknown model"
    r"|model .*?not (?:available|entitled|supported)|not entitled to (?:this |use )?model",
    re.I,
)


def _claude_model_rejected(terminal_failure: str | None) -> str | None:
    """Return a short rejection detail when Claude refused the requested model before doing work."""
    if not isinstance(terminal_failure, str) or not terminal_failure.strip():
        return None
    text = terminal_failure.strip()
    if _CLAUDE_MODEL_ERROR_MESSAGE.search(text):
        return text.splitlines()[0][:240]
    return None


def resolve_claude_model_access(cfg: Config, profile: AuthoringProfile) -> AuthoringProfile:
    """Apply a cached Claude model-access fallback without running a preflight probe.

    Claude Code has no free ephemeral probe, so the default model runs directly until a 0-turn round
    confirms a model-access rejection and caches the next model in ``profile.fallback_models``.
    """
    fallbacks = profile.fallback_models
    if profile.provider != "claude" or not fallbacks:
        return profile

    chain = (profile.model, *fallbacks)
    fp = Quota(cfg).claude_account_fingerprint()
    cache_path = cfg.quota_cache / "claude-model-access.json"
    cached = _read_json_file(cache_path) or {}
    fetched_at = cached.get("fetched_at")
    age_ok = (
        isinstance(fetched_at, (int, float))
        and not isinstance(fetched_at, bool)
        and time.time() - fetched_at <= CLAUDE_MODEL_ACCESS_TTL
    )
    cached_selected = cached.get("selected_model")
    if (
        fp is not None
        and cached.get("fp") == fp
        and cached.get("primary_model") == profile.model
        and cached.get("fallback_models") == list(fallbacks)
        and age_ok
        and isinstance(cached_selected, str)
        and cached_selected in chain
    ):
        selected_model = cached_selected
    else:
        selected_model = profile.model

    if selected_model == profile.model:
        return replace(profile, fallback_models=())
    log(f"claude: {profile.model} is unavailable to this subscription; using {selected_model}")
    return replace(profile, model=selected_model, model_source="subscription fallback", fallback_models=())


def _record_claude_model_access(cfg: Config, fp: str, profile: AuthoringProfile, selected_model: str) -> None:
    cfg.quota_cache.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(
        cfg.quota_cache / "claude-model-access.json",
        {
            "fetched_at": int(time.time()),
            "fp": fp,
            "primary_model": profile.model,
            "fallback_models": list(profile.fallback_models),
            "selected_model": selected_model,
        },
    )


def note_claude_round_rejection(
    cfg: Config, profile: AuthoringProfile, selected: AuthoringProfile, run: dict | None
) -> None:
    """Cache a 0-turn Claude model rejection so the next round steps down ``profile.fallback_models``.

    ``run`` is the round's ``take_last_agent_run()`` record.
    """
    if not run or run.get("provider") != "claude" or not run.get("rc") or run.get("saw_work"):
        return
    detail = _claude_model_rejected(run.get("terminal_failure"))
    if not detail:
        return
    chain = (profile.model, *profile.fallback_models)
    try:
        idx = chain.index(selected.model)
    except ValueError:
        idx = len(chain) - 1
    if idx >= len(chain) - 1:
        warn_red(f"claude: the authoring round rejected the fallback model {selected.model} ({detail})")
        return
    next_model = chain[idx + 1]
    fp = _refused_login(
        run, Quota(cfg).claude_account_fingerprint(), cfg.quota_cache / "claude-model-access.json", fallback=idx > 0
    )
    if fp is not None:
        _record_claude_model_access(cfg, fp, profile, next_model)
    warn_red(
        f"claude: the authoring round rejected {selected.model} ({detail}). "
        + (
            f"Later rounds use {next_model} until the cached result expires."
            if fp is not None
            else "The login it ran under is unknown or has changed, so the miss is not cached."
        )
    )


def _kiro_model_ids(payload) -> set[str]:
    """Extract exact ids from the documented `--list-models --format json` shapes."""
    found: set[str] = set()
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, str):
                found.add(item)
            else:
                found.update(_kiro_model_ids(item))
    elif isinstance(payload, dict):
        for key in ("id", "modelId", "model_id"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                found.add(value)
        for key in ("models", "availableModels", "available_models", "data"):
            if key in payload:
                found.update(_kiro_model_ids(payload[key]))
    return found


def validate_kiro_model_access(cfg: Config, profile: AuthoringProfile) -> AuthoringProfile:
    """Confirm that Kiro advertises the exact pinned model without sending a prompt."""
    if profile.provider != "kiro":
        return profile
    _validate_kiro_model_pin(profile.model, profile.model_source)
    cfg.state.mkdir(parents=True, exist_ok=True)
    env = kiro_process_env(_without_usage_credentials(dict(os.environ)))
    try:
        result = subprocess.run(
            ["kiro-cli", "chat", "--list-models", "--format", "json"],
            cwd=cfg.state,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=60,
        )
    except OSError as e:
        raise NoProgress(f"Kiro model-access check could not launch: {e}") from e
    except subprocess.TimeoutExpired as e:
        raise NoProgress("Kiro model-access check timed out after 60s; not launching authoring") from e
    if result.returncode != 0:
        detail = ends(result.stderr or result.stdout or f"exit {result.returncode}", 1000)
        raise NoProgress(f"Kiro could not list this account's models: {detail}")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        raise NoProgress("Kiro returned malformed JSON from --list-models; not risking its Auto router") from e
    models = _kiro_model_ids(payload)
    if not models:
        raise NoProgress("Kiro returned no model ids from --list-models; not risking its Auto router")
    if profile.model not in models:
        available = ", ".join(sorted(models))
        raise NoProgress(
            f"Kiro model {profile.model!r} is not available to this account (available: {available}); "
            "the worker will not fall back to Auto"
        )
    return profile


def _agy_auth_dir(home: Path) -> Path:
    return home / ".gemini" / "antigravity-cli"


def _agy_has_auth_files(agy_dir: Path) -> bool:
    return _safe_exists(agy_dir / "antigravity-oauth-token") or _safe_exists(agy_dir / "jetski_state.pbtxt")


def _write_agy_token_atomic(dst: Path, raw: str) -> None:
    gem_dir = dst.parent.parent
    gem_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(gem_dir, 0o700)
    dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(dst.parent, 0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", dir=dst.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(raw)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, dst)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _ensure_isolated_agy_auth(home: Path) -> None:
    """Lazy-seed Antigravity credentials into an isolated worker HOME without exposing real HOME."""
    iso_agy = _agy_auth_dir(home)
    marker = iso_agy / ".tauceti-creds-source"
    if not _safe_exists(marker):
        return
    try:
        marker_text = marker.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        marker_text = ""
    src_dir = Path(marker_text) if marker_text else None
    tok_dst = iso_agy / "antigravity-oauth-token"
    if not _safe_exists(tok_dst):
        copied = False
        if src_dir is not None:
            tok_src = src_dir / "antigravity-oauth-token"
            try:
                if _safe_exists(tok_src):
                    raw = _parse_agy_token_json(tok_src.read_text(encoding="utf-8", errors="replace"))
                    if raw is not None:
                        _write_agy_token_atomic(tok_dst, raw)
                        copied = True
            except OSError:
                pass
        if not copied:
            kr_tok = _agy_keyring_token(src_dir.parent if src_dir is not None else None)
            if kr_tok is not None:
                try:
                    _write_agy_token_atomic(tok_dst, kr_tok)
                except OSError:
                    pass
    if src_dir is not None:
        for name in _AGY_STAGE_META_FILES:
            dst = iso_agy / name
            src = src_dir / name
            if not _safe_exists(dst) and _safe_exists(src):
                try:
                    shutil.copyfile(src, dst)
                    os.chmod(dst, 0o600)
                except OSError:
                    pass


GROK_ENV = {
    "GROK_TELEMETRY_TRACE_UPLOAD": "0",
    "GROK_TELEMETRY_ENABLED": "0",
    "DISABLE_TELEMETRY": "1",
    "DISABLE_ERROR_REPORTING": "1",
    "GROK_FEEDBACK_ENABLED": "0",
    "GROK_DISABLE_AUTOUPDATER": "1",
    "GROK_DISABLE_EXPERIMENTS": "1",
    "GROK_MEMORY": "0",
    # `off` is the built-in name. $GROK_SANDBOX reads `disabled` as a custom profile, which does not exist.
    "GROK_SANDBOX": "off",
    **{
        f"GROK_{tool}_{kind}_ENABLED": "false"
        for tool in ("CLAUDE", "CURSOR")
        for kind in ("AGENTS", "RULES", "SKILLS", "MCPS", "HOOKS")
    },
}


# The only inherited GROK_* variables a round keeps: which gateway and sign-in service the operator uses,
# and limits on what may be used. Any other could replace the selected login, billing, model or agent:
# GROK_AUTH and GROK_AUTH_PATH, GROK_CODE_XAI_API_KEY, GROK_DEPLOYMENT_KEY, GROK_CONFIG, GROK_AGENT, ...
GROK_INHERITED = (
    "GROK_CLI_CHAT_PROXY_BASE_URL",
    "GROK_XAI_API_BASE_URL",
    "GROK_MODELS_BASE_URL",
    "GROK_MODELS_LIST_URL",
    "GROK_EXTRA_CA_BUNDLE",
    "GROK_OIDC_",
    "GROK_OAUTH2_",
    "GROK_FORCE_LOGIN_TEAM_ID",
    "GROK_DISABLE_API_KEY_AUTH",
)


def _grok_path(env: Mapping[str, str], name: str) -> Path | None:
    """The path in ``name``, or None when it is blank. `~` is expanded: no shell does it for `workers.toml`."""
    value = (env.get(name) or "").strip()
    return Path(os.path.expanduser(value)).absolute() if value else None


def _grok_home(env: Mapping[str, str]) -> Path:
    default = Path(env.get("HOME") or os.path.expanduser("~")) / ".grok"
    return _grok_path(env, "TAUCETI_GROK_HOME") or _grok_path(env, "GROK_HOME") or default.absolute()


def grok_auth_file(env: Mapping[str, str]) -> Path:
    """The login file for Grok: ``TAUCETI_GROK_HOME``'s (the worker's own copy once isolate_home has run),
    else the one the operator's own `grok` reads, where ``GROK_AUTH_PATH`` outranks ``GROK_HOME``."""
    override = None if _grok_path(env, "TAUCETI_GROK_HOME") else _grok_path(env, "GROK_AUTH_PATH")
    return override or _grok_home(env) / "auth.json"


def _has_grok_login(auth: Path) -> bool:
    """Whether ``auth`` holds a login. An empty file holds none, nor does one with only the plain API
    key that Grok can store there. Raises OSError for a file that cannot be read."""
    try:
        return bool(json.loads(auth.read_text(encoding="utf-8").strip() or "{}").keys() - {"xai::api_key"})
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (ValueError, AttributeError):
        raise OSError(errno.EINVAL, "it is not a JSON object") from None


def grok_credential(env: Mapping[str, str]) -> Path | None:
    """The login file a Grok round uses, or None for ``XAI_API_KEY``: without a login, or when API billing
    was asked for.

    Raises Die when neither can be used. That includes a login that exists but is unusable: the key must
    not replace it, because nobody chose to pay.
    """
    billing = (env.get("TAUCETI_GROK_BILLING") or "").strip()
    if billing not in ("", "api"):
        raise Die("TAUCETI_GROK_BILLING must be `api`, or unset to use the `grok login`.")
    auth = grok_auth_file(env)
    if not billing:
        problem = env.get("TAUCETI_GROK_LOGIN_ERROR")  # isolate_home could not copy the operator's login
        try:
            if not problem and _has_grok_login(auth):
                return auth
        except OSError as error:
            problem = f"cannot read the Grok login {auth}: {error.strerror}"
        other = next((name for name in ("GROK_AUTH", "GROK_AUTH_PROVIDER_COMMAND") if env.get(name)), None)
        if not problem and other:
            problem = f"there is no Grok login {auth}, and rounds do not use ${other}"
        if problem:
            raise Die(
                f"{problem}. Fix that and restart the worker, or set TAUCETI_GROK_BILLING=api to bill "
                "$XAI_API_KEY instead."
            )
    if not (env.get("XAI_API_KEY") or "").strip():
        why = "TAUCETI_GROK_BILLING is `api`" if billing else f"there is no Grok login in {auth}"
        legacy = "; rounds do not read $GROK_CODE_XAI_API_KEY" if env.get("GROK_CODE_XAI_API_KEY") else ""
        fix = "Set the key" if billing else "Run `grok login`, or set the key"
        raise Die(f"{why}, and $XAI_API_KEY is not set{legacy}. {fix}.")
    # Grok refuses every API key under either of these restrictions, which are the operator's to lift.
    disabled = (env.get("GROK_DISABLE_API_KEY_AUTH") or "").strip().lower() not in ("", "0", "false", "off", "no")
    if disabled or (env.get("GROK_FORCE_LOGIN_TEAM_ID") or "").strip():
        name = "GROK_DISABLE_API_KEY_AUTH" if disabled else "GROK_FORCE_LOGIN_TEAM_ID"
        raise Die(f"Grok would have to use $XAI_API_KEY, which ${name} forbids. Run `grok login`, or unset ${name}.")
    return None


def grok_process_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for `grok` subprocesses: telemetry and compat loaders off, and one chosen credential.

    That is ``grok_credential``'s, which may raise Die. With a login, ``XAI_API_KEY`` is removed and Grok's
    own switch against API keys is set, which also covers a key in ``auth.json`` and an xAI key in
    ``config.toml``. Grok itself prefers a login to the key, so ``TAUCETI_GROK_BILLING=api`` moves
    ``GROK_HOME`` to a subdirectory without one.
    Inherited ``GROK_*`` variables are dropped, except ``GROK_INHERITED``.
    """
    source = _without_usage_credentials(dict(os.environ if env is None else env))
    out = {k: v for k, v in source.items() if not k.startswith("GROK_") or k.startswith(GROK_INHERITED)}
    for provider in ("ANTHROPIC", "OPENAI", "KIRO", "OPENROUTER"):
        out.pop(f"{provider}_API_KEY", None)
    out.pop("OPENROUTER_MANAGEMENT_KEY", None)
    out.update(GROK_ENV)
    login = grok_credential(source)
    grok_home = _grok_home(source)
    if login:
        out.pop("XAI_API_KEY", None)
        out["GROK_DISABLE_API_KEY_AUTH"] = "1"
    if (source.get("TAUCETI_GROK_BILLING") or "").strip():
        grok_home /= "tauceti-api"
        try:
            grok_home.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as error:
            raise Die(f"cannot create the Grok API home {grok_home}: {error.strerror}") from error
    else:
        out["GROK_AUTH_PATH"] = str(grok_auth_file(source))
    out["GROK_HOME"] = str(grok_home)
    return out


def agy_process_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for `agy` subprocesses, keeping isolated worker HOMEs clean."""
    out = _without_usage_credentials(dict(os.environ if env is None else env))
    agy_home = (out.get("TAUCETI_AGY_HOME") or "").strip()
    cur_home = Path(out.get("HOME", os.path.expanduser("~")))
    # An isolated worker home (isolate_home marks it with .tauceti-creds-source) always wins. On
    # Linux it is $HOME; on macOS $HOME stays the operator's and only TAUCETI_AGY_HOME points at it,
    # so an operator login in $HOME must not take over the worker's own credentials and config.
    for home in (cur_home, *((Path(agy_home),) if agy_home else ())):
        if _safe_exists(_agy_auth_dir(home) / ".tauceti-creds-source"):
            _ensure_isolated_agy_auth(home)
            out["HOME"] = str(home)
            return out
    # Otherwise an explicit TAUCETI_AGY_HOME always wins, as it does for the quota fingerprint, the
    # Bubble seed and the reviewer, so every agy call uses one account. An override without a login
    # fails closed instead of falling back to whatever account $HOME holds.
    if agy_home:
        out["HOME"] = agy_home
    return out


def _agy_model_ids(stdout: str) -> set[str]:
    """Extract exact model ids from `agy models` text output.

    `agy models` accepts only `-h`/`--help` (no `--output-format json`), and
    `agy -p /model --output-format json` reports only the single default model.
    """
    ignored = {"id", "model", "models", "name", "available", "description", "alias", "default"}
    found: set[str] = set()
    for line in (stdout or "").splitlines():
        s = line.strip()
        if not s or s.endswith(":"):
            continue
        tok = s.split()[0]
        if tok.lower() in ignored:
            continue
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", tok) and ("-" in tok or "." in tok or "/" in tok):
            found.add(tok)
    return found


def validate_agy_model_access(cfg: Config, profile: AuthoringProfile) -> AuthoringProfile:
    """Confirm that `agy models` advertises the exact pinned model without sending a prompt."""
    if profile.provider != "agy":
        return profile
    _validate_agy_model_pin(profile.model, profile.model_source)
    cfg.state.mkdir(parents=True, exist_ok=True)
    env = agy_process_env(dict(os.environ))
    raw_cmd = os.environ.get("TAUCETI_AGY_CMD")
    base = shlex_split(raw_cmd if raw_cmd is not None else AGY_CMD) or ["agy"]
    try:
        result = subprocess.run(
            [*base, "models"],
            cwd=cfg.state,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=60,
        )
    except OSError as e:
        raise NoProgress(f"Antigravity model-access check could not launch: {e}") from e
    except subprocess.TimeoutExpired as e:
        raise NoProgress("Antigravity model-access check timed out after 60s; not launching authoring") from e
    if result.returncode != 0:
        detail = ends(result.stderr or result.stdout or f"exit {result.returncode}", 1000)
        raise NoProgress(f"Antigravity could not list this account's models: {detail}")
    models = _agy_model_ids(result.stdout)
    if not models:
        raise NoProgress("Antigravity returned no model ids from `agy models`; not risking Auto")
    if profile.model not in models:
        for fallback in profile.fallback_models:
            if fallback in models:
                log(f"agy: {profile.model} is not available to this account; using {fallback}")
                return replace(profile, model=fallback, model_source="subscription fallback", fallback_models=())
        available = ", ".join(sorted(models))
        raise NoProgress(
            f"Antigravity model {profile.model!r} is not available to this account (available: {available})"
        )
    return replace(profile, fallback_models=()) if profile.fallback_models else profile


# Agents — prompt filling, the host checkout, and the agent launch. The host argv lists are a frozen
# contract — keep them byte-for-byte stable (the historical `( cd … ) 9>&-` and `env -u` shell
# mechanics map to cwd=, close_fds=True, and a pruned env). claim.sh / git-safe-push /
# gh-safe-pr-create are put on the agent's PATH, AND named by absolute path in the prompts — see
# wrapper_bin.
# ============================================================================


def wrapper_bin(bubble: bool = False) -> str:
    """The directory holding the write wrappers, as the prompts must spell it.

    PATH alone is not enough. Codex runs its shell as `bash -lc`, and a login shell re-runs the
    system profile: on NixOS /etc/profile REPLACES $PATH outright unless $__ETC_PROFILE_SOURCED
    came in with the environment, so the `HERE/scripts` prefix host_agent_argv exports is silently
    dropped. Observed on 131 of 1525 codex transcripts and none of 1161 claude ones (claude uses a
    non-login shell): `git-safe-push: command not found`, at the one moment that matters — after a
    green build, before anything is pushed. 120 of those rounds spent two to four turns hunting for
    the wrapper with `rg --files`; 11 never pushed at all and their work was lost.

    The agents were right to refuse a raw `git push` — the prompts forbid it and it would bypass the
    branch CAS. So the fix belongs here: name the wrapper by a path that no shell startup file can
    take away. The PATH prefix stays as well, so a hand-written `git-safe-push` keeps working."""
    return "/opt/round" if bubble else str(HERE / "scripts")


_PLACEHOLDER_RE = re.compile(r"__[A-Z][A-Z0-9_]*__")


def fill_prompt(path: Path, **subs) -> str:
    """Render a prompt template, substituting `__KEY__` for each keyword argument.

    One pass over the TEMPLATE, never over what was substituted into it. Several values are
    untrusted: `__CLAIMED__` is text copied from other contributors' intention issues, and
    `__SOURCE_GUIDANCE__` names an operator-supplied repository. Substituting sequentially let a
    claim that happened to contain `__BIN__` be rewritten by a later pass, and validating the
    RENDERED text would let a claim containing any `__WORD__` abort the round — turning a mechanism
    documented as cooperative and fail-open into a way to stop a roadmap worker."""
    path = Path(path)
    if (
        path.parent == HERE / "prompts"
        and os.environ.get("TAUCETI_VERIFY_HELPER", "0") != "1"
        and (path.parent / "v0" / path.name).is_file()
    ):
        path = path.parent / "v0" / path.name
    text = path.read_text()
    if path.parent in (HERE / "prompts", HERE / "prompts/v0"):
        from tauceti_tools.project import active
        from tauceti_tools.templates import render

        if active():
            from .source_project import shared_settings

            text = render(text, shared_settings(active()))
    from .worker_sources import current

    source = current()
    if source is not None:
        host_repo = source.repository.forge.url.split("://", 1)[1] + "/" + source.repo
        # Match a complete repository token. Shared repositories such as
        # TauCetiRoadmap have the content repository's name as a prefix.
        boundary = r"(?![A-Za-z0-9_-]|\.[A-Za-z0-9_.-])"
        text = re.sub(
            re.escape("https://github.com/" + TAUCETI) + r"(\.git)?" + boundary,
            lambda match: source.repository.url + (match[1] or ""),
            text,
        )
        text = re.sub(
            re.escape("--repo " + TAUCETI) + boundary,
            lambda _: "--repo " + host_repo,
            text,
        )
    # An unfilled placeholder ships literal `__BIN__/git-safe-push` to the agent, which is the
    # command-not-found failure wrapper_bin exists to end. Fail here instead, but only for the
    # prompts we ship: the progress prompt is served by the pinned TauCetiProgress build (written
    # to a scratch file), and its placeholder set is that repo's business, not ours.
    if path.parent in (HERE / "prompts", HERE / "prompts/v0"):
        missing = sorted({m.group(0) for m in _PLACEHOLDER_RE.finditer(text)} - {f"__{k}__" for k in subs})
        if missing:
            raise Die(f"{path.name}: unfilled prompt placeholder(s) {', '.join(missing)}")
    # A function replacement is taken literally, so a value containing a backslash escape or a
    # `\g<name>` group reference cannot be reinterpreted either.
    return _PLACEHOLDER_RE.sub(lambda m: str(subs.get(m.group(0)[2:-2], m.group(0))), text)


def scope_policy(labels=(), head_ref: str = "", *, bump: bool = False) -> str:
    """The local audit scope policy for a PR, from labels and branch the survey already holds.

    Mirrors TauCeti's CI: pin bumps, `full-lint`-labelled PRs and `lint-repair/` branches audit the
    whole library; everything else may scope to the changed modules. Never fetches labels."""
    if bump:
        return "bump"
    if head_ref.startswith("lint-repair/"):
        return "lint-repair"
    # CI's lint_scope_policy.py matches comma-delimited components, so a label like `a,full-lint` counts.
    if any("full-lint" in label.lower().split(",") for label in labels):
        return "full-lint"
    return "ordinary"


def self_tested_guidance(policy: str) -> str:
    from .self_tested_label import enabled, forgejo
    from .worker_sources import current

    if policy != "ordinary" or enabled():
        return ""
    comment_requests = getattr(current(), "supports_label_requests", True)
    request = (
        "confirm you are the PR author and its head still matches the verified commit, then post a new "
        "standalone `self-tested` comment with "
        "`gh pr comment <number> --repo TauCetiProject/TauCeti --body self-tested`. "
        "The comment handler is asynchronous; do not post duplicate requests while it runs. "
    )
    if forgejo(current()):
        # Forgejo reports no triage permission to check, and a contributor fleet's account has no
        # write on the pull-requests unit: try the edit, and on refusal ask the queue in a comment.
        permission = ""
        fallback = (
            " If Forgejo refuses the label edit (HTTP 403), you lack label permissions: do not retry it. Instead "
            + request
        )
    elif comment_requests:
        # Most authors lack triage permission on TauCeti; send them straight to the comment request
        # rather than through a label edit GitHub will deny.
        permission = (
            "First check whether you can edit labels: `gh api repos/TauCetiProject/TauCeti --jq .permissions.triage`. "
        )
        fallback = (
            " If that check did not print `true`, you lack label permissions: do not run `gh pr edit` with "
            "`--add-label` or `--remove-label`. Instead " + request
        )
    else:
        permission, fallback = "", " "
    remove_fallback = (
        " (or post `-self-tested` as the PR author if you lack label permissions)" if comment_requests else ""
    )
    return (
        "### Apply the self-tested label after verification\n"
        "For an ordinary mathematics PR entirely under `TauCeti/`, after the final source changes "
        "successfully complete the local verification below (equivalent to "
        "`lake build --iofail && lake test && lake lint`). Wait for its successful exit; "
        "failed, incomplete, or outdated checks do not qualify. Reuse successful checks whose inputs "
        "have not changed; this adds no verification pass.\n"
        "Apply the `self-tested` label to the PR. Create new PRs through the existing "
        "`gh-safe-pr-create` wrapper; do not bypass it. After creation or pushing an update, "
        "confirm the live PR commit matches your verified commit. " + permission + "If you can, use "
        "`gh pr edit <number> --repo TauCetiProject/TauCeti "
        "--add-label self-tested`."
        + fallback
        + "Keep the label in place through fix/rebase pushes after local verification succeeds. "
        "The label is a persistent author declaration, not a per-commit receipt. "
        "Remove it only when local verification of the current head actually fails, with `gh pr edit <number> "
        "--repo TauCetiProject/TauCeti --remove-label self-tested`" + remove_fallback + ". Do not leave it on work you "
        "cannot stand behind. Never remove `self-tested` (or post `-self-tested`) to request or re-trigger PR CI, "
        "or because of `awaiting-CI` or `ci-failed` labels; those concern PR CI, not your local verification. "
        "Do not apply it for infrastructure or pin changes, or full-lint/lint-repair requests. "
        "After the round, the worker also applies the label to pushed heads with a successful complete "
        "matching verification receipt. Admission checks trusted-author and source-scope eligibility directly; reviews and all staging tests still run.\n\n"
    )


def description_command(pr) -> str:
    """What an author whose `gh` cannot edit the PR description does instead.

    Some contributor fleets run agents in sandboxes whose `gh` allows `gh pr comment` and thread
    replies but refuses `gh pr edit --body`. The `quality-pass` rubric accepts a report the PR's
    author posts in a comment (TauCetiReview `runner/quality_pass_comments.py`), so such an agent
    posts the report in its reply on the finding's thread. Forgejo lets a PR's poster edit its body,
    so a Forgejo round gets nothing here."""
    from .self_tested_label import forgejo
    from .worker_sources import current

    if forgejo(current()):
        return ""
    return (
        " If `gh pr edit` refuses to change the description because your workspace cannot edit it, "
        "do not ask a maintainer to paste it in. For a `quality-pass` finding, put the whole updated "
        "`Quality pass:` block, every line, in your reply on the finding's thread: the rubric accepts a "
        "report the PR's author posts in a comment, and the reply re-runs it. For any other finding about "
        "the description, say in your reply on its thread that your workspace cannot edit the description, "
        "and give the corrected text there."
    )


def quality_scope() -> str:
    """Which quality-pass checks agents run: all of them by default, or under `--not-full-quality` only the
    duplicate and proof-length checks, named as the template titles them. A PR keeps the template its
    branch was cut with, which numbers proof length Q5 of five checks or Q3 of three (TauCeti#40207)."""
    if full_quality():
        return "Run every check."
    return (
        "Run only the Mathlib duplicates, Tau Ceti duplicates and Proofs of at most 50 lines checks: Q1, Q2 "
        "and Q5 when the template has five checks, Q1 to Q3 when it has three. Each other line, such as "
        "Hypotheses or Section variables, reads `declined — not run`."
    )


def local_verification(policy: str, bubble: bool = False) -> str:
    """The shared verification rules and scope recipe every authoring/repair prompt embeds."""
    if policy not in {"ordinary", "full-lint", "lint-repair", "bump"}:
        raise Die(f"unknown local verification scope policy {policy!r}")
    wait_ms = _codex_terminal_wait_ms()
    codex_wait = (
        "If Codex returns an execution session ID, wait on that session using "
        f'`write_stdin` with `chars=""` and `yield_time_ms={wait_ms}` until it exits. '
        f"If `exec` returns a cell ID, call `wait` with that `cell_id` and `yield_time_ms={wait_ms}`."
    )
    if os.environ.get("TAUCETI_VERIFY_HELPER", "0") != "1":
        python = "/usr/bin/python3" if bubble else sys.executable
        return self_tested_guidance(policy) + fill_prompt(
            HERE / "prompts" / "local-verification.md",
            SCOPE_POLICY=policy,
            CODEX_WAIT=codex_wait,
            LOCAL_CHECKS=f'"{python}" "{wrapper_bin(bubble)}/tauceti-local-checks"',
        )
    python = "/usr/bin/python3" if bubble else sys.executable
    helper = f'"{python}" "{wrapper_bin(bubble)}/tauceti-verify"'
    return self_tested_guidance(policy) + (
        "### Local verification\n"
        f"Run `{helper}` synchronously after the last edit or integration. "
        f"The worker's local actual-source scope policy is `{policy}`. "
        "The helper runs cheap source guards, the full `lake build --iofail`, fast changed-file axiom checks, "
        "module-system, lint and shim-expiry phases. It prints `scope:`, phase exits and a durable receipt path. "
        "For diagnosis, use `--stage build|axioms|module-system|lint|shim-expiry`; final verification uses all stages. "
        "Exact-input phase receipts avoid repeated successful work; use `--no-reuse` only to investigate evidence. "
        "Each foreground command may run up to the worker's command limit (an hour by default, never past "
        "the round); do not impose a ten-minute timeout. If one is stopped at the limit, rerun it: Lake keeps "
        "what it built and phase receipts keep what passed. "
        f"{codex_wait} "
        "Write diagnostic logs and module lists outside the checkout (the helper already keeps logs in worker state). "
        "A failed/incomplete receipt is never green; do not spin on unchanged checks. "
        "Push work when it is ready: anything unpushed is discarded when the round ends. "
        "Do not background tools or wait with `pgrep`, and do not expect a background job to notify or resume you. "
        "Do not run the old scope recipe, raw final audit/lint commands or `scripts/lint-scope.sh` alongside the helper. "
        "If piping diagnostic commands, use `set -o pipefail`. In your report quote the `scope:` line, "
        "phase results and receipt path. Axiom checks read only changed modules' own compiled declarations; "
        "transitive axiom and global duplicate checks run in CI. No local whole-library audit fallback. "
        "These are local checks, not full CI.\n"
        f"```bash\n{helper}\n```\n"
    )


def sync_mathlib_pool(cfg: Config) -> None:
    """Exchange finished `.ltar`s with the machine pool before the agent runs.

    This is how the Mathlib cache is shared without pointing two unlocked downloaders at one
    directory: the worker promotes what it fetched last round, then takes a link to everything the
    pool has that it lacks, so `lake exe cache get` downloads only what nobody here has and still
    writes nowhere another process can see. Best effort — a worker that cannot reach the pool
    downloads more, which is slow rather than wrong. It must run before the agent starts, since the
    worker's own directory is only quiescent until then."""
    private = Path(os.environ.get("MATHLIB_CACHE_DIR") or (cfg.data_home / ".cache" / "mathlib"))
    pool = build_caches.mathlib_pool(_host_home(), {k: v for k, v in os.environ.items() if k != "MATHLIB_CACHE_DIR"})
    if private.resolve() == pool.resolve():
        return  # operator pointed this worker straight at the pool; nothing to exchange
    try:
        from .cache_storage import initialize
        from .expanded_cache import root

        if pool == root() / "mathlib":
            initialize(root())
        promoted, hydrated = build_caches.sync_pool(private, pool)
    except (OSError, ValueError) as e:
        log(f"mathlib cache pool: skipped ({e})")
        return
    if promoted or hydrated:
        log(f"mathlib cache pool: promoted {promoted}, hydrated {hydrated} ({pool})")


def clean_lake_cache_after_toolchain_bump(cfg: Config) -> None:
    """Drop this worker's owned Lake artifact store when canonical main changes toolchains.

    The marker follows ``origin/main``, not the branch left by the previous round and not a PR the
    worker is about to check out.  Otherwise alternating between an old-toolchain PR and current
    main would erase the cache every round.  The first observation only seeds the marker, so enabling
    this policy does not unexpectedly discard an established store.

    Only the default per-worker path is ours to delete.  An explicit ``LAKE_CACHE_DIR`` can name an
    operator-managed or shared store, and is therefore reported but left untouched.
    """
    import hashlib

    toolchain_file = cfg.checkout / "lean-toolchain"
    try:
        contents = toolchain_file.read_bytes()
    except OSError:
        return
    digest = hashlib.sha256(contents).hexdigest()
    label = next((line.strip() for line in contents.decode(errors="replace").splitlines() if line.strip()), "empty")
    label = label[:160]

    marker = cfg.state / "cache" / "lake-cache-toolchain.json"
    previous = _read_json_file(marker)
    if not isinstance(previous, dict) or not isinstance(previous.get("sha256"), str):
        # Missing is the expected migration path.  A corrupt marker is also treated conservatively:
        # replace it, but do not turn unreadable bookkeeping into permission for a destructive clean.
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            _write_json_atomic(marker, {"sha256": digest, "toolchain": label})
        except OSError as e:
            log(f"Lake artifact cache: could not record toolchain marker ({e})")
        return
    if previous["sha256"] == digest:
        return

    old_label = str(previous.get("toolchain") or previous["sha256"][:12])
    owned_cache = cfg.data_home / ".cache" / "lake"
    configured_cache = Path(os.environ.get("LAKE_CACHE_DIR") or owned_cache)
    same_path = os.path.abspath(configured_cache) == os.path.abspath(owned_cache)
    if not same_path or configured_cache.is_symlink():
        log(
            f"Lake artifact cache: main toolchain changed ({old_label} → {label}); "
            f"leaving operator-managed LAKE_CACHE_DIR untouched ({configured_cache})"
        )
    else:
        try:
            had_cache = configured_cache.exists()
            if had_cache:
                shutil.rmtree(configured_cache)
        except OSError as e:
            # Do not advance the marker: retry at the next quiescent checkout preparation.
            log(f"Lake artifact cache: main toolchain changed ({old_label} → {label}), but cleanup failed ({e})")
            return
        result = f"cleared {configured_cache}" if had_cache else "cache already empty"
        log(f"Lake artifact cache: main toolchain changed ({old_label} → {label}); {result}")

    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(marker, {"sha256": digest, "toolchain": label})
    except OSError as e:
        log(f"Lake artifact cache: cleanup completed but could not update toolchain marker ({e})")


CHECKOUT_URL = f"https://github.com/{TAUCETI}"


def checkout_url():
    from .worker_sources import current

    source = current()
    return source.repository.url if source is not None else CHECKOUT_URL


def _same_repository(url: str, canonical: str) -> bool:
    """Compare raw remote URLs, ignoring .git, a trailing slash, case, and GitHub's SSH spelling."""

    def norm(value: str) -> str:
        value = value.strip().rstrip("/").removesuffix(".git")
        if value.startswith("git@github.com:"):
            value = "https://github.com/" + value[len("git@github.com:") :]
        return value.lower()

    return bool(url) and norm(url) == norm(canonical)


def _remote_url(co: Path, name: str) -> str:
    # The raw config value: `git remote get-url` applies insteadOf rewrites (sandbox git proxies).
    p = subprocess.run(["git", "-C", str(co), "config", "--get", f"remote.{name}.url"], capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else ""


def repair_origin(co: Path) -> bool:
    """Make `origin` the canonical repository again, keeping any other origin under a new name.

    Everything downstream reads `origin/main` as canonical main: the per-round reset and the
    main-cache warm-up. A clone whose origin was re-pointed (at a fork, say) silently resets each
    round to that remote's main, however stale, and searches the cache for its history instead."""
    current = _remote_url(co, "origin")
    if _same_repository(current, checkout_url()):
        return True
    if current:
        spare = next(
            name
            for name in ("previous-origin", *(f"previous-origin-{n}" for n in range(2, 1000)))
            if not _remote_url(co, name)
        )
        if subprocess.run(["git", "-C", str(co), "remote", "rename", "origin", spare]).returncode:
            return False
        log(f"checkout origin was {current}, not {checkout_url()}; kept it as remote '{spare}'")
    return subprocess.run(["git", "-C", str(co), "remote", "add", "origin", checkout_url()]).returncode == 0


def discard_checkout(path: Path, why: str, *, walkers: bool = True) -> bool:
    """Delete a checkout that cannot be reset in place; anything unpushed in it is abandoned.

    Deletion goes through ``retention.remove``: never through a symlink, never a mount point, and
    never a tree a live process still uses (that is reported and retried next round).
    ``walkers=False``: a read-only directory descriptor alone is not a use (``live_use``)."""
    from . import retention

    report = retention.fresh_report()
    try:
        # Anchored one level up, so a symlinked parent directory is refused like any other link.
        retention.remove(path, path.parent.parent, report, check_users=True, walkers=walkers)
    except OSError as error:
        retention.note(report, "errors", f"{path}: {error}")
    for error in report["errors"]:
        log(f"checkout: deletion deferred: {error}")
    if path.exists() or path.is_symlink():
        log(f"checkout: could not delete {path} ({why}); retrying next round")
        return False
    log(f"checkout: deleted {path} ({why})")
    return True


def prepare_checkout(
    cfg: Config, *, work: str | None = None, pr: int | None = None, roadmap: str | None = None
) -> bool:
    """Clean checkout of TauCeti main; keep .lake for fast rebuilds, drop every other leftover.

    Rounds are all-or-nothing: whatever an earlier round pushed is on the remote, and anything it
    left unpushed in the checkout is discarded here. A checkout that cannot be reset in place (no
    git metadata, a failed forced checkout) is deleted and cloned afresh.
    `work`/`pr`/`roadmap` name the round that takes the checkout (unused; kept for callers)."""
    from . import background_relink

    # From here until this round exits, no between-rounds relink may walk this worker's trees.
    if not background_relink.stop(cfg.state):
        log("checkout preparation refused: this worker's between-rounds relink would not stop")
        return False
    sync_mathlib_pool(cfg)
    co = cfg.checkout
    from . import round_worktrees
    from .live_use import checkout_kind

    if round_worktrees.enabled():
        if not round_worktrees.prepare(cfg, checkout_url()):
            return False
        return _finish_checkout(cfg, co)
    if not round_worktrees.retire(cfg):
        return False

    def clone(why: str) -> bool:
        co.parent.mkdir(parents=True, exist_ok=True)
        log(f"cloning {TAUCETI} → {co} ({why})")
        return subprocess.run(["git", "clone", "-q", checkout_url(), str(co)]).returncode == 0

    if co.exists() and checkout_kind(co) is None:
        # An interrupted clone (or anything else without git metadata) would fail every round.
        if not discard_checkout(co, "the checkout has no git metadata"):
            return False
    if not (co / ".git").exists() and not clone("first run"):
        return False
    round_worktrees.restore_parked(cfg)

    def g(*a) -> int:
        return subprocess.run(["git", "-C", str(co), *a]).returncode

    if not repair_origin(co):
        log("checkout preparation refused: could not restore the canonical origin remote")
        return False
    if g("fetch", "-q", "origin"):
        return False  # usually the network; the next round retries
    base = os.environ.get("TAUCETI_BASE_BRANCH", "main")
    # -f discards a prior round's leftover edits and lands us on main in one step; a plain
    # switch/checkout would refuse on a dirty tree (two noisy errors) and could leave HEAD on the old
    # branch with only main's content. A local failure (a stale index.lock, a damaged worktree)
    # deletes the checkout and starts again from a fresh clone instead of failing every round.
    if g("checkout", "-q", "-f", "-B", base, "origin/" + base):
        if not discard_checkout(co, "forced checkout of main failed"):
            return False
        if not clone("forced checkout failed") or g("checkout", "-q", "-f", "-B", base, "origin/" + base):
            return False
    g("clean", "-fdxq", "-e", ".lake")
    return _finish_checkout(cfg, co)


def _finish_checkout(cfg: Config, co: Path) -> bool:
    """Shared tail of checkout preparation, once HEAD is canonical main."""
    # Origin was validated and fetched above, and HEAD is now its main commit.
    # Carry that exact base into verification rather than asking the standalone
    # verifier to rediscover a canonical remote (which defaults to GitHub).
    os.environ.pop("TAUCETI_VERIFY_BASE", None)
    with contextlib.suppress(subprocess.CalledProcessError):
        os.environ["TAUCETI_VERIFY_BASE"] = subprocess.check_output(
            ["git", "-C", str(co), "rev-parse", "--verify", "HEAD^{commit}"], text=True
        ).strip()
    os.environ["TAUCETI_VERIFY_STATE"] = str(cfg.state.resolve())
    # The checkout is quiescent here: the previous agent has exited and the next one has not started.
    # Compare canonical main, rather than an arbitrary PR branch, and retire old-toolchain artifacts
    # before anything can begin writing this worker's private Lake store again.
    clean_lake_cache_after_toolchain_bump(cfg)
    return True


def _fetch_shallow(url: str, dir: Path) -> bool:
    """Clone or refresh a worker-owned shallow checkout and make its origin fetch-only."""
    if (dir / ".git").is_dir():
        ok = (
            subprocess.run(["git", "-C", str(dir), "fetch", "-q", "--depth", "1", "origin", "HEAD"]).returncode == 0
            and subprocess.run(["git", "-C", str(dir), "reset", "-q", "--hard", "FETCH_HEAD"]).returncode == 0
        )
        clean = subprocess.run(["git", "-C", str(dir), "clean", "-fdxq"]).returncode == 0
        no_push = subprocess.run(["git", "-C", str(dir), "config", "remote.origin.pushurl", "no_push"]).returncode == 0
        return ok and clean and no_push
    import shutil

    shutil.rmtree(dir, ignore_errors=True)
    dir.parent.mkdir(parents=True, exist_ok=True)
    cloned = subprocess.run(["git", "clone", "-q", "--depth", "1", "--", url, str(dir)]).returncode == 0
    return (
        cloned and subprocess.run(["git", "-C", str(dir), "config", "remote.origin.pushurl", "no_push"]).returncode == 0
    )


def fetch_ref(repo: str, dir: Path) -> bool:
    """Worker-owned throwaway shallow mirror of repo's default branch (reset hard, clean)."""
    if repo in (ROADMAP, REVIEW):
        from .shared_repositories import attach

        return attach(repo, dir, ttl=3600 if repo == ROADMAP else 900)
    return _fetch_shallow(f"https://github.com/{repo}", dir)


def fetch_git_source(url: str, dir: Path) -> bool:
    """Clone or refresh a worker-owned shallow snapshot of a source Git repository."""
    return _fetch_shallow(url, dir)


# One agent shell command's default budget. Long enough for a cold build that waits for compiler
# capacity, short enough that a hung process (seen: a deadlocked `lean` idle for hours) costs an
# hour of the round rather than all of it. Launchers set TAUCETI_SHELL_LIMIT_SECONDS to choose
# another budget; it never exceeds the round's remaining time.
DEFAULT_SHELL_LIMIT_SECONDS = 3600


def _foreground_shell_env(deadline: float, limit_seconds: float | None = None) -> dict[str, str]:
    # Keep commands in the foreground, bounded by the round and a per-command budget rather than
    # Claude Code's unrelated ten-minute ceiling: waiting for compiler capacity consumes wall time too.
    if limit_seconds is None:
        try:
            value = os.environ.get("TAUCETI_SHELL_LIMIT_SECONDS")
            limit_seconds = float(value) if value else DEFAULT_SHELL_LIMIT_SECONDS
        except ValueError:
            limit_seconds = DEFAULT_SHELL_LIMIT_SECONDS
    remaining_ms = max(1000, int((deadline - time.time()) * 1000))
    timeout_ms = min(remaining_ms, max(1000, int(limit_seconds * 1000)))
    return {
        "BASH_DEFAULT_TIMEOUT_MS": str(timeout_ms),
        "BASH_MAX_TIMEOUT_MS": str(timeout_ms),
        "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
    }


def _codex_terminal_wait_ms() -> str:
    """Codex waits at most the smaller of the command limit and the time left in the round."""
    deadline = float(os.environ.get("TAUCETI_ROUND_DEADLINE") or time.time() + 7200)
    return _foreground_shell_env(deadline)["BASH_MAX_TIMEOUT_MS"]


# Claude Code's Bash startup file (``CLAUDE_ENV_FILE``) for unattended agents: it keeps every command's
# stdin at EOF, so a command that reads stdin by mistake (``grep pattern $(cat empty-list)``,
# ``cat > file`` with no heredoc) ends at once instead of waiting out the shell limit. Claude's own
# redirect misses compound commands (anthropics/claude-code#84424); explicit redirections and heredocs
# still win. A CLAUDE_ENV_FILE the worker inherited is still sourced after it
# (``TAUCETI_INHERITED_CLAUDE_ENV_FILE``). The queue's repair agents supply their own file (``repair.prepare_claude_shell_env``),
# which does the same and also sources their shell guard.
AGENT_BASH_ENV = Path(__file__).with_name("agent-bash-env.sh")


# Linux rejects any single argv string above MAX_ARG_STRLEN (128 KiB) with E2BIG, so a prompt longer
# than this many UTF-8 bytes leaves argv and is written to the agent's stdin instead. Half the kernel
# limit keeps a wide margin for multi-byte text and for wrapper commands that re-quote their arguments.
PROMPT_ARGV_LIMIT = 64 * 1024

# Providers whose CLI reads the prompt from stdin when the positional prompt is absent (`claude -p`
# with no prompt argument), `-` (`codex exec -`), or stream-json (`agy --input-format stream-json`).
# Kiro and the legacy Pi wrapper only take argv.
_STDIN_PROMPT_PROVIDERS = frozenset({"claude", "codex", "agy"})


def prompt_on_stdin(prompt: str, profile: AuthoringProfile | str) -> bool:
    """Whether this prompt must reach the agent on stdin rather than in argv."""
    provider = _authoring_profile(profile).provider
    # Older native Pi releases reject the "--" separator even for short prompts.
    if provider == "pi":
        return True
    return provider in _STDIN_PROMPT_PROVIDERS and len(prompt.encode("utf-8", errors="replace")) > PROMPT_ARGV_LIMIT


def validate_host_agent_credentials(profile: AuthoringProfile | str, env: dict) -> None:
    """Recheck the selected native Claude file at launch; argv inspection remains side-effect free."""
    if (
        sys.platform != "darwin"
        or _authoring_profile(profile).provider != "claude"
        or claude_usage_credentials() is None
        or env.get("CLAUDE_CODE_OAUTH_TOKEN", "").strip()
        or env.get("TAUCETI_CLAUDE_BILLING") == "api"
        or env.get("TAUCETI_API_CONTEXT")
    ):
        return
    from .quota import (
        claude_file_credential_problem,
        claude_file_keychain_problem,
        claude_file_store_problem,
        claude_saved_api_key_problem,
    )

    if problem := claude_file_store_problem(env):
        raise NoProgress(problem)
    if problem := claude_saved_api_key_problem(env.get("CLAUDE_CONFIG_DIR")):
        raise NoProgress(problem)
    directory = Path(env["CLAUDE_CONFIG_DIR"]) if env.get("CLAUDE_CONFIG_DIR") else Path.home() / ".claude"
    if problem := claude_file_credential_problem(directory / ".credentials.json", renewable=False):
        raise NoProgress(problem)
    if problem := claude_file_keychain_problem(env.get("CLAUDE_CONFIG_DIR"), env=env):
        raise NoProgress(problem)


def host_agent_launch(prompt: str, profile: AuthoringProfile | str) -> tuple[list[str], dict, str | None]:
    """Return argv, environment and optional stdin. Pi always reads the prompt from stdin."""
    resolved = _authoring_profile(profile)
    on_stdin = prompt_on_stdin(prompt, resolved)
    argv, env = host_agent_argv(prompt, resolved, prompt_on_stdin=on_stdin)
    validate_host_agent_credentials(resolved, env)
    if not on_stdin:
        return argv, env, None
    stdin_text = (
        json.dumps({"event": "user", "message": {"role": "user", "content": prompt}}) + "\n"
        if resolved.provider == "agy"
        else prompt
    )
    return argv, env, stdin_text


def pin_pi_installation() -> None:
    """Capture the operator's Pi paths before HOME or the round's working directory changes."""
    if "TAUCETI_PI_EXECUTABLE" in os.environ:
        return  # The round child inherits the paths, including a missing managed Node installation.
    executable = shutil.which("pi")
    os.environ["TAUCETI_PI_EXECUTABLE"] = str(Path(executable).absolute()) if executable else ""
    if config := os.environ.get("PI_CODING_AGENT_DIR"):
        os.environ["PI_CODING_AGENT_DIR"] = str(Path(config).expanduser().absolute())
    data_home = Path.home() / ".local/share"
    data_roots = [data_home]
    if xdg_data_home := os.environ.get("XDG_DATA_HOME"):
        data_roots.insert(0, Path(xdg_data_home).expanduser())
    for root in data_roots:
        node_bin = (root / "pi-node/current/bin").absolute()
        node = node_bin / "node"
        if node.is_file() and os.access(node, os.X_OK):
            os.environ["TAUCETI_PI_NODE_BIN"] = str(node_bin)
            break


def pi_executable() -> str:
    return os.environ.get("TAUCETI_PI_EXECUTABLE") or "pi"


def _codex_config_args(profile: AuthoringProfile) -> list[str]:
    """The ``-c`` options of every host Codex launch. ``codex exec resume`` reads them from its own
    command line and does not restore them from the session, so a resumed turn gets the same ones."""
    args = ["-c", f'model_reasoning_effort="{profile.effort}"'] if profile.effort else []
    args += ["-c", 'model_reasoning_summary="detailed"', "-c", "show_raw_agent_reasoning=false"]
    return [*args, "-c", f"background_terminal_max_timeout={_codex_terminal_wait_ms()}"]


def host_agent_argv(
    prompt: str, profile: AuthoringProfile | str, *, prompt_on_stdin: bool = False
) -> tuple[list[str], dict]:
    """The exact argv + env for the host work agent. HERE is on PATH so the agent
    resolves git-safe-push / gh-safe-pr-create / claim.sh; close_fds=True replaces `9>&-`.

    Pi always reads stdin. With ``prompt_on_stdin`` the prompt is left out of argv (Claude), replaced
    by ``-`` (Codex), or wrapped as a stream-json message (Antigravity). See ``host_agent_launch``."""
    from .build_resources import defaults

    wrappers = [str(HERE / "scripts")]
    if tools := os.environ.get("TAUCETI_AGENT_TOOLS"):
        wrappers.insert(0, tools)  # the queue repair agent's sandboxed toolchain shims come first
    original_path = os.environ.get("PATH", "")
    env = defaults({**os.environ, "PATH": os.pathsep.join([*wrappers, original_path])})
    env = _without_usage_credentials(env)
    env["TAUCETI_VERIFY_PYTHON"] = sys.executable
    env.update(_foreground_shell_env(float(env.get("TAUCETI_ROUND_DEADLINE") or time.time() + 7200)))
    profile = _authoring_profile(profile)
    if profile.provider == "codex":
        # Explicit model/effort flags are authoritative while preserving unrelated operator config
        # such as enterprise model providers, MCP servers, and notification hooks.
        env.pop("OPENAI_API_KEY", None)  # Codex rounds are paced against ChatGPT subscription usage
        argv = ["codex", "exec", "--json", "--model", profile.model, *_codex_config_args(profile)]
        argv += ["--sandbox", "danger-full-access", "--skip-git-repo-check", "-" if prompt_on_stdin else prompt]
    elif profile.provider == "kiro":
        # --model is mandatory: Kiro's Auto router is never allowed to choose on
        # the worker's behalf. Isolate its platform credential store for API-key
        # runs so a persisted browser login cannot shadow the key.
        env = kiro_process_env(env)
        argv = [
            "kiro-cli",
            "chat",
            "--no-interactive",
            "--trust-all-tools",
            "--model",
            profile.model,
        ]
        if profile.effort:
            argv += ["--effort", profile.effort]
        argv += [prompt]
    elif profile.provider == "agy":
        env = agy_process_env(env)
        raw_cmd = os.environ.get("TAUCETI_AGY_CMD")
        base = shlex_split(raw_cmd if raw_cmd is not None else AGY_CMD) or ["agy"]
        argv = [*base]
        if prompt_on_stdin:
            argv += ["--input-format", "stream-json"]
        else:
            argv += ["-p", prompt]
        argv += ["--output-format", "stream-json", "--model", profile.model]
        if profile.effort:
            argv += ["--effort", profile.effort]
        argv += ["--dangerously-skip-permissions"]
    elif profile.provider == "pi":
        # Keep the worker's tool wrappers and prefer the runtime selected by the Pi installer.
        if (node_bin := env.get("TAUCETI_PI_NODE_BIN")) and node_bin not in env["PATH"].split(os.pathsep):
            env["PATH"] = os.pathsep.join([*wrappers, node_bin, original_path])
        argv = [
            pi_executable(),
            "--mode",
            "json",
            "--provider",
            profile.inference_provider,
            "--model",
            profile.model,
            "--thinking",
            profile.effort,
        ]
    elif profile.provider == "grok":
        env = grok_process_env(env)
        raw_cmd = os.environ.get("TAUCETI_GROK_CMD")
        base = shlex_split(raw_cmd if raw_cmd is not None else GROK_CMD) or ["grok"]
        argv = [
            *base,
            "-p",
            prompt,
            "-m",
            profile.model,
            "--output-format",
            "streaming-json",
            "--permission-mode",
            "bypassPermissions",
            "--sandbox",
            "off",
            "--no-memory",
            "--verbatim",  # otherwise Grok cuts a prompt over 100 kB down to an excerpt
        ]
        if profile.effort:
            argv += ["--reasoning-effort", profile.effort]
    elif profile.provider in OPENROUTER_MODELS:
        argv = [PI_RUN, "openrouter", profile.model, "--prompt", prompt]
    else:  # claude (Opus); ANTHROPIC_API_KEY unset so it bills the Max plan
        # The one exception is a launcher that bills the API with the key in its own environment and
        # no accounting shim (the queue's repair task, `TAUCETI_CLAUDE_BILLING=api` without
        # `TAUCETI_API_CONTEXT`); the fleet's API mode routes the key through the shim instead and has
        # already removed it from the environment (claude_api.configure_api).
        if not (env.get("TAUCETI_CLAUDE_BILLING") == "api" and not os.environ.get("TAUCETI_API_CONTEXT")):
            env.pop("ANTHROPIC_API_KEY", None)
        command = (
            os.environ.get("TAUCETI_CLAUDE_CMD", CLAUDE_CMD) if os.environ.get("TAUCETI_API_CONTEXT") else CLAUDE_CMD
        )
        base = shlex_split(command) or ["claude"]  # empty / whitespace-only falls back, not a broken argv
        argv = [*base, "-p", *([] if prompt_on_stdin else [prompt])]
        argv += ["--output-format", "stream-json", "--verbose", "--model", profile.model]
        if profile.effort:
            argv += ["--effort", profile.effort]
        argv += ["--dangerously-skip-permissions"]
        # The worker's startup file must beat project/user env settings and an inherited
        # CLAUDE_ENV_FILE, so it goes in --settings (AGENT_BASH_ENV).
        shell_env = env.get("TAUCETI_REPAIR_CLAUDE_ENV_FILE")
        if not shell_env:
            shell_env = str(AGENT_BASH_ENV)
            if inherited := env.get("CLAUDE_ENV_FILE"):
                env["TAUCETI_INHERITED_CLAUDE_ENV_FILE"] = inherited
        argv += ["--settings", json.dumps({"env": {"CLAUDE_ENV_FILE": shell_env}})]
    return argv, env


# How long a run whose login was revoked waits for the operator's new token to reach the credential file.
# The refresh that revokes the old token writes the new one moments later.
CLAUDE_ROTATION_WAIT = 30
# Resumes per round. Each one needs a token the round has not used yet, so this only stops a login that
# keeps changing without ever working.
CLAUDE_ROTATION_RESUMES = 3
CLAUDE_ROTATION_MIN_SECONDS = 60  # of the round left, or resuming is not worth it

CLAUDE_ROTATION_PROMPT = (
    "Your previous turn was cut off because the login this session used was replaced. That is fixed, and "
    "this is the same session in the same checkout: your files, including uncommitted edits, are as you "
    "left them. Check `git status` and whether your last command took effect before repeating it. Then "
    "continue the task from where you stopped; the original instructions still apply."
)


def _claude_file_token(cfg: Config) -> str | None:
    """The access token in the credential file this worker's Claude agents read."""
    oauth = (_read_json_file(claude_dir(cfg.home) / ".credentials.json") or {}).get("claudeAiOauth")
    token = oauth.get("accessToken") if isinstance(oauth, dict) else None
    return token if isinstance(token, str) and token else None


def _claude_login_replaced(rc: int, env: dict, cfg: Config, used: set[str], cancel_event=None) -> str | None:
    """The session to resume when the agent run that just ended lost its login partway, else None.

    An isolated worker's agent holds an access token without its refresh token. When the operator's own
    Claude Code refreshes the login, every eight hours or so, the token of a running agent is revoked and
    its next request fails with HTTP 401 (#1407). The session is intact on disk, so it can go on with the
    new token. A token this round has not used yet is the evidence that this is what happened: with none,
    the login itself is bad, and the failure stands as it is."""
    run = _LAST_AGENT_RUN
    if rc in (0, 70) or not run or not run["saw_work"]:
        return None  # 70: the agent's processes may still be running, so nothing may join them
    if not re.fullmatch(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", run["session"] or ""):
        return None  # it came from the agent's output and goes on a command line
    statuses = _API_ERROR_RE.findall(run["terminal_failure"] or "")
    if not run["terminal_failure_final"] or not statuses or statuses[-1] != "401":
        return None  # a 401 the agent retried past is not what ended it
    deadline = env.get("TAUCETI_ROUND_DEADLINE")
    if deadline and float(deadline) - time.time() < CLAUDE_ROTATION_WAIT + CLAUDE_ROTATION_MIN_SECONDS:
        return None
    until = time.monotonic() + CLAUDE_ROTATION_WAIT
    while cancel_event is None or not cancel_event.is_set():
        mirror_creds(cfg)
        token = _claude_file_token(cfg)
        if token and token not in used:
            used.add(token)
            return run["session"]
        if time.monotonic() >= until:
            break
        time.sleep(1)
    return None


def run_agent_host(
    cwd: Path,
    prompt: str,
    profile: AuthoringProfile | str,
    logdir: Path,
    *,
    cancel_event=None,
    resume=None,
    session_path=None,
    session_actor=None,
    session_scope=None,
    quota_cfg=None,
    cache_note: bool = True,
    host_caches: bool = True,
) -> int:
    """``cache_note=False`` leaves out the build-cache appendix (fetch commands and the
    ``TAUCETI_PR_CACHE_MISS`` stop rule): the queue's repair worker warms the tree itself and its own
    prompt tells the agent not to fetch, and a queue head's tip is never in the public cache.

    ``host_caches=False`` is only for the queue's repair service: its worker prepares the checkout
    (Mathlib, the TauCeti outputs, or a batch tree already built) before the first round, and its
    sandboxed builds use its own artifact pool. The round then runs with no host cache preparation
    and no canonical-store passes. Worker rounds never pass it."""
    global _LAST_AGENT_FAILURE, _LAST_AGENT_RUN
    profile = _authoring_profile(profile)
    if (
        cache_note
        and TAUCETI_CACHE_SERVICE
        and any((cwd / name).is_file() for name in ("lakefile.toml", "lakefile.lean"))
    ):
        prompt += (
            "\n\nBuild cache preparation: Mathlib and its dependencies (Batteries, Aesop, Qq, ProofWidgets "
            "and the rest) come from this host's shared, read-only build, attached under "
            "`.lake/packages`; the worker also warmed TauCeti artifacts for this checkout and current "
            "main. Never run `lake exe cache get` or `lake update`: there is nothing to fetch, and the "
            "shared sources cannot be changed from this round. If merging/rebasing changes the Mathlib "
            "pin in `lake-manifest.json`, `lake` refuses to build until it matches the shared build "
            "again; stop and report instead of working around it. The public `tauceti-public` Lake "
            "service remains configured during this run. When TAUCETI_PR_CACHE_INSTALLED=1, TauCeti's "
            "published outputs for this checkout and for current main are already installed from "
            "this host's shared cache: after merging/rebasing onto main, build directly, without "
            "`lake cache get` (this round's `lake` answers it as done, because a fetch of its own "
            "would replace the shared outputs with private archive copies). Otherwise the worker "
            "could not fetch for this workspace; once it loads, fetch TauCeti's cache before building:\n"
            f"lake cache get --service {TAUCETI_CACHE_SERVICE} --repo {TAUCETI} "
            f"--max-revs={lake_cache_max_revs(os.environ)}\n"
            "A transport or incomplete-artifact download failure is infrastructure trouble: report "
            "it instead of falling back to a full source compilation."
            " If TAUCETI_PR_CACHE_MISS=1, your PR history is uncached: merge/rebase onto current main "
            "before building; if that cannot be done, report the cache miss and stop."
        )
    argv, env, stdin_text = host_agent_launch(prompt, profile)
    if resume:
        if profile.provider == "codex":
            # exec resume does not accept the fresh-run sandbox/repo-check flags.
            argv = [
                "codex",
                "exec",
                "resume",
                "--json",
                "--model",
                profile.model,
                "--dangerously-bypass-approvals-and-sandbox",
                *_codex_config_args(profile),
                resume,
                "-" if stdin_text is not None else prompt,
            ]
        elif profile.provider == "claude":
            argv += ["--resume", resume]
        elif profile.provider == "agy":
            argv += ["--conversation", resume]
    if session_path:
        from .runtime_status import atomic_json

        try:
            atomic_json(
                session_path,
                dict(
                    profile=asdict(profile),
                    actor=session_actor,
                    scope=session_scope,
                    session=resume,
                    cwd=str(cwd),
                ),
            )
        except OSError as error:
            log(f"provider session record could not be saved: {error}; follow-up turns start afresh")
            session_path = None
    if not env.get("TAUCETI_VERIFY_BASE") and (cwd / ".git").exists():
        from .verification_scope import local_main

        with contextlib.suppress(ValueError, subprocess.CalledProcessError):
            env["TAUCETI_VERIFY_BASE"] = local_main(cwd)
    env.setdefault(
        "TAUCETI_VERIFY_STATE", str(legacy_data_root(HERE) / "state" / env.get("TAUCETI_WORKER_ID", "local"))
    )
    if os.environ.get("TAUCETI_AGENT_ECHO"):
        print(f"HOST cwd={cwd}\n  " + " ".join(_shq(a) for a in argv))
        return 0
    _LAST_AGENT_FAILURE = None
    from . import round_storage

    # Worker rounds wait for a cache with their dependencies; the queue's repair service prepares its own.
    if host_caches:
        caches = host_build_cache_context(cwd, env, logdir, cache_wait=True)
    else:
        from .build_resources import defaults

        defaults(env)
        env.pop(PR_CACHE_INSTALLED, None)  # nothing was installed for this round's agent
        env.pop(PR_CACHE_PREPARED, None)
        caches = contextlib.nullcontext(None)
    grok_prompt_file: Path | None = None
    with caches as prefix:
        if not cache_note:
            env.pop("TAUCETI_PR_CACHE_MISS", None)  # the convention belongs to the appendix left out
        try:
            if profile.provider == "grok" and len(prompt.encode("utf-8", errors="replace")) > PROMPT_ARGV_LIMIT:
                logdir.mkdir(parents=True, exist_ok=True)
                fd, raw_path = tempfile.mkstemp(prefix="grok-prompt-", suffix=".md", dir=logdir)
                grok_prompt_file = Path(raw_path)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(prompt)
                idx = argv.index(prompt) - 1  # the `-p` before the prompt, not one in $TAUCETI_GROK_CMD
                argv[idx : idx + 2] = ["--prompt-file", str(grok_prompt_file)]
            # Before launch, after preparation: the baseline is the build state the round inherits. A
            # resumed run keeps it, so the cap still covers the whole round.
            storage = round_storage.start(cwd, env, quota_cfg)

            def launch() -> int:
                return run_agent_proc(
                    [*(prefix or []), *argv],
                    env=env,
                    cwd=cwd,
                    logdir=logdir,
                    label=f"agent-{profile.provider}",
                    provider=profile.provider,
                    cancel_event=cancel_event,
                    session_path=session_path,
                    quota_cfg=quota_cfg,
                    stdin_text=stdin_text,
                    storage=storage,
                )

            # Only for an agent that authenticates with the credential file: not on macOS (the Keychain),
            # nor with API billing or a token in its environment.
            rotation = (
                quota_cfg
                if profile.provider == "claude"
                and sys.platform != "darwin"
                and env.get("TAUCETI_CLAUDE_BILLING") != "api"
                and not env.get("CLAUDE_CODE_OAUTH_TOKEN")
                else None
            )
            used: set[str] = set()
            if rotation is not None:
                mirror_creds(rotation)  # preparation takes minutes, long enough for the login to be replaced
                used.add(_claude_file_token(rotation) or "")
            rc = launch()
            for _ in range(CLAUDE_ROTATION_RESUMES if rotation is not None else 0):
                session = _claude_login_replaced(rc, env, rotation, used, cancel_event)
                if session is None:
                    break
                log(f"agent-claude: its login was replaced mid-round; resuming session {session} with the new one")
                report_runtime(failure_reason=None, failure_code=None, failure_log=None)
                argv, fresh = host_agent_argv(CLAUDE_ROTATION_PROMPT, profile)
                argv += ["--resume", session]
                stdin_text = None
                for name in ("BASH_DEFAULT_TIMEOUT_MS", "BASH_MAX_TIMEOUT_MS"):
                    env[name] = fresh[name]  # less of the round is left than at the first launch
                worked = _LAST_AGENT_RUN
                try:
                    rc = launch()
                except AgentLaunchUnavailable as error:
                    # Callers refund this as an agent that never started, but the round has worked: it
                    # ends as the run that lost its login did, and stays charged.
                    _LAST_AGENT_FAILURE, _LAST_AGENT_RUN = None, worked
                    reason = f"claude agent exited with status {rc}; its session could not be resumed: {error}"
                    warn_red(reason)
                    report_failure(reason, code=rc)
                    break
                # The round has worked, whatever the resumed run did: a limit or an overload that stops it
                # at once must not be refunded as an agent that never ran.
                _LAST_AGENT_FAILURE = None
                if _LAST_AGENT_RUN is not None:
                    _LAST_AGENT_RUN["saw_work"] = True
                    _LAST_AGENT_RUN["session"] = _LAST_AGENT_RUN["session"] or session
        finally:
            if grok_prompt_file is not None:
                grok_prompt_file.unlink(missing_ok=True)
        if env.get("TAUCETI_SHARED_MATHLIB_KEY"):
            from .shared_mathlib import record_result

            record_result(env, rc)
        # H2: the agent's process group has been reaped, so no Lake can be writing the checkout.
        # Exit 70 is the guardian's "child lifetime cleanup incomplete": no quiescent boundary.
        if host_caches and rc == 70:
            log("canonical store (round-end): agent cleanup incomplete; relinking left for the next round")
        elif host_caches:
            from . import background_relink

            background_relink.after_round_end(cwd, env, relink_build_outputs(cwd, env, phase="round-end"))
    if rc == 75:
        from .claude_api import blocked_reason

        if reason := blocked_reason():
            _LAST_AGENT_FAILURE = "local API admission unavailable: " + reason
    return rc


# Provider statuses that mean "the service could not serve this request right now", as opposed to
# "this request was wrong". An explicit allowlist, not a 5xx range: an unrecognised status stays
# charged, which is the behaviour that existed before this classifier, so the cost of omitting one is
# a single attempt rather than a retry loop. 401/403/404 are
# deliberately absent: a real auth or entitlement failure must stay charged and stay loud, or a
# misconfigured worker would retry for ever having reviewed nothing (TauCetiReview#105 is exactly
# that failure, and it burned two PRs' worth of scoreboards before a human noticed).
_TRANSIENT_STATUSES = frozenset({408, 429, 500, 502, 503, 504, 529})

# Claude Code in -p mode reports a provider failure as `API Error: <status> <text>` and, when the
# call never produced a turn, that single line is the WHOLE log — observed verbatim as
# "Failed to authenticate. API Error: 401 Invalid authentication credentials". Jeremy Kahn's report
# (kim-em/TauCetiWorker, the #1434 casualty) shows the same shape carrying 529 Overloaded. The colon
# is required: both observed samples have it, and making it optional would match prose like
# "API Error529" or an agent quoting a status number.
# Grok Build 1.0.116 writes `API error (status 503 Service Unavailable): <text>`.
_API_ERROR_RE = re.compile(r"API Error(?::\s*| \(status )(\d{3})\b", re.I)

# Pi passes through each SDK's final error: a leading status (with or without a colon),
# a named API error, or Google's JSON error code. Prefer the outer status to any in the body.
_PI_STATUS_RE = re.compile(r'(?:^\s*|\bAPI error(?: \(|:\s*)|"code"\s*:\s*)([45]\d{2})\b', re.I)

# Antigravity (agy) runs on Google's Cloud Code backend, whose quota refusals use Google's API error
# model: gRPC status RESOURCE_EXHAUSTED (HTTP 429), written `RESOURCE_EXHAUSTED` in JSON errors and
# `code = ResourceExhausted` by Go gRPC clients, with messages such as "Resource has been exhausted
# (e.g. check quota)." and "Quota exceeded for quota metric ...". Matched only in a short transcript
# (see _INFRA_MAX_LINES), and never as "disk quota exceeded", which is the machine's own fault. No
# refusal from agy itself has been captured yet; a real sample should replace this guess.
_AGY_QUOTA_RE = re.compile(
    r"\bRESOURCE_EXHAUSTED\b"
    r"|\bcode\s*=\s*ResourceExhausted\b"
    r"|\bresource has been exhausted\b"
    r"|(?<!disk )\bquota exceeded\b",
    re.I,
)

# A refund asserts "the agent never ran", so only a log with nothing in it BUT the failure qualifies.
# The log is a combined stdout+stderr transcript: agent prose, tool output, test output, and under
# bubble the pre-agent build. Scanning that for a status number refunds a genuine task failure whose
# transcript merely quotes one — a flaky `lake exe cache get` that the agent recovered from, a test
# asserting on an error string, the agent reading a log. Requiring the whole transcript to be this
# short is what distinguishes "the call never happened" from "the call happened and something later
# went wrong", and it is the claim the refund actually makes.
_INFRA_MAX_LINES = 6

# Grok Build's own texts for a 429 without a server message, a used-up free allowance, and an overload
# (sampling/error.rs in xai-org/grok-build). It shows a 429 that has a server message as only that text,
# which stays charged.
_GROK_LIMIT_RE = re.compile(
    r"^You\u2019ve hit the rate limit for your plan\."
    r"|^You\u2019ve hit your team\u2019s API rate limit\."
    r"|^You\u2019ve reached your free Grok Build usage limit\b"
    r"|^Model is temporarily overloaded\. Try again in a moment\."
)

# Transport failures that never reach a status line at all. Kept deliberately short and literal:
# over-matching here refunds a real task failure, and the whole point of the budget is that a PR the
# agent genuinely cannot fix stops consuming rounds. Anything not listed simply stays charged, which
# is the behaviour that existed before this classifier.
_TRANSPORT_RE = re.compile(
    r"\b(?:ECONNRESET|ECONNREFUSED|ETIMEDOUT|ENETUNREACH|EAI_AGAIN)\b"
    r"|\bsocket hang up\b"
    r"|\bConnection (?:error|reset by peer)\b"
    r"|\bTLS handshake timeout\b"
    r"|\berror sending request for url\b",  # Grok Build (reqwest) on a refused connection
    re.I,
)


def classify_agent_failure(text: str) -> str | None:
    """Name the INFRASTRUCTURE reason an agent run failed, or None when the failure is the agent's own.

    "Infrastructure" means: this round would have failed identically no matter which PR it was pointed
    at, and no work was lost that retrying cannot redo. Such a failure must not be charged to a PR's
    attempt budget — the same principle the host-agent-binary preflight already applies in
    work_units.py, where a machine-wide fault raises NoProgress instead of marching PRs one by one to
    the escalation cap.

    Returns a short human-readable reason ("provider returned 529") for logging, or None.
    """
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines or len(lines) > _INFRA_MAX_LINES:
        return None  # the agent produced a transcript, so it ran; whatever failed is its own
    hay = "\n".join(lines)
    # The LAST status is the terminal one. Taking the first would refund a run that saw a 529, retried
    # past it, and then died of a 401 — and would charge the reverse. Only the outcome counts.
    status = None
    for m in _API_ERROR_RE.finditer(hay):
        status = int(m.group(1))
    if status is not None:
        if status == 400 and any(re.fullmatch(r"Credit balance is too low", line, re.I) for line in lines):
            return "provider credit balance exhausted"
        # A status we DID parse and that is not transient is a definite task-side answer (a bad
        # request, a dead credential). Stop here rather than falling through to the transport
        # patterns, which could otherwise rescue a 401 that happens to mention a socket.
        return f"provider returned {status}" if status in _TRANSIENT_STATUSES else None
    if _TRANSPORT_RE.search(hay):
        return "could not reach the provider"
    if any(
        re.search(
            r"^(?:you(?:'ve| have) hit your (?:session|weekly|monthly|usage) limit\b|"
            r"claude ai usage limit reached\b)",
            line,
            re.I,
        )
        for line in lines
    ):
        return "provider subscription limit reached"
    if any(_GROK_LIMIT_RE.search(line) for line in lines):
        return "provider rate limited or overloaded"
    if _AGY_QUOTA_RE.search(hay):
        return "provider subscription limit reached"
    return None


# The classification of the most recent agent subprocess this round, or None. A round runs exactly one
# work agent (run_round dispatches a single work unit), so a module-level record is unambiguous here,
# and it keeps run_agent_proc's `-> int` contract intact for its several callers. Written on every
# non-zero exit, including the bubble path, which funnels through the same function.
_LAST_AGENT_FAILURE: str | None = None


def take_last_agent_infra_failure() -> str | None:
    """The infrastructure reason the last agent subprocess failed, or None (agent's own failure or no
    agent run yet). Reads AND CLEARS: a refund is granted against one observed failure, so a second
    caller must not be able to spend the same one twice."""
    global _LAST_AGENT_FAILURE
    reason, _LAST_AGENT_FAILURE = _LAST_AGENT_FAILURE, None
    return reason


# What the transcript renderer saw of the most recent agent subprocess: whether the agent did any work
# (a tool call, a tool result, an assistant message), the final structured failure, and the last Claude
# rate-limit status. A launcher with a chain of providers (the queue's repair task) reads this to tell
# a provider that refused the request before any work from an agent that worked and failed.
_LAST_AGENT_RUN: dict | None = None


def take_last_agent_run() -> dict | None:
    """The renderer's record of the last agent subprocess (``provider``, ``account``, ``rc``, ``saw_work``,
    ``terminal_failure``, ``rate_limit_status``, ``usage``, the last lines of its ``tail``, its
    ``final_text`` and, uncut, its ``last_message``, and the ``transcript`` file unless it was streamed),
    or None.
    Reads AND CLEARS, like ``take_last_agent_infra_failure``."""
    global _LAST_AGENT_RUN
    record, _LAST_AGENT_RUN = _LAST_AGENT_RUN, None
    return record


def _feed_stdin(proc: subprocess.Popen, text: str) -> None:
    """Write ``text`` to ``proc.stdin`` and close it; an agent that exits first just closes the pipe."""
    assert proc.stdin is not None
    with contextlib.suppress(OSError, ValueError):
        proc.stdin.write(text)
        proc.stdin.flush()
    with contextlib.suppress(OSError, ValueError):
        proc.stdin.close()


def run_agent_proc(
    argv: list[str],
    *,
    env: dict,
    logdir: Path,
    label: str,
    provider: str,
    cwd: Path | None = None,
    cancel_event=None,
    session_path=None,
    quota_cfg=None,
    stdin_text: str | None = None,
    storage=None,
) -> int:
    """Run an agent subprocess through its readable transcript renderer.

    By default the normalized transcript goes to a timestamped file under logdir. ``--stream`` sends
    the identical content to the terminal instead. On a non-zero exit we always tail the logfile so
    failures aren't silent. ``stdin_text`` (see ``host_agent_launch``) is
    written to the process's stdin from a separate thread, so a prompt larger than the pipe buffer
    cannot deadlock against the transcript being read here, and stdin is closed once it is delivered.
    ``storage`` (a ``round_storage.RoundStorage``) watches the round's private bytes while the agent
    runs; past its cap it kills the group and, once the group is reaped, raises ``RoundAbandoned``.
    """
    global _LAST_AGENT_FAILURE, _LAST_AGENT_RUN
    _LAST_AGENT_FAILURE = None
    _LAST_AGENT_RUN = None
    telemetry_stamp = time.strftime("%Y%m%d-%H%M%S")
    cwds = str(cwd) if cwd is not None else None
    # Close unused stdin explicitly: Bubble reaches the agent through a non-PTY SSH
    # channel, so an inherited terminal becomes a non-TTY stream there; Codex then treats it as
    # additional prompt input and waits forever for EOF.
    quota_reader, launch_credential, stream_identity = None, None, None
    if (
        quota_cfg is not None
        and provider in {"claude", "codex", "agy"}
        and (provider != "claude" or env.get("TAUCETI_CLAUDE_BILLING") != "api")
    ):
        from .quota import Quota

        try:
            quota_reader = Quota(quota_cfg)
            launch_credential = quota_reader.launch_credential(provider)
            if provider == "claude":
                stream_identity = quota_reader.claude_stream_identity(env)
        except Exception:
            quota_reader = None  # optional failure evidence must never become a launch dependency
    # Each Claude rate_limit_event restates both quota windows from the agent's own model responses;
    # sharing them keeps the usage cache fresh without asking the rate-limited usage endpoint.
    renderer = AgentTranscriptRenderer(
        provider,
        on_rate_limit=(
            (lambda windows: quota_reader.note_claude_stream_windows(windows, stream_identity))
            if quota_reader is not None and stream_identity is not None
            else None
        ),
    )
    authoring_account = None
    tail: deque[str] = deque(maxlen=20)
    pi_summary = ""

    def write_rendered(destination, rendered: str) -> None:
        # TextIOWrapper defaults to strict encoding errors. Preserve live streaming even under a
        # non-UTF-8 locale by replacing characters that the terminal encoding cannot represent.
        encoding = getattr(destination, "encoding", None)
        if encoding:
            rendered = rendered.encode(encoding, errors="replace").decode(encoding)
        destination.write(rendered)
        destination.flush()
        tail.extend(rendered.splitlines())

    def run_rendered(destination) -> int:
        nonlocal authoring_account, pi_summary
        if cancel_event is not None and cancel_event.is_set():
            raise NoProgress("shared lease lost before agent launch")
        from .fleet_capacity import check_launch_admission

        check_launch_admission()
        from .shared_mathlib import lease_fds

        if provider in {"claude", "codex"} and quota_cfg is not None:
            # Last, so that little time is left for the login to change before the agent reads it.
            from .quota import Quota

            with contextlib.suppress(Exception):  # evidence for the fallback, never a launch dependency
                quota = Quota(quota_cfg)
                authoring_account = (
                    quota.claude_account_fingerprint() if provider == "claude" else quota.codex_account_fingerprint()
                )
        stack = contextlib.ExitStack()
        try:
            proc = stack.enter_context(
                owned_process(
                    argv,
                    cwd=cwds,
                    env=env,
                    stdin=subprocess.DEVNULL if stdin_text is None else subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8" if provider == "pi" else None,
                    errors="replace",
                    bufsize=1,
                    pass_fds=lease_fds(env),
                )
            )
        except OSError as error:
            raise AgentLaunchUnavailable(f"Agent process could not start: {error}") from error
        assert proc.stdout is not None
        finished = threading.Event()
        feeder = None
        if stdin_text is not None:
            feeder = threading.Thread(target=_feed_stdin, args=(proc, stdin_text), daemon=True)
            feeder.start()

        def cancel_on_lease_loss():
            while not finished.wait(0.5):
                if cancel_event.is_set():
                    # This agent owns a separate process group, so tools cannot
                    # outlive a lost lease and continue publishing afterwards.
                    with contextlib.suppress(ProcessLookupError):
                        proc.terminate()
                    if not finished.wait(35):
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(proc.pid, signal.SIGKILL)
                    return

        monitor = None
        try:
            if cancel_event is not None:
                thread = threading.Thread(target=cancel_on_lease_loss, daemon=True)
                thread.start()
                monitor = thread
            if storage is not None:
                storage.watch(proc, finished)
            for line in proc.stdout:
                if session_path:
                    try:
                        event = json.loads(line)
                        session = (
                            event.get("thread_id")
                            if event.get("type") == "thread.started"
                            else event.get("session_id")
                            if event.get("type") == "system" and event.get("subtype") == "init"
                            else event.get("conversation_id")
                            or (
                                (event.get("init") or {}).get("conversation_id")
                                if isinstance(event.get("init"), dict)
                                else None
                            )
                            if event.get("event") == "init"
                            else None
                        )
                        if session:
                            from .live_use import fsync_dir as _fsync_dir
                            from .runtime_status import atomic_json, read_json

                            value = read_json(session_path)
                            value["session"] = session
                            atomic_json(session_path, value)
                            _fsync_dir(session_path.parent)
                    except (ValueError, AttributeError):
                        pass
                    except OSError as error:
                        log(f"provider session record could not be saved: {error}")
                rendered = renderer.render_line(line)
                if rendered:
                    write_rendered(destination, rendered)
            rc = proc.wait()
            if rendered := renderer.finish(rc):
                write_rendered(destination, rendered)
        finally:
            try:
                stack.close()
            finally:
                finished.set()
                if monitor is not None:
                    monitor.join(3)
                if feeder is not None:
                    feeder.join(3)
                if storage is not None:
                    # The group is reaped. Also on an exceptional exit, so a killed round is
                    # still abandoned; past the cap this raises RoundAbandoned.
                    storage.conclude(proc.returncode)
        # Grok can exit 0 after a turn that was cancelled, refused or cut off; only its `end` event tells.
        # Pi may also report a terminal inference error with a successful exit.
        if provider in {"grok", "pi"} and rc == 0 and renderer.terminal_failure_final:
            rc = 1
        if provider == "pi" and rc != 0:
            # Pi can print a session header and documentation links around a plain startup error.
            # Keep setup advice out of the failure reason and the provider diagnostic.
            diagnostic = next(
                (line.strip() for line in reversed(tail) if re.match(r"\s*(?:Error:|No API key\b)", line, re.I)),
                "",
            )
            pi_summary = (
                renderer.terminal_failure_text
                or diagnostic
                or next((line.strip() for line in reversed(tail) if line.strip()), "")
            )
            if (not renderer.saw_assistant and not renderer.terminal_failure_text) or re.search(
                r"\b(?:401|403|api key|credentials?|unauthori[sz]ed|(?:unknown|missing) (?:provider|model))\b",
                pi_summary,
                re.I,
            ):
                write_rendered(
                    destination,
                    "[pi setup] Check the selected provider, model and credentials. To reuse your Pi "
                    'configuration, set PI_CODING_AGENT_DIR="$HOME/.pi/agent" before starting the worker.\n'
                    '[pi setup] If Node.js is missing, add "$HOME/.local/share/pi-node/current/bin" '
                    "to PATH before starting the worker or install a working Node.js runtime.\n",
                )
        from .overlap_support import atomic

        telemetry = {
            "provider": provider,
            "compactions": renderer.compactions,
            "usage": renderer.usage,
            "usage_note": "Provider totals; cumulative input is not peak context occupancy.",
        }
        atomic(logdir / f"{label}-{telemetry_stamp}-telemetry.json", telemetry)
        atomic(logdir / f"{label}-telemetry.json", telemetry)
        global _LAST_AGENT_RUN
        _LAST_AGENT_RUN = {
            "provider": provider,
            "account": authoring_account,  # Claude and Codex: the fingerprint of the login at launch
            "rc": rc,
            "saw_work": renderer.saw_work,
            "session": renderer.session_id,
            "terminal_failure": renderer.terminal_failure_text,
            "terminal_failure_final": renderer.terminal_failure_final,
            "rate_limit_status": renderer.rate_limit_status,
            "usage": dict(renderer.usage),
            "tail": list(tail)[-6:],  # the guardian's fixed diagnostic when the executable cannot start
            "final_text": (renderer.final_text or "")[:4000] or None,  # the agent's own last word
            "last_message": renderer.final_text,
        }
        if provider in {"codex", "claude", "agy", "grok"} and not renderer.active:
            write_rendered(destination, f"[warning] no structured {provider} events were recognized\n")
        return rc

    def classify_rendered_failure() -> str | None:
        # A refund asserts that the agent never ran. Structured work events are stronger evidence
        # than transcript length, while a final structured provider diagnostic is stronger evidence
        # than Bubble prelude lines. A retry event alone is deliberately not terminal evidence.
        if provider in {"codex", "claude", "agy", "grok", "pi"} and renderer.saw_work:
            return None
        classification_text = "\n".join(tail)
        pi_status = None
        if provider == "pi":
            if not renderer.saw_assistant and not renderer.terminal_failure_text:
                return "Pi failed before inference started"
            if match := _PI_STATUS_RE.search(pi_summary):
                pi_status = int(match.group(1))
                classification_text = f"API Error: {pi_status}"
            else:
                classification_text = pi_summary
        elif renderer.terminal_failure_final and renderer.terminal_failure_text:
            classification_text = renderer.terminal_failure_text
        reason = classify_agent_failure(classification_text)
        # Pi can retry a 503 and finish on a 401. The final client status takes precedence.
        # The shared classifier already refunds 408 and 429, even when Pi skipped retries.
        if (
            reason is None
            and provider == "pi"
            and renderer.pi_retry_failed
            and renderer.terminal_failure_final
            and (pi_status is None or pi_status >= 500)
        ):
            return "Pi provider retry failed"
        if reason == "provider credit balance exhausted" and not all(
            type(renderer.usage.get(key)) is int and renderer.usage[key] == 0
            for key in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
        ):
            return None  # Refunding a credit refusal requires explicit zero-token evidence.
        if reason == "provider subscription limit reached" and quota_reader is not None:
            quota_reader.note_model_refusal(provider, launch_credential)
        return reason

    from .round_phases import timed

    if os.environ.get("TAUCETI_STREAM"):
        with timed("agent"):
            rc = run_rendered(sys.stdout)
        if rc != 0:
            _LAST_AGENT_FAILURE = classify_rendered_failure()
            reason = f"{label.removeprefix('agent-')} agent exited with status {rc}"
            if pi_summary:
                reason += f": {pi_summary}"
            report_failure(reason, code=rc)
        return rc
    logdir.mkdir(parents=True, exist_ok=True)
    logf = logdir / f"{label}-{time.strftime('%Y%m%d-%H%M%S')}.log"
    log(f"{label}: output → {logf}  (run with --stream to watch live)")
    with open(logf, "a", encoding="utf-8", errors="replace") as f, timed("agent"):
        rc = run_rendered(f)
    if _LAST_AGENT_RUN is not None:
        _LAST_AGENT_RUN["transcript"] = str(logf)
    if rc != 0:
        log(f"{label}: exited {rc}; last lines of {logf.name}:")
        for line in tail:
            print("    " + line)
        summary = next((line.strip() for line in reversed(tail) if line.strip()), "")
        if provider == "pi":
            summary = pi_summary
        reason = f"{label.removeprefix('agent-')} agent exited with status {rc}"
        if summary:
            reason += f": {summary}"
        _LAST_AGENT_FAILURE = classify_rendered_failure()
        report_failure(reason, code=rc, log_file=logf)
    return rc


def run_to_logfile(argv: list[str], logf: Path, label: str, *, env_overrides: dict | None = None) -> int:
    """Run a subprocess with stdout+stderr redirected to logf, keeping the worker's MAIN log clean. Used
    for the review engine, which prints a lot (git clones, the full scoreboard dump, per-rubric lines) —
    detail that belongs in a subsidiary per-review log, not the orchestration stream. TAUCETI_STREAM=1
    streams to the terminal instead. Tails logf to the main log on a non-zero exit so failures aren't
    silent. The caller logs a one-line pointer to logf so the detail is discoverable."""
    from .claude_api import review_environment
    from .fleet_capacity import check_launch_admission

    check_launch_admission()
    api_env = review_environment()
    if label.startswith("review #"):
        api_env = {
            **(os.environ if api_env is None else api_env),
            "TAUCETI_GITHUB_HISTORY_BRIDGE": "1",
            "TAUCETI_REVIEW_RESULT_FILE": str(logf.parent / "review-results" / (logf.stem + ".json")),
        }
        if "tauceti-review" in argv:
            from .shared_repositories import review_mathlib_cache

            api_env["TAUCETI_REVIEW_MATHLIB_CACHE"] = review_mathlib_cache()
            from .github import claims_repo
            from .paths import CLAIM_SH
            from .worker_sources import current

            if current() is None:
                api_env.update(CLAIM_REPO=claims_repo(), TAUCETI_CLAIM_SH=CLAIM_SH)
    environment = dict(os.environ) if api_env is None else dict(api_env)
    # A value of None removes the variable (for example GITHUB_TOKEN beside an App's GH_TOKEN).
    for name, value in (env_overrides or {}).items():
        if value is None:
            environment.pop(name, None)
        else:
            environment[name] = value
    env_kwargs = {"env": _without_usage_credentials(environment)}
    from .round_phases import timed

    phase = timed("review") if label.startswith("review #") else contextlib.nullcontext()
    if os.environ.get("TAUCETI_STREAM"):
        with phase:
            return run_process(argv, **env_kwargs).returncode
    logf.parent.mkdir(parents=True, exist_ok=True)
    log(f"  {label}: engine output → {logf}  (run with --stream to watch live)")
    with open(logf, "ab") as f, phase:
        rc = run_process(argv, stdout=f, stderr=subprocess.STDOUT, **env_kwargs).returncode
    if rc != 0 and not (rc in (EX_CLAIM_COLLISION, REVIEW_HEAD_CHANGED_EXIT) and label.startswith("review #")):
        log(f"{label}: exited {rc}; last lines of {logf.name}:")
        tail: list[str] = []
        try:
            tail = logf.read_text(errors="replace").splitlines()[-20:]
            for line in tail:
                log("    " + line)
        except OSError:
            pass
        summary = failure_summary(logf)
        reason = f"{label} exited with status {rc}"
        if summary:
            reason += f": {summary}"
        report_failure(reason, code=rc, log_file=logf)
    return rc


def _shq(s: str) -> str:
    import shlex

    return shlex.quote(s)


# ===== Bubble authoring path (opt in with --bubble; the host is the default) =======
# The checkout, lake build, and every git/gh call happen IN a repo-scoped bubble
# container. GitHub goes through bubble's auth proxy (the host gh token never
# enters); only the one credential the work model needs is seeded; no host config
# crosses the boundary. The in-container agent invocation is a frozen contract (see agent_inner_cmd).

BUBBLE_REPO = "git+https://github.com/kim-em/bubble.git"
BUBBLE_MIN_VERSION = "0.7.30"
KIRO_BUBBLE_MIN_VERSION = "0.7.31"

# TauCeti's public, anonymous Lake artifact cache. Mathlib's separate cache is fetched by
# `lake exe cache get`; this one contains TauCeti's own main-built outputs.
#
# The custom domain, NOT the bucket's `pub-<id>.r2.dev` development URL. That development URL is
# disabled on this bucket and answers 401 for every path, root included, so every round's
# `lake cache get` failed and fell through to a from-scratch `lake build` -- silently, because a
# cache miss is non-fatal here. The custom domain is also what TauCeti's own CI publishes and reads
# through (the LAKE_CACHE_*_PUBLIC repo variables). Keep the two in step.
TAUCETI_CACHE_DOMAIN = os.environ.get("TAUCETI_CACHE_DOMAIN", "cache.taucetiproject.org")
TAUCETI_CACHE_SERVICE = os.environ.get("TAUCETI_CACHE_SERVICE", "tauceti-public")
TAUCETI_CACHE_ARTIFACT_URL = os.environ.get("TAUCETI_CACHE_ARTIFACT_URL", f"https://{TAUCETI_CACHE_DOMAIN}/artifacts")
TAUCETI_CACHE_REVISION_URL = os.environ.get("TAUCETI_CACHE_REVISION_URL", f"https://{TAUCETI_CACHE_DOMAIN}/revisions")


class BuildCacheUnavailable(NoProgress):
    """A known pre-agent outage, never chargeable to a PR's attempt budget."""

    def __init__(self, message: str, *, log_file: Path | None = None, timed_out: bool = False):
        super().__init__(message)
        self.log_file = log_file
        # A preparation command hit its timeout (host contention): a deferral, recorded as
        # no-progress. Refusals, integrity stops and broken checkouts stay failures.
        self.timed_out = timed_out


class AgentLaunchUnavailable(BuildCacheUnavailable):
    """A process creation failure before the agent existed."""


class BuildCacheWait(BuildCacheUnavailable):
    """The published TauCeti cache does not match this round's dependencies yet (build_cache_wait).

    A deferral, like ProgressPreparationUnavailable: no failure, no attempt, other work next.
    """

    state = "waiting-build-cache"

    def __init__(self, message: str, *, retry_at: float | None = None, commit: str = ""):
        super().__init__(message)
        self.retry_at = retry_at
        self.commit = commit
        # Activity records the round as waiting on this dependency (activity.Round.finish).
        self.failure = dict(dependency="build-cache", reason=commit[:12] or "unpublished")


_LAKE_FALSE = {"0", "false", "no", "off", "n", "f"}


# Set (to "1") for an agent once the worker has fetched and installed TauCeti's outputs for this
# round; scripts/lake-guard.py reads it. `finish` in expanded_cache copies TAUCETI_PR_CACHE_* back.
PR_CACHE_INSTALLED = "TAUCETI_PR_CACHE_INSTALLED"
# The commits (HEAD, then the base branch's tip) whose outputs that installation covers, space
# separated. `tauceti-verify` prepares again when the checkout's merge base is neither of them nor
# an ancestor of one: the agent rebased onto a newer main whose outputs the round never fetched.
PR_CACHE_PREPARED = "TAUCETI_PR_CACHE_PREPARED"


def lake_cache_max_revs(env: dict) -> str:
    value = env.get("LAKE_CACHE_MAX_REVS", "100")
    if not re.fullmatch(r"[0-9]+", value):
        raise Die("LAKE_CACHE_MAX_REVS must be a natural number")
    return value


@contextlib.contextmanager
def host_build_cache_context(cwd: Path, env: dict, logdir: Path, *, cache_wait: bool = False):
    """Keep the public service available through repairs, merges and dependency changes.

    ``cache_wait=True`` (worker agent rounds) raises BuildCacheWait instead of starting on a
    cache whose dependencies differ from the checkout's (see build_cache_wait)."""
    from .build_resources import defaults

    defaults(env)
    env.pop(PR_CACHE_INSTALLED, None)  # set again only by this round's own successful fetch
    env.pop(PR_CACHE_PREPARED, None)
    if not any((cwd / name).is_file() for name in ("lakefile.toml", "lakefile.lean")):
        yield
        return
    logdir.mkdir(parents=True, exist_ok=True)  # callers append their own logs here afterwards
    from . import shared_mathlib

    def mathlib_view():
        return shared_mathlib.view(cwd, env, logdir, _cache_fetch)

    from .build_cache_wait import ENABLE

    if cache_wait:
        env[ENABLE] = "1"
    try:
        with _host_build_cache_context(cwd, env, logdir, mathlib_view) as prefix:
            yield prefix
    finally:
        env.pop(ENABLE, None)


def _shared_mathlib_unavailable(error: Exception, logdir: Path) -> BuildCacheUnavailable:
    """The round's deferral for a shared Mathlib outage, with its detail in shared-mathlib-prepare.log.

    Mathlib extraction already appends its own output there; every other cause (a `lake env lean`
    timeout in `signature()`, a lock wait, a refused pin) is recorded here, with whatever output a
    timed-out command captured, so the log the failure names always exists and describes it. Only a
    timed-out command marks the deferral `timed_out`."""
    message = f"shared Mathlib preparation unavailable: {error}"
    path = logdir / "shared-mathlib-prepare.log"
    lines = [f"{datetime.now(UTC).isoformat(timespec='seconds')} {message}"]
    cause = error.__cause__
    timed_out = isinstance(cause, subprocess.TimeoutExpired)
    if timed_out:
        for name in ("stdout", "stderr"):
            output = getattr(cause, name)
            if isinstance(output, bytes):
                output = output.decode(errors="replace")
            if output:
                lines.append(f"--- captured {name} before the timeout ---\n{output.rstrip()}")
    try:
        logdir.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", errors="replace") as log_file:
            log_file.write("\n".join(lines) + "\n")
    except OSError as write_error:
        log(f"shared Mathlib: could not write {path}: {write_error}")
        return BuildCacheUnavailable(message, timed_out=timed_out)
    return BuildCacheUnavailable(message, log_file=path, timed_out=timed_out)


@contextlib.contextmanager
def _host_build_cache_context(cwd: Path, env: dict, logdir: Path, mathlib_view):
    if not TAUCETI_CACHE_SERVICE:
        # No TauCeti artifact service to warm, but Mathlib must still come from the shared
        # build: without the view the agent's first `lake build` compiles it privately.
        from . import shared_mathlib

        try:
            with (
                shared_mathlib.rebase_target(cwd, env) as restore,
                mathlib_view() as prefix,
            ):
                if prefix:
                    env["TAUCETI_SHARED_MATHLIB_VIEW"] = json.dumps(prefix)
                try:
                    restore()
                    yield prefix
                finally:
                    env.pop("TAUCETI_SHARED_MATHLIB_VIEW", None)
        except shared_mathlib.Unavailable as error:
            raise _shared_mathlib_unavailable(error, logdir) from error
        return
    with tempfile.TemporaryDirectory(prefix="tauceti-lake-config-") as tmp:
        config = Path(tmp) / "lake.toml"
        config.write_text(
            f'[[cache.service]]\nname = "{TAUCETI_CACHE_SERVICE}"\nkind = "s3"\n'
            f'artifactEndpoint = "{TAUCETI_CACHE_ARTIFACT_URL}"\n'
            f'revisionEndpoint = "{TAUCETI_CACHE_REVISION_URL}"\n'
        )
        env["LAKE_CONFIG"] = str(config)
        env.pop("TAUCETI_PR_CACHE_MISS", None)
        env.setdefault("LAKE_ARTIFACT_CACHE", "1")
        env.setdefault("LAKE_RESTORE_ARTIFACTS", "1")
        from . import expanded_cache, shared_mathlib

        report = {}
        mathlib_started = expanded_cache.clock()
        try:
            with (
                shared_mathlib.rebase_target(cwd, env) as restore,
                mathlib_view() as prefix,
            ):
                expanded_cache.record_phase(report, "mathlib_view", mathlib_started)
                if prefix:
                    env["TAUCETI_SHARED_MATHLIB_VIEW"] = json.dumps(prefix)
                try:
                    try:
                        prepare_host_build_caches(cwd, env, logdir, report=report)
                    except BuildCacheWait:
                        if prefix:
                            shared_mathlib.preparation_status(env)  # Mathlib itself is ready
                        raise
                    except expanded_cache.Unavailable as error:
                        if prefix:
                            shared_mathlib.preparation_status(env, error=error)
                        message = f"shared build outputs unavailable: {error}; agent not started"
                        log(message)
                        raise BuildCacheUnavailable(message) from error
                    except Exception as error:
                        if prefix:
                            shared_mathlib.preparation_status(env, error=error)
                        raise
                    if prefix:
                        shared_mathlib.preparation_status(env)
                    restore()  # a rebase round's agent starts on its own branch's files
                    relink_build_outputs(cwd, env, phase="prepare", prefix=prefix)  # H1
                    yield prefix
                finally:
                    env.pop("TAUCETI_SHARED_MATHLIB_VIEW", None)
        except shared_mathlib.Unavailable as error:
            raise _shared_mathlib_unavailable(error, logdir) from error


def relink_build_outputs(cwd: Path, env: dict, *, phase: str, prefix=()) -> dict | None:
    """Converge the checkout's TauCeti outputs on the host's canonical objects (one inode each).

    `prepare` runs before the agent starts and probes hard links in its namespace: a failed probe
    stops the round, because Lake would silently copy. Relinking itself is maintenance: failures
    are logged and retried at the next boundary, never allowed to discard or block a round.
    """
    from . import canonical_store

    try:
        return canonical_store.boundary(cwd, env, phase=phase, prefix=prefix or ())
    except canonical_store.expanded_cache.Unavailable as error:
        message = f"canonical build outputs ({phase}): {error}"
        log(message)
        if phase == "prepare":
            raise BuildCacheUnavailable(message + "; agent not started") from error
        return None


def prepare_host_build_caches(cwd: Path, env: dict, logdir: Path, *, report=None, runner=None) -> None:
    """Fetch and hydrate shared artifacts before either normal work or recovery verification.

    ``runner`` is the argv prefix for Lake's fetches; by default the shared Mathlib view's. A caller
    already inside that view (`tauceti-verify` under an agent) passes ``[]``."""
    from .round_phases import timed

    # Failed preparations count too: their time is as lost as a successful one's.
    with timed("cache_preparation"):
        _prepare_host_build_caches(cwd, env, logdir, report=report, runner=runner)


def _prepare_host_build_caches(cwd: Path, env: dict, logdir: Path, *, report=None, runner=None) -> None:
    from . import expanded_cache, shared_mathlib

    # Map the shared Mathlib build in this worker's Lake store, so Lake restores Mathlib
    # outputs it already has instead of saving (and copying) them. Never stops the round.
    shared_mathlib.seed_lake_store(cwd, env)

    prefix = json.loads(env.get("TAUCETI_SHARED_MATHLIB_VIEW", "[]")) if runner is None else runner
    wait = None
    with expanded_cache.preparation(
        cwd,
        env,
        report=report,
        refetch=lambda warm: _cache_fetch(
            [
                *prefix,
                "lake",
                "cache",
                "get",
                "--service",
                TAUCETI_CACHE_SERVICE,
                "--repo",
                TAUCETI,
                f"--max-revs={lake_cache_max_revs(warm)}",
            ],
            cwd,
            warm,
            subprocess.DEVNULL,
            30,
        ),
    ) as warm_env:
        try:
            warm_host_build_caches(cwd, warm_env, logdir, report=report, runner=runner)
        except BuildCacheWait as error:
            wait = error  # finish preparation first: a later round keeps what was downloaded and hydrated
    if wait is not None:
        raise wait


def _cache_fetch(command: list[str], cwd: Path, env: dict, output, timeout: float | None) -> int:
    """Bind the downloader process group to the worker, including after parent SIGKILL.

    The pipe guardian retains the snapshot lease and kills its process group if
    the worker disappears. Ordinary timeout/interruption also tears down the group.

    The worker's own fetches always run: with `scripts` on PATH, the installed marker would make
    the agent's `lake` wrapper answer them (a corrupt-archive refetch, say) without fetching.
    """
    from .shared_mathlib import lease_fds

    env = {key: value for key, value in env.items() if key != PR_CACHE_INSTALLED}
    reader, writer = os.pipe()
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-c", _PARENT_BOUND_AGENT, str(reader), *command],
            pass_fds=(reader, *lease_fds(env)),
            cwd=cwd,
            env=env,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except BaseException:
        os.close(writer)
        raise
    finally:
        os.close(reader)
    sweep = True
    try:
        try:
            return proc.wait(timeout=timeout)
        except BaseException:
            sweep = False
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                proc.wait(timeout=35)
            except subprocess.TimeoutExpired:
                pass
            finally:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            raise
    finally:
        os.close(writer)
        if sweep:
            from .round import reap_round_group

            reap_round_group(proc.pid)


def warm_host_build_caches(cwd: Path, env: dict, logdir: Path, *, report=None, runner=None) -> None:
    """Fetch both caches on the selected branch; warm main too for subsequent rebases.

    Genuine workspace errors must reach repair agents. Transport, publication and partial-download
    failures stop before an agent starts. Lake verifies and atomically installs artifacts, so retries
    retain successful downloads. Fetches have no wall-clock deadline of their own: Lake's HTTP
    timeouts cover a hung connection, and the round's hard cap (TAUCETI_ROUND_TIMEOUT) the rest.
    """
    from . import shared_mathlib

    prefix = json.loads(env.get("TAUCETI_SHARED_MATHLIB_VIEW", "[]")) if runner is None else runner
    max_revs = lake_cache_max_revs(env)
    has_mathlib = shared_mathlib._names_mathlib(cwd)
    logdir.mkdir(parents=True, exist_ok=True)
    logf = logdir / f"build-cache-{time.strftime('%Y%m%d-%H%M%S')}.log"
    log(f"host build caches: warming Mathlib and TauCeti; output → {logf}")

    def unavailable(reason: str):
        message = f"{reason}; agent not started (see {logf})"
        log(message)
        report_failure(message, code=75, log_file=logf)
        raise BuildCacheUnavailable(message, log_file=logf)

    def fetch(label: str, command: list[str]) -> str:
        from .expanded_cache import before_fetch, measured, record_fetch, reuse_fetch

        with measured(report, label.lower().replace(" ", "_") + "_fetch"):
            reused = reuse_fetch(command, cwd, env)
        if reused is not None:
            with logf.open("a") as output:
                output.write(f"{label} cache: {' '.join(command)} answered from this host (map {reused})\n")
            log(f"host build caches: {label} cache ready (this host's map for {reused[:12]}; Lake not run)")
            return "ready"
        before_fetch(env)
        for attempt in range(1, 3):
            with logf.open("ab") as output:
                offset = output.tell()
                output.write(f"{label} cache, attempt {attempt}: {' '.join(command)}\n".encode())
                output.flush()
                try:
                    with measured(report, label.lower().replace(" ", "_") + "_fetch"):
                        rc = _cache_fetch([*prefix, *command], cwd, env, output, None)
                except (OSError, subprocess.TimeoutExpired) as e:
                    output.write(f"cache command failed: {e}\n".encode())
                    rc = 1
            with logf.open("rb") as output:
                output.seek(offset)
                detail = output.read().decode(errors="replace")
            if rc == 0:
                record_fetch(command, cwd, env, detail)
                log(f"host build caches: {label} cache ready")
                return "ready"
            if attempt == 1 and re.search(r"(?i)no space left on device|disk quota exceeded|\bENOSPC\b", detail):
                from .retention import pressure_cleanup

                pressure_cleanup()
            # Preserve real outages even when Lake also wraps them in a dependency-fetch error.
            transport_error = re.search(
                r"(?i)(?:\bHTTP\b|status(?: code)?|response)[^\n]*\b(?:401|403|429|5\d\d)\b|"
                r"could not resolve host|connection (?:reset|refused|timed out)|"
                r"SSL certificate|\bTLS\b|authentication failed|network is unreachable",
                detail,
            )
            # These errors precede artifact transfer and can be repaired in the checked-out PR.
            workspace_error = re.search(
                r"(?im)^error:.*(?:lakefile\.(?:toml|lean)|lake-manifest\.json|"
                r"could not resolve revision|unknown revision|invalid manifest|"
                r"invalid toolchain name|"
                r"no (?:such release|release found)|could not download nonexistent lean version)|"
                r"(?im:couldn't find remote ref|unknown package)",
                detail,
            )
            # Lake wraps every failed git fetch with the same dependency error. Only positive
            # evidence of a missing ref/repository belongs to repair; unknown failures stay outages.
            missing_dependency = re.search(r"failed to fetch (?:the )?package revision", detail) and re.search(
                r"(?i)not our ref|unadvertised object|repository ['\"][^\n]*['\"] not found|"
                r"couldn't find remote ref",
                detail,
            )
            if (workspace_error or missing_dependency) and not transport_error:
                log(f"warning: {label} cache cannot load this workspace; leaving it to the repair agent")
                for line in detail.splitlines()[-8:]:
                    log("  cache: " + line)
                return "workspace-error"
            # Lake's CLI emits these only after all revision lookups returned 404 (Main.lean).
            if label != "Mathlib" and re.search(
                r"^error:.*(?:no outputs found|outputs not found for revision)", detail, re.M
            ):
                return "miss"
            if attempt == 1:
                log(f"host build caches: {label} fetch failed; retrying verified downloads")
                continue
            for line in detail.splitlines()[-12:]:
                log("  cache: " + line)
            unavailable(f"{label} build cache download failed")
        raise AssertionError("unreachable")

    shared_view = bool(json.loads(env.get("TAUCETI_SHARED_MATHLIB_VIEW", "[]")))
    if not has_mathlib:
        log("host build caches: the workspace does not depend on Mathlib; no Mathlib cache to fetch")
    elif shared_view:
        # The shared entry holds the build of Mathlib and its whole dependency closure. Running
        # `lake exe cache get` inside the view re-extracts every archive, and each new file lands in
        # this checkout's private overlay upper: a full private copy under a "shared" round.
        log("host build caches: Mathlib and its dependencies come from the shared build; not fetching them")
    else:
        # Sharing is the only way a round gets Mathlib; a private `cache get` is a private copy.
        unavailable("this workspace needs Mathlib but has no shared Mathlib view")
    # Mathlib itself knows which compressed archives the selected dependency tree
    # needs. Prune stale private links daily so pool GC can actually release them;
    # otherwise the old promote/hydrate-all exchange resurrects dead archives forever.
    from . import expanded_cache
    from .runtime_status import read_json

    mathlib_private = Path(env.get("MATHLIB_CACHE_DIR", "/nonexistent"))
    home = Path(env.get("HOME", "/nonexistent"))
    mathlib_pool = expanded_cache.root(env) / "mathlib"
    marker = mathlib_private.parent / "mathlib-cleanup.json"
    if (
        env.get("TAUCETI_SHARED_ARTIFACTS", "1") != "0"
        and mathlib_private.is_relative_to(home)
        and mathlib_private != home
        and (mathlib_pool.parent / "owner.json").is_file()
        and time.time() - read_json(marker).get("at", 0) > 86400
    ):
        try:
            # Failed housekeeping retries in an hour, never on every paid round.
            expanded_cache.atomic_json(marker, dict(at=time.time() - 23 * 3600))
            with logf.open("ab") as output:
                rc = _cache_fetch(
                    [*prefix, "lake", "exe", "cache", "clean"],
                    cwd,
                    env,
                    output,
                    30,  # housekeeping only; a slow clean is retried in an hour
                )
            if rc == 0:
                build_caches.link_into(mathlib_private, mathlib_pool)
                for path in mathlib_private.glob("*.ltar"):
                    pooled = mathlib_pool / path.name
                    if pooled.is_file() and not pooled.is_symlink():
                        os.utime(pooled, None)  # Current-tree reuse, not download age.
                expanded_cache.atomic_json(marker, dict(at=time.time()))
        except Exception as error:
            log(f"Mathlib archive housekeeping deferred: {error}")
    if env.get("LAKE_ARTIFACT_CACHE", "1").lower() in _LAKE_FALSE:
        log("host build caches: TauCeti artifact caching explicitly disabled by LAKE_ARTIFACT_CACHE")
        return
    if not TAUCETI_CACHE_SERVICE:
        return
    from . import build_cache_wait

    base = ["lake", "cache", "get", "--service", TAUCETI_CACHE_SERVICE, "--repo", TAUCETI]
    result = fetch("TauCeti", [*base, f"--max-revs={max_revs}"])
    if result == "workspace-error":
        return
    waits = env.get(build_cache_wait.ENABLE) == "1"
    # Before the main fetch adds its own map: which revision this fetch actually installed.
    installed = (
        build_cache_wait.installed_revision(cwd, env.get("LAKE_CACHE_DIR"), max_revs)
        if waits and result == "ready"
        else None
    )
    main_hit = None

    def git(*args: str) -> str:
        p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
        return p.stdout.strip() if p.returncode == 0 else ""

    base_ref = "origin/" + os.environ.get("TAUCETI_BASE_BRANCH", "main")
    main = git("rev-parse", "--verify", base_ref)
    head = git("rev-parse", "HEAD")
    if main and main != head:
        # An explicit toolchain fetch also primes the store for a rebase that changes Lean versions.
        toolchain = git("show", base_ref + ":lean-toolchain")
        revisions = git("rev-list", *([] if max_revs == "0" else [f"--max-count={max_revs}"]), base_ref)
        for revision in revisions.splitlines():
            status = fetch(
                "TauCeti main", [*base, "--rev", revision, *(["--toolchain", toolchain] if toolchain else [])]
            )
            if status != "miss":
                if status == "workspace-error":
                    return
                main_hit = revision
                break
        else:
            origin = git("config", "--get", "remote.origin.url")
            unavailable(
                "TauCeti main cache has no published outputs in the requested history"
                + (
                    ""
                    if _same_repository(origin, checkout_url())
                    else f" (checkout origin is {origin}, not {checkout_url()})"
                )
            )
    elif result == "miss":
        unavailable("TauCeti main cache has no published outputs in the requested history")
    if waits:
        build_cache_wait.check(cwd, env, head=head, main=main, installed=installed, main_hit=main_hit)
    if result == "miss":
        env["TAUCETI_PR_CACHE_MISS"] = "1"
        log("warning: PR history is uncached; current main artifacts are ready for the rebase")
    # The agent's `lake` (scripts/lake-guard.py) answers its own `lake cache get` as done from here
    # on. Run with this round's private LAKE_CACHE_DIR, that fetch would rewrite every mapping the
    # preparation expanded back to an archive, and Lake would unpack a private copy of each module.
    env[PR_CACHE_INSTALLED] = "1"
    env[PR_CACHE_PREPARED] = " ".join(dict.fromkeys(commit for commit in (head, main) if commit))


def bubble_cmd() -> list[str]:
    """Resolve the Bubble CLI. The uvx fallback is suitable for dry-run capability probes only;
    real sandbox rounds require an installed executable because Bubble owns host-global services."""
    import shutil

    override = os.environ.get("TAUCETI_BUBBLE")
    if override:
        return shlex_split(override)
    if shutil.which("bubble"):
        return ["bubble"]
    return ["uvx", "--from", BUBBLE_REPO, "bubble"]


@functools.lru_cache(maxsize=1)
def _bubble_open_help() -> str:
    """The resolved Bubble's `open --help`, fetched once for all capability probes."""
    try:
        p = subprocess.run([*bubble_cmd(), "open", "--help"], capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.SubprocessError):
        return ""
    return (p.stdout or "") + (p.stderr or "")


def bubble_supports_allow_push() -> bool:
    """Does the resolved Bubble support repo-scoped fork pushes?"""
    return "--allow-push" in _bubble_open_help()


def bubble_supports_github_account() -> bool:
    """Account selection must reach the shared proxy, not just the Bubble CLI process."""
    return re.search(r"(?<![\w-])--github-account(?=[\s=,]|$)", _bubble_open_help()) is not None


AGY_BUBBLE_DOMAINS = (
    "daily-cloudcode-pa.googleapis.com",
    "cloudcode-pa.googleapis.com",
    "jetski-webchannel.googleapis.com",
)
_AGY_BUBBLE_MIN_TOKEN_TTL_S = 2700
# Login metadata only. Never add jetbox_summaries_proto.pb (the operator's conversation-summary
# store) or conversations/: they hold personal session history, not login state.
_AGY_STAGE_META_FILES = ("installation_id", "jetski_state.pbtxt")


def bubble_supports_allow_domain() -> bool:
    """Does the resolved Bubble support per-launch egress domain allowlisting?"""
    return re.search(r"(?<![\w-])--allow-domain(?=[\s=,]|$)", _bubble_open_help()) is not None


def bubble_supports_lake_cache_service() -> bool:
    """Does the resolved Bubble support its host-global, download-only Lake cache proxy?"""
    import re

    return re.search(r"(?<![\w-])--lake-cache-service(?=[\s=,]|$)", _bubble_open_help()) is not None


@functools.lru_cache(maxsize=1)
def tauceti_cache_unreachable_reason() -> str | None:
    """``None`` if TauCeti's public artifact cache serves anonymous reads, else why it does not.

    Probes the revision endpoint rather than trusting the URL. A healthy bucket answers 404 for a
    path that holds no object -- including its own root -- so ANY 404 here means the host is serving
    us. What we are looking for is 401/403, which is what R2 returns for a bucket whose public access
    is switched off: the host then rejects every path identically and no revision can ever be found.

    That is not hypothetical. The worker pointed at the bucket's `pub-<id>.r2.dev` development URL
    after it had been disabled, so `lake cache get` failed on every round and the non-fatal fallback
    quietly rebuilt TauCeti from source each time. A dead endpoint must stop a round in preflight,
    where it is one loud line, not 30 minutes into a build the cache existed to avoid.
    """
    import urllib.error

    from . import cache_http

    if not TAUCETI_CACHE_REVISION_URL:
        return None
    url = f"{TAUCETI_CACHE_REVISION_URL}/"
    try:
        # cache_http identifies the client: the CDN answers urllib's default User-Agent 403, which
        # this probe would report as "bucket not publicly readable" and stop every round.
        with cache_http.urlopen(url, timeout=30):
            return None
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return f"{url} answered {e.code} {e.reason}; the cache is not publicly readable"
        return None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        # Unreachable for a reason that is not an auth wall (DNS, TLS, offline). Do not block the
        # round on it: the round's own `lake cache get` retries, and a transient network fault must
        # not be indistinguishable from a misconfigured bucket.
        log(f"could not probe TauCeti's artifact cache ({e}); continuing")
        return None


def _host_home() -> Path:
    """The login user's real home, unaffected by per-worker ``$HOME`` isolation."""
    try:
        import pwd

        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError, OSError):
        return Path(os.path.expanduser("~"))


def bubble_cmd_is_disposable(cmd: list[str] | None = None) -> bool:
    """Whether Bubble would run from uv's disposable one-shot tool cache."""
    cmd = cmd or bubble_cmd()
    names = [Path(arg).name for arg in cmd]
    return bool(names) and (names[0] == "uvx" or names[:3] == ["uv", "tool", "run"])


def _bubble_version(cmd: list[str]) -> str:
    """Return the installed Bubble package version, or ``""`` when it cannot be read."""
    import re

    try:
        result = subprocess.run([*cmd, "--version"], capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return ""
    match = re.search(r"\bversion\s+([^\s,]+)", (result.stdout or result.stderr or ""))
    return match.group(1) if result.returncode == 0 and match else ""


def installed_bubble_version() -> str:
    """Return the version of the exact stable Bubble command this worker would execute."""
    return _bubble_version(bubble_cmd())


def bubble_version_meets_minimum(version: str, minimum: str = BUBBLE_MIN_VERSION) -> bool:
    """Compare stable three-component Bubble versions without adding a packaging dependency."""
    import re

    pattern = r"(\d+)\.(\d+)\.(\d+)(?:\+[0-9A-Za-z.-]+)?"
    found = re.fullmatch(pattern, version)
    required = re.fullmatch(pattern, minimum)
    if found is None or required is None:
        return False
    return tuple(map(int, found.groups()[:3])) >= tuple(map(int, required.groups()[:3]))


def _bubble_proxy_endpoint_healthy(*, newer_than: int | None = None, expected_version: str | None = None) -> bool:
    """Whether Bubble's host-global endpoint describes a live compatible daemon.

    Validate pid liveness, the fork-push capability, and (when known) the installed
    Bubble version. The version check restarts the daemon once after upgrades so
    fixes inside the proxy process take effect even when its protocol is unchanged.
    """
    import json

    endpoint_file = _host_home() / ".bubble" / "auth-proxy.endpoint"
    try:
        if newer_than is not None and endpoint_file.stat().st_mtime_ns <= newer_than:
            return False
        endpoint = json.loads(endpoint_file.read_text())
        tcp = endpoint["tcp"]
        host, port = tcp["host"], tcp["port"]
        capabilities = endpoint.get("capabilities")
        if not isinstance(capabilities, list) or "allow-push" not in capabilities:
            return False
        if os.environ.get("TAUCETI_GITHUB_ACCOUNT") and "github-account" not in capabilities:
            return False
        if expected_version is not None and endpoint.get("bubble_version") != expected_version:
            return False
        pid = endpoint.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
            return False
        if not isinstance(host, str) or not host or not isinstance(port, int) or isinstance(port, bool):
            return False
        os.kill(pid, 0)
        return True
    except (KeyError, TypeError, ValueError, OSError, json.JSONDecodeError):
        return False


def _wait_bubble_proxy_endpoint_healthy(
    *, newer_than: int | None = None, expected_version: str | None = None, timeout: float = 30
) -> bool:
    """Wait for a freshly started daemon to publish and bind its endpoint."""
    import time

    deadline = time.monotonic() + timeout
    while True:
        if _bubble_proxy_endpoint_healthy(newer_than=newer_than, expected_version=expected_version):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)


def _bubble_proxy_endpoint_mtime() -> int | None:
    try:
        return (_host_home() / ".bubble" / "auth-proxy.endpoint").stat().st_mtime_ns
    except OSError:
        return None


def _auth_proxy_lock_path() -> Path:
    import tempfile

    return Path(tempfile.gettempdir()) / f"tauceti-worker-auth-proxy-{os.getuid()}.lock"


def ensure_fork_proxy_current() -> None:
    """Keep bubble's git auth-proxy daemon in step with the installed `bubble` CLI; Die if it can't be.

    The proxy that enforces `--allow-push` runs as a long-lived launchd/systemd daemon. Upgrading the
    `bubble` CLI does NOT restart it, so a daemon started before kim-em/bubble#320 keeps rejecting fork
    pushes with `403 Repository mismatch` even though `bubble open --help` (and so bubble_supports_allow_push)
    advertises the flag — the fork round then silently falls back to canonical (a wrong-target PR for an
    account with canonical write) or fails outright (a read-only contributor). The CLI capability probe
    can't catch this: it inspects the binary, not the running daemon.

    A healthy endpoint explicitly advertises fork-push support, so unrelated Bubble upgrades do not churn
    the shared daemon. Missing, dead, or pre-capability endpoints are refreshed through Bubble's own
    `gh proxy start`. The refresh is serialized under a host-global file lock so concurrent TauCeti workers
    do not race; Bubble separately serializes all service installers. Fail-CLOSED throughout: if the refresh
    cannot publish a fresh endpoint we Die rather than burn a long round that cannot authenticate. Call this
    for fork authoring or an explicitly selected GitHub account, including selected-account reviews."""
    import fcntl

    # The lock lives in the always-writable temp dir, per OS user, so acquiring it effectively never fails.
    lockpath = _auth_proxy_lock_path()
    lockf = None
    try:
        try:
            lockf = open(lockpath, "w")
            fcntl.flock(lockf, fcntl.LOCK_EX)
        except OSError:
            lockf = None  # extraordinary (temp dir unwritable) — fall through and refresh anyway
        cmd = bubble_cmd()
        if bubble_cmd_is_disposable(cmd):
            if _bubble_proxy_endpoint_healthy():
                return
            raise Die(
                "preflight: fork authoring and GitHub account selection need Bubble installed at a stable path; the uvx fallback "
                "cannot safely own a host-global launchd/systemd daemon. Install dev-bubble or set "
                "$TAUCETI_BUBBLE to a stable Bubble executable, then re-run."
            )
        version = _bubble_version(cmd)
        if _bubble_proxy_endpoint_healthy(expected_version=version or None):
            return
        endpoint_mtime = _bubble_proxy_endpoint_mtime()
        try:
            subprocess.run([*cmd, "gh", "proxy", "start"], capture_output=True, text=True, timeout=120, check=True)
        except subprocess.CalledProcessError as e:
            detail = ends(e.stderr or e.stdout, 500)
            suffix = f"\n  Bubble said: {detail}" if detail else ""
            raise Die(
                "preflight: bubble's git auth-proxy daemon lacks required GitHub capabilities and could not be "
                f"refreshed: {e}{suffix}"
            ) from e
        except (OSError, subprocess.SubprocessError) as e:
            raise Die(
                "preflight: bubble's git auth-proxy daemon lacks required GitHub capabilities and could not be "
                f"refreshed: {e}\n"
                "  Restart it yourself with `bubble gh proxy start`, then re-run."
            ) from e
        if not _wait_bubble_proxy_endpoint_healthy(newer_than=endpoint_mtime, expected_version=version or None):
            raise Die(
                "preflight: `bubble gh proxy start` returned success but did not publish a reachable "
                "fresh auth-proxy endpoint with the required GitHub capabilities. Check ~/.bubble/auth-proxy.log and "
                "/tmp/bubble-auth-proxy.log, then re-run."
            )
        log("bubble auth-proxy: restarted daemon with the required GitHub capabilities")
    finally:
        if lockf is not None:
            try:
                fcntl.flock(lockf, fcntl.LOCK_UN)
            finally:
                lockf.close()


def shlex_split(s: str) -> list[str]:
    import shlex

    return shlex.split(s)


def bubble_name(cfg: Config) -> str:
    return f"tauceti-worker-{cfg.wid}"


def bubble_home(cfg: Config) -> Path:
    env = os.environ.get("TAUCETI_BUBBLE_HOME")
    return Path(env) if env else (cfg.data_home / ".cache" / "tauceti-worker" / cfg.wid / "bubble")


def ensure_bubble_home(cfg: Config) -> dict:
    """Fail-closed hardening of the private Bubble home.

    Both shared Lean caches must be writable only through a per-round overlay. A persistent writable
    cache would let one untrusted agent poison artifacts restored by later rounds, so verify the actual
    config rather than trusting the legacy `.worker-init` sentinel.
    """
    import tomllib

    home = bubble_home(cfg)
    env = {**os.environ, "BUBBLE_HOME": str(home)}
    # Host cache paths mean nothing inside the container, and Bubble supplies the in-container Lake and
    # Mathlib cache configuration itself (through its own download-only proxy and a per-round overlay,
    # below). Drop the host redirects so they cannot reach the container if Bubble ever forwards them.
    for var in ("ELAN_HOME", "MATHLIB_CACHE_DIR", "LAKE_CACHE_DIR"):
        env.pop(var, None)
    home.mkdir(parents=True, exist_ok=True)

    def overlay_configured() -> bool:
        try:
            with open(home / "config.toml", "rb") as f:
                return tomllib.load(f).get("security", {}).get("shared_cache") == "overlay"
        except (OSError, tomllib.TOMLDecodeError):
            return False

    if not overlay_configured():
        try:
            p = subprocess.run(
                [*bubble_cmd(), "security", "set", "shared-cache", "overlay"],
                env=env,
                capture_output=True,
                text=True,
                timeout=180,
            )
        except (OSError, subprocess.SubprocessError) as e:
            raise Die(f"could not configure Bubble's shared-cache overlay; refusing unsafe cache mounts: {e}") from e
        if p.returncode != 0 or not overlay_configured():
            detail = ends(p.stderr or p.stdout or "Bubble did not persist security.shared-cache=overlay", 300)
            raise Die(
                "could not configure Bubble's shared-cache overlay; refusing to expose persistent "
                f"writable Lean caches to the agent. Bubble said: {detail}"
            )
    return env


def claude_review_file_flags(reviewers: str) -> list[str]:
    """Require a compatible private-file reviewer only for separate-usage Claude subscriptions."""
    if (
        claude_usage_credentials() is not None
        and _uses_claude_credentials(reviewers)
        and os.environ.get("TAUCETI_CLAUDE_BILLING") != "api"
    ):
        return ["--auth", "subscription", "--require-claude-config-file"]
    return []


def _uses_claude_credentials(work_model: str) -> bool:
    """Keep Bubble's Claude credential flag and macOS private-seed decision on one predicate."""
    models = {m.strip() for m in work_model.split(",")}
    known_non_claude = {"codex", "agy", "kiro", "grok", *OPENROUTER_MODELS}
    return bool(models & {"claude", "sonnet"}) or not models <= known_non_claude


def _copy_kiro_auth_db(src: Path, dst: Path) -> None:
    """Take a consistent snapshot of Kiro's live SQLite credential store."""
    try:
        snapshot_kiro_auth_db(src, dst)
    except UsageError as e:
        raise Die(str(e)) from e


def _uses_kiro_credentials(models: str) -> bool:
    return "kiro" in {model.strip() for model in models.split(",")}


def _stage_kiro_credentials(cfg: Config, rounddir: Path) -> None:
    """Stage exactly one Kiro auth mechanism for a read-only Bubble mount."""
    key = (os.environ.get("KIRO_API_KEY") or "").strip()
    keyf = rounddir / "kiro.key"
    keyf.write_text(key)
    os.chmod(keyf, 0o600)
    if key:
        return
    src = kiro_data_dir(cfg.home) / "data.sqlite3"
    if _safe_exists(src):
        _copy_kiro_auth_db(src, rounddir / "kiro-auth.sqlite3")


def _uses_agy_credentials(models: str) -> bool:
    return "agy" in {model.strip() for model in models.split(",")}


def _agy_source_auth_dir(cfg: Config) -> Path:
    configured = (os.environ.get("TAUCETI_AGY_HOME") or "").strip()
    return (Path(configured) if configured else cfg.home) / ".gemini" / "antigravity-cli"


def _parse_agy_token_json(raw: str) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return text if isinstance(parsed, dict) and parsed else None


_GO_KEYRING_B64_PREFIX = "go-keyring-base64:"
_GO_KEYRING_HEX_PREFIX = "go-keyring-encoded:"  # older go-keyring releases wrote hex


def _decode_agy_keyring_value(raw: str) -> str:
    """Decode Antigravity's OS keyring payload, including go-keyring's macOS wrappers."""
    text = (raw or "").strip()
    try:
        if text.startswith(_GO_KEYRING_B64_PREFIX):
            return base64.b64decode(text[len(_GO_KEYRING_B64_PREFIX) :].strip(), validate=True).decode("utf-8")
        if text.startswith(_GO_KEYRING_HEX_PREFIX):
            return bytes.fromhex(text[len(_GO_KEYRING_HEX_PREFIX) :].strip()).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return ""
    return text


# `agy` keeps its OAuth token in the OS keyring under service "gemini". A legacy Google sign-in uses
# username "antigravity"; the unified sign-in of agy 1.6 (Google, Workspace or GCP) uses
# "antigravity-unified" and marks itself with ~/.gemini/antigravity-unified-session.
_AGY_KEYRING_USERS = ("antigravity", "antigravity-unified")
_AGY_UNIFIED_SESSION_FLAG = "antigravity-unified-session"


def _agy_keyring_users(gemini_dir: Path | None = None) -> tuple[str, ...]:
    """Keyring usernames to try, the one the source login currently uses first."""
    if gemini_dir is not None and _safe_exists(gemini_dir / _AGY_UNIFIED_SESSION_FLAG):
        return tuple(reversed(_AGY_KEYRING_USERS))
    return _AGY_KEYRING_USERS


def _agy_keyring_lookup(gemini_dir: Path | None = None) -> tuple[str, str] | None:
    """Return (username, OAuth JSON) of Antigravity's OS keyring entry when available.

    `gemini_dir` is the source login's ~/.gemini; its unified-session flag decides which
    username is tried first, so a stale entry from an earlier sign-in does not win while the
    current one is readable. A missing keyring tool ends the lookup; a timeout or an unusable
    entry moves on to the other username."""
    if sys.platform.startswith("linux"):
        env = dict(os.environ)
        if not env.get("DBUS_SESSION_BUS_ADDRESS"):
            bus = Path(f"/run/user/{os.getuid()}/bus")
            if bus.exists():
                env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"

        def command(user: str) -> list[str]:
            return ["secret-tool", "lookup", "service", "gemini", "username", user]
    elif sys.platform == "darwin":
        env = None

        def command(user: str) -> list[str]:
            return ["security", "find-generic-password", "-s", "gemini", "-a", user, "-w"]
    else:
        return None
    for user in _agy_keyring_users(gemini_dir):
        try:
            proc = subprocess.run(command(user), env=env, capture_output=True, text=True, timeout=10)
        except OSError:
            return None
        except subprocess.SubprocessError:
            continue
        if proc.returncode != 0:
            continue
        token = _parse_agy_token_json(_decode_agy_keyring_value(proc.stdout))
        if token is not None:
            return user, token
    return None


def _agy_keyring_token(gemini_dir: Path | None = None) -> str | None:
    """Read only Antigravity's OAuth token entry from the OS keyring when available."""
    found = _agy_keyring_lookup(gemini_dir)
    return found[1] if found is not None else None


def _read_agy_oauth_token(cfg: Config) -> str | None:
    """Resolve Antigravity's OAuth JSON token file-first, falling back to OS keyring snapshot."""
    auth_dir = _agy_source_auth_dir(cfg)
    token_file = auth_dir / "antigravity-oauth-token"
    try:
        if token_file.is_file():
            parsed = _parse_agy_token_json(token_file.read_text(encoding="utf-8", errors="replace"))
            if parsed is not None:
                return parsed
    except OSError:
        pass
    return _agy_keyring_token(auth_dir.parent)


def _agy_token_remaining_seconds(raw: str) -> float | None:
    """Return seconds remaining until the snapshotted Antigravity access token expires."""
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    token = parsed.get("token") if isinstance(parsed, dict) else None
    expiry = token.get("expiry") if isinstance(token, dict) else None
    if not isinstance(expiry, str) or not expiry.strip():
        return None
    normalized = re.sub(r"(\.\d{6})\d+", r"\1", expiry.strip())
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (dt - datetime.now(UTC)).total_seconds()


def _refresh_agy_oauth_token_for_bubble(raw: str, *, min_remaining_s: float = _AGY_BUBBLE_MIN_TOKEN_TTL_S) -> str:
    """Refresh an aging Antigravity OAuth snapshot on the host before staging into Bubble.

    Bubble resolves ``oauth2.googleapis.com`` once at container launch into static /32 iptables
    rules, so an in-container refresh near expiry can fail once Google DNS rotates. Refreshing in a
    DBus-isolated temp HOME before launch buys a fresh ~60m window without touching host state.
    """
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return raw
    tok = parsed.get("token") if isinstance(parsed, dict) else None
    refresh_tok = tok.get("refresh_token") if isinstance(tok, dict) else None
    if not isinstance(refresh_tok, str) or not refresh_tok:
        return raw

    remaining = _agy_token_remaining_seconds(raw)
    if remaining is not None and remaining >= min_remaining_s:
        return raw

    forced = json.loads(raw)
    forced["token"]["access_token"] = ""
    forced["token"]["expiry"] = "2020-01-01T00:00:00Z"

    raw_cmd = os.environ.get("TAUCETI_AGY_CMD")
    base = shlex_split(raw_cmd if raw_cmd is not None else AGY_CMD) or ["agy"]
    reason = ""
    try:
        with tempfile.TemporaryDirectory(prefix="tauceti-agy-refresh-") as td:
            td_path = Path(td)
            gem_dir = td_path / ".gemini"
            auth_dir = gem_dir / "antigravity-cli"
            gem_dir.mkdir(mode=0o700)
            os.chmod(gem_dir, 0o700)
            auth_dir.mkdir(mode=0o700)
            os.chmod(auth_dir, 0o700)
            tf = auth_dir / "antigravity-oauth-token"
            tf.write_text(json.dumps(forced), encoding="utf-8")
            os.chmod(tf, 0o600)
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": td,
                "LANG": os.environ.get("LANG", "C.UTF-8"),
                "CI": "1",
                "XDG_RUNTIME_DIR": td,
                "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent/dbus",
            }
            proc = subprocess.run(
                [*base, "models"],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode == 0 and tf.is_file():
                refreshed = _parse_agy_token_json(tf.read_text(encoding="utf-8", errors="replace"))
                if refreshed is not None:
                    new_remaining = _agy_token_remaining_seconds(refreshed)
                    if new_remaining is not None and (remaining is None or new_remaining > remaining):
                        return refreshed
                reason = "refreshed token missing or unrenewed"
            else:
                detail = ends(proc.stderr or proc.stdout, 200) or f"exit {proc.returncode}"
                reason = f"`agy models` failed ({detail})"
    except (OSError, subprocess.SubprocessError) as e:
        reason = str(e)

    if remaining is not None and remaining <= 0:
        raise Die(
            "Antigravity OAuth access token is expired and host refresh failed before Bubble launch; "
            "re-authenticate with `agy` and retry"
        )
    log(f"agy: host OAuth pre-refresh did not complete ({reason}); staging existing token")
    return raw


def _resolve_agy_bubble_binary() -> Path:
    """Locate the Linux ELF `agy` binary to mount read-only into Bubble."""
    override = (os.environ.get("TAUCETI_AGY_LINUX_BIN") or "").strip()
    if override:
        candidate = Path(override).expanduser()
        label = f"$TAUCETI_AGY_LINUX_BIN ({override})"
    else:
        raw_cmd = os.environ.get("TAUCETI_AGY_CMD")
        tok = (shlex_split(raw_cmd if raw_cmd is not None else AGY_CMD) or ["agy"])[0]
        resolved_cmd = shutil.which(tok)
        if not resolved_cmd:
            raise Die(
                f"Antigravity CLI executable {tok!r} was not found on PATH for --bubble "
                "(install `agy` or set $TAUCETI_AGY_LINUX_BIN to a Linux ELF `agy` binary)"
            )
        candidate = Path(resolved_cmd)
        label = str(candidate)
    try:
        resolved = candidate.resolve()
        if not resolved.is_file():
            raise Die(f"Antigravity binary for --bubble is not a regular file: {label}")
        with open(resolved, "rb") as f:
            magic = f.read(4)
    except OSError as e:
        raise Die(f"cannot read Antigravity binary for --bubble ({label}): {e}") from None
    if magic != b"\x7fELF":
        raise Die(
            f"Antigravity binary for --bubble must be a Linux ELF executable (got non-ELF header at {resolved}; "
            "set $TAUCETI_AGY_LINUX_BIN to a Linux x86_64/arm64 `agy` ELF binary on non-Linux hosts)"
        )
    return resolved


def _strip_agy_refresh_token(raw: str) -> str:
    """Remove any long-lived refresh_token from an Antigravity OAuth JSON payload."""
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return raw
    if isinstance(parsed, dict) and isinstance(parsed.get("token"), dict):
        tok = dict(parsed["token"])
        tok.pop("refresh_token", None)
        parsed = {**parsed, "token": tok}
        return json.dumps(parsed)
    return raw


def _write_staged_agy_home(cfg: Config, agy_home: Path, token_json: str) -> None:
    """Write staged Antigravity OAuth JSON and non-secret metadata files into `agy_home`."""
    agy_home.mkdir(mode=0o755, parents=True, exist_ok=True)
    os.chmod(agy_home, 0o755)
    tok_path = agy_home / "antigravity-oauth-token"
    tok_path.write_text(token_json, encoding="utf-8")
    os.chmod(tok_path, 0o644)
    src_dir = _agy_source_auth_dir(cfg)
    for name in _AGY_STAGE_META_FILES:
        src = src_dir / name
        try:
            if src.is_file():
                dst = agy_home / name
                shutil.copyfile(src, dst)
                os.chmod(dst, 0o644)
        except OSError:
            pass


def _stage_agy_creds_for_bubble(cfg: Config, *, strip_refresh: bool = True, raw_token: str | None = None) -> Path:
    """Stage Antigravity's OAuth token (without refresh_token) and state in a mode-0700 host parent."""
    cfg.state.mkdir(parents=True, exist_ok=True)
    for stale in cfg.state.glob("bubble-agy-seed-*"):
        shutil.rmtree(stale, ignore_errors=True)
    if raw_token is None:
        token = _read_agy_oauth_token(cfg)
        if token is None:
            raise Die(
                "Antigravity (--agent agy) with --bubble requires an OAuth credential "
                "(sign in with `agy` on the host keyring, or provide "
                "$TAUCETI_AGY_HOME/.gemini/antigravity-cli/antigravity-oauth-token)"
            )
        token = _refresh_agy_oauth_token_for_bubble(token)
    else:
        token = raw_token
    if strip_refresh:
        token = _strip_agy_refresh_token(token)
    seed_root = Path(tempfile.mkdtemp(prefix="bubble-agy-seed-", dir=cfg.state))
    os.chmod(seed_root, 0o700)
    _write_staged_agy_home(cfg, seed_root / "agy-home", token)
    return seed_root


def agent_cred_flags(work_model: str) -> list[str]:
    """Bubble flags seeding ONLY the work model's credential; all config and other models' creds stay out."""
    if work_model == "codex":
        return ["--codex-credentials", "--no-codex-config", "--no-claude-credentials", "--no-claude-config"]
    if _uses_claude_credentials(work_model):
        return ["--claude-credentials", "--no-claude-config", "--no-codex-credentials", "--no-codex-config"]
    return ["--no-claude-credentials", "--no-claude-config", "--no-codex-credentials", "--no-codex-config"]


def _agy_oauth_proxy_setup_shell() -> str:
    """Shell snippet starting the in-container OAuth proxy/mailbox bridge and CA bundle."""
    return (
        '_agy_ca_src=""; _agy_pf=""; _agy_leaf_ca=""; '
        "if [ -S /opt/agy-oauth-proxy/p.sock ] && [ -f /opt/round/agy_oauth_proxy.py ]; then "
        '_agy_pf="$(mktemp /tmp/tauceti-agy-proxy.XXXXXX)"; '
        'python3 /opt/round/agy_oauth_proxy.py forward /opt/agy-oauth-proxy/p.sock "$_agy_pf" '
        ">/dev/null 2>&1 & "
        '_agy_ca_src="/opt/agy-oauth-proxy/ca.pem"; '
        "elif [ -d /opt/agy-oauth-proxy/inbox ] && [ -d /opt/agy-oauth-proxy/outbox ] "
        "&& [ -f /opt/round/agy_oauth_proxy.py ]; then "
        '_agy_pf="$(mktemp /tmp/tauceti-agy-proxy.XXXXXX)"; '
        '_agy_leaf_ca="$(mktemp /tmp/tauceti-agy-leaf-ca.XXXXXX)"; '
        "python3 /opt/round/agy_oauth_proxy.py mailbox-bridge "
        '/opt/agy-oauth-proxy/inbox /opt/agy-oauth-proxy/outbox "$_agy_pf" "$_agy_leaf_ca" '
        ">/dev/null 2>&1 & "
        '_agy_ca_src="$_agy_leaf_ca"; '
        "fi; "
        'if [ -n "$_agy_pf" ]; then '
        '_i=0; while [ ! -s "$_agy_pf" ] && [ "$_i" -lt 100 ]; do '
        "sleep 0.05; _i=$((_i+1)); done; "
        'if [ -s "$_agy_pf" ]; then export TAUCETI_AGY_OAUTH_PROXY="$(cat "$_agy_pf")"; fi; '
        'rm -f "$_agy_pf"; '
        'if [ -n "$_agy_ca_src" ] && [ -s "$_agy_ca_src" ]; then '
        '_agy_ca="$(mktemp /tmp/tauceti-agy-ca.XXXXXX)"; '
        '{ if [ -r /etc/ssl/certs/ca-certificates.crt ]; then cat /etc/ssl/certs/ca-certificates.crt; printf "\\n"; fi; '
        'cat "$_agy_ca_src"; } > "$_agy_ca"; '
        'chmod 600 "$_agy_ca"; '
        'export TAUCETI_AGY_OAUTH_CA_FILE="$_agy_ca"; '
        "fi; "
        'if [ -n "$_agy_leaf_ca" ]; then rm -f "$_agy_leaf_ca"; fi; '
        "fi"
    )


def _codex_model() -> str:
    """Compatibility helper for callers that only need the resolved Codex model."""
    return resolve_authoring_profile("codex").model


def agent_inner_cmd(profile: AuthoringProfile | str) -> str:
    """The command bubble runs INSIDE the container (bash -lc); a frozen contract, kept byte-for-byte
    stable: the prompt is read from the read-only /opt/round mount; *_API_KEY emptied to force
    subscription auth."""
    import shlex

    profile = _authoring_profile(profile)
    if profile.provider == "codex":
        effort_config = f'model_reasoning_effort="{profile.effort}"'
        effort = f" -c {shlex.quote(effort_config)}" if profile.effort else ""
        summary = shlex.quote('model_reasoning_summary="detailed"')
        raw_reasoning = shlex.quote("show_raw_agent_reasoning=false")
        return (
            f"env OPENAI_API_KEY= ANTHROPIC_API_KEY= codex exec --json --model "
            f"{shlex.quote(profile.model)}{effort} -c {summary} -c {raw_reasoning} "
            f"-c background_terminal_max_timeout={_codex_terminal_wait_ms()} "
            '--sandbox danger-full-access --skip-git-repo-check "$(cat /opt/round/prompt.txt)"'
        )
    if profile.provider == "agy":
        effort = f" --effort {shlex.quote(profile.effort)}" if profile.effort else ""
        py_emit = (
            "import json, pathlib; "
            'print(json.dumps({"event": "user", "message": {"role": "user", '
            '"content": pathlib.Path("/opt/round/prompt.txt").read_text(encoding="utf-8")}}))'
        )
        scrub_hooks = json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "run_command",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "python3 /opt/round/agy_oauth_proxy.py scrub-hook",
                                    "timeout": 10,
                                }
                            ],
                        }
                    ]
                }
            }
        )
        setup = (
            "set -eu; "
            "export HOME=/tmp/tauceti-agy-home; "
            'mkdir -p "$HOME/.gemini/antigravity-cli" "$HOME/.gemini/config"; '
            'chmod 700 "$HOME" "$HOME/.gemini" "$HOME/.gemini/antigravity-cli" "$HOME/.gemini/config"; '
            "test -s /opt/agy-home/antigravity-oauth-token || "
            "{ echo 'Antigravity OAuth token missing in /opt/agy-home' >&2; exit 2; }; "
            'cp /opt/agy-home/* "$HOME/.gemini/antigravity-cli/"; '
            'chmod 600 "$HOME/.gemini/antigravity-cli/"*; '
            f"{_agy_oauth_proxy_setup_shell()}; "
            'if [ -n "${TAUCETI_AGY_OAUTH_PROXY:-}" ]; then '
            f'export HTTPS_PROXY="$TAUCETI_AGY_OAUTH_PROXY" NO_PROXY={shlex.quote(AGY_OAUTH_NO_PROXY)}; '
            'if [ -n "${TAUCETI_AGY_OAUTH_CA_FILE:-}" ]; then export SSL_CERT_FILE="$TAUCETI_AGY_OAUTH_CA_FILE"; fi; '
            f"printf '%s\\n' {shlex.quote(scrub_hooks)} > \"$HOME/.gemini/config/hooks.json\"; "
            'chmod 600 "$HOME/.gemini/config/hooks.json"; '
            "fi; "
            'export PATH="/opt/agy-bin:$PATH"; '
            f"python3 -c {shlex.quote(py_emit)} | "
            f"exec agy --input-format stream-json --output-format stream-json --model {shlex.quote(profile.model)}"
            f"{effort} --dangerously-skip-permissions"
        )
        return (
            "env ANTHROPIC_API_KEY= OPENAI_API_KEY= OPENROUTER_API_KEY= OPENROUTER_MANAGEMENT_KEY= GEMINI_API_KEY= sh -c "
            + shlex.quote(setup)
        )
    if profile.provider in OPENROUTER_MODELS:
        return (
            'env ANTHROPIC_API_KEY= OPENAI_API_KEY= OPENROUTER_API_KEY="$(cat /opt/round/openrouter.key)" '
            f"pi --provider openrouter --model {shlex.quote(profile.model)} --print "
            '"$(cat /opt/round/prompt.txt)"'
        )
    if profile.provider == "kiro":
        effort = f" --effort {shlex.quote(profile.effort)}" if profile.effort else ""
        setup = (
            "set -eu; "
            "export KIRO_HOME=/tmp/tauceti-kiro-home XDG_DATA_HOME=/tmp/tauceti-kiro-data; "
            'mkdir -p "$KIRO_HOME" "$XDG_DATA_HOME/kiro-cli"; '
            "if [ -s /opt/round/kiro.key ]; then "
            'export KIRO_API_KEY="$(cat /opt/round/kiro.key)"; '
            "else unset KIRO_API_KEY; "
            "test -f /opt/round/kiro-auth.sqlite3 || "
            "{ echo 'Kiro is not logged in and KIRO_API_KEY is unset' >&2; exit 2; }; "
            'cp /opt/round/kiro-auth.sqlite3 "$XDG_DATA_HOME/kiro-cli/data.sqlite3"; fi; '
            f"exec kiro-cli chat --no-interactive --trust-all-tools --model {shlex.quote(profile.model)}"
            f'{effort} "$(cat /opt/round/prompt.txt)"'
        )
        return (
            "env ANTHROPIC_API_KEY= OPENAI_API_KEY= OPENROUTER_API_KEY= OPENROUTER_MANAGEMENT_KEY= sh -c "
            + shlex.quote(setup)
        )
    effort = f" --effort {shlex.quote(profile.effort)}" if profile.effort else ""
    return (
        'env ANTHROPIC_API_KEY= OPENAI_API_KEY= CLAUDECODE= claude -p "$(cat /opt/round/prompt.txt)" '
        f"--output-format stream-json --verbose --model {shlex.quote(profile.model)}{effort} "
        "--dangerously-skip-permissions"
    )


def bubble_work_cmd(inner: str, *, verify_helper=False) -> str:
    """Trusted bootstrap run before the work agent inside Bubble.

    Bubble's noninteractive `--command` mode deliberately does not run a hook-generated build, so do
    both cache fetches explicitly: Mathlib's `lake exe cache`, then Lake's built-in cache for TauCeti's
    own outputs. Bubble's login shell supplies `MATHLIB_CACHE_GET_URL` and the generated user-level Lake
    cache config for the host-global proxy. Keep a Lake-cache miss and the preliminary build non-fatal:
    fix/fix-ci/bump/rebase rounds often start from a red tree, and repairing it is the agent's job. A
    Mathlib-cache failure is fatal because compiling Mathlib would consume the round.

    A Lake-cache miss stays non-fatal but no longer stays quiet, and the two reasons for one are now
    told apart. "No outputs for this revision" is ordinary: it is every round on a commit main has not
    built yet, and there is nothing to do but build them. Any OTHER failure means the cache did not
    answer, which is infrastructure being broken rather than cold, and it used to look identical in the
    log to the ordinary case. It printed one `warning: TauCeti Lake cache miss` line and rebuilt the
    library from source, every round, for as long as the endpoint stayed down.
    """
    preliminary = (
        '"$TAUCETI_VERIFY_PYTHON" "/opt/round/tauceti-verify" --stage build' if verify_helper else "lake build"
    )
    if not TAUCETI_CACHE_SERVICE:
        return f"set -e; lake exe cache get || lake exe cache get; {preliminary} || true; exec {inner}"
    fetch = f"lake cache get --service {TAUCETI_CACHE_SERVICE} --repo {TAUCETI}"
    return (
        "set -e; "
        "lake exe cache get || lake exe cache get; "
        'tc_log="$(mktemp)"; tc_hit=0; tc_cold=0; '
        # Two attempts, because a dropped connection is worth one retry, but stop immediately when
        # Lake reports the revision simply is not cached: retrying cannot change that answer.
        "for _ in 1 2; do "
        f'if {fetch} >"$tc_log" 2>&1; then tc_hit=1; break; fi; '
        "if grep -q 'no outputs found' \"$tc_log\"; then tc_cold=1; break; fi; "
        "sleep 2; "
        "done; "
        'if [ "$tc_hit" != 1 ]; then '
        'if [ "$tc_cold" = 1 ]; then '
        "echo 'warning: TauCeti Lake cache holds no outputs for this revision; building them' >&2; "
        "else "
        "echo 'error: TauCeti Lake cache did not answer (not a missing revision); building TauCeti "
        "from scratch. The cache endpoint is probably broken -- this should not happen.' >&2; "
        "sed 's/^/  cache: /' \"$tc_log\" >&2; "
        "fi; "
        "fi; "
        'rm -f "$tc_log"; '
        f"if ! {preliminary}; then "
        "echo 'warning: pre-agent lake build failed or timed out; the agent starts from a red tree' >&2; "
        "fi; "
        f"exec {inner}"
    )


def _bubble_pop(cfg: Config, env: dict) -> bool:
    return subprocess.run([*bubble_cmd(), "pop", bubble_name(cfg), "-f"], env=env, capture_output=True).returncode == 0


def _stage_claude_creds_for_bubble(cfg: Config) -> Path | None:
    """Return a private Claude config dir for one macOS Bubble launch, or ``None`` off macOS.

    Bubble seeds the in-container Claude from ``<CLAUDE_CONFIG_DIR>/.credentials.json`` but cannot read
    the macOS Keychain. The Keychain is authoritative and may hold tokens rotated since the prior round,
    so read it interactively and write the current blob into a mode-0700 temporary directory owned by the
    worker. ``run_in_bubble`` exposes that directory only through the Bubble subprocess environment and
    removes it after the container exits. In particular, never create or overwrite the operator's
    configured credential file: a persistent Keychain snapshot can later shadow the live Keychain in a
    host review process. If the Keychain is unavailable, copy an existing configured credential file into
    the private directory as the same fallback the old in-place handoff provided.

    With a usage login (claude_usage_credentials) the configured file is the agents' credential and is
    staged without a Keychain password read or unlock.

    The caller owns and must remove the returned directory."""
    if sys.platform != "darwin":
        return None  # Linux/Windows: the configured file is the store; Bubble reads it directly
    cfg.state.mkdir(parents=True, exist_ok=True)
    # A SIGKILL bypasses both finally and RoundContext's signal/atexit cleanup. Bound the lifetime and
    # number of those orphaned snapshots by removing them before the next staging attempt.
    for stale in cfg.state.glob("bubble-claude-seed-*"):
        shutil.rmtree(stale, ignore_errors=True)

    source = claude_dir(cfg.home) / ".credentials.json"
    if claude_usage_credentials() is not None:
        from .quota import claude_file_credential_problem

        if problem := claude_file_credential_problem(source, renewable=False):
            raise Die(problem)
        # The configured file is the agents' credential here; the Keychain item for the default config
        # directory is at most the operator's own sign-in.
        blob = _read_json_file(source)
        oauth = blob.get("claudeAiOauth") if isinstance(blob, dict) else None
        if not isinstance(oauth, dict) or not oauth.get("accessToken"):
            raise Die(f"no Claude agent credentials to seed the bubble from {source}")
        # This private copy cannot persist a renewal to the canonical source.
        blob = {"claudeAiOauth": {key: value for key, value in oauth.items() if key != "refreshToken"}}
    else:
        blob = _claude_keychain_creds_interactive()
    if not (blob or {}).get("claudeAiOauth"):
        blob = _read_json_file(source)
        if (blob or {}).get("claudeAiOauth"):
            expires = blob["claudeAiOauth"].get("expiresAt")
            expired = (
                isinstance(expires, (int, float)) and not isinstance(expires, bool) and expires <= time.time() * 1000
            )
            suffix = " (access token is already expired)" if expired else ""
            log(f"claude creds: Keychain unavailable; seeding Bubble from file snapshot {source}{suffix}")
    if not (blob or {}).get("claudeAiOauth"):
        raise Die(
            "no Claude credentials to seed the bubble: none in "
            f'{source} and could not read the "Claude Code-credentials" login Keychain item. Unlock '
            "the Keychain and retry, or drop --bubble (the host claude reads the Keychain itself)."
        )

    seed_dir = Path(tempfile.mkdtemp(prefix="bubble-claude-seed-", dir=cfg.state))
    try:
        _write_json_atomic(seed_dir / ".credentials.json", blob)
    except BaseException:
        shutil.rmtree(seed_dir, ignore_errors=True)
        raise
    return seed_dir


def resolved_mount(spec: str) -> str:
    """Resolve Linux host sources in Bubble's `--mount SRC:DST[:MODE]` syntax.

    A restricted Incus project opens a disk source beneath its allowed path and refuses one that
    crosses an absolute symlink, wherever the link points. `shared_repositories.attach` publishes
    the roadmap and review-engine checkouts as such links. Darwin spellings are
    preserved because the VM may share /tmp without sharing /private/tmp."""
    if not sys.platform.startswith("linux"):
        return spec
    parts = spec.split(":")
    if (
        len(parts) not in (2, 3)
        or not parts[0].startswith("/")
        or not parts[1].startswith("/")
        or (len(parts) == 3 and parts[2] not in ("ro", "rw"))
    ):
        return spec
    try:
        source = str(Path(parts[0]).resolve())
    except (OSError, RuntimeError) as error:
        raise Die(f"cannot resolve Bubble mount source {parts[0]}: {error}") from None
    return ":".join([source, *parts[1:]])


def run_in_bubble(
    w: Worker,
    target: str,
    prompt: str,
    opts: RoundOpts,
    mounts: list[str] | None = None,
    *,
    inner_cmd: str | None = None,
    cred_model: str | None = None,
    allow_push: str | None = None,
    cancel_event=None,
) -> int:
    """Open a fresh repo-scoped bubble for target, run a command inside it, pop it. By default runs the
    work agent (agent_inner_cmd) seeding the work model's credential; pass inner_cmd / cred_model to run
    something else in the same sandbox (e.g. the review engine — see review_in_bubble)."""
    import shlex

    cfg, wm = w.cfg, opts.work_model
    github_account = os.environ.get("TAUCETI_GITHUB_ACCOUNT")
    if github_account and not os.environ.get("TAUCETI_AGENT_ECHO"):
        if not bubble_supports_github_account():
            raise Die(
                "--github-account with --bubble requires account-aware Bubble; this install has no --github-account"
            )
        ensure_fork_proxy_current()
    # Review/probe commands bring their own model policy. Do not let an unrelated authoring override
    # (including a malformed effort value) prevent those isolated commands from running.
    profile = getattr(opts, "authoring_profile", None) or resolve_authoring_profile(wm) if inner_cmd is None else None
    cred_model = cred_model or wm
    # OpenRouter agents run in the bubble: the image ships `pi` and allows openrouter.ai egress
    # (kim-em/bubble#299), and the key is staged 0600 at /opt/round/openrouter.key below.
    # Bubble honors $CLAUDE_CONFIG_DIR for its own credential seeding (kim-em/bubble#317). On macOS we
    # replace it in this subprocess env with a private, transient Keychain handoff below; the process-wide
    # value and any operator-owned credential file remain untouched.
    env = ensure_bubble_home(cfg)
    helper_on = inner_cmd is None and os.environ.get("TAUCETI_VERIFY_HELPER", "0") == "1"
    rounddir = cfg.state / "bubble-round"

    shutil.rmtree(rounddir, ignore_errors=True)
    rounddir.mkdir(parents=True, exist_ok=True)
    (rounddir / "prompt.txt").write_text(prompt)
    # Stage the write wrappers (contract §1/§4): mounted read-only at /opt/round and put on PATH inside
    # the container, so the agent's ONLY push path is the branch-CAS git-safe-push.
    for f in ("git-safe-push", "gh-safe-pr-create", "claim.sh", "tauceti-lean", "roadmap-report-check"):
        shutil.copy(HERE / "scripts" / f, rounddir / f)
        os.chmod(rounddir / f, 0o755)
    shutil.copy(Path(__file__).with_name("roadmap_reports.py"), rounddir / "roadmap_reports.py")
    shutil.copy(HERE / "scripts/tauceti-lean", rounddir / "lean")
    (rounddir / "lean").chmod(0o755)
    (rounddir / "tauceti-tools").write_text('#!/bin/sh\nexec python3 -m tauceti_tools "$@"\n')
    (rounddir / "tauceti-tools").chmod(0o755)
    shutil.copy(
        HERE / "verification_resources.py"
        if (HERE / "verification_resources.py").exists()
        else HERE / "tauceti_worker/verification_resources.py",
        rounddir / "verification_resources.py",
    )
    # Cheap V0 diagnostics also need these; do not tie them to the helper canary opt-in.
    from tauceti_tools.templates import ASSETS

    for name, source in {
        "tauceti-local-axioms": "local_axioms.py",
        "tauceti-local-lint": "local_lint.py",
        "LocalAxioms.lean": "LocalAxioms.lean",
        "LocalLint.lean": "LocalLint.lean",
    }.items():
        shutil.copy(ASSETS / "scripts" / source, rounddir / name)
    shutil.copy(HERE / "scripts/tauceti-local-checks", rounddir / "tauceti-local-checks")
    # Container-produced executables must never enter the host's checker cache.
    local_axioms_cache = cfg.state / "bubble-local-axioms"
    local_axioms_cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    local_lint_cache = cfg.state / "bubble-local-lint"
    local_lint_cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    if helper_on:
        from .verification import cache_root

        package = rounddir / "tauceti_worker"
        shutil.copytree(
            Path(__file__).parent, package, ignore=shutil.ignore_patterns("__pycache__", "scripts", "prompts")
        )
        shutil.copytree(HERE / "scripts", package / "scripts")
        shutil.copytree(HERE / "prompts", package / "prompts")
        shutil.copy(HERE / "scripts" / "tauceti-verify", rounddir / "tauceti-verify")
        (rounddir / "tauceti-verify").chmod(0o755)
        verify_state = cfg.state / "verification-state"
        verify_state.mkdir(parents=True, exist_ok=True)
        host_cache = None
        with contextlib.suppress(OSError, ValueError):
            host_cache = cache_root()
    if wm in OPENROUTER_MODELS:  # OpenRouter key has no proxy — stage it 0600, mounted read-only
        keyf = rounddir / "openrouter.key"
        keyf.write_text(os.environ.get("OPENROUTER_API_KEY", ""))
        os.chmod(keyf, 0o600)
    if _uses_kiro_credentials(cred_model):
        # Prefer API-key authentication. Otherwise snapshot the browser login;
        # never expose the live SQLite store to the untrusted container.
        _stage_kiro_credentials(cfg, rounddir)
    uses_agy = _uses_agy_credentials(cred_model)
    echo_mode = bool(os.environ.get("TAUCETI_AGENT_ECHO"))
    agy_seed: Path | None = None
    agy_oauth_proxy: AgyOAuthProxy | AgyOAuthMailboxProxy | None = None
    domain_flags: list[str] = []

    _bubble_pop(cfg, env)  # clear any container a SIGKILLed prior round left behind

    mount_flags = [
        "--mount",
        f"{rounddir}:/opt/round:ro",
        "--mount",
        f"{local_axioms_cache}:/opt/local-axioms-cache:rw",
        "--mount",
        f"{local_lint_cache}:/opt/local-lint-cache:rw",
    ]
    if uses_agy:
        shutil.copy(Path(__file__).with_name("agy_oauth_proxy.py"), rounddir / "agy_oauth_proxy.py")
        domain_flags = [flag for d in AGY_BUBBLE_DOMAINS for flag in ("--allow-domain", d)]
        if echo_mode:
            raw_agy_cmd = os.environ.get("TAUCETI_AGY_CMD")
            agy_tok = (shlex_split(raw_agy_cmd if raw_agy_cmd is not None else AGY_CMD) or ["agy"])[0]
            agy_echo_bin = (
                (os.environ.get("TAUCETI_AGY_LINUX_BIN") or "").strip() or shutil.which(agy_tok) or "/usr/bin/agy"
            )
            mount_flags += [
                "--mount",
                f"{rounddir / 'agy-home'}:/opt/agy-home:ro",
                "--mount",
                f"{agy_echo_bin}:/opt/agy-bin/agy:ro",
            ]
        else:
            if not bubble_supports_allow_domain():
                raise Die(
                    "this bubble install has no `--allow-domain` required for `--agent agy`; "
                    "update Bubble or set $TAUCETI_BUBBLE to an updated executable"
                )
            agy_bin = _resolve_agy_bubble_binary()
            mirror_creds(cfg)
            cfg.state.mkdir(parents=True, exist_ok=True)
            for pattern in ("bubble-agy-seed-*", "agy-oauth-mb-*"):
                for stale in cfg.state.glob(pattern):
                    shutil.rmtree(stale, ignore_errors=True)
            token = _read_agy_oauth_token(cfg)
            if token is None:
                raise Die(
                    "Antigravity (--agent agy) with --bubble requires an OAuth credential "
                    "(sign in with `agy` on the host keyring, or provide "
                    "$TAUCETI_AGY_HOME/.gemini/antigravity-cli/antigravity-oauth-token)"
                )
            tok_meta = (json.loads(token).get("token") if isinstance(json.loads(token), dict) else {}) or {}
            has_rt = (
                isinstance(tok_meta, dict)
                and isinstance(tok_meta.get("refresh_token"), str)
                and bool(tok_meta["refresh_token"])
            )
            has_at = (
                isinstance(tok_meta, dict)
                and isinstance(tok_meta.get("access_token"), str)
                and bool(tok_meta["access_token"])
            )
            rem = _agy_token_remaining_seconds(token)
            if not has_rt and (not has_at or rem is None or rem <= 0):
                raise Die(
                    "Antigravity OAuth token is expired or lacks a refresh_token; re-authenticate with `agy` and retry"
                )
            agy_oauth_proxy = start_agy_oauth_proxy(oauth_token_json=token, base_dir=cfg.state)
            if agy_oauth_proxy is not None:
                if getattr(w, "rc", None) is not None:
                    w.rc.add_cleanup(agy_oauth_proxy.stop)
                # Hold real refresh_token + cached access_token solely in host RAM; stage only the
                # non-secret placeholder stub into rounddir / agy-home (zero secrets on disk).
                _write_staged_agy_home(cfg, rounddir / "agy-home", agy_oauth_proxy.stub_token_json)
                mount_flags += [flag for spec in agy_oauth_proxy.mount_specs() for flag in ("--mount", spec)]
                mount_flags += [
                    "--mount",
                    f"{rounddir / 'agy-home'}:/opt/agy-home:ro",
                ]
            else:
                agy_seed = _stage_agy_creds_for_bubble(
                    cfg, strip_refresh=True, raw_token=_refresh_agy_oauth_token_for_bubble(token)
                )
                if getattr(w, "rc", None) is not None:
                    w.rc.add_cleanup(lambda p=agy_seed: shutil.rmtree(p, ignore_errors=True))
                mount_flags += [
                    "--mount",
                    f"{agy_seed / 'agy-home'}:/opt/agy-home:ro",
                ]
            mount_flags += [
                "--mount",
                f"{agy_bin}:/opt/agy-bin/agy:ro",
            ]
    if helper_on:
        mount_flags += [
            "--mount",
            f"{verify_state}:/opt/verification-state:rw",
        ]
        if host_cache is not None:
            mount_flags += ["--mount", f"{host_cache}:/opt/verification-cache:rw"]
    api_bridge = os.environ.get("TAUCETI_API_CONTEXT")
    api_boundary = None
    if api_bridge and _uses_claude_credentials(cred_model):
        from .claude_api_client import atomic

        bridge = Path(api_bridge)
        api_bin = rounddir / "api-bin"
        api_bin.mkdir(mode=0o700)
        shutil.copy(Path(__file__).with_name("claude_api_client.py"), api_bin / "claude")
        for name in ("usage_accounting.py", "usage_lifecycle.py", "prices.json"):
            shutil.copy(Path(__file__).with_name(name), api_bin / name)
        (api_bin / "claude").chmod(0o700)
        keyfile = rounddir / "anthropic.key"
        keyfile.write_text((bridge / "key").read_text())
        keyfile.chmod(0o600)
        w.rc.add_cleanup(lambda: keyfile.unlink(missing_ok=True))
        settings = json.loads((bridge / "bin/config.json").read_text())
        usage_dir = settings.get("usage_dir")
        if not isinstance(usage_dir, str) or not Path(usage_dir).is_absolute():
            raise Die("API accounting requires an absolute durable usage_dir")
        from .usage_supervisor import prepare_boundary

        api_boundary = prepare_boundary(bridge)
        settings.update(
            command=["claude"], key="/opt/round/anthropic.key", bridge="/opt/api-bridge", boundary=api_boundary
        )
        if usage_dir:
            settings["usage_dir"] = "/opt/api-usage"
            mount_flags += ["--mount", f"{usage_dir}:/opt/api-usage:rw"]
        atomic(api_bin / "config.json", settings)
        mount_flags += [
            "--mount",
            f"{api_bin}:/opt/api-bin:ro",
            "--mount",
            f"{bridge / 'inbox'}:/opt/api-bridge/inbox:rw",
            "--mount",
            f"{bridge / 'outbox'}:/opt/api-bridge/outbox:ro",
        ]
    for m in mounts or []:
        mount_flags += ["--mount", m]
    import tauceti_tools

    mount_flags += ["--mount", f"{Path(tauceti_tools.__file__).parent}:/opt/tools/tauceti_tools:ro"]
    snapshot = os.environ.get("TAUCETI_CONF_SNAPSHOT")
    if snapshot:
        mount_flags += ["--mount", f"{snapshot}:/opt/project.toml:ro"]

    # Fork-PR write support (kim-em/bubble#320): grant the in-container agent git fetch/push to the
    # contributor's own fork on top of the base-scoped GitHub access, so it can push an authored branch
    # (roadmap) or a fix to a fork-headed PR. The base repo keeps its allowlist-write-graphql scope; the
    # fork gets git only. (For a PR target, bubble also auto-derives the head fork, so this is belt-and-
    # suspenders for maintenance and the sole grant for authoring, which has no PR to derive from.)
    push_flags = ["--allow-push", allow_push] if allow_push else []
    account_flags = ["--github-account", github_account] if github_account else []
    if github_account:
        account_flags += ["--git-name", os.environ["GIT_AUTHOR_NAME"], "--git-email", os.environ["GIT_AUTHOR_EMAIL"]]

    # Push-arbiter env crossing into the container: /opt/round on PATH + the branch-CAS inputs the
    # agent's git-safe-push / gh-safe-pr-create need. \$PATH stays literal so it expands to the
    # CONTAINER PATH inside bubble's bash -lc. We do NOT forward TAUCETI_CLAIM_* (the claim+heartbeat
    # are host-side; the branch CAS is the [HARD] guarantee and needs no in-container claim).
    tcenv = "env PYTHONPATH=/opt/tools PATH=/opt/round:$PATH TAUCETI_LOCAL_AXIOMS_CACHE=/opt/local-axioms-cache"
    if api_bridge and _uses_claude_credentials(cred_model):
        tcenv = "env PYTHONPATH=/opt/tools PATH=/opt/api-bin:/opt/round:$PATH TAUCETI_LOCAL_AXIOMS_CACHE=/opt/local-axioms-cache"
        if inner_cmd is not None:  # Only the external review engine needs its free --auth api check.
            tcenv += ' ANTHROPIC_API_KEY="$(cat /opt/round/anthropic.key)"'
    tcenv += " TAUCETI_LOCAL_LINT_CACHE=/opt/local-lint-cache TAUCETI_VERIFY_PYTHON=/usr/bin/python3"
    if resource_wait := os.environ.get("TAUCETI_BUILD_RESOURCE_WAIT"):
        wait_path = Path(resource_wait)
        wait_path.parent.mkdir(parents=True, exist_ok=True)
        mount_flags += ["--mount", f"{wait_path.parent}:/opt/resource-waits:rw"]
        tcenv += " TAUCETI_BUILD_RESOURCE_WAIT=/opt/resource-waits/" + shlex.quote(wait_path.name)
    tcenv += " LAKE_OVERRIDE_LEAN=true LEAN=/opt/round/tauceti-lean"
    from .build_resources import DEFAULTS

    for name, value in DEFAULTS.items():
        tcenv += f" {name}={shlex.quote(os.environ.get(name, value))}"
    if inner_cmd is None:
        for key, value in _foreground_shell_env(
            getattr(getattr(w, "rc", None), "deadline", time.time() + 7200)
        ).items():
            tcenv += f" {key}={shlex.quote(value)}"
    for var in (
        "TAUCETI_PUSH_REF",
        "TAUCETI_PUSH_EXPECT",
        "TAUCETI_PUSH_REMOTE",
        "TAUCETI_TARGET_MARKER",
        "TAUCETI_REQUIRE_TARGET_MARKER",
        "TAUCETI_ROADMAP_DIR",
    ):
        val = os.environ.get(var)
        if val:
            tcenv += f" {var}={shlex.quote(val)}"
    if any(m.endswith(":/opt/roadmap:ro") for m in (mounts or ())):
        tcenv += " TAUCETI_ROADMAP_CHECKOUT=/opt/roadmap"
    if helper_on:
        for key, value in {
            "TAUCETI_VERIFY_STATE": "/opt/verification-state",
            "TAUCETI_VERIFY_HOST_STATE": str(verify_state.resolve()),
            "TAUCETI_VERIFY_CACHE_DIR": "/opt/verification-cache"
            if host_cache is not None
            else "/tmp/verification-cache",
            "TAUCETI_VERIFY_POLICY": os.environ.get("TAUCETI_VERIFY_POLICY", "ordinary"),
            "TAUCETI_VERIFY_BUBBLE": "1",
        }.items():
            tcenv += f" {key}={shlex.quote(value)}"
    if snapshot:
        tcenv += " TAUCETI_CONF=/opt/project.toml TAUCETI_CONF_SOURCE=/opt/project.toml TAUCETI_CONF_SNAPSHOT=/opt/project.toml"
        from tauceti_tools.project import active

        for key, value in active().qualified_environment().items():
            tcenv += f" {key}={shlex.quote(value)}"
    command_inner = inner_cmd if inner_cmd is not None else agent_inner_cmd(profile)
    if inner_cmd is None:
        command_inner = f"bash -c {shlex.quote(bubble_work_cmd(command_inner, verify_helper=helper_on))}"
    if helper_on:
        # Resolve the canonical local main once after Bubble has checked out the target.
        setup = (
            'export TAUCETI_VERIFY_BASE="$(PYTHONPATH=/opt/round python3 -c '
            + shlex.quote(
                "from pathlib import Path; from tauceti_worker.verification_scope import local_main; print(local_main(Path.cwd()))"
            )
            + ')"; '
            + tcenv
            + " "
            + command_inner
        )
        command = "bash -c " + shlex.quote(setup)
    else:
        command = f"{tcenv} {command_inner}"

    # Only work-agent rounds compile TauCeti. Bubble turns the two immutable public endpoints into
    # capability-scoped routes through its host-global download cache; the upstream host is not exposed
    # to the container. Review/probe commands neither compile nor need an artifact-cache capability.
    cache_flags = (
        [
            "--lake-cache-service",
            TAUCETI_CACHE_SERVICE,
            TAUCETI_CACHE_ARTIFACT_URL,
            TAUCETI_CACHE_REVISION_URL,
        ]
        if inner_cmd is None and TAUCETI_CACHE_SERVICE
        else []
    )

    # All optional mounts, including resource-waits, have now been appended.
    mount_flags = [arg if arg == "--mount" else resolved_mount(arg) for arg in mount_flags]
    argv = [
        *bubble_cmd(),
        "open",
        target,
        "--shell",
        "--local",
        "--name",
        bubble_name(cfg),
        "--ephemeral",
        "--github-security",
        "allowlist-write-graphql",
        *push_flags,
        *account_flags,
        *cache_flags,
        *domain_flags,
        *mount_flags,
        *(
            ["--no-claude-credentials", "--no-claude-config", "--no-codex-credentials", "--no-codex-config"]
            if api_bridge and _uses_claude_credentials(cred_model)
            else agent_cred_flags(cred_model)
        ),
        "--command",
        command,
    ]

    if os.environ.get("TAUCETI_AGENT_ECHO"):
        print("BUBBLE " + " ".join(_shq(a) for a in argv))
        (rounddir / "anthropic.key").unlink(missing_ok=True)
        return 0

    if allow_push and not _wait_bubble_proxy_endpoint_healthy(timeout=5):
        raise Die(
            "bubble auth-proxy became unavailable before the fork-writing round started; re-run to refresh it safely"
        )

    # Re-mirror the operator's fresh creds into the isolated home at the last moment before bubble seeds
    # the container (provider-neutral: covers codex too, and the unpaced review / probe paths that never
    # call the pacer). No-op when not isolated or on macOS.
    mirror_creds(cfg)
    # That re-mirror is the LAST thing to touch the credential before bubble seeds the container, so it
    # can hand the container an account rotated in since the round's earlier --account checks. Re-check
    # against what bubble is about to receive; this is the final gate before the container spends.
    account = getattr(opts, "account", None)
    if account and cred_model == "codex":
        problem = Quota(cfg).codex_account_problem(account)
        if problem:
            raise Die(f"bubble: {problem}")
    # On macOS, Claude Code keeps creds in the Keychain, not a file. Stage a current snapshot privately
    # and override only Bubble's subprocess env (done after the echo path so a dry-run never prompts the
    # Keychain). Register cleanup before launch for signals; the normal finally removes it promptly too.
    claude_seed: Path | None = None
    if _uses_claude_credentials(cred_model) and not api_bridge:
        claude_seed = _stage_claude_creds_for_bubble(cfg)
        if claude_seed is not None:
            env = {**env, "CLAUDE_CONFIG_DIR": str(claude_seed)}
            # Register the seed first: RoundContext cleans up LIFO, so the pop registered next runs
            # before the container's credential source disappears.
            w.rc.add_cleanup(lambda p=claude_seed: shutil.rmtree(p, ignore_errors=True))

    def cleanup_bubble():
        if _bubble_pop(cfg, env) and api_bridge and api_boundary:
            from .usage_supervisor import record_boundary_stopped

            try:
                record_boundary_stopped(api_bridge, api_boundary)
            except OSError as error:
                log(f"usage boundary evidence pending: {error}")

    w.rc.add_cleanup(cleanup_bubble)  # pop if we're killed mid-run
    try:
        if inner_cmd is None:  # the work agent — quiet/log it like the host path
            rc = run_agent_proc(
                argv,
                env=env,
                logdir=cfg.logdir,
                label=f"agent-{wm}",
                quota_cfg=cfg,
                provider=profile.provider,
                cancel_event=cancel_event,
            )
        else:  # review engine / probe — leave its output inline
            from .fleet_capacity import check_launch_admission

            check_launch_admission()
            rc = subprocess.run(argv, env=env).returncode
    finally:
        try:
            cleanup_bubble()  # confirm this bridge's container stopped even on an exception
        finally:
            if agy_oauth_proxy is not None:
                agy_oauth_proxy.stop()
            if claude_seed is not None:
                shutil.rmtree(claude_seed, ignore_errors=True)
            if agy_seed is not None:
                shutil.rmtree(agy_seed, ignore_errors=True)
            (rounddir / "anthropic.key").unlink(missing_ok=True)
    return rc


def _claude_review_model(reviewers: str) -> str | None:
    """Pin direct Claude reviews to the shared default unless explicitly overridden."""
    if "claude" not in [r.strip() for r in reviewers.split(",")]:
        return None
    configured = (os.environ.get("TAUCETI_CLAUDE_MODEL") or "").strip()
    model = configured or AUTHORING_DEFAULTS["claude"][0]
    _reject_retired_opus(model, "$TAUCETI_CLAUDE_MODEL" if configured else "repository default")
    return model


def review_roadmap(cfg) -> list[str]:
    """`--roadmap-dir` naming the host's shared roadmap snapshot, refreshed at most every 5 minutes.

    The engine otherwise clones the roadmap afresh for every review; without a snapshot it still does.
    """
    from .shared_repositories import attach

    staged = cfg.state / "refs" / "review-roadmap"
    return ["--roadmap-dir", str(staged)] if attach(ROADMAP, staged, ttl=300) else []


def _codex_review_model_override(reviewers: str) -> str | None:
    """Independent review-model override, or None for the engine's own policy."""
    m = os.environ.get("TAUCETI_REVIEW_CODEX_MODEL")
    return m if (m and "codex" in [r.strip() for r in reviewers.split(",")]) else None


def _kiro_review_model(reviewers: str) -> str | None:
    """Exact Kiro review model, independent of authoring model policy."""
    if "kiro" not in [r.strip() for r in reviewers.split(",")]:
        return None
    configured = (os.environ.get("TAUCETI_REVIEW_KIRO_MODEL") or "").strip()
    model = configured or AUTHORING_DEFAULTS["kiro"][0]
    return _validate_kiro_model_pin(model, "$TAUCETI_REVIEW_KIRO_MODEL" if configured else "repository default")


def _agy_review_model(reviewers: str) -> str | None:
    """Exact Antigravity review model, independent of authoring model policy."""
    if "agy" not in [r.strip() for r in reviewers.split(",")]:
        return None
    configured = (os.environ.get("TAUCETI_REVIEW_AGY_MODEL") or "").strip()
    model = configured or AUTHORING_DEFAULTS["agy"][0]
    return _validate_agy_model_pin(model, "$TAUCETI_REVIEW_AGY_MODEL" if configured else "repository default")


def review_in_bubble(
    w: Worker, pr: int, head: str, reviewers: str, opts: RoundOpts, *, result_file: Path | None = None
) -> int:
    """Hold the review lease outside the repo-scoped container, through publication."""
    from tauceti_tools.claims import GitClaim, record_review_start

    from .github import claims_repo

    nonce = uuid.uuid4().hex
    key = f"review/{TAUCETI.lower()}/{pr}/{head}"
    claim = GitClaim(claims_repo(), key, f"{w.cfg.wid}-{nonce}")
    rc = claim.acquire()
    if rc == 0:
        claim_outage.reached(w.cfg.state)
    if rc == 1:
        return EX_CLAIM_COLLISION
    if rc != 0:
        # An unreadable namespace is a host or GitHub outage that every idle worker here sees at
        # once: pause the worker, not this PR, so a blip never reviews one head twice. After the
        # bounded wait the review runs unclaimed, so a long outage cannot stop the fleet.
        repo = claims_repo()
        retry_at = claim_outage.defer_or_proceed(w.cfg.state, key, f"review #{pr}", repo)
        if retry_at is not None:
            raise GitHubUnavailable(f"review #{pr}: claim namespace {repo} unavailable", retry_at=retry_at)
    else:
        claim.start_heartbeat()
    try:
        try:
            record_review_start(TAUCETI, pr, head, nonce, git_held=rc == 0)
        except Exception:
            pass  # Reporting must not prevent useful work.
        return _review_in_bubble(w, pr, head, reviewers, opts, result_file=result_file)
    finally:
        if rc == 0:
            claim.release()


_REVIEW_SOURCE_STAGING = ".tauceti-source-staging.json"


def _prune_review_mathlib_staging(base):
    """Only marked, unlocked temporary producers; published Bubble mounts stay alone."""
    from . import live_use, retention

    try:
        candidates = list(base.glob("mathlib-src-tmp-*"))
    except OSError as error:
        log(f"review source staging inventory deferred: {error}")
        return
    observations = None
    for path in candidates:
        try:
            if path.is_symlink() or not path.is_dir() or path.stat().st_uid != os.getuid():
                continue
            marker = path / _REVIEW_SOURCE_STAGING
            with contextlib.ExitStack() as stack:
                try:
                    lease = stack.enter_context(os.fdopen(os.open(marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)))
                except FileNotFoundError:
                    if not path.name.endswith(".retention-deleting"):
                        continue
                    lease = None  # Its validated, released owner already committed disposal.
                if lease is not None:
                    if not stat.S_ISREG(os.fstat(lease.fileno()).st_mode):
                        continue
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if json.load(lease) != dict(version=1, uid=os.getuid()):
                        continue
                original = path.stat()
                if observations is None:
                    observations = live_use.process_references(), retention.mount_points()
                references, mounts = observations
                if live_use.referenced_users(path, references) or mounts is None:
                    continue
                current = path.stat()
                if (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino):
                    continue
                if lease is not None:
                    locked = os.fstat(lease.fileno())
                    current_lock = marker.lstat()
                    if (locked.st_dev, locked.st_ino) != (current_lock.st_dev, current_lock.st_ino):
                        continue
                report = retention.fresh_report()
                retention.remove(path, base, report, check_users=False, mounts=mounts)
                for error in report["errors"]:
                    log(f"review source staging cleanup deferred: {error}")
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as error:
            if not isinstance(error, BlockingIOError):
                log(f"review source staging cleanup deferred for {path}: {error}")


@contextlib.contextmanager
def _review_mathlib_staging(base):
    staging = Path(tempfile.mkdtemp(prefix="mathlib-src-tmp-", dir=base))
    try:
        with (staging / _REVIEW_SOURCE_STAGING).open("x+") as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            json.dump(dict(version=1, uid=os.getuid()), lease)
            lease.flush()
            source = staging / "source"
            source.mkdir(mode=0o700)
            yield source, lease.fileno()
    finally:
        # Close this producer's descriptor first. A surviving Git child keeps
        # the inherited lock, so the ordinary prune will defer its staging.
        _prune_review_mathlib_staging(base)


REVIEW_SOURCE_MIN_AGE = 86400


def _review_source_base() -> Path:
    """One host-wide directory of exact Mathlib sources for Bubble reviewers, shared by workers."""
    from .shared_repositories import root

    return root() / "mathlib-sources-v1"


def _discard_legacy_review_sources(cfg: Config) -> None:
    """Delete the per-worker snapshots earlier workers kept under their own state."""
    legacy = cfg.state / "refs"
    with contextlib.suppress(OSError):
        _prune_review_mathlib_staging(legacy)
        for old in legacy.glob("mathlib-src-*"):
            if not old.name.startswith("mathlib-src-tmp-") and old.is_dir() and not old.is_symlink():
                shutil.rmtree(old, ignore_errors=True)


@contextlib.contextmanager
def _review_source_lease(base: Path, rev: str, *, exclusive=False, blocking=True):
    locks = base / "locks"
    locks.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (locks / f"{rev}.lock").open("a+") as stream:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(stream, mode | (0 if blocking else fcntl.LOCK_NB))
        yield stream.fileno()


@contextlib.contextmanager
def _review_mathlib_source(cfg: Config, head: str):
    """Mathlib source at the reviewed head's pin, for the reviewers' greps, held while in use.

    Staged host-side because the bubble's repo-scoped proxy cannot reach mathlib4. One read-only
    snapshot per revision for the whole host, the two newest kept; a review holds a shared lease
    on its revision, so pruning never removes a mounted snapshot. Yields None when the manifest
    declares no Mathlib dependency; staging failures stop the round before a reviewer can run
    without required sources.
    """
    from .github import gh_run

    got = gh_run(
        [
            "gh",
            "api",
            f"repos/{TAUCETI}/contents/lake-manifest.json?ref={head}",
            "-H",
            "Accept: application/vnd.github.raw",
        ]
    )
    if got.returncode:
        raise NoProgress("review: could not read the exact-head dependency manifest; no review started")
    try:
        packages = json.loads(got.stdout)["packages"]
        if not isinstance(packages, list) or not all(isinstance(p, dict) for p in packages):
            raise ValueError("invalid package list")
        mathlib = next((p for p in packages if p.get("name") == "mathlib"), None)
        if mathlib is None:
            yield None
            return
        rev = mathlib["rev"]
    except (ValueError, KeyError, TypeError) as error:
        raise NoProgress("review: invalid exact-head dependency manifest; no review started") from error
    if not isinstance(rev, str) or not re.fullmatch(r"[0-9a-f]{40}", rev):
        raise NoProgress("review: Mathlib revision is not pinned to a commit; no review started")
    _discard_legacy_review_sources(cfg)
    base = _review_source_base()
    base.mkdir(parents=True, exist_ok=True)
    _prune_review_mathlib_staging(base)
    src = base / f"mathlib-src-{rev}"
    with _review_source_lease(base, rev):
        if not (src / "Mathlib.lean").is_file():
            with _review_mathlib_staging(base) as (tmp, lease_fd):
                steps = (
                    ["git", "init", "-q", str(tmp)],
                    [
                        "git",
                        "-C",
                        str(tmp),
                        "fetch",
                        "-q",
                        "--depth",
                        "1",
                        "https://github.com/leanprover-community/mathlib4",
                        rev,
                    ],
                    ["git", "-C", str(tmp), "checkout", "-q", "FETCH_HEAD"],
                )
                try:
                    failed = any(subprocess.run(step, timeout=600, pass_fds=(lease_fd,)).returncode for step in steps)
                except (OSError, subprocess.TimeoutExpired):
                    failed = True
                if failed:
                    raise NoProgress("review: could not stage the pinned Mathlib sources; no review started")
                shutil.rmtree(tmp / ".git", ignore_errors=True)
                # Shared by every worker on the host: nobody writes the published files.
                for directory, _, files in os.walk(tmp):
                    for name in files:
                        path = Path(directory, name)
                        if not path.is_symlink():
                            path.chmod(0o444)
                try:
                    tmp.rename(src)
                except OSError:  # a concurrent worker staged the same revision first
                    pass  # This producer's private staging is removed before releasing its lease.
        if not (src / "Mathlib.lean").is_file():
            raise NoProgress("review: the pinned Mathlib source snapshot is incomplete; no review started")
        os.utime(src)
        ages = {}
        for path in base.glob("mathlib-src-*"):
            if not path.name.startswith("mathlib-src-tmp-"):
                with contextlib.suppress(FileNotFoundError):  # another worker pruned it
                    ages[path] = path.stat().st_mtime
        snapshots = sorted(ages, key=ages.get)
        for old in snapshots[:-2]:
            # The lease covers a live worker; the age also covers a container that outlived
            # its worker (a failed pop, or a killed worker), since each use refreshes the mtime.
            if old == src or time.time() - ages[old] < REVIEW_SOURCE_MIN_AGE:
                continue
            try:
                with _review_source_lease(base, old.name.removeprefix("mathlib-src-"), exclusive=True, blocking=False):
                    shutil.rmtree(old, ignore_errors=True)
            except BlockingIOError:
                pass  # Another worker's reviewer still mounts it; a later review prunes it.
        yield src


def _review_in_bubble(
    w: Worker, pr: int, head: str, reviewers: str, opts: RoundOpts, *, result_file: Path | None = None
) -> int:
    # The Mathlib source lease lasts as long as the container that mounts it.
    with contextlib.ExitStack() as stack:
        return _review_in_bubble_with(stack, w, pr, head, reviewers, opts, result_file=result_file)


def _review_in_bubble_with(
    stack, w: Worker, pr: int, head: str, reviewers: str, opts: RoundOpts, *, result_file: Path | None = None
) -> int:
    """Run the tauceti-review engine INSIDE bubble — a hard container boundary around an engine that
    reads an untrusted PR diff and runs a model on it (and, once review gains tool use, runs that
    model's tools). The repo-scoped proxy can't reach a second repo, so we pre-stage everything the
    engine would otherwise fetch and run it OFFLINE: the engine itself, the roadmap, and the review
    store are host→container mounts; `--no-sync` makes the engine archive review records to the mounted
    outbox but NOT push (the bubble can't reach TauCetiData) — do_review drains that outbox to
    TauCetiData host-side afterwards. The only traffic that
    crosses the boundary is the engine's TauCeti code clone + PR API + scoreboard post (all scoped to
    TauCeti, already allowed by the proxy) and the reviewer model's provider egress. The engine and its shared Tools dependency are mounted as source and run with the image's
    python3 — no package downloads inside the container.

    The store is mounted READ-WRITE from the worker's persistent store_dir (not /tmp): it holds the
    scoreboard/thread comment ids the next round edits in place — an ephemeral store would post a
    duplicate scoreboard. The engine mount keeps its `.git` so the engine never falls back to a
    cross-repo `gh api` for its own rev. TAUCETI_REVIEW_ENGINE_DIR pins a local engine checkout
    (operator override / pre-merge testing); otherwise a shallow REVIEW clone is staged."""
    cfg = w.cfg
    from .review_runtime import resolve

    runtime = getattr(w, "review_runtime", None) or resolve(cfg)
    engine_dir = runtime.directory
    roadmap_dir = cfg.state / "refs" / "roadmap"
    if not fetch_ref(ROADMAP, roadmap_dir):
        raise Die(f"fetch {ROADMAP} failed")
    store = cfg.store_dir
    store.mkdir(parents=True, exist_ok=True)
    mounts = [f"{engine_dir}:/opt/engine:ro", f"{roadmap_dir}:/opt/roadmap:ro", f"{store}:/opt/review-store:rw"]
    if result_file is not None:
        mounts.append(f"{result_file.parent}:/opt/review-result:rw")
    # The reuse rubric greps Mathlib, and the merge gate does not count an approval whose judge
    # says Mathlib was missing from its checkout.
    mathlib = stack.enter_context(_review_mathlib_source(cfg, head))
    if mathlib is not None:
        mounts.append(f"{mathlib}:/opt/mathlib:ro")
    mathlib_flag = "--mathlib-dir /opt/mathlib" if mathlib is not None else "--no-mathlib"
    # No --rubrics-sha/--shadow (they'd re-fetch TauCetiReview).
    # run_in_bubble prefixes `env PATH=… `, so the inner command must start with an executable, not the
    # `cd` shell builtin — carry the engine on PYTHONPATH instead of cwd (cwd is irrelevant: the engine
    # uses --repo-dir for its files and an absolute temp workdir).
    import shlex

    claude_model = _claude_review_model(reviewers)
    claude_flag = f" --claude-model {shlex.quote(claude_model)}" if claude_model else ""
    cm = _codex_review_model_override(reviewers)
    codex_flag = f" --codex-model {shlex.quote(cm)}" if cm else ""  # operator override; else engine default
    km = _kiro_review_model(reviewers)
    kiro_flag = f" --kiro-model {shlex.quote(km)}" if km else ""
    am = _agy_review_model(reviewers)
    agy_flag = f" --agy-model {shlex.quote(am)}" if am else ""
    inner = (
        "env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/opt/engine:/opt/tools python3 -m runner.cli "
        f"{pr} --repo {TAUCETI} --repo-dir /opt/engine --roadmap-dir /opt/roadmap "
        f"{mathlib_flag} --no-sync --no-coordinate --store /opt/review-store --post "
        f"--reviewer {reviewers} --expect-head {head} --submitted-by {me()}"
        f"{claude_flag}{codex_flag}{kiro_flag}{agy_flag}"
    )
    if strict_file_flags := claude_review_file_flags(reviewers):
        inner += " " + " ".join(strict_file_flags)
    if result_file is not None:
        inner = f"env TAUCETI_REVIEW_RESULT_FILE=/opt/review-result/{shlex.quote(result_file.name)} " + inner
    if os.environ.get("TAUCETI_CLAUDE_BILLING") == "api":
        inner += " --auth api"
    if km or am:
        setup_parts = ["set -eu"]
        if km:
            # The review engine creates another clean reviewer HOME. Seed this
            # container's provider-only credential first so that clean-room copy has
            # a source, while keeping the operator's live database outside Bubble.
            setup_parts += [
                "export KIRO_HOME=/tmp/tauceti-kiro-home XDG_DATA_HOME=/home/user/.local/share",
                'mkdir -p "$KIRO_HOME" "$XDG_DATA_HOME/kiro-cli"',
                "if [ -s /opt/round/kiro.key ]; then "
                'export KIRO_API_KEY="$(cat /opt/round/kiro.key)"; '
                "else unset KIRO_API_KEY; "
                "test -f /opt/round/kiro-auth.sqlite3 || "
                "{ echo 'Kiro is not logged in and KIRO_API_KEY is unset' >&2; exit 2; }; "
                'cp /opt/round/kiro-auth.sqlite3 "$XDG_DATA_HOME/kiro-cli/data.sqlite3"; fi',
            ]
        if am:
            # Seed Antigravity's OAuth file token into the container's clean /home/user
            # so runner/reviewers.py copies only minimal login files into its clean HOME,
            # and opt into container mode (nested userns sandbox is blocked inside Incus).
            setup_parts += [
                "mkdir -p /home/user/.gemini/antigravity-cli",
                "chmod 700 /home/user/.gemini /home/user/.gemini/antigravity-cli",
                "test -s /opt/agy-home/antigravity-oauth-token || "
                "{ echo 'Antigravity OAuth token missing in /opt/agy-home' >&2; exit 2; }",
                "cp /opt/agy-home/* /home/user/.gemini/antigravity-cli/",
                "chmod 600 /home/user/.gemini/antigravity-cli/*",
                _agy_oauth_proxy_setup_shell(),
                'export PATH="/opt/agy-bin:$PATH" TAUCETI_AGY_DISABLE_INNER_SANDBOX=1',
            ]
        setup_parts.append(f"exec {inner}")
        inner = "sh -c " + shlex.quote("; ".join(setup_parts))
    # target is the PR so bubble checks it out; prompt unused by the engine.
    from .round_phases import timed

    with timed("review"):
        return run_in_bubble(w, f"{TAUCETI}/pull/{pr}", "", opts, mounts=mounts, inner_cmd=inner, cred_model=reviewers)


def _worker_iso_home(wid: str, _base: Path | None = None) -> Path:
    """The per-worker isolated home: on macOS the parent of the isolated $CLAUDE_CONFIG_DIR and
    $CODEX_HOME, elsewhere the isolated $HOME itself.

    The macOS location is kept SHORT and anchored at the real login user's home (via `pwd`, NOT $HOME).
    That began as a hard requirement — bubble ran the sandbox in a colima VM whose lima/incus unix
    sockets nested under the isolated $HOME, and the location beneath the installed package
    (site-packages) pushed those socket paths past UNIX_PATH_MAX (104), so colima refused to start
    ("instance name … too long"). isolate_home no longer moves $HOME on macOS, so those sockets nest
    under the operator's real home and the bound no longer binds anything. The path is unchanged anyway:
    workers already hold their codex credential copy and their creds-source markers here, and moving it
    would strand them. The per-worker component stays bounded and deterministic for the same reason it
    always was — a long --worker-id or login name must still produce a stable, recomputable path.

    Linux keeps the in-tree location beside the worker's other state. Either way the path must be a pure
    function of wid (no $HOME), so a loop child recomputes the same one its parent isolated to."""
    from tauceti_tools.project import active

    project = active()
    if project and not project.legacy:
        return project.state_root / "workers" / wid / "home"
    if sys.platform != "darwin":
        return legacy_data_root(HERE) / "state" / wid / "home"
    base = _base
    if base is None:
        try:
            import pwd

            base = Path(pwd.getpwuid(os.getuid()).pw_dir)
        except (ImportError, KeyError, OSError):
            base = Path(os.path.expanduser("~"))
    root = base / ".tauceti"
    # colima binds <home>/.colima/_lima/<profile>/ssh.sock.<16-digit id>; keep that whole path strictly
    # under UNIX_PATH_MAX (104) by bounding the per-worker component.
    sock_suffix = len("/.colima/_lima/colima-bubble-colima/ssh.sock.") + 16
    budget = (104 - 1 - sock_suffix) - len(str(root)) - 1  # max home length, minus root and its trailing "/"
    if len(wid) <= budget:
        return root / wid
    import hashlib

    digest = hashlib.sha1(wid.encode()).hexdigest()[:8]
    keep = max(1, budget - 9)  # leave room for "-" + 8 hex chars
    return root / f"{wid[:keep]}-{digest}"


def share_build_caches(wid: str, data_home: Path) -> dict[str, str]:
    """Settle where this worker's Lean build caches live: what it shares, and what stays its own.

    Toolchains are shared. Every worker installs the same ones, an install takes a per-toolchain lock
    and lands by rename, and 22 installs covering 6 distinct toolchains is 46 GB of duplicate disk and
    a redundant download per worker per bump. So `ELAN_HOME` points at the login user's `~/.elan`,
    where the operator's own toolchains already are.

    Lake's cache is NOT shared, even though it normally sits under the toolchain directory and would
    otherwise follow `ELAN_HOME` there. It is written throughout a build rather than once at install,
    and that its concurrent writers are safe is not established; `LAKE_CACHE_DIR` therefore stays in
    the worker's own data root. That also keeps a per-worker experiment with `LAKE_ARTIFACT_CACHE`
    honest, since the store it fills is then that worker's alone.

    Mathlib's `.ltar` cache also stays per-worker — as the download target. `lake exe cache get` takes
    no lock and, in any checkout older than mathlib4#42752, writes fixed-name temporaries, so pointing
    two workers at one directory risks a corrupt `.ltar` under a name every later run trusts. It is
    pooled instead by hardlink, before the agent starts; see `tauceti_worker.build_caches`.

    Called on both isolate_home() paths, so a round child of a loop that predates this still gets it,
    and resolved through `_host_home()` (pwd, not $HOME) so it computes the same answer either way. An
    operator-supplied value always wins. Returns the resolved mapping, for logging."""
    host = _host_home()
    from .shared_mathlib import pin_root

    pin_root(os.environ)
    os.environ.setdefault("ELAN_HOME", str(build_caches.elan_pool(host)))
    os.environ.setdefault("MATHLIB_CACHE_DIR", str(data_home / ".cache" / "mathlib"))
    os.environ.setdefault("LAKE_CACHE_DIR", str(data_home / ".cache" / "lake"))
    return {var: os.environ[var] for var in ("ELAN_HOME", "MATHLIB_CACHE_DIR", "LAKE_CACHE_DIR")}


# Operator config that is tooling the WORKER runs, not instructions the AGENT reads. Symlinked into
# the isolated config dir as before: none of it reaches a prompt.
_MIRRORED_TOOLING = ("swap-account", "bin", "config.json")

# The one skill the worker itself dispatches through: $PI_RUN defaults to
# ~/.claude/skills/pi/scripts/run.sh, and in a loop child `~` is already the isolated home, so the
# OpenRouter agents need this path to resolve. Symlinked individually rather than by exposing the
# whole skills dir.
_WORKER_SKILL = "pi"

# What the isolated config dir gets instead of the operator's settings.json. Only the settings that
# change how an UNATTENDED round behaves; --model / --effort / --dangerously-skip-permissions come
# from host_agent_argv, so they are deliberately absent rather than a second source of truth.
_WORKER_CLAUDE_SETTINGS = {
    # The isolated .claude/projects/*.jsonl is the only per-turn record of what a claude round did;
    # the worker's own logs/agent-*.log is a rendered summary. Keep a month of transcripts
    # (retention.TRANSCRIPT_LIFETIME, which also bounds Codex sessions): unbounded, they filled disks.
    "cleanupPeriodDays": 30,
    "permissions": {"defaultMode": "bypassPermissions"},
    # An unattended round has no one to show an artifact to, and publishing one is outward-facing.
    "enableArtifact": False,
    # The task prompts give the PR sign-off and the commit trailer (`__AGENT__`, which names the
    # model). Claude Code's own versions would be added beside them, or used in their place. Empty
    # strings rather than `"attribution": false`: Claude Code before 2.1.281 rejects the latter and
    # then ignores this whole file.
    "attribution": {"commit": "", "pr": "", "sessionUrl": False},
    "alwaysThinkingEnabled": True,
    # host_agent_argv already passes --dangerously-skip-permissions, and a clean home was verified to
    # run a tool-using headless round without this. Set anyway: it is the documented setting for
    # accepting that mode without a human, it costs nothing, and the alternative failure — every
    # claude round stopping at an acceptance prompt nobody can answer — is not one to discover in
    # production.
    "skipDangerousModePermissionPrompt": True,
}
# Earlier generated versions. A settings.json still exactly equal to one of them was never edited
# by the operator, so it is upgraded in place (and discarded like the current one).
_WORKER_CLAUDE_SETTINGS_BEFORE_ATTRIBUTION = {k: v for k, v in _WORKER_CLAUDE_SETTINGS.items() if k != "attribution"}
_PREVIOUS_WORKER_CLAUDE_SETTINGS = (
    _WORKER_CLAUDE_SETTINGS_BEFORE_ATTRIBUTION,
    {**_WORKER_CLAUDE_SETTINGS_BEFORE_ATTRIBUTION, "cleanupPeriodDays": 36500},
)


def _config_sources(real_claude: Path | None, iso_claude: Path) -> tuple[Path, ...]:
    """Every config dir a symlink in `iso_claude` could have been created from, newest first.

    The current one, plus the one recorded in `.tauceti-creds-source` when this home was first
    seeded. They differ when a worker id is relaunched against a different `$CLAUDE_CONFIG_DIR`, and
    without the recorded one a stale symlink into the ORIGINAL directory would survive the migration
    and keep feeding that operator's instructions to the round. `real_claude` is None on the
    early-return path, where `$CLAUDE_CONFIG_DIR` has already been repointed at `iso_claude` and the
    marker is the only surviving record of where the credential came from."""
    out = [] if real_claude is None else [real_claude]
    try:
        recorded = (iso_claude / ".tauceti-creds-source").read_text().strip()
    except OSError:
        recorded = ""
    if recorded and Path(recorded) not in out:
        out.append(Path(recorded))
    return tuple(out)


def _ours(dst: Path, item: str, sources: tuple[Path, ...]) -> bool:
    """True when `dst` is a symlink WE created into one of the operator's config dirs. A real file,
    or a symlink the operator pointed somewhere else, is theirs and is never touched."""
    if not dst.is_symlink():
        return False
    try:
        target = Path(os.readlink(dst))
    except OSError:
        return False
    return any(target == src / item for src in sources)


def seed_worker_claude_config(real_claude: Path | None, iso_claude: Path) -> None:
    """Give the worker's Claude config dir its own instruction surface, not the operator's.

    isolate_home used to symlink `CLAUDE.md`, `settings.json` and `skills` from the operator's real
    config dir, so every authoring round loaded whatever that operator happens to keep there. On this
    fleet that is a 7 KB personal CLAUDE.md and 63 personal skills — roughly 5,500 tokens per round of
    Kindle, WhatsApp and mathlib-fork instructions — and several of its rules contradict the task
    prompt outright (a different PR-body sign-off, "always clone to /tmp for a repository that isn't
    the cwd", "'draft a reply' means show it to me first" against a fix round that must post its
    contest). It also made a round's behaviour depend on who ran it.

    This is the same clean-room the review engine already builds for a reviewer, and for the same
    stated reason: seed the credential, not the personality. Tooling the worker itself shells out to
    is still symlinked (none of it reaches a prompt), and so is the single `pi` skill $PI_RUN
    resolves through.

    Idempotent, and safe to call on both isolate_home paths — which it must be, because a round child
    of a loop parent started before this code exists reaches only the early-return one, and would
    otherwise keep the operator's config until the whole fleet restarts.

    What we created, we may replace: a symlink into any config dir this home was seeded from
    (_config_sources), and a `settings.json` still byte-identical to the one we generated. Anything
    the operator put there by hand — a real file, a symlink somewhere else, an edited settings.json —
    is left exactly as found, in both directions. `$TAUCETI_INHERIT_CLAUDE_CONFIG=1` goes back to
    mirroring the operator's config, including from a home already seeded the clean way."""
    sources = _config_sources(real_claude, iso_claude)
    src_dir = sources[0] if sources else None

    for item in _MIRRORED_TOOLING:
        dst = iso_claude / item
        if src_dir is not None and _safe_exists(src_dir / item) and not dst.exists():
            try:
                dst.symlink_to(src_dir / item)
            except OSError:
                pass

    if os.environ.get("TAUCETI_INHERIT_CLAUDE_CONFIG") == "1":
        # Undo our own generated surface first, or the escape hatch silently does nothing on a home
        # that has already run once the clean way: the entries exist, so a plain "link if absent"
        # never replaces them.
        _discard_generated(iso_claude)
        for item in ("skills", "settings.json", "CLAUDE.md"):
            dst = iso_claude / item
            if src_dir is not None and _safe_exists(src_dir / item) and not dst.exists():
                try:
                    dst.symlink_to(src_dir / item)
                except OSError:
                    pass
        return

    # Drop the inherited instruction surface. Only ever a symlink we created.
    for item in ("CLAUDE.md", "settings.json", "skills"):
        dst = iso_claude / item
        if _ours(dst, item, sources):
            try:
                dst.unlink()
            except OSError:
                pass

    # One skill, not the operator's shelf. A pre-existing real skills dir is left alone.
    skills = iso_claude / "skills"
    if not skills.exists() and not skills.is_symlink():
        try:
            skills.mkdir(parents=True, exist_ok=True)
            for src in sources:
                if _safe_exists(src / "skills" / _WORKER_SKILL):
                    (skills / _WORKER_SKILL).symlink_to(src / "skills" / _WORKER_SKILL)
                    break
        except OSError:
            pass

    # Written once, so an operator can tune a worker by editing it in place; a file still exactly
    # as an earlier version generated it is brought up to date.
    settings = iso_claude / "settings.json"
    try:
        stale = settings.is_file() and not settings.is_symlink()
        stale = stale and json.loads(settings.read_text()) in _PREVIOUS_WORKER_CLAUDE_SETTINGS
    except (OSError, ValueError):
        stale = False
    if stale or (not settings.exists() and not settings.is_symlink()):
        try:
            _write_json_atomic(settings, _WORKER_CLAUDE_SETTINGS)
        except OSError:
            pass


def _discard_generated(iso_claude: Path) -> None:
    """Remove the entries this module generates, and only while they are still exactly as generated.

    An operator who edited the settings.json we wrote has made it theirs; it is preserved and the
    inherit symlink is simply not created over it, which is visible rather than silent. The skills
    directory counts as generated only while it holds nothing but our own single symlink."""
    settings = iso_claude / "settings.json"
    try:
        if settings.is_file() and not settings.is_symlink():
            if json.loads(settings.read_text()) in (_WORKER_CLAUDE_SETTINGS, *_PREVIOUS_WORKER_CLAUDE_SETTINGS):
                settings.unlink()
    except (OSError, ValueError):
        pass
    skills = iso_claude / "skills"
    try:
        if skills.is_dir() and not skills.is_symlink():
            entries = list(skills.iterdir())
            if all(e.name == _WORKER_SKILL and e.is_symlink() for e in entries):
                for e in entries:
                    e.unlink()
                skills.rmdir()
    except OSError:
        pass


def isolate_home(wid: str) -> Path:
    """Give this worker its OWN $HOME so its credentials can't race other workers or the operator (Codex
    review / the --isolate-home flag). Gives the config dir its own agent-facing surface rather than
    the operator's (seed_worker_claude_config) and symlinks the worker's own tooling from the real
    config dir; copies the mutable Claude/Codex auth files in ONCE, then records the source dirs in
    .tauceti-creds-source markers so mirror_creds() can re-mirror a fresher access token whenever the
    operator's external refresher rotates it. The worker itself never refreshes (never touches the
    single-use refresh token). The copy always lives at <home>/.claude and $CLAUDE_CONFIG_DIR is repointed
    there, so both the pacer and the spawned claude read the isolated creds even when the operator's real
    config dir is elsewhere. Returns the worker home and sets $HOME. Children inherit.

    macOS does NOT move $HOME. Both Claude Code and gh keep their credentials in the login Keychain,
    which `security` resolves through $HOME, so repointing it made both unreachable: the pacer found no
    Claude creds and parked every non-default worker in a 300s sleep for ever (#135, Jeremy Kahn), and
    gh lost its token (Bryan's report) until a $GH_TOKEN seed was bolted on to compensate. Nothing was
    bought in exchange. The Keychain is ONE per-login-user store, so the credential copy never isolated
    Claude on macOS in the first place — which is why mirror_creds() returns early there and the pacer
    reads the Keychain ahead of any file. So on macOS isolate the two things that genuinely are
    per-worker and are addressed by environment variable, $CLAUDE_CONFIG_DIR and $CODEX_HOME, and leave
    $HOME alone. Workers share the one Claude account there, which is what was already happening.

    Returns the worker home. Children inherit the exported variables (and, off macOS, $HOME)."""
    import shutil

    from .quota import normalize_claude_usage_credentials

    normalize_claude_usage_credentials()
    home = _worker_iso_home(wid)
    iso_claude, iso_codex = home / ".claude", home / ".codex"
    iso_kiro_home, iso_kiro_data = home / ".kiro", kiro_data_dir(home, {})
    iso_agy = _agy_auth_dir(home)
    iso_grok = home / ".grok"
    # Idempotence: a loop child inherits its parent's isolation and must not re-copy or re-warn. The
    # signal is one sentinel naming the isolation root, not any individual redirect: keying on
    # $CLAUDE_CONFIG_DIR alone would return early for an operator who happens to export that path,
    # leaving codex unisolated and the directories uncreated, and keying on $HOME alone cannot work
    # on macOS where $HOME deliberately does not move. The sentinel is written last, so it means
    # "isolation completed", and a partially built environment re-runs the whole setup.
    if os.environ.get("TAUCETI_DATA_HOME") == str(home):
        # Reassert the redirects rather than trusting them: they are what every credential read
        # resolves through, and a child that lost one would silently use the operator's account.
        # The build caches are asserted here too, so a round child running this code under a loop
        # parent that predates it still pools its downloads.
        share_build_caches(wid, home)
        # Same reason, same shape: a round child of a loop parent started before this code exists
        # would otherwise keep the operator's CLAUDE.md/settings/skills until the whole fleet is
        # restarted, and this is the one place such a child runs. Idempotent, a few stat calls.
        seed_worker_claude_config(
            None, iso_claude
        )  # $CLAUDE_CONFIG_DIR already repoints here; the marker knows the source
        os.environ["CLAUDE_CONFIG_DIR"] = str(iso_claude)
        os.environ["CODEX_HOME"] = str(iso_codex)
        os.environ["TAUCETI_AGY_HOME"] = str(home)
        os.environ["TAUCETI_GROK_HOME"] = str(iso_grok)
        os.environ["GROK_HOME"] = str(iso_grok)
        os.environ["TAUCETI_KIRO_HOME"] = str(iso_kiro_home)
        os.environ["TAUCETI_KIRO_DATA_DIR"] = str(iso_kiro_data)
        if sys.platform == "darwin":
            os.environ["TAUCETI_KIRO_PROCESS_HOME"] = str(home)
        else:
            os.environ["TAUCETI_KIRO_XDG_DATA_HOME"] = str(iso_kiro_data.parent)
        return home
    real = Path(os.environ.get("HOME", os.path.expanduser("~")))
    configured_agy = (os.environ.get("TAUCETI_AGY_HOME") or "").strip()
    real_agy = _agy_auth_dir(Path(configured_agy) if configured_agy else real)
    real_claude = claude_dir(real)  # honors the operator's $CLAUDE_CONFIG_DIR before we repoint it
    real_kiro_data = kiro_data_dir(real)
    iso_claude.mkdir(parents=True, exist_ok=True)
    iso_codex.mkdir(parents=True, exist_ok=True)
    (home / ".gemini").mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(home / ".gemini", 0o700)
    iso_agy.mkdir(mode=0o700, exist_ok=True)
    os.chmod(iso_agy, 0o700)
    iso_grok.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(iso_grok, 0o700)
    grok_auth_src, grok_auth_dst = grok_auth_file(os.environ), iso_grok / "auth.json"
    os.environ.pop("TAUCETI_GROK_LOGIN_ERROR", None)
    grok_marker = iso_grok / ".tauceti-creds-source"
    if not grok_auth_dst.exists():
        try:
            if _has_grok_login(grok_auth_src):
                shutil.copyfile(grok_auth_src, grok_auth_dst)
                os.chmod(grok_auth_dst, 0o600)
                grok_marker.write_text(str(grok_auth_src))
        except OSError as error:
            # Only a Grok round needs it, so grok_process_env reports this, not every worker here.
            with contextlib.suppress(OSError):
                grok_auth_dst.unlink(missing_ok=True)  # a partial copy would pass for a login next time
            os.environ["TAUCETI_GROK_LOGIN_ERROR"] = (
                f"cannot copy the Grok login {grok_auth_src} to {grok_auth_dst}: {error.strerror or error}"
            )
    elif grok_marker.exists() and grok_marker.read_text().strip() != str(grok_auth_src):
        log(
            f"WARNING: worker '{wid}' keeps the Grok login first copied from {grok_marker.read_text().strip()} "
            f"(not {grok_auth_src}); use a fresh --worker-id to switch accounts."
        )
    os.environ["TAUCETI_GROK_HOME"] = str(iso_grok)
    os.environ["GROK_HOME"] = str(iso_grok)
    iso_kiro_home.mkdir(parents=True, exist_ok=True)
    iso_kiro_data.mkdir(parents=True, exist_ok=True)
    seed_worker_claude_config(real_claude, iso_claude)
    # Seed file-only Antigravity auth here without invoking OS keyring so non-agy workers never prompt.
    agy_tok_src, agy_tok_dst = real_agy / "antigravity-oauth-token", iso_agy / "antigravity-oauth-token"
    if _safe_exists(agy_tok_src) and not agy_tok_dst.exists():
        try:
            shutil.copyfile(agy_tok_src, agy_tok_dst)
            os.chmod(agy_tok_dst, 0o600)
        except OSError:
            pass
    for name in _AGY_STAGE_META_FILES:
        src_meta, dst_meta = real_agy / name, iso_agy / name
        if _safe_exists(src_meta) and not dst_meta.exists():
            try:
                shutil.copyfile(src_meta, dst_meta)
                os.chmod(dst_meta, 0o600)
            except OSError:
                pass
    agy_marker = iso_agy / ".tauceti-creds-source"
    if agy_marker.exists():
        if agy_marker.read_text().strip() != str(real_agy):
            log(
                f"WARNING: worker '{wid}' keeps Antigravity creds first copied from "
                f"{agy_marker.read_text().strip()} (not {real_agy}); use a fresh "
                "--worker-id to switch accounts."
            )
    else:
        agy_marker.write_text(str(real_agy))
    os.environ["TAUCETI_AGY_HOME"] = str(home)
    for f in (".credentials.json", ".gist-id", ".gist-encryption-key"):
        src, dst = real_claude / f, iso_claude / f
        if _safe_exists(src) and not dst.exists():
            shutil.copy2(src, dst)
    # The initial copy is once-only; thereafter mirror_creds() RE-MIRRORS a fresher access token from the
    # source whenever the operator's external refresher rotates it (the worker never refreshes its own
    # tokens). So a reused --worker-id stays pinned to whatever account it was first seeded from. Record the
    # source and warn if it changes, rather than silently pacing/running the stale account.
    marker = iso_claude / ".tauceti-creds-source"
    if marker.exists():
        if marker.read_text().strip() != str(real_claude):
            log(
                f"WARNING: worker '{wid}' keeps Claude creds first copied from {marker.read_text().strip()} "
                f"(not {real_claude}); use a fresh --worker-id to switch accounts."
            )
    else:
        marker.write_text(str(real_claude))
    # Honour an operator-supplied $CODEX_HOME, exactly as real_claude honours $CLAUDE_CONFIG_DIR
    # above. Reading the literal <home>/.codex would seed the isolated dir from a directory the
    # operator may not be using, and since we then repoint $CODEX_HOME at our own copy, the worker
    # would end up authenticated nowhere. Must be captured BEFORE the repoint below.
    real_codex = codex_dir(real)
    src, dst = real_codex / "auth.json", iso_codex / "auth.json"
    if _safe_exists(src) and not dst.exists():
        shutil.copy2(src, dst)
    # Record the real ~/.codex so mirror_creds() can re-mirror the codex token too (the Claude marker only
    # names the Claude source). Written unconditionally so homes seeded before this marker existed get it
    # backfilled on their next isolate_home() run.
    codex_marker = iso_codex / ".tauceti-creds-source"
    if not codex_marker.exists():
        try:
            codex_marker.write_text(str(real_codex))
        except OSError:
            pass
    # Kiro's browser login is a SQLite database outside KIRO_HOME. Give each
    # worker a consistent snapshot, but do not let an absent or malformed Kiro
    # login break a worker that may only use Codex or Claude.
    kiro_src, kiro_dst = real_kiro_data / "data.sqlite3", iso_kiro_data / "data.sqlite3"
    if _safe_exists(kiro_src) and not kiro_dst.exists():
        try:
            _copy_kiro_auth_db(kiro_src, kiro_dst)
        except Die as e:
            log(f"WARNING: {e}; Kiro browser authentication was not isolated")
    kiro_marker = iso_kiro_data / ".tauceti-creds-source"
    if kiro_marker.exists():
        if kiro_marker.read_text().strip() != str(real_kiro_data):
            log(
                f"WARNING: worker '{wid}' keeps Kiro creds first copied from "
                f"{kiro_marker.read_text().strip()} (not {real_kiro_data}); use a fresh "
                "--worker-id to switch accounts."
            )
    else:
        kiro_marker.write_text(str(real_kiro_data))
    # Both credential dirs are addressed by environment variable, and both CLIs honour the same ones the
    # worker's own claude_dir()/codex_dir() read, so the pacer and the spawned agent always agree. These
    # are the WHOLE isolation on macOS, and they ride alongside the $HOME move elsewhere.
    os.environ["CLAUDE_CONFIG_DIR"] = str(iso_claude)
    os.environ["CODEX_HOME"] = str(iso_codex)
    os.environ["TAUCETI_KIRO_HOME"] = str(iso_kiro_home)
    os.environ["TAUCETI_KIRO_DATA_DIR"] = str(iso_kiro_data)
    if sys.platform == "darwin":
        # Change HOME only in Kiro subprocesses so that its native macOS data
        # path resolves to the private profile without disrupting Keychain/gh.
        os.environ["TAUCETI_KIRO_PROCESS_HOME"] = str(home)
    else:
        os.environ["TAUCETI_KIRO_XDG_DATA_HOME"] = str(iso_kiro_data.parent)
    # Which build caches this worker shares with the machine and which stay its own; see
    # share_build_caches(). Set on both platforms, and before the sentinel below.
    caches = share_build_caches(wid, home)
    log("build caches: " + ", ".join(f"{var}={path}" for var, path in caches.items()))
    # The worker's data root, wherever $HOME ends up pointing. Config.resolve hangs the review store,
    # the bubble home and the claim scratch off this, so those stay per-worker and stay put on macOS
    # even though $HOME no longer moves. Written last: it doubles as the completion sentinel above.
    os.environ["TAUCETI_DATA_HOME"] = str(home)
    if sys.platform == "darwin":
        # Leave $HOME at the operator's, so `security` keeps resolving the login Keychain for the pacer,
        # for the spawned claude, and for gh. See the docstring for why moving it cost three separate
        # workarounds and isolated nothing.
        log(f"isolated config for worker '{wid}': CLAUDE_CONFIG_DIR={iso_claude}, CODEX_HOME={iso_codex}")
        return home
    # Keep host-side gh and git working under the isolated $HOME: the survey's `gh pr list` and host
    # pushes run in this $HOME, but their config (unlike Claude/Codex tokens) doesn't refresh-race, so
    # point them back at the operator's real config rather than an empty isolated one. Respect a value
    # the operator already exported. Children inherit these, so the early-return path above is covered.
    gh_cfg = real / ".config" / "gh"
    if gh_cfg.is_dir():
        os.environ.setdefault("GH_CONFIG_DIR", str(gh_cfg))
    git_cfg = real / ".gitconfig"
    if git_cfg.exists():
        os.environ.setdefault("GIT_CONFIG_GLOBAL", str(git_cfg))
    os.environ["HOME"] = str(home)
    log(f"isolated HOME={home} (worker '{wid}')")
    return home
