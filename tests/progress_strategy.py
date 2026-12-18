#!/usr/bin/env python3
"""progress_strategy, progress_max_open and progress_skip: unset is today's plan and due check;
`threshold` polls `plan` on its own timer under the account's open-report limit."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tauceti_worker import cli, config
from tauceti_worker import progress_publication as publication
from tauceti_worker import work_units as wu
from tauceti_worker.config import Die
from tauceti_worker.constants import (
    EX_NOPROGRESS,
    PROGRESS_ATTEMPT_GAP,
    PROGRESS_ERROR_KEY,
    PROGRESS_FLAGS_KEY,
    PROGRESS_POLL,
    PROGRESS_TTL,
)
from tauceti_worker.github import GitHubError
from tauceti_worker.survey import progress_due

SHA = "b" * 40
PLAN = {
    "roadmap": "Area",
    "from_sha": "c" * 40,
    "to_sha": SHA,
    "prs": [1],
    "status_path": "Area/STATUS.md",
    "progress_path": "Area/PROGRESS.md",
}
FACTS = {"docs_sha": SHA, "to_sha": SHA, "declarations": [{"name": "A.t"}]}
SETTINGS = ("TAUCETI_PROGRESS_STRATEGY", "TAUCETI_PROGRESS_MAX_OPEN", "TAUCETI_PROGRESS_SKIP")
REJECTED = (
    "usage: tauceti-progress plan [-h]\ntauceti-progress plan: error: unrecognized arguments: --strategy threshold"
)


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    with contextlib.suppress(OSError):  # a zombie is dead, whoever reaps it
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    return True


class ProgressStrategyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work = self.root / "progress/work"
        self.work.mkdir(parents=True)
        self.roadmap = self.root / "progress/roadmap"
        (self.roadmap / ".git").mkdir(parents=True)
        self.table = self.root / "progress/table.json"
        self.cfg = SimpleNamespace(state=self.root, logdir=self.root / "logs", checkout=self.root / "code")
        self.values = {}
        self.counters = SimpleNamespace(
            read=lambda key: self.values.get(key, 0),
            write=lambda key, value: self.values.__setitem__(key, value),
            incr=lambda key: self.values.__setitem__(key, self.values.get(key, 0) + 1),
        )
        self.worker = SimpleNamespace(cfg=self.cfg, counters=self.counters)
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in SETTINGS:
            os.environ.pop(name, None)
        self.plans, self.open_reports, self.listings = [], [], 0
        self.plan_result = lambda args: self.wrote(args)
        self.while_writing, self.on_publish = None, None

    def wrote(self, args, roadmap="Area"):
        Path(args[args.index("--out") + 1]).write_text(json.dumps({**PLAN, "roadmap": roadmap}))
        return subprocess.CompletedProcess([], 0, "wrote plan", "")

    def not_due(self, next_qualifies_at, message="not due: no roadmap qualifies yet: 2 have new pull requests"):
        def result(args):
            self.assertFalse(self.table.exists(), "the previous plan's table is removed before each plan")
            if next_qualifies_at != "absent":
                self.table.write_text(
                    json.dumps({"version": 1, "chosen": None, "next_qualifies_at": next_qualifies_at})
                )
            return subprocess.CompletedProcess([], EX_NOPROGRESS, "", f"Updating registry\n{message}\n")

        return result

    def run_tool(self, stage, *args, capture=False, docs_cache=None):
        if stage == "plan":
            self.plans.append(list(args))
            return self.plan_result(args)
        Path(args[args.index("--out") + 1]).write_text(json.dumps(FACTS))
        return subprocess.CompletedProcess([], 0, "", "")

    def prepare(self):
        with patch.object(wu.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
            return wu._prepare_progress(self.worker, self.run_tool, self.roadmap, self.work)

    def due(self, *, at=None):
        """The survey's verdict, with the `due` subcommand counted and answering "due"."""
        answer = subprocess.CompletedProcess([], 0, "due: cadence elapsed", "")
        with contextlib.ExitStack() as stack:
            tool = stack.enter_context(patch("tauceti_worker.survey.subprocess.run", return_value=answer))
            if at is not None:
                stack.enter_context(patch("tauceti_worker.survey.time.time", return_value=at))
            return (*progress_due(self.cfg, self.counters), tool.call_count)

    def round(self, *, retained=None, listing=None, apply=0, worker=None, claimed=False, receipts=False):
        """One `_do_progress_inner`, with GitHub, git, the tool and the writer stubbed; `claimed`,
        the whole `do_progress` with its host lock and the real claim.sh; `receipts`, with the real
        publication receipts in the worker's state."""

        def pr_list(_self, fields, *, author=None, state="open", limit=200):
            self.listings += 1
            self.assertEqual((fields, author, state), (["number", "headRefName"], "fixture", "open"))
            if listing is not None:
                raise listing
            return self.open_reports[:limit]

        def execute(args, **kwargs):
            if args[0] == "git":
                return subprocess.CompletedProcess(args, 0, "", "")
            if args[1] in ("plan", "facts"):
                return self.run_tool(args[1], *args[2:], capture=True, docs_cache=kwargs["env"]["TAUCETI_DOCS_CACHE"])
            return subprocess.CompletedProcess(args, 0, "writer prompt", "")

        def writer(directory, *_args, **_kwargs):
            if self.while_writing:
                self.while_writing()
            (Path(directory) / "status-body.md").write_text("status")
            (Path(directory) / "section-body.md").write_text("section")
            return 0

        receipt_stubs = [
            (publication, "retained", retained),
            (publication, "save", {}),
            (publication, "defer", retained or {}),
        ]
        with contextlib.ExitStack() as stack:
            for obj, attr, value in (
                *([] if receipts else receipt_stubs),
                (publication, "parked_window", None),
                (wu, "prepare_checkout", True),
                (wu, "fill_prompt", "prompt"),
                (wu, "me", "fixture"),
            ):
                stack.enter_context(patch.object(obj, attr, return_value=value))
            self.applied = stack.enter_context(
                patch.object(wu, "_apply_prepared_progress", side_effect=self.on_publish, return_value=apply)
            )
            stack.enter_context(patch.object(wu.GitHub, "pr_list", pr_list))
            stack.enter_context(patch.object(wu, "progress_argv", side_effect=lambda _state, *args: ["tool", *args]))
            stack.enter_context(patch.object(wu.subprocess, "run", side_effect=execute))
            stack.enter_context(patch.object(wu, "run_agent_host", side_effect=writer))
            opts = SimpleNamespace(agent_name="fixture", work_model="fixture")
            if claimed:
                return wu.do_progress(worker or self.worker, None, None, opts, None)
            return wu._do_progress_inner(worker or self.worker, opts)

    # ------------------------------------------------------------------ unset

    def test_unset_plans_and_asks_due_as_before(self):
        self.assertIsNotNone(self.prepare())
        self.assertEqual(
            self.plans[0][:8],
            [
                "--roadmap-dir",
                str(self.roadmap),
                "--roadmap-ref",
                "origin/main",
                "--code-dir",
                str(self.cfg.checkout),
                "--min-prs",
                "25",
            ],
        )
        self.assertEqual(self.plans[0][8:10], ["--label-cache", str(wu.progress_host_dir() / "label-cache.json")])
        self.assertEqual((self.plans[0][10], len(self.plans[0])), ("--out", 12))
        self.assertEqual(self.due(), (True, "due: cadence elapsed", 1))
        self.assertEqual(self.round(), 0)
        self.assertEqual(self.listings, 0, "the open-report limit belongs to the threshold strategy")
        self.assertGreater(self.values["progress-attempt-ts"], 0)

    def test_unset_not_due_keeps_the_due_cache_delay(self):
        self.plan_result = self.not_due("absent")
        before = time.time()
        self.assertIsNone(self.prepare())
        self.assertAlmostEqual(self.values["progress-mechanical-retry-at"], before + PROGRESS_TTL, delta=5)
        self.assertNotIn("progress-poll-at", self.values)

    def test_unset_exit_2_is_an_ordinary_mechanical_failure(self):
        self.plan_result = lambda args: subprocess.CompletedProcess([], 2, "", REJECTED)
        with self.assertRaisesRegex(Die, "tauceti-progress plan failed"):
            self.prepare()
        self.assertNotIn(PROGRESS_FLAGS_KEY, self.values)
        self.assertEqual(self.values[PROGRESS_ERROR_KEY], 1)

    # ------------------------------------------------------------------ threshold: the plan and its timer

    def test_threshold_plan_flags_and_skip_list(self):
        os.environ["TAUCETI_PROGRESS_STRATEGY"] = "threshold"
        os.environ["TAUCETI_PROGRESS_SKIP"] = " Beta, -Alpha ,,Beta"
        self.assertIsNotNone(self.prepare())
        args = self.plans[0]
        self.assertNotIn("--min-prs", args)
        self.assertEqual(args[args.index("--strategy") + 1], "threshold")
        self.assertEqual(args[args.index("--table") + 1], str(self.table))
        self.assertEqual(args.count("--label-cache"), 1)
        self.assertEqual(args[args.index("--label-cache") + 1], str(wu.progress_host_dir() / "label-cache.json"))
        self.assertEqual([a for a in args if a.startswith("--skip-area")], ["--skip-area=-Alpha", "--skip-area=Beta"])
        self.assertEqual(args[-2], "--out")

    def test_skip_list_reaches_the_default_plan(self):
        os.environ["TAUCETI_PROGRESS_SKIP"] = "Beta"
        self.assertIsNotNone(self.prepare())
        self.assertEqual(self.plans[0][6:9], ["--min-prs", "25", "--skip-area=Beta"])
        self.assertNotIn("--strategy", self.plans[0])

    def test_threshold_survey_never_runs_due(self):
        os.environ["TAUCETI_PROGRESS_STRATEGY"] = "threshold"
        due, reason, calls = self.due()
        self.assertTrue(due)
        self.assertIn("threshold", reason)
        self.assertEqual(calls, 0)
        # A fresh cached verdict from the default strategy is not this strategy's answer.
        cache = self.root / "cache/progress-due.json"
        cache.parent.mkdir()
        cache.write_text(json.dumps({"due": False, "reason": "not due: cadence"}))
        self.assertTrue(self.due()[0])

    def test_threshold_waits_for_the_time_the_table_names(self):
        os.environ["TAUCETI_PROGRESS_STRATEGY"] = "threshold"
        now = time.time()
        for named, expected in (
            (iso(now + 1500), 1500),
            (iso(now + 10 * PROGRESS_POLL), PROGRESS_POLL),
            (iso(now - 60), PROGRESS_TTL),
            (None, PROGRESS_POLL),
            ("absent", PROGRESS_POLL),
            ("soon", PROGRESS_POLL),
        ):
            self.values.clear()
            self.values["progress-mechanical-retry-at"] = int(now) + PROGRESS_ATTEMPT_GAP
            self.table.write_text("{}")
            self.plan_result = self.not_due(named)
            self.assertIsNone(self.prepare())
            self.assertAlmostEqual(self.values["progress-poll-at"], now + expected, delta=5, msg=named)
            self.assertEqual(self.values["progress-mechanical-retry-at"], 0, "the reservation gives way to the poll")
        due, reason, calls = self.due()
        self.assertFalse(due)
        self.assertIn("no roadmap qualifies yet: 2 have new pull requests; next plan after", reason)
        self.assertNotIn("not due:", reason)
        self.assertEqual(calls, 0)
        self.assertEqual(self.due(at=self.values["progress-poll-at"] + 1)[::2], (True, 0))

    def test_threshold_keeps_the_gap_and_the_error_limit_for_failures(self):
        os.environ["TAUCETI_PROGRESS_STRATEGY"] = "threshold"
        self.values["progress-attempt-ts"] = int(time.time()) - 60
        self.assertIn("waiting out the attempt gap", self.due()[1])
        self.values["progress-attempt-ts"] = 0
        self.values[PROGRESS_ERROR_KEY] = 3
        self.assertIn("backing off", self.due()[1])

    def test_threshold_publication_clears_the_attempt_gap(self):
        def tool(*_args, **_kwargs):
            return subprocess.CompletedProcess([], 0, "https://example.invalid/pull/1", "")

        for strategy, expected in ((None, 123), ("threshold", 0)):
            os.environ.pop("TAUCETI_PROGRESS_STRATEGY", None)
            if strategy:
                os.environ["TAUCETI_PROGRESS_STRATEGY"] = strategy
            self.values["progress-attempt-ts"] = 123
            with patch.object(publication, "complete"):
                self.assertEqual(wu._apply_prepared_progress(self.worker, tool, self.roadmap, self.work, {}), 0)
            self.assertEqual(self.values["progress-attempt-ts"], expected, strategy)

    def test_threshold_refused_window_keeps_the_attempt_gap(self):
        def tool(*_args, **_kwargs):
            return subprocess.CompletedProcess([], EX_NOPROGRESS, "", "this window was already proposed and closed")

        os.environ["TAUCETI_PROGRESS_STRATEGY"] = "threshold"
        self.values["progress-attempt-ts"] = 123
        with patch.object(publication, "complete"), self.assertRaises(wu.NoProgress):
            wu._apply_prepared_progress(self.worker, tool, self.roadmap, self.work, {})
        self.assertEqual(self.values["progress-attempt-ts"], 123)

    # ------------------------------------------------------------------ threshold: the open-report limit

    def test_threshold_holds_at_the_open_report_limit(self):
        os.environ["TAUCETI_PROGRESS_STRATEGY"] = "threshold"
        self.open_reports = [
            {"number": 31, "headRefName": "progress/aaaaaaa-bbbbbbb/Area"},
            {"number": 12, "headRefName": "roadmap/unrelated-worker1"},
            {"number": 7, "headRefName": "progress/ccccccc-ddddddd/Other"},
        ]
        before = time.time()
        self.assertIsNone(self.round())
        self.assertEqual((self.plans, self.listings), ([], 1))
        self.assertNotIn("progress-mechanical-retry-at", self.values, "a held round reserves nothing")
        self.assertAlmostEqual(self.values["progress-poll-at"], before + PROGRESS_TTL, delta=5)
        reason = self.due()[1]
        self.assertIn("2 report(s) of this account open (#7, #31), the limit is 2", reason)

        os.environ["TAUCETI_PROGRESS_MAX_OPEN"] = "3"
        self.assertEqual(self.round(), 0)
        self.assertEqual(len(self.plans), 1)
        self.applied.assert_called_once()

    def test_threshold_counts_reports_behind_other_open_prs(self):
        os.environ["TAUCETI_PROGRESS_STRATEGY"] = "threshold"
        others = [{"number": 1000 - n, "headRefName": f"roadmap/worker-{n}"} for n in range(200)]
        self.open_reports = [*others, *({"number": n, "headRefName": f"progress/{n}/Area"} for n in (3, 4))]
        self.assertIsNone(self.round())
        self.assertEqual(self.plans, [])
        self.assertIn("2 report(s) of this account open (#3, #4)", self.due()[1])

        self.open_reports = [{"number": n, "headRefName": f"roadmap/worker-{n}"} for n in range(5000)]
        self.values.pop("progress-poll-at")
        self.assertIsNone(self.round())
        self.assertEqual(self.plans, [])
        self.assertIn(
            f"could not count this account's open reports (more than {wu.PROGRESS_REPORT_SCAN}", self.due()[1]
        )

    def test_threshold_counts_reports_from_github_not_the_state_mirror(self):
        from tauceti_worker import github_state
        from tauceti_worker import github_transport as transport

        os.environ["TAUCETI_PROGRESS_STRATEGY"] = "threshold"
        login = {"author": {"login": "fixture"}}
        mirror = [{"number": 1, "headRefName": "progress/1/Area", **login}]
        current = [{"number": n, "headRefName": f"progress/{n}/Area"} for n in (1, 2)]

        def read(_repo, _operation, **_args):
            return (False, None) if transport.direct_reads() else (True, mirror)

        listing = subprocess.CompletedProcess([], 0, json.dumps(current), "")
        with (
            patch.object(github_state, "read", side_effect=read),
            patch.object(wu.GitHub, "_gh", return_value=listing) as gh,
            patch.object(wu, "me", return_value="fixture"),
        ):
            reason = wu._progress_reports_held(self.worker)
        self.assertIn("2 report(s) of this account open (#1, #2)", reason or "")
        self.assertEqual(gh.call_count, 1)

    def test_threshold_does_not_plan_when_the_count_is_unknown(self):
        os.environ["TAUCETI_PROGRESS_STRATEGY"] = "threshold"
        self.assertIsNone(self.round(listing=GitHubError("gh pr list failed: HTTP 502")))
        self.assertEqual(self.plans, [])
        self.assertIn("could not count this account's open reports (gh pr list failed: HTTP 502)", self.due()[1])

    def test_threshold_publishes_a_prepared_report_at_the_limit(self):
        os.environ["TAUCETI_PROGRESS_STRATEGY"] = "threshold"
        self.open_reports = [{"number": n, "headRefName": f"progress/{n}/Area"} for n in (1, 2)]
        self.assertEqual(self.round(retained={"actor": "fixture", "attempts": 1}), 0)
        self.assertEqual((self.plans, self.listings), ([], 0))
        self.applied.assert_called_once()

    # ------------------------------------------------------------------ threshold: hosts sharing a namespace

    def on_host(self, name):
        """The settings of a worker on host `name`: the same worker id everywhere, a host lock and a
        claim scratch repository of its own, one claim namespace (a local bare repository)."""
        remote = self.root / "claims.git"
        if not remote.exists():
            subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        os.environ.update(
            TAUCETI_WORKER_ID="worker1",
            TAUCETI_PROGRESS_HOST_DIR=str(self.root / name / "progress-host"),
            CLAIM_REPO="fixture/claims",
            CLAIM_GITDIR_BASE=str(self.root / name / "claims"),
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0=f"url.file://{remote}.insteadOf",
            GIT_CONFIG_VALUE_0="https://github.com/fixture/claims",
        )

    def host_worker(self, name):
        values = {}
        state = self.root / name / "state"
        return SimpleNamespace(
            cfg=SimpleNamespace(state=state, logdir=state / "logs", checkout=state / "code"),
            counters=SimpleNamespace(
                read=lambda key: values.get(key, 0),
                write=lambda key, value: values.__setitem__(key, value),
                incr=lambda key: values.__setitem__(key, values.get(key, 0) + 1),
            ),
        )

    def test_threshold_counts_reports_another_host_is_writing(self):
        os.environ["TAUCETI_PROGRESS_STRATEGY"] = "threshold"
        self.on_host("peers")
        for owner, area in (("worker1.0@someone-else", "Beta"), ("worker9.1", "Delta")):
            # Another account's report, and one whose round does not name its account: neither counts.
            env = {**os.environ, "TAUCETI_WORKER_ID": owner}
            subprocess.run([wu.CLAIM_SH, "acquire", f"progress-report/{area}", "600"], env=env, check=True)
        self.open_reports = [{"number": 5, "headRefName": "progress/aaaaaaa-bbbbbbb/Gamma"}]
        host_b, seen_by_b = self.host_worker("b"), []

        def round_on_b():
            self.while_writing = self.on_publish = None
            self.on_host("b")
            self.assertIsNone(self.round(worker=host_b, claimed=True))
            seen_by_b.append(progress_due(host_b.cfg, host_b.counters)[1])
            self.on_host("a")

        def publish(*_args):
            self.open_reports.append({"number": 6, "headRefName": "progress/ccccccc-bbbbbbb/Area"})
            round_on_b()  # A's report is open and A still holds Area's claim
            return 0

        # Host A plans Area, then host B's round runs while A writes, and again once A's report is open.
        self.on_host("a")
        self.while_writing, self.on_publish = round_on_b, publish
        self.assertEqual(self.round(claimed=True), 0)
        self.assertEqual(len(self.plans), 1, "host B planned nothing")
        self.assertIn("1 report(s) of this account open (#5) and 1 being written (Area), the limit is 2", seen_by_b[0])
        self.assertIn("2 report(s) of this account open (#5, #6), the limit is 2;", seen_by_b[1])

        os.environ["TAUCETI_PROGRESS_MAX_OPEN"] = "3"
        self.on_host("b")
        self.assertEqual(self.round(worker=host_b, claimed=True), 0)
        self.assertEqual(len(self.plans), 2)

    def test_threshold_counts_a_report_being_written_beside_an_older_report_of_its_roadmap(self):
        """The account's report on an earlier window of Area is still open (the planner sets such a
        report aside once it has been open 72 hours), and host A writes Area's next window. Host B
        counts both, as two reports; once A's report is open, A's claim and pull request are one."""
        os.environ["TAUCETI_PROGRESS_STRATEGY"] = "threshold"
        self.open_reports = [{"number": 101, "headRefName": "progress/aaaaaaa-ccccccc/Area"}]
        host_b, seen_by_b, rounds_on_b = self.host_worker("b"), [], []

        def round_on_b():
            self.while_writing = None
            self.on_host("b")
            self.plan_result = lambda args: self.wrote(args, "Beta")
            self.on_publish = lambda *_args: (
                self.open_reports.append({"number": 103, "headRefName": "progress/ccccccc-bbbbbbb/Beta"}) or 0
            )
            rounds_on_b.append(self.round(worker=host_b, claimed=True))
            seen_by_b.append(progress_due(host_b.cfg, host_b.counters)[1])
            self.on_host("a")

        def publish(*_args):
            self.open_reports.append({"number": 102, "headRefName": "progress/ccccccc-bbbbbbb/Area"})
            round_on_b()  # A's report is open and A still holds Area's claim
            return 0

        self.on_host("a")
        self.while_writing, self.on_publish = round_on_b, publish
        self.assertEqual(self.round(claimed=True), 0)
        self.assertEqual(
            [r["number"] for r in self.open_reports], [101, 102], "host B opened no third report at the limit of 2"
        )
        self.assertEqual((rounds_on_b, len(self.plans)), ([None, None], 1))
        self.assertIn(
            "1 report(s) of this account open (#101) and 1 being written (Area), the limit is 2", seen_by_b[0]
        )
        self.assertIn("2 report(s) of this account open (#101, #102), the limit is 2;", seen_by_b[1])

    def test_a_stuck_renewal_does_not_hold_back_a_written_report(self):
        """The writer finishes while a renewal of the round's claim hangs in Git. The round stops that
        renewal, with its children, and goes on to keep the report and publish it, instead of waiting
        in the renewal (until the round's timeout, with the prose never kept)."""
        stuck = self.root / "stuck"
        wrapper = self.root / "claim.sh"
        wrapper.write_text(
            "#!/usr/bin/env bash\n"
            '[[ $1 == renew && -e $STUCK ]] && { sleep 20 & echo $! > "$STUCK.pid"; wait; exit 0; }\n'
            'exec "$REAL_CLAIM_SH" "$@"\n'
        )
        wrapper.chmod(0o755)
        os.environ.update(STUCK=str(stuck), REAL_CLAIM_SH=wu.CLAIM_SH)
        pid_file, kept = Path(f"{stuck}.pid"), []

        def writing():
            stuck.touch()
            deadline = time.monotonic() + 10
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(pid_file.exists(), "a renewal was stuck while the writer ran")
            stuck.unlink()

        def publish(*_args):
            kept.append(((self.work / "publication.json").exists(), (self.work / "status-body.md").read_text()))
            return 0

        self.on_host("a")
        self.while_writing, self.on_publish = writing, publish
        with patch.object(wu, "CLAIM_TTL_S", 3), patch.object(wu, "CLAIM_SH", str(wrapper)):
            started = time.monotonic()
            self.assertEqual(self.round(claimed=True, receipts=True), 0)
            took = time.monotonic() - started
        self.assertEqual(kept, [(True, "status")], "the report was kept before it was published")
        self.assertLess(took, 10, "the round did not wait for the stuck renewal")
        sleeper, deadline = int(pid_file.read_text()), time.monotonic() + 5
        while time.monotonic() < deadline and alive(sleeper):
            time.sleep(0.05)
        self.assertFalse(alive(sleeper), "the stuck renewal's children were stopped with it")

    def test_threshold_counts_again_before_publishing_a_report_whose_claim_ran_out(self):
        """Host A's renewals fail for longer than a term while it writes Area, so its claim runs out;
        host B then counts without A's report, writes Beta and opens it, taking the account's last
        place. A keeps its written report and publishes it only once a count finds it a place,
        charging no attempt while it waits."""
        os.environ.update(TAUCETI_PROGRESS_STRATEGY="threshold", TAUCETI_GITHUB_ACCOUNT="fixture")
        self.open_reports = [{"number": 5, "headRefName": "progress/aaaaaaa-bbbbbbb/Gamma"}]
        beta = {"number": 7, "headRefName": "progress/ccccccc-ddddddd/Beta"}
        host_b, published, failed, down = self.host_worker("b"), [], [], set()
        claim_sh = wu._ProgressClaim._run

        def claims(claim, *args, **kwargs):
            """claim.sh, except that renewals from the hosts in `down` fail, as in an outage."""
            if args[0] == "renew" and claim.env["CLAIM_GITDIR_BASE"] in down:
                failed.append(args[1])
                return subprocess.CompletedProcess(args, 2, "", "claim: unexpected push error")
            return claim_sh(claim, *args, **kwargs)

        def publishing(host, report=None):
            def publish(*_args):
                published.append(host)
                if report:
                    self.open_reports.append(report)
                return 0

            return publish

        def outage_while_a_writes():
            self.while_writing = None
            down.add(os.environ["CLAIM_GITDIR_BASE"])
            time.sleep(wu.CLAIM_TTL_S + 0.5)  # every renewal fails, and A's claim on Area runs out
            self.on_host("b")
            self.plan_result = lambda args: self.wrote(args, "Beta")
            self.on_publish = publishing("B", beta)
            self.assertEqual(self.round(worker=host_b, claimed=True), 0)
            self.on_host("a")
            down.clear()  # A's claim on Area is still its own: no other round took it

        def a_round():
            self.on_publish = publishing("A")
            return self.round(claimed=True, receipts=True)

        def receipt():
            return json.loads((self.work / "publication.json").read_text())

        with patch.object(wu, "CLAIM_TTL_S", 2), patch.object(wu._ProgressClaim, "_run", claims):
            self.on_host("a")
            self.while_writing = outage_while_a_writes
            self.assertIsNone(a_round())
            self.assertEqual((len(self.plans), published), (2, ["B"]), "A wrote Area and kept it")
            self.assertTrue(failed and set(failed) == {"progress-report/Area"}, failed)
            self.assertEqual((receipt()["place"], receipt().get("attempts", 0)), (True, 0))
            self.assertEqual(
                progress_due(self.cfg, self.counters),
                (False, "prepared progress report waiting for a place under progress_max_open"),
            )

            self.assertIsNone(a_round())  # B's report is still open
            self.assertEqual((published, receipt()["place"], receipt().get("attempts", 0)), (["B"], True, 0))

            self.open_reports.remove(beta)  # and lands
            self.assertEqual(a_round(), 0)
            self.assertEqual((published, "place" in receipt(), receipt()["attempts"]), (["B", "A"], False, 1))
        self.assertEqual(len(self.plans), 2, "no new plan, nor a second writer for Area")

    def test_threshold_does_not_plan_while_reports_being_written_are_unknown(self):
        os.environ["TAUCETI_PROGRESS_STRATEGY"] = "threshold"
        claim = SimpleNamespace(written_by_account=lambda: None)
        with patch.object(wu.GitHub, "pr_list", return_value=[]), patch.object(wu, "me", return_value="fixture"):
            reason = wu._progress_reports_held(self.worker, claim)
        self.assertIn("could not count the reports this account is writing", reason or "")
        self.assertIn("could not count the reports this account is writing", self.due()[1])

    # ------------------------------------------------------------------ a revision without the flags

    def test_rejected_flags_fail_once_and_then_hold_the_phase(self):
        os.environ["TAUCETI_PROGRESS_STRATEGY"] = "threshold"
        self.plan_result = lambda args: subprocess.CompletedProcess([], 2, "", REJECTED)
        with self.assertRaisesRegex(Die, "rejected the `plan` flags .* set TAUCETI_PROGRESS_REF"):
            self.round()
        self.assertEqual(len(self.plans), 1, "no replanning against a parser that cannot change")
        self.assertEqual(self.values[PROGRESS_FLAGS_KEY], 1)
        self.assertEqual(self.values.get(PROGRESS_ERROR_KEY, 0), 0)
        self.assertEqual(self.values["progress-mechanical-retry-at"], 0)
        self.assertIn("unrecognized arguments", next(self.cfg.logdir.glob("progress-plan-*.log")).read_text())
        due, reason, calls = self.due()
        self.assertEqual((due, calls), (False, 0))
        self.assertIn(f"clear state/{PROGRESS_FLAGS_KEY} to retry", reason)

        # Removing the settings returns the worker to the default strategy at once.
        del os.environ["TAUCETI_PROGRESS_STRATEGY"]
        self.assertEqual(self.due(), (True, "due: cadence elapsed", 1))
        os.environ["TAUCETI_PROGRESS_SKIP"] = "Beta"
        self.assertFalse(self.due()[0])

    def test_rejected_skip_flag_under_the_default_strategy(self):
        os.environ["TAUCETI_PROGRESS_SKIP"] = "Beta"
        answer = "tauceti-progress plan: error: unrecognized arguments: --skip-area=Beta"
        self.plan_result = lambda args: subprocess.CompletedProcess([], 2, "", answer)
        with self.assertRaisesRegex(Die, "rejected the `plan` flags"):
            self.prepare()
        self.assertEqual(self.values[PROGRESS_FLAGS_KEY], 1)

    def test_other_plan_failures_under_threshold_stay_ordinary(self):
        os.environ["TAUCETI_PROGRESS_STRATEGY"] = "threshold"
        self.plan_result = lambda args: subprocess.CompletedProcess([], 1, "", "plan: a shallow clone is refused")
        with self.assertRaisesRegex(Die, "tauceti-progress plan failed"):
            self.prepare()
        self.assertNotIn(PROGRESS_FLAGS_KEY, self.values)
        self.assertEqual(self.values[PROGRESS_ERROR_KEY], 1)

    # ------------------------------------------------------------------ settings

    def test_settings_readers(self):
        self.assertEqual(
            (config.progress_strategy(), config.progress_max_open(), config.progress_skip()), (None, 2, [])
        )
        os.environ.update(TAUCETI_PROGRESS_STRATEGY=" threshold ", TAUCETI_PROGRESS_MAX_OPEN="1")
        self.assertEqual((config.progress_strategy(), config.progress_max_open()), ("threshold", 1))
        os.environ["TAUCETI_PROGRESS_MAX_OPEN"] = "0"
        with self.assertRaises(ValueError):
            config.progress_max_open()

    def test_work_flags(self):
        parser = cli.build_parser()
        args = parser.parse_args(
            ["work", "--progress-strategy", "threshold", "--progress-max-open", "1", "--progress-skip=-Alpha,Beta"]
        )
        self.assertEqual(
            (args.progress_strategy, args.progress_max_open, args.progress_skip), ("threshold", 1, "-Alpha,Beta")
        )
        plain = parser.parse_args(["work"])
        self.assertEqual((plain.progress_strategy, plain.progress_max_open, plain.progress_skip), (None, None, None))
        for bad in (["--progress-strategy", "busiest"], ["--progress-max-open", "0"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                parser.parse_args(["work", *bad])


if __name__ == "__main__":
    unittest.main()
