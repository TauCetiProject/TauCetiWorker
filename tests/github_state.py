#!/usr/bin/env python3
"""Service age independence, conditional results, outage fallback, and cutoff configuration."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import http.client
import io
import json
import os
import sys
import tempfile
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tauceti_worker import github_state as state
from tauceti_worker import github_transport as transport
from tauceti_worker.cli import build_parser
from tauceti_worker.config import max_open_prs, positive_integer
from tauceti_worker.survey import Survey
from tauceti_worker.worker_manager import WorkersError, WorkerSpec

for value in (True, False, 0, -1, 1.5, "1.5", "invalid", "0"):
    try:
        positive_integer(value)
    except ValueError:
        pass
    else:
        raise AssertionError(value)
assert positive_integer("128") == 128
with patch.dict(os.environ, {"TAUCETI_MAX_OPEN_PRS": "128"}):
    assert max_open_prs() == 128 and Survey("test").max_open_prs == 128
    sv = Survey("test", max_open_prs=128)
    with patch("tauceti_worker.survey.roadmap_open_count", return_value=127):
        sv.rescope_roadmap()
        assert not sv.roadmap_backpressure
    with patch("tauceti_worker.survey.roadmap_open_count", return_value=128):
        sv.rescope_roadmap()
        assert sv.roadmap_backpressure
spec = WorkerSpec.from_dict(
    {
        "id": "science",
        "max_open_prs": 128,
        "github_state_url": "https://state.test",
        "github_state_token_file": "/private/token",
    },
    0,
)
assert spec.as_dict()["max_open_prs"] == 128 and "--max-open-prs" in spec.work_argv()
assert WorkerSpec.from_dict(spec.as_dict(), 0).fingerprint() == spec.fingerprint()
for value in (True, 0, -1, 1.2, "128"):
    try:
        WorkerSpec.from_dict({"id": "science", "max_open_prs": value}, 0)
    except WorkersError:
        pass
    else:
        raise AssertionError(value)
assert build_parser().parse_args(["work", "--max-open-prs", "128"]).max_open_prs == 128

# Old runtimes persisted a hash without the applied definition. This must still protect paid work.
from tauceti_worker.worker_manager import _defer_read_policy_reload

old = WorkerSpec(id="busy")
new = WorkerSpec(id="busy", max_open_prs=128)
assert _defer_read_policy_reload(new, {"spec_hash": old.fingerprint(), "state": "reviewing"})
assert _defer_read_policy_reload(new, {"applied_spec": old.as_dict(), "state": "reviewing"})
assert _defer_read_policy_reload(new, {"spec_hash": "unknown", "state": "authoring"})


class Response(io.BytesIO):
    def __init__(self, payload, etag='"1"'):
        super().__init__(json.dumps(payload).encode())
        self.headers = {"ETag": etag}


# Unconfigured Tau Ceti workers read the public mirror without a per-machine secret.
with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": tmp}):
    for key in ("TAUCETI_GITHUB_STATE_URL", "TAUCETI_GITHUB_STATE_TOKEN_FILE", "TAUCETI_REPO"):
        os.environ.pop(key, None)
    assert state.enabled()
    from tauceti_worker import work_units

    with patch("tauceti_worker.github_transport.observed_budget", return_value={"graphql": (0, 9999999999)}):
        work_units._check_stage_read_quota("review")
    # Mirrored workers continue with unknown quota or a low direct read pool,
    # but recorded REST exhaustion stops a paid launch until the existing reset.
    from tauceti_worker import loop
    from tauceti_worker.config import GitHubUnavailable

    for budget, expected_launch in [
        ({}, True),
        ({"graphql": (0, 9999999999)}, True),
        ({"core": (1, 9999999999)}, True),
        ({"core": (0, 9999999999)}, False),
    ]:
        with (
            patch.object(loop, "api_mode", return_value=False),
            patch.object(loop, "choose_model", return_value=("codex", {})),
            patch.object(loop, "github_budget", side_effect=AssertionError("no quota probe needed")),
            patch("tauceti_worker.github_transport.scope", return_value="fixture"),
            patch("tauceti_worker.github_transport.observed_budget", return_value=budget),
            patch.object(loop, "run_round_subprocess", side_effect=KeyboardInterrupt) as launch,
            patch.object(loop.time, "sleep", side_effect=KeyboardInterrupt),
        ):
            loop.cmd_loop(
                SimpleNamespace(ignore_quota=False, bubble=False, quota_cmd=None),
                SimpleNamespace(wid="default-state-test"),
                only=["review"],
                agent="codex",
            )
            assert launch.called is expected_launch
            try:
                work_units._check_stage_read_quota("review")
            except GitHubUnavailable as error:
                assert not expected_launch and 9999999999 <= error.retry_at <= 9999999999 + 120
            else:
                assert expected_launch
    # Plain gh-auth workers retain their pre-existing probe because no token
    # identity is available for local observations. Failure stays nonblocking.
    for budget, expected_launch in [
        (None, True),
        ({"core": (1, 9999999999), "graphql": (0, 9999999999)}, True),
        ({"core": (0, 9999999999)}, False),
    ]:
        with (
            patch.object(loop, "api_mode", return_value=False),
            patch.object(loop, "choose_model", return_value=("codex", {})),
            patch("tauceti_worker.github_transport.scope", return_value=None),
            patch.object(loop, "github_budget", return_value=budget) as probe,
            patch.object(loop, "run_round_subprocess", side_effect=KeyboardInterrupt) as launch,
            patch.object(loop.time, "sleep", side_effect=KeyboardInterrupt),
        ):
            loop.cmd_loop(
                SimpleNamespace(ignore_quota=False, bubble=False, quota_cmd=None),
                SimpleNamespace(wid="unconfigured-account-test"),
                only=["review"],
                agent="codex",
            )
            probe.assert_called_once()
            assert launch.called is expected_launch
    public = {
        "version": 1,
        "repository": state.PUBLIC_REPOSITORY,
        "operation": "issue_comments",
        "status": "ok",
        "complete": True,
        "revision": 1,
        "observed_at": 1,
        "verified_at": 1,
        "data": [{"id": "123", "body": "mirrored"}],
    }
    with patch.object(state.urllib.request, "urlopen", return_value=Response(public)) as fetch:
        assert state.read(state.PUBLIC_REPOSITORY, "issue_comments", number=7) == (
            True,
            [{"id": 123, "body": "mirrored"}],
        )
        request = fetch.call_args.args[0]
        assert request.full_url.startswith(state.DEFAULT_URL + "/v1/query?")
        assert not request.has_header("Authorization")
    with (
        patch.dict(os.environ, {"TAUCETI_GITHUB_STATE_URL": ""}),
        patch.object(state.urllib.request, "urlopen") as fetch,
    ):
        assert not state.enabled()
        assert state.read(state.PUBLIC_REPOSITORY, "issue_comments", number=7) == (False, None)
        fetch.assert_not_called()
    with (
        patch.dict(os.environ, {"TAUCETI_REPO": "other/private"}),
        patch.object(state.urllib.request, "urlopen") as fetch,
    ):
        assert state.read("other/private", "issue_comments", number=7) == (False, None)
        fetch.assert_not_called()
    with patch.object(
        state.urllib.request,
        "urlopen",
        side_effect=urllib.error.HTTPError(state.DEFAULT_URL, 401, "unavailable", {}, io.BytesIO(b"{}")),
    ) as rejected:
        assert state.read(state.PUBLIC_REPOSITORY, "issue_comments", number=8) == (False, None)
        assert state.last_failure()["reason"] == "public_read_unavailable"
        assert rejected.call_count == 1
    assert state.read("other/private", "issue_comments", number=7) == (False, None)
    assert state.last_failure() is None
    with (
        patch.dict(os.environ, {"TAUCETI_GITHUB_STATE_URL": "https://custom.test"}),
        patch.object(state.urllib.request, "urlopen") as fetch,
    ):
        assert state.read(state.PUBLIC_REPOSITORY, "issue_comments", number=7) == (False, None)
        assert state.last_failure()["reason"] == "client_auth_configuration"
        fetch.assert_not_called()
    with (
        patch.dict(os.environ, {"TAUCETI_GITHUB_STATE_TOKEN_FILE": tmp + "/missing"}),
        patch.object(state.urllib.request, "urlopen") as fetch,
    ):
        assert state.read(state.PUBLIC_REPOSITORY, "issue_comments", number=7) == (False, None)
        assert state.last_failure()["reason"] == "client_auth_configuration"
        fetch.assert_not_called()
    # TauCetiRoadmap is not mirrored: a configured client goes to GitHub without asking, so the
    # server's answer for a removed repository cannot set the host's fallback marker.
    roadmap_token = Path(tmp) / "roadmap-token"
    roadmap_token.write_text("client-token\n")
    with (
        patch.dict(os.environ, {"TAUCETI_GITHUB_STATE_TOKEN_FILE": str(roadmap_token)}),
        patch.object(state.urllib.request, "urlopen") as fetch,
        patch.object(state, "_unavailable", side_effect=AssertionError("not a failure")),
    ):
        for repository in ("TauCetiProject/TauCetiRoadmap", "taucetiproject/taucetiroadmap"):
            assert state.read(repository, "open_issues") == (False, None)
            assert state.refresh_pr(repository, 7, "a" * 40)["status"] == "unavailable"
        assert state.last_failure() is None
        fetch.assert_not_called()

    # A public 429 is shared across operations, then expires without an operator.
    with tempfile.TemporaryDirectory() as limited, patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": limited}):
        now = time.time()
        rejected = urllib.error.HTTPError(state.DEFAULT_URL, 429, "limited", {"Retry-After": "60"}, io.BytesIO(b"{}"))
        with patch.object(state.urllib.request, "urlopen", side_effect=rejected) as fetch:
            assert state.read(state.PUBLIC_REPOSITORY, "issue_comments", number=9) == (False, None)
            assert not fetch.call_args.args[0].has_header("Authorization")
            assert state.read(state.PUBLIC_REPOSITORY, "pr", number=9) == (False, None)
            assert fetch.call_count == 1
            assert state.last_failure()["actionable"] is False
        with (
            patch.object(state.time, "time", return_value=now + 61),
            patch.object(state.urllib.request, "urlopen", return_value=Response(public)) as fetch,
        ):
            assert state.read(state.PUBLIC_REPOSITORY, "issue_comments", number=9)[0]
            assert fetch.call_count == 1
            assert state.last_failure() is None


with (
    tempfile.TemporaryDirectory() as tmp,
    patch.dict(
        os.environ,
        {
            "GH_TOKEN": "fake",
            "TAUCETI_GITHUB_SHARED_DIR": tmp,
            "TAUCETI_GITHUB_STATE_URL": "https://state.test",
            "TAUCETI_GITHUB_STATE_TOKEN_FILE": tmp + "/token",
        },
    ),
):
    Path(tmp + "/token").write_text("client-secret")
    observed = {
        "version": 1,
        "repository": "org/repo",
        "operation": "workflow_jobs",
        "status": "ok",
        "complete": False,
        "coverage": "webhook_observed",
        "revision": 1,
        "data": [{"id": "9"}],
    }
    with patch.object(state.urllib.request, "urlopen", return_value=Response(observed)):
        assert state.read("org/repo", "workflow_jobs", id="77") == (False, None)
    with patch.object(state.urllib.request, "urlopen", return_value=Response(observed)) as fetch:
        available, result = state.read_workflow_jobs("org/repo", 77, allow_observed=True)
        assert available and result["complete"] is False and result["coverage"] == "webhook_observed"
        assert "allow_observed=true" in fetch.call_args.args[0].full_url
    payload = {
        "version": 1,
        "repository": "org/repo",
        "operation": "issue_comments",
        "status": "ok",
        "complete": True,
        "revision": 1,
        "observed_at": 1,
        "verified_at": 1,
        "data": [{"id": "123", "body": "old-but-newest-available"}],
    }
    # The real mirror returned a complete 5KB history in 3.58s. The old
    # 2.4s per-attempt timeout abandoned it twice and opened the shared circuit.
    clock = [0.0]

    def healthy_slow_read(request, timeout):
        assert timeout == state.READ_PAGE_SECONDS
        clock[0] += 3.6
        return Response(payload)

    with (
        patch.object(state.time, "monotonic", side_effect=lambda: clock[0]),
        patch.object(state.urllib.request, "urlopen", side_effect=healthy_slow_read) as fetch,
    ):
        assert state.read("org/repo", "issue_comments", number=7)[0]
        assert fetch.call_count == 1

    def stalled_read(request, timeout):
        clock[0] += timeout
        raise TimeoutError("timed out")

    with (
        patch.object(state.time, "monotonic", side_effect=lambda: clock[0]),
        patch.object(state.urllib.request, "urlopen", side_effect=stalled_read) as fetch,
    ):
        assert state.read("org/repo", "issue_comments", number=7) == (False, None)
        assert fetch.call_count == 1, "a stalled read must exhaust the page budget, not retry with a fresh one"
        assert clock[0] == 3.6 + state.READ_PAGE_SECONDS
    with patch.object(state.urllib.request, "urlopen", return_value=Response(payload)) as fetch:
        available, rows = state.read("org/repo", "issue_comments", number=7)
        assert available and rows[0]["id"] == 123 and fetch.call_count == 1
    with patch.object(
        state.urllib.request,
        "urlopen",
        side_effect=urllib.error.HTTPError("https://state.test", 401, "outside repository scope", {}, None),
    ):
        for _ in range(3):
            assert state.read("org/private", "issue_comments", number=7) == (False, None)
    with patch.object(state.urllib.request, "urlopen", return_value=Response(payload)) as fetch:
        assert state.read("org/repo", "issue_comments", number=7)[0] and fetch.call_count == 1
    with patch.object(
        state.urllib.request,
        "urlopen",
        side_effect=urllib.error.HTTPError("https://state.test", 304, "unchanged", {}, None),
    ) as fetch:
        assert state.read("org/repo", "issue_comments", number=7)[0]
        assert fetch.call_args.args[0].get_header("If-none-match") == '"1"'
    # A force context still contacts the server and accepts its newest, arbitrarily aged result.
    with (
        transport.read_context(fresh=True),
        patch.object(state.urllib.request, "urlopen", return_value=Response(payload)) as fetch,
    ):
        assert state.read("org/repo", "issue_comments", number=7)[0] and fetch.call_count == 1
    with patch.object(
        state.urllib.request, "urlopen", return_value=Response({**payload, "status": "unavailable", "complete": False})
    ):
        assert state.read("org/repo", "issue_comments", number=7) == (False, None)
    with patch.object(state.urllib.request, "urlopen", side_effect=OSError("offline")) as fetch:
        for _ in range(3):
            assert state.read("org/repo", "issue_comments", number=7) == (False, None)
        calls = fetch.call_count
        assert state.read("org/repo", "issue_comments", number=7) == (False, None) and fetch.call_count == calls
    assert "client-secret" not in (Path(tmp) / "requests.jsonl").read_text()
    # Healthy pagination can take longer than the initial outage deadline.
    clock = [0.0]

    def paginated(request, **kwargs):
        clock[0] += 2
        params = state.urllib.parse.parse_qs(state.urllib.parse.urlsplit(request.full_url).query)
        offset = int(params.get("cursor", ["page:0"])[0].split(":")[1])
        page = {**payload, "data": [{"id": str(offset + 1)}]}
        if offset < 2:
            page["cursor"] = f"page:{offset + 1}"
        return Response(page)

    # A different query avoids the earlier deliberate outage circuit.
    Path(tmp + "/token").write_text("pagination-client")
    with (
        patch.object(state.time, "monotonic", side_effect=lambda: clock[0]),
        patch.object(state.urllib.request, "urlopen", side_effect=paginated),
    ):
        available, rows = state.read("org/repo", "issue_comments", number=7)
        assert available and [r["id"] for r in rows] == [1, 2, 3] and clock[0] > 5
    for i, error in enumerate((http.client.IncompleteRead(b"partial"), http.client.BadStatusLine("invalid"))):
        Path(tmp + "/token").write_text("broken-http-" + str(i))
        with patch.object(state.urllib.request, "urlopen", side_effect=error):
            assert state.read("org/repo", "issue_comments", number=7) == (False, None)
    Path(tmp + "/token").write_text("malformed-json-client")
    with patch.object(state.urllib.request, "urlopen", side_effect=lambda *_a, **_kw: Response([])):
        assert state.read("org/repo", "issue_comments", number=7) == (False, None)
    # A cold survey snapshot takes 5-6s to build its first page; that is a success, not an outage.
    clock = [0.0]
    budgets = []

    def cold_survey(request, timeout):
        budgets.append(timeout)
        clock[0] += 6
        return Response({**payload, "operation": "survey", "data": [{"id": "1"}]})

    Path(tmp + "/token").write_text("cold-survey-client")
    with (
        patch.object(state.time, "monotonic", side_effect=lambda: clock[0]),
        patch.object(state.urllib.request, "urlopen", side_effect=cold_survey),
    ):
        assert state.read("org/repo", "survey")[0]
        assert budgets == [state.READ_PAGE_SECONDS]
    assert state.PROBE_LEASE > state.READ_PAGE_SECONDS, "a recovery probe must outlive the page it covers"
# `workers add` declares the state flags with a None default; an unset one leaves this process's
# configuration alone instead of crashing, and an explicit one still applies.
from tauceti_worker import cli

with patch.object(cli, "cmd_workers", return_value=0), patch.dict(os.environ):
    os.environ.pop("TAUCETI_GITHUB_STATE_TOKEN_FILE", None)
    os.environ["TAUCETI_GITHUB_STATE_URL"] = "https://inherited.test"
    assert cli.main(["workers", "add", "foo"]) == 0
    assert os.environ["TAUCETI_GITHUB_STATE_URL"] == "https://inherited.test"
    assert "TAUCETI_GITHUB_STATE_TOKEN_FILE" not in os.environ
    argv = ["workers", "add", "foo", "--github-state-url", "", "--github-state-token-file", "/private/token"]
    assert cli.main(argv) == 0
    assert os.environ["TAUCETI_GITHUB_STATE_URL"] == ""
    assert os.environ["TAUCETI_GITHUB_STATE_TOKEN_FILE"] == str(Path("/private/token").resolve())
print("PASS: shared-state freshness, fallback, conditional reads and configurable cutoff")
