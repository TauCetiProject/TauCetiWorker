#!/usr/bin/env python3
"""Synthetic transcript coverage for the read-only cost model."""

from __future__ import annotations

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import tempfile
from pathlib import Path

from tauceti_worker.cost_model import (
    _api_cost,
    _category,
    _model_family,
    _mutates,
    _parse_claude,
    _parse_codex,
    analyze,
    analyze_review_archive,
    current_ci_model,
    distribution,
    format_report,
    infrastructure_model,
    loc_cost_model,
    measured_ai_model,
)


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


with tempfile.TemporaryDirectory() as raw:
    root = Path(raw)
    logs = root / "logs"
    state = root / "state"
    agent = logs / "worker1" / "agent-codex-20260101-000000.log"
    agent.parent.mkdir(parents=True)
    sid = "01234567-89ab-cdef-0123-456789abcdef"
    agent.write_text(f"[session] codex {sid}\n")
    roadmap = state / "worker1/refs/roadmap/TauCetiRoadmap/ActualArea/README.md"
    roadmap.parent.mkdir(parents=True)
    roadmap.write_text("roadmap\n" * 20)
    transcript = state / "worker1/home/.codex/sessions/2026/01/01" / f"rollout-2026-01-01T00-00-00-{sid}.jsonl"
    write_jsonl(
        transcript,
        [
            {
                "timestamp": "2026-01-01T00:00:00Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": (
                                "You are authoring a new pull request. Work ONLY within the `<target-roadmap>` roadmap."
                            ),
                        }
                    ],
                },
            },
            {
                "timestamp": "2026-01-01T00:01:00Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "exec_command",
                    "call_id": "claim",
                    "arguments": json.dumps({"cmd": 'claim.sh acquire "author/ActualArea/item"'}),
                },
            },
            {
                "timestamp": "2026-01-01T00:01:02Z",
                "type": "response_item",
                "payload": {"type": "function_call_output", "call_id": "claim", "output": "Wall time: 2 seconds"},
            },
            {
                "timestamp": "2026-01-01T00:02:00Z",
                "type": "response_item",
                "payload": {"type": "custom_tool_call", "name": "apply_patch", "call_id": "edit", "input": "patch"},
            },
            {
                "timestamp": "2026-01-01T00:02:01Z",
                "type": "response_item",
                "payload": {"type": "custom_tool_call_output", "call_id": "edit", "output": "Done"},
            },
            {
                "timestamp": "2026-01-01T00:03:00Z",
                "type": "response_item",
                "payload": {
                    "type": "function_call",
                    "name": "exec_command",
                    "call_id": "build",
                    "arguments": json.dumps({"cmd": "lake build"}),
                },
            },
            {
                "timestamp": "2026-01-01T00:03:12Z",
                "type": "response_item",
                "payload": {"type": "function_call_output", "call_id": "build", "output": "Wall time: 12 seconds"},
            },
        ],
    )

    report = analyze(logs, state, limit=10)
    assert report["coverage"]["sessions_parsed"] == 1
    group = report["groups"]["codex/preparation"]
    assert group["tools"]["lake-build"]["calls"]["median"] == 12
    assert report["orientation"]["to_claim_seconds"]["median"] == 60
    assert report["orientation"]["to_first_edit_seconds"]["median"] == 120
    assert report["orientation"]["roadmap_bytes"]["median"] == roadmap.stat().st_size
    assert report["orientation"]["sessions_without_claim_timing"] == 0

    modern = root / "modern.jsonl"
    write_jsonl(
        modern,
        [
            {
                "timestamp": "2026-01-01T00:00:00Z",
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "call_id": "search",
                    "input": 'const r = await tools.exec_command({\n  cmd: "gh run view 1 --log | rg \\"lake build\\"",\n  yield_time_ms: 30000\n});',
                },
            },
            {
                "timestamp": "2026-01-01T00:00:01.300Z",
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call_output",
                    "call_id": "search",
                    "output": "Script completed\nWall time 1.3 seconds",
                },
            },
            {
                "timestamp": "2026-01-01T00:00:01.300Z",
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "CommandExecution",
                        "command": ["bash", "-lc", 'gh run view 1 --log | rg "lake build"'],
                        "started_at_ms": 1767225600000,
                        "completed_at_ms": 1767225601300,
                    },
                },
            },
            {
                "timestamp": "2026-01-01T00:00:02Z",
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "call_id": "build",
                    "input": 'const r = await tools.exec_command({\n  cmd: "set -e\\nlake build\\nlake exe axioms",\n  yield_time_ms: 30000\n});',
                },
            },
            {
                "timestamp": "2026-01-01T00:00:32Z",
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call_output",
                    "call_id": "build",
                    "output": "Script running with session ID 16678\nWall time 30.0 seconds",
                },
            },
            {
                "timestamp": "2026-01-01T00:00:33Z",
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "call_id": "poll",
                    "input": 'const r = await tools.write_stdin({session_id:16678,chars:"",yield_time_ms:30000});',
                },
            },
            {
                "timestamp": "2026-01-01T00:01:03Z",
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call_output",
                    "call_id": "poll",
                    "output": "Script completed\nWall time 30.0 seconds",
                },
            },
            {
                "timestamp": "2026-01-01T00:01:04Z",
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call",
                    "name": "exec",
                    "call_id": "patch",
                    "input": 'const r = await tools.apply_patch("*** Begin Patch\\n*** End Patch");',
                },
            },
            {
                "timestamp": "2026-01-01T00:01:05Z",
                "type": "response_item",
                "payload": {"type": "custom_tool_call_output", "call_id": "patch", "output": "Done"},
            },
            {
                "timestamp": "2026-01-01T00:03:11Z",
                "type": "event_msg",
                "payload": {
                    "type": "item_completed",
                    "item": {
                        "type": "CommandExecution",
                        "command": ["bash", "-lc", "set -e\nlake build\nlake exe axioms"],
                        "started_at_ms": 1767225602000,
                        "completed_at_ms": 1767225791000,
                    },
                },
            },
        ],
    )
    modern_parsed = _parse_codex(modern)
    modern_tools = modern_parsed.tools
    assert len(modern_tools) == 3
    assert modern_tools[0].category is None
    assert modern_tools[0].seconds == 1.3
    assert modern_tools[1].category == "mixed-lean"
    assert modern_tools[1].seconds == 189
    assert modern_tools[2].mutates

    token_events = root / "token-events.jsonl"
    write_jsonl(
        token_events,
        [
            {
                "timestamp": "2026-09-29T00:00:00Z",
                "type": "turn_context",
                "payload": {"model": "gpt-6.1-sol"},
            },
            {
                "timestamp": "2026-09-29T00:00:01Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {"input_tokens": 100, "output_tokens": 10},
                        "last_token_usage": {"input_tokens": 100, "output_tokens": 10},
                    },
                },
            },
            {
                "timestamp": "2026-09-29T00:00:02Z",
                "type": "event_msg",
                "payload": {"type": "token_count", "info": None},
            },
        ],
    )
    assert _parse_codex(token_events).tokens["input_tokens"] == 100

    claude = root / "claude.jsonl"
    duplicate_usage = {
        "input_tokens": 10,
        "cache_creation_input_tokens": 100,
        "cache_read_input_tokens": 200,
        "output_tokens": 20,
        "cache_creation": {"ephemeral_1h_input_tokens": 100, "ephemeral_5m_input_tokens": 0},
    }
    write_jsonl(
        claude,
        [
            {
                "timestamp": "2026-01-01T00:00:00Z",
                "type": "assistant",
                "requestId": "request-1",
                "message": {
                    "id": "message-1",
                    "model": "claude-opus-5",
                    "usage": duplicate_usage,
                    "content": [{"type": "text", "text": "Opened PR #42"}],
                },
            },
            {
                "timestamp": "2026-01-01T00:00:01Z",
                "type": "assistant",
                "requestId": "request-1",
                "message": {
                    "id": "message-1",
                    "model": "claude-opus-5",
                    "usage": duplicate_usage,
                    "content": [{"type": "text", "text": "same message, another content block"}],
                },
            },
            {
                "timestamp": "2026-01-01T00:00:02Z",
                "type": "assistant",
                "message": {
                    "id": "message-2",
                    "model": "claude-opus-5",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "create-pr",
                            "name": "Bash",
                            "input": {"command": "scripts/gh-safe-pr-create --repo TauCetiProject/TauCeti"},
                        }
                    ],
                },
            },
            {
                "timestamp": "2026-01-01T00:00:03Z",
                "type": "user",
                "message": {
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "create-pr",
                            "content": "https://github.com/TauCetiProject/TauCeti/pull/43",
                        }
                    ]
                },
            },
            {
                "timestamp": "2026-01-01T00:00:04Z",
                "type": "assistant",
                "message": {
                    "id": "message-3",
                    "model": "claude-opus-5",
                    "content": [
                        {
                            "type": "text",
                            "text": "Submitted: https://github.com/TauCetiProject/TauCeti/pull/43",
                        }
                    ],
                },
            },
        ],
    )
    claude_parsed = _parse_claude(claude)
    assert claude_parsed.tokens["input_tokens"] == 10
    assert claude_parsed.tokens["cache_creation_input_tokens"] == 100
    assert claude_parsed.opened_pr == 43
    assert abs(_api_cost("claude", claude_parsed.model, claude_parsed.tokens) - 0.00165) < 1e-12

    review_data = root / "review-data"
    review_runs = review_data / "records/runs/42"
    review_runs.mkdir(parents=True)
    for number, (model, provider, cost, round_no) in enumerate(
        [("gpt-5.6-sol", "codex", 1.0, 1), ("claude-opus-5", "claude", 2.0, 2)]
    ):
        (review_runs / f"run-{number}.json").write_text(
            json.dumps(
                {
                    "arm": "production",
                    "dedupe_key": f"key-{number}",
                    "pr": 42,
                    "round": round_no,
                    "model": model,
                    "provider": provider,
                    "cost_usd": cost,
                    "cost_estimated": provider == "codex",
                    "started_at": "2026-07-10T00:00:00Z",
                    "usage": (
                        {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
                        if provider == "codex"
                        else {"input_tokens": 100, "output_tokens": 10}
                    ),
                    "attempts": (
                        [
                            {"cost_estimated": True, "returncode": 1, "error_kind": "transient"},
                            {
                                "cost_estimated": True,
                                "usage": {"input_tokens": 600_000, "cached_input_tokens": 0, "output_tokens": 0},
                            },
                            {
                                "cost_estimated": True,
                                "usage": {"input_tokens": 400_000, "cached_input_tokens": 0, "output_tokens": 0},
                            },
                        ]
                        if provider == "codex"
                        else []
                    ),
                }
            )
        )
    reviews = analyze_review_archive(review_data)
    assert reviews["production_runs_priced"] == 2
    assert reviews["estimated_cost_runs_repriced"] == 1
    assert reviews["review_usd_per_pr"]["mean"] == 7
    assert reviews["aggregate_attempts_priced_at_standard_rate"] == 2
    assert reviews["aggregate_attempts_above_long_context_threshold"] == 2
    assert reviews["attempts_without_usage"] == 1
    assert reviews["extra_review_rounds_per_pr"]["mean"] == 1

    local_run_dir = (
        root
        / "state"
        / "science"
        / "home"
        / ".cache"
        / "tauceti-review"
        / "account"
        / "store"
        / "TauCetiProject__TauCeti"
        / "outbox"
        / "records"
        / "runs"
        / "43"
    )
    local_run_dir.mkdir(parents=True)
    # A durable-key duplicate of an archived run is excluded.
    (local_run_dir / "duplicate.json").write_text((review_runs / "run-0.json").read_text())
    (local_run_dir / "opus55.json").write_text(
        json.dumps(
            {
                "arm": "production",
                "dedupe_key": "local-opus55",
                "pr": 43,
                "round": 1,
                "model": "claude-opus-5-5",
                "provider": "claude",
                "cost_usd": 4.0,
                "started_at": "2026-10-12T00:00:00Z",
                "usage": {"input_tokens": 100, "output_tokens": 10},
            }
        )
    )
    reviews_with_local = analyze_review_archive(review_data, root / "state")
    assert reviews_with_local["production_runs_priced"] == 3
    assert reviews_with_local["duplicates_excluded"] == 1
    assert reviews_with_local["sources"] == {"canonical_archive": 2, "worker_outboxes": 2}
    assert reviews_with_local["models"]["claude-opus-5-5"]["rubric_runs"] == 1

    synthetic_sessions = {
        "ai_sessions": {
            "preparation_prs_observed": 1,
            "priced_preparation_prs_observed": 1,
            "priced_revision_sessions_for_prepared_prs": 1,
            "revision_sessions_per_prepared_pr": 1.0,
            "transcript_date_range": ["2026-01-01", "2026-01-02"],
            "groups": {
                "sol/preparation": {
                    "priced_sessions": 2,
                    "prs_observed": 1,
                    "priced_prs_observed": 1,
                    "api_equivalent_usd_per_session": {"n": 2, "mean": 5.0},
                },
                "sol/revision": {
                    "priced_sessions": 1,
                    "prs_observed": 1,
                    "priced_prs_observed": 1,
                    "api_equivalent_usd_per_session": {"n": 1, "mean": 2.0},
                },
            },
            "model_groups": {
                "claude/claude-opus-5-5/preparation": {
                    "priced_prs_observed": 1,
                    "api_equivalent_usd_per_session": {"n": 2, "mean": 4.0},
                },
                "claude/claude-opus-5-5/revision": {
                    "api_equivalent_usd_per_session": {"n": 1, "mean": 1.0},
                },
            },
        }
    }
    synthetic_reviews = {
        "prs": 1,
        "rubric_runs_per_pr": {"mean": 2.0},
        "review_usd_per_pr": {"mean": 3.0},
        "families": {"sol": {"api_equivalent_usd_per_rubric_run": {"mean": 1.0}}},
        "models": {
            "claude-opus-5-5": {
                "rubric_runs": 10,
                "api_equivalent_usd_per_rubric_run": {"mean": 0.5},
            }
        },
    }
    ai_model = measured_ai_model(synthetic_sessions, synthetic_reviews, 100)
    assert ai_model["scenarios"]["observed"]["components_usd_per_pr"] == {
        "preparation": 10.0,
        "reviews": 3.0,
        "revisions": 2.0,
    }
    assert ai_model["scenarios"]["sol"]["usd_per_changed_loc"] == 0.14
    assert ai_model["model_scenarios"]["claude-opus-5-5"]["components_usd_per_pr"] == {
        "preparation": 8.0,
        "reviews": 1.0,
        "revisions": 1.0,
    }

assert not _mutates("exec_command", "printf '#check x' | lake env lean /dev/stdin 2>/dev/null")
assert not _mutates("exec_command", "echo problem >&2")
assert _mutates("exec_command", "printf '%s' x > TauCeti/X.lean")
assert _mutates("MultiEdit", "")
assert _category("timeout 10m lake build") == "lake-build"
assert _category("env FOO=bar nice -n 5 lake exe cache get") == "cache-get"
million_input = {"input_tokens": 1_000_000, "cached_input_tokens": 0, "output_tokens": 0}
assert _api_cost("codex", "gpt-5.6-sol", million_input, "2026-08-20") == 5
assert _api_cost("codex", "gpt-5.6-sol", million_input, "2026-08-21") == 4
assert _api_cost("codex", "gpt-5.6-terra", million_input, "2026-07-30") == 2
assert _api_cost("codex", "gpt-6-sol", million_input, "2026-09-22") == 2
assert _api_cost("codex", "gpt-6.1-sol", million_input, "2026-09-29") == 2
assert (
    _api_cost(
        "codex",
        "gpt-5.6-sol",
        {"long_input_tokens": 1_000_000, "long_cached_input_tokens": 0, "long_output_tokens": 0},
        "2026-08-20",
    )
    == 10
)
assert (
    _api_cost(
        "codex",
        "gpt-6.1-sol",
        {"input_tokens": 100_000, "cached_input_tokens": 50_000, "output_tokens": 10_000},
        "2026-09-29",
    )
    == 0.205
)
assert (
    _api_cost(
        "codex",
        "gpt-6-sol",
        {"input_tokens": 100_000, "cached_input_tokens": 0, "cache_write_input_tokens": 100_000},
        "2026-09-22",
    )
    == 0.25
)
assert _api_cost("claude", "claude-opus-5-5", million_input, "2026-09-22") == 4
# Astra is its own Codex family: an unclassified model is skipped as unpriced even with a price row.
assert _model_family("codex", "gpt-6-astra") == "astra"
assert _model_family("claude", "gpt-6-astra") is None

assert distribution([1, 100])["median"] == 50.5
assert distribution([1, 2, 10, 20])["median"] == 6

infra = infrastructure_model(
    pr_builds=4,
    pr_runner_minutes=10,
    pr_runner_vcpus=8,
    main_runner_minutes=10,
    main_runner_vcpus=2,
    pr_runner_usd_minute=0.02,
    main_runner_usd_minute=0.01,
    cache_objects=1000,
    cache_gib=1,
    retained_cache_gib=5,
    merged_prs_month=1000,
)
assert abs(infra["ci"]["vcpu_hours_per_merged_pr"] - 340 / 60) < 1e-9
assert abs(infra["ci"]["equivalent_usd_per_merged_pr"] - 0.9) < 1e-9
assert abs(infra["r2_complete_cache_fetch"]["gross_class_b_usd"] - 1001 / 1_000_000 * 0.36) < 1e-12
assert infra["r2_storage"]["usd_month_after_10_gb_free_tier"] == 0
assert infra["r2_complete_cache_fetch"]["monthly_gib"] == 5000
assert (
    abs(
        sum(component["equivalent_usd_per_merged_pr"] for component in infra["ci"]["decomposition"].values())
        - infra["ci"]["equivalent_usd_per_merged_pr"]
    )
    < 1e-12
)
renormalized = infrastructure_model(
    pr_builds=1,
    pr_runner_minutes=1,
    pr_runner_vcpus=1,
    main_runner_minutes=1,
    main_runner_vcpus=1,
    pr_runner_usd_minute=1,
    main_runner_usd_minute=1,
    cache_objects=0,
    cache_gib=0,
    retained_cache_gib=9.5,
    pr_component_shares=(2, 3, 5),
    main_component_shares=(1, 1, 2),
)
assert (
    abs(
        sum(component["equivalent_usd_per_merged_pr"] for component in renormalized["ci"]["decomposition"].values()) - 2
    )
    < 1e-12
)
assert renormalized["r2_storage"]["usd_month_after_10_gb_free_tier"] > 0
try:
    infrastructure_model(
        pr_builds=1,
        pr_runner_minutes=1,
        pr_runner_vcpus=1,
        main_runner_minutes=1,
        main_runner_vcpus=1,
        pr_runner_usd_minute=1,
        main_runner_usd_minute=1,
        cache_objects=0,
        cache_gib=0,
        retained_cache_gib=0,
        pr_component_shares=(0, 0, 0),
    )
    raise AssertionError("all-zero component shares should fail")
except ValueError:
    pass

loc = loc_cost_model(
    infra,
    ai_usd_per_changed_loc=0.077,
    changed_loc_per_pr=100,
    changed_per_net_loc=1.1,
    reference_repo_loc=1_000_000,
    current_repo_loc=2_000_000,
    projection_locs=[1_000_000, 10_000_000],
)
scaling = loc["best_scaling_scenario"]
at_reference = loc["reference_usd_per_changed_loc"]
assert (
    abs(
        scaling["marginal_intercept_usd"]
        + scaling["marginal_slope_usd_per_existing_loc"] * 1_000_000
        - at_reference["total"]
    )
    < 1e-12
)
at_current = loc["current_usd_per_changed_loc"]
assert loc["current_repo_loc"] == 2_000_000
assert (
    abs(
        scaling["marginal_intercept_usd"]
        + scaling["marginal_slope_usd_per_existing_loc"] * 2_000_000
        - at_current["total"]
    )
    < 1e-12
)
assert abs(at_current["ci_repository"] - 2 * at_reference["ci_repository"]) < 1e-12
assert abs(at_current["r2_repository"] - 2 * at_reference["r2_repository"]) < 1e-12
current_ci = loc["current_ci"]
for key in ("runner_minutes_per_merged_pr", "vcpu_hours_per_merged_pr", "equivalent_usd_per_merged_pr"):
    assert abs(current_ci[key] - infra["ci"][key] - infra["ci"]["decomposition"]["repository"][key]) < 1e-12
assert (
    abs(
        current_ci["equivalent_usd_per_merged_pr"]
        - 100 * sum(at_current[key] for key in ("ci_fixed", "ci_touched", "ci_repository"))
    )
    < 1e-12
)
for name in ("fixed", "touched"):
    assert (
        current_ci["decomposition"][name]["runner_minutes_per_merged_pr"]
        == infra["ci"]["decomposition"][name]["runner_minutes_per_merged_pr"]
    )
# The CI estimate at the current size needs no AI figure, and matches the LOC model's copy.
assert current_ci_model(infra, reference_repo_loc=1_000_000, current_repo_loc=2_000_000) == current_ci
assert current_ci["current_repo_loc"] == 2_000_000

model_groups = {
    "codex/gpt-6-sol/preparation": {
        "sessions": 1,
        "priced_sessions": 1,
        "api_equivalent_usd_per_session": distribution([1]),
    },
    "codex/gpt-6.1-sol/preparation": {
        "sessions": 1,
        "priced_sessions": 1,
        "api_equivalent_usd_per_session": distribution([9]),
    },
    "claude/<unknown>/revision": {
        "sessions": 1,
        "priced_sessions": 0,
        "api_equivalent_usd_per_session": distribution([]),
    },
}
formatted = format_report(
    {
        **report,
        "ai_sessions": {**report["ai_sessions"], "model_groups": model_groups},
        "ai_reviews": {"available": False},
        "ai_cost_model": None,
        "infrastructure": infra,
        "current_ci": current_ci,
        "loc_cost": loc,
    }
)
assert "codex/gpt-6-sol/preparation: n=1, median=$1.00" in formatted
assert "codex/gpt-6.1-sol/preparation: n=1, median=$9.00" in formatted
assert "claude/<unknown>/revision: 0/1 sessions priced" in formatted
assert "  sol/preparation:" not in formatted
assert "CI model at current N=2.000e+06:" in formatted
assert "calibration N=" not in formatted
assert f"${current_ci['equivalent_usd_per_merged_pr']:.2f} equivalent compute" in formatted
projection = loc["projections"][0]
expected_total = scaling["integrated_linear_usd"] * 1_000_000 + scaling["integrated_quadratic_usd"] * 1_000_000**2
assert abs(projection["changed_loc"]["no_churn_cumulative_usd"] - expected_total) < 1e-9
assert (
    abs(projection["net_retained_loc"]["cumulative_usd"] - projection["changed_loc"]["no_churn_cumulative_usd"] * 1.1)
    < 1e-9
)
assert abs(scaling["retained_integrated_linear_usd"] - scaling["integrated_linear_usd"] * 1.1) < 1e-12
assert "LOC cost: omitted" not in formatted

# A local sample that prices no AI scenario has no LOC model; the CI headline still prints.
without_ai = format_report(
    {
        **report,
        "ai_sessions": {**report["ai_sessions"], "model_groups": model_groups},
        "ai_reviews": {"available": False},
        "ai_cost_model": None,
        "infrastructure": infra,
        "current_ci": current_ci,
    }
)
assert "CI model at current N=2.000e+06:" in without_ai
assert f"${current_ci['equivalent_usd_per_merged_pr']:.2f} equivalent compute" in without_ai
assert "LOC cost at the current repository size" not in without_ai
assert "LOC cost: omitted" in without_ai

print("cost model: PASS")
