#!/usr/bin/env python3
"""TAUCETI_SHARED_ATTEMPTS_DIR gives every worker naming one directory one attempt budget per PR."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import errno
import fcntl
import importlib
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
survey_mod = importlib.import_module("tauceti_worker.survey")
from tauceti_worker import agents, incidents, work_units
from tauceti_worker import github_transport as transport
from tauceti_worker.config import GitHubUnavailable, NoProgress

HEAD = "a" * 40
FIX = "fix-7-" + HEAD[:12]
SHARED_NAMES = (
    FIX,
    "ci-7-" + HEAD[:12],
    "ci-pr-7",
    "bump-7-" + HEAD[:12],
    "bump-pr-7",
    "lint-repair-7-" + HEAD[:12],
    "lint-repair-pr-7",
    "rebase-pr-7",
    "rebase-pr-7-0123456789abcdef0123",
    "infra-fix-ci-7",
)
WORKER_NAMES = (
    "review-err-7",
    "review-contest-7",
    "review-contest-7-style",
    "round-base-7",
    "state-refresh-7-aaaaaaaaaaaa-retry-at",
    "progress-attempt-ts",
)


def healthy(number=7):
    return survey_mod.PRInfo(
        number=number,
        head_oid=HEAD,
        head_ref="feature",
        head_owner="me",
        head_repo="TauCeti",
        is_draft=False,
        mergeable="MERGEABLE",
        author="me",
        build_success=True,
        build_failed=False,
    )


class SharedAttemptsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.shared = self.root / "attempts"

    def counters(self, worker, *, shared=True):
        environment = {"TAUCETI_SHARED_ATTEMPTS_DIR": str(self.shared) if shared else ""}
        with patch.dict(os.environ, environment):
            return survey_mod.Counters(SimpleNamespace(state=self.root / worker))

    def number(self, path):
        """The number a shared counter file starts with; its stamp follows."""
        return path.read_text().split()[0]

    def test_unset_keeps_every_counter_in_the_worker_state(self):
        first, second = self.counters("first", shared=False), self.counters("second", shared=False)
        for name in SHARED_NAMES + WORKER_NAMES:
            self.assertEqual(first.incr(name), 1)
            self.assertEqual(second.read(name), 0)
            self.assertEqual((self.root / "first" / name).read_text(), "1")
        first.write(FIX, 0)
        self.assertEqual(first.read(FIX), 0)
        first.observe_rebase_progress(healthy(), handoff=False)
        self.assertEqual(second.rebase_budget_key(7), "rebase-pr-7")
        self.assertFalse(self.shared.exists())

    def test_each_forge_source_has_its_own_budgets_on_every_host(self):
        from tauceti_tools.forge import GITHUB, Forge, RepositoryRef

        from tauceti_worker.config import Config
        from tauceti_worker.worker_sources import source_config

        def host(name):
            base = self.root / name
            paths = (base / "state", base / "checkout", base / "store", base / "sb", base / "logs", base / "quota")
            return Config("worker", base, base, *paths)

        forgejo = RepositoryRef(Forge("forgejo", "https://forge.example"), "Project/Repo")
        source = SimpleNamespace(repository=forgejo, identity=SimpleNamespace(native_id=1))
        other = SimpleNamespace(repository=RepositoryRef(GITHUB, "Project/Repo"), identity=SimpleNamespace(native_id=1))
        self.shared.mkdir()
        self.shared.chmod(0o2770)
        with patch.dict(os.environ, {"TAUCETI_SHARED_ATTEMPTS_DIR": str(self.shared)}):
            github = survey_mod.Counters(host("one"))
            native = [survey_mod.Counters(source_config(host(name), source)) for name in ("one", "two")]
            elsewhere = survey_mod.Counters(source_config(host("one"), other))
        github.incr(FIX)
        self.assertEqual(native[0].read(FIX), 0)
        native[0].incr(FIX)
        self.assertEqual(native[1].incr(FIX), 2)
        self.assertEqual((github.read(FIX), elsewhere.read(FIX)), (1, 0))
        digest = source_config(host("one"), source).state.name
        self.assertEqual(self.number(self.shared / FIX), "1")
        self.assertEqual(self.number(self.shared / "sources" / digest / FIX), "2")
        for directory in (self.shared / "sources", self.shared / "sources" / digest):
            self.assertEqual(directory.stat().st_mode, self.shared.stat().st_mode)

        with patch.dict(os.environ, {"TAUCETI_SHARED_ATTEMPTS_DIR": ""}):
            private = survey_mod.Counters(source_config(host("one"), source))
        private.incr(FIX)
        self.assertTrue((source_config(host("one"), source).state / FIX).is_file())
        self.assertEqual(native[0].read(FIX), 2)

    def test_workers_charge_one_budget(self):
        first, second = self.counters("first"), self.counters("second")
        for name in SHARED_NAMES:
            self.assertEqual(first.incr(name), 1)
            self.assertEqual(second.incr(name), 2)
            self.assertEqual(first.read(name), 2)
            self.assertEqual(self.number(self.shared / name), "2")
        for name in WORKER_NAMES:
            first.incr(name)
            self.assertEqual(second.read(name), 0)
            self.assertFalse((self.shared / name).exists())
        first.record_foreign_repair_launch(7, HEAD, "evidence", "main")
        self.assertFalse(second.foreign_repair_launched(7))
        self.assertEqual(sorted(path.name for path in (self.root / "first").iterdir() if path.name in SHARED_NAMES), [])

    def test_a_refund_returns_the_callers_own_charge(self):
        first, second = self.counters("first"), self.counters("second")
        second.incr(FIX)

        # The decrement every refund path writes, with a peer charging between its read and write.
        first.incr(FIX)
        seen = first.read(FIX)
        second.incr(FIX)
        first.write(FIX, max(0, seen - 1))
        self.assertEqual(second.read(FIX), 2)

        # The restore a paused stage writes, likewise.
        before = first.read(FIX)
        first.incr(FIX)
        second.incr(FIX)
        first.write(FIX, min(before, first.read(FIX)))
        self.assertEqual(second.read(FIX), 3)
        first.write(FIX, min(before, first.read(FIX)))
        self.assertEqual(second.read(FIX), 3)

        # A worker that charged nothing lowers nothing; one that charged can hand all of it back.
        third = self.counters("third")
        third.write(FIX, max(0, third.read(FIX) - 1))
        third.write(FIX, 0)
        self.assertEqual(second.read(FIX), 3)
        for _ in range(5):
            second.write(FIX, max(0, second.read(FIX) - 1))
        self.assertEqual(first.read(FIX), 0)

    def test_a_rebase_checkpoint_renews_the_budget_for_every_worker(self):
        first, second = self.counters("first"), self.counters("second")
        for _ in range(3):
            first.incr("rebase-pr-7")
        self.assertEqual(second.read(second.rebase_budget_key(7)), 3)
        first.observe_rebase_progress(healthy(), handoff=False)
        renewed = second.rebase_budget_key(7)
        self.assertNotEqual(renewed, "rebase-pr-7")
        self.assertEqual(renewed, first.rebase_budget_key(7))
        self.assertTrue((self.shared / "rebase-progress-7.json").is_file())
        self.assertFalse((self.root / "first" / "rebase-progress-7.json").exists())
        second.incr(renewed)
        self.assertEqual(first.read(renewed), 1)

    def test_a_delayed_survey_cannot_restore_an_older_checkpoint(self):
        first, second = self.counters("first"), self.counters("second")
        older = replace(healthy(), head_oid="a" * 40, build_status_at=100)
        newer = replace(healthy(), head_oid="b" * 40, build_status_at=200)
        first.observe_rebase_progress(older, handoff=False)
        second.observe_rebase_progress(newer, handoff=False)
        current = second.rebase_budget_key(7)
        for _ in range(3):
            second.incr(current)

        # The first worker's survey read these heads before the newer one was recorded.
        first.observe_rebase_progress(older, handoff=False)
        first.observe_rebase_progress(replace(older, head_oid="c" * 40, build_status_at=None), handoff=False)
        self.assertEqual(first.rebase_budget_key(7), current)
        self.assertEqual(first.read(current), 3)

        first.observe_rebase_progress(replace(older, head_oid="d" * 40, build_status_at=300), handoff=False)
        self.assertNotEqual(second.rebase_budget_key(7), current)

    def test_a_test_process_never_inherits_the_shared_directory(self):
        environment = {**os.environ, "TAUCETI_SHARED_ATTEMPTS_DIR": str(self.shared)}
        environment.pop(_isolated_state.ROOT_VARIABLE)
        code = "import os, _isolated_state; print(os.environ.get('TAUCETI_SHARED_ATTEMPTS_DIR', 'unset'))"
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=REPO / "tests",
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.stdout.strip(), "unset", result.stderr)
        self.assertIn("TAUCETI_SHARED_ATTEMPTS_DIR", _isolated_state.UNSET)

    def test_files_take_the_directory_read_and_write_bits(self):
        for mode, expected in ((0o2770, 0o660), (0o700, 0o600), (0o775, 0o664)):
            self.shared.mkdir(exist_ok=True)
            self.shared.chmod(mode)
            counters = self.counters("first")
            counters.incr(FIX)
            counters.observe_rebase_progress(healthy(), handoff=False)
            for name in (FIX, "rebase-progress-7.json"):
                self.assertEqual(stat.S_IMODE((self.shared / name).stat().st_mode), expected)
                (self.shared / name).unlink()

    def test_concurrent_processes_lose_no_charge(self):
        script = (
            "import sys; from pathlib import Path; from types import SimpleNamespace\n"
            "from tauceti_worker.survey import Counters\n"
            "counters = Counters(SimpleNamespace(state=Path(sys.argv[1])))\n"
            "for _ in range(25):\n"
            "    counters.incr(sys.argv[2])\n"
            "    counters.incr(sys.argv[2])\n"
            "    counters.write(sys.argv[2], max(0, counters.read(sys.argv[2]) - 1))\n"
        )
        environment = {**os.environ, "TAUCETI_SHARED_ATTEMPTS_DIR": str(self.shared), "PYTHONPATH": str(REPO)}
        workers = [
            subprocess.Popen([sys.executable, "-c", script, str(self.root / f"w{index}"), FIX], env=environment)
            for index in range(4)
        ]
        self.assertEqual([worker.wait(timeout=120) for worker in workers], [0] * 4)
        self.assertEqual(self.counters("reader").read(FIX), 100)
        self.assertEqual([path.name for path in self.shared.iterdir()], [FIX])

    def test_a_github_pause_leaves_a_peers_charge(self):
        first, second = self.counters("first"), self.counters("second")
        second.incr(FIX)
        candidate = SimpleNamespace(pr=7, head=HEAD)

        def interrupted(*_args):
            first.incr(FIX)
            second.incr(FIX)
            transport.record_block("core", 2000000000)
            return 1

        with (
            patch.dict(
                os.environ,
                {"TAUCETI_GITHUB_SHARED_DIR": str(self.root / "github"), "GH_TOKEN": "fixture"},
            ),
            self.assertRaises(GitHubUnavailable),
        ):
            work_units._run_github_stage(
                "fix", interrupted, SimpleNamespace(counters=first, cfg=None), None, candidate, None, False
            )
        self.assertEqual(second.read(FIX), 2)

    def test_a_github_pause_refunds_its_charge_when_a_peer_refunds_meanwhile(self):
        first, second = self.counters("first"), self.counters("second")
        second.incr(FIX)
        candidate = SimpleNamespace(pr=7, head=HEAD)

        def interrupted(*_args):
            first.incr(FIX)
            second.write(FIX, max(0, second.read(FIX) - 1))
            raise GitHubUnavailable("paused")

        with (
            patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": str(self.root / "github")}),
            self.assertRaises(GitHubUnavailable),
        ):
            work_units._run_github_stage(
                "fix", interrupted, SimpleNamespace(counters=first, cfg=None), None, candidate, None, False
            )
        self.assertEqual(second.read(FIX), 0)

    def test_restore_keeps_the_private_arithmetic(self):
        counters = self.counters("first", shared=False)
        counters.incr(FIX)
        saved = survey_mod.checkpoint_counters(counters, (FIX,))
        counters.incr(FIX)
        counters.incr(FIX)
        survey_mod.restore_counters(counters, saved)
        self.assertEqual(counters.read(FIX), 1)
        counters.write(FIX, 0)
        survey_mod.restore_counters(counters, saved)
        self.assertEqual(counters.read(FIX), 0)

    def test_a_peer_closes_a_pr_only_on_completed_attempts(self):
        first, second = self.counters("first"), self.counters("second")
        candidate = SimpleNamespace(pr=7, head=HEAD, foreign_repair_base="")
        pr = SimpleNamespace(number=7, automatic_bump=False, head_ref="feature", head_owner="me", head_repo="TauCeti")
        sv = SimpleNamespace(open_prs=[pr], owns=lambda _pr: True)
        claims = SimpleNamespace(begin_branch_work=Mock(return_value=False))
        closer = SimpleNamespace(counters=second, claims=claims)
        closures = []

        def attempt(*, refunded=False):
            def stage(*_args):
                self.assertTrue(first.charge({FIX: survey_mod.MAX_FIX_ATTEMPTS}))
                closures.append(work_units._close_spent_pr(closer, sv, candidate))
                if refunded:
                    first.write(FIX, max(0, first.read(FIX) - 1))
                    return None
                return 0

            work_units._run_github_stage(
                "fix", stage, SimpleNamespace(counters=first, cfg=None), None, candidate, None, False
            )

        with patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": str(self.root / "github")}):
            for _ in range(survey_mod.MAX_FIX_ATTEMPTS - 1):
                attempt()
            # The last attempt is reserved, then refunded when its worker loses the branch claim.
            attempt(refunded=True)
            self.assertEqual(second.read(FIX), survey_mod.MAX_FIX_ATTEMPTS - 1)
            claims.begin_branch_work.assert_not_called()
            attempt()
            self.assertEqual(survey_mod.completed_attempts(second, FIX), survey_mod.MAX_FIX_ATTEMPTS)
            self.assertIsNone(work_units._close_spent_pr(closer, sv, candidate))
            claims.begin_branch_work.assert_called_once()
        self.assertEqual(closures, [None] * (survey_mod.MAX_FIX_ATTEMPTS + 1))

        private = self.counters("private", shared=False)
        private.write(FIX, 2)
        self.assertEqual(survey_mod.completed_attempts(private, FIX), 2)
        survey_mod.settle_counters(private, survey_mod.checkpoint_counters(private, (FIX,)))
        self.assertEqual(sorted(path.name for path in (self.root / "private").iterdir()), [FIX])

    def test_the_last_attempt_instruction_counts_only_completed_attempts(self):
        first, second = self.counters("first"), self.counters("second")
        saved = first.checkpoint((FIX,))
        first.charge({FIX: None})
        first.settle(saved)
        # A peer's reservation makes this look like the last attempt when the candidate is chosen.
        first.charge({FIX: None})
        pr = SimpleNamespace(number=7, head_ref="feature", head_owner="me", head_repo="TauCeti")
        sv = SimpleNamespace(open_prs=[pr])
        candidate = SimpleNamespace(pr=7, head=HEAD, foreign_repair_base="", final_resolution=True)
        claims = SimpleNamespace(begin_branch_work=lambda *_args: True, held=("branch/7", "claims"))
        seen = []

        def snapshot(_w, c):
            seen.append(c.final_resolution)
            raise NoProgress("stop after the claim")

        with patch.object(work_units, "_progress_snapshot", side_effect=snapshot), self.assertRaises(NoProgress):
            self.assertTrue(second.charge({FIX: survey_mod.MAX_FIX_ATTEMPTS}))
            first.write(FIX, max(0, first.read(FIX) - 1))
            work_units._do_fixlike(
                SimpleNamespace(counters=second, claims=claims),
                sv,
                candidate,
                None,
                False,
                prompt_file="fix.md",
                label="fix",
                charged=(FIX,),
            )
        self.assertEqual(seen, [False])

        private = self.counters("private", shared=False)
        private.write(FIX, survey_mod.MAX_FIX_ATTEMPTS - 1)
        private.incr(FIX)
        candidate.final_resolution = True
        with patch.object(work_units, "_progress_snapshot", side_effect=snapshot), self.assertRaises(NoProgress):
            work_units._do_fixlike(
                SimpleNamespace(counters=private, claims=claims),
                sv,
                candidate,
                None,
                False,
                prompt_file="fix.md",
                label="fix",
                charged=(FIX,),
            )
        self.assertEqual(seen, [False, True])

    def test_the_helpers_need_only_read_and_write(self):
        values = {}
        counters = SimpleNamespace(read=lambda key: values.get(key, 0), write=values.__setitem__)
        saved = survey_mod.checkpoint_counters(counters, (FIX,))
        self.assertTrue(survey_mod.charge_attempts(counters, {FIX: 1, "ci-pr-7": None}))
        self.assertEqual(values, {FIX: 1, "ci-pr-7": 1})
        survey_mod.restore_counters(counters, saved)
        self.assertEqual(values[FIX], 0)
        survey_mod.settle_counters(counters, saved)
        self.assertEqual(survey_mod.completed_attempts(counters, "ci-pr-7"), 1)

    def test_a_candidate_surveyed_before_a_peer_spent_the_budget_is_declined(self):
        first, second = self.counters("first"), self.counters("second")
        ci = ("ci-7-" + HEAD[:12], "ci-pr-7")
        for _ in range(survey_mod.MAX_CI_ATTEMPTS - 1):
            first.charge(dict.fromkeys(ci))
        candidate = SimpleNamespace(pr=7, head=HEAD, rebase_budget_key="rebase-pr-7", foreign_repair_base="")
        sv = SimpleNamespace(open_prs=[])
        with patch.object(work_units, "_do_fixlike", return_value=0) as launched:
            self.assertEqual(work_units.do_fix_ci(SimpleNamespace(counters=first), sv, candidate, None, False), 0)
            self.assertIsNone(work_units.do_fix_ci(SimpleNamespace(counters=second), sv, candidate, None, False))
            self.assertEqual(launched.call_count, 1)
            self.assertEqual([first.read(key) for key in ci], [survey_mod.MAX_CI_ATTEMPTS] * 2)

            # Each budget declines at its own limit, and nothing is charged when one of two is spent.
            for stage, key, limit in (
                (work_units.do_fix, FIX, survey_mod.MAX_FIX_ATTEMPTS),
                (work_units.do_rebase, "rebase-pr-7", survey_mod.MAX_REBASE_ATTEMPTS),
                (work_units.do_bump, "bump-pr-7", survey_mod.MAX_BUMP_PR_ATTEMPTS),
                (work_units.do_lint_repair, "lint-repair-pr-7", survey_mod.MAX_LINT_REPAIR_PR_ATTEMPTS),
            ):
                (self.shared / key).write_text(str(limit))
                self.assertIsNone(stage(SimpleNamespace(counters=second), sv, candidate, None, False), key)
            self.assertEqual(second.read("bump-7-" + HEAD[:12]), 0)
            self.assertEqual(launched.call_count, 1)

            # An automatic bump PR has no attempt limit.
            sv.open_prs.append(SimpleNamespace(number=7, automatic_bump=True))
            self.assertEqual(work_units.do_bump(SimpleNamespace(counters=second), sv, candidate, None, False), 0)

            # A private store charges as it always has.
            private = self.counters("private", shared=False)
            for _ in range(survey_mod.MAX_CI_ATTEMPTS + 1):
                work_units.do_fix_ci(SimpleNamespace(counters=private), sv, candidate, None, False)
            self.assertEqual(private.read(ci[0]), survey_mod.MAX_CI_ATTEMPTS + 1)

    def run_fix_stage(self, counters, candidate, *, stage=None):
        """Run `_run_github_stage` with a stage that charges its fix attempt, or with `stage`."""

        def charged(*_args):
            self.assertTrue(counters.charge({FIX: survey_mod.MAX_FIX_ATTEMPTS}))
            return 0

        with patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": str(self.root / "github")}):
            return work_units._run_github_stage(
                "fix", stage or charged, SimpleNamespace(counters=counters, cfg=None), None, candidate, None, False
            )

    def test_a_stopped_stage_leaves_its_reservation_uncompleted(self):
        first, second = self.counters("first"), self.counters("second")
        candidate = SimpleNamespace(pr=7, head=HEAD, foreign_repair_base="")
        sv = SimpleNamespace(open_prs=[], owns=lambda _pr: True)
        claims = SimpleNamespace(begin_branch_work=Mock(return_value=True))
        for _ in range(survey_mod.MAX_FIX_ATTEMPTS - 1):
            self.run_fix_stage(first, candidate)

        for signal_exit in (SystemExit(143), KeyboardInterrupt()):

            def stopped(*_args, signal_exit=signal_exit):
                # RoundContext turns SIGTERM into SystemExit(143) while the claim is being taken.
                self.assertTrue(first.charge({FIX: None}))
                raise signal_exit

            with self.assertRaises(type(signal_exit)):
                self.run_fix_stage(first, candidate, stage=stopped)
        self.assertEqual(second.read(FIX), survey_mod.MAX_FIX_ATTEMPTS + 1)
        self.assertEqual(survey_mod.completed_attempts(second, FIX), survey_mod.MAX_FIX_ATTEMPTS - 1)
        self.assertIsNone(work_units._close_spent_pr(SimpleNamespace(counters=second, claims=claims), sv, candidate))
        claims.begin_branch_work.assert_not_called()

    def test_a_charge_that_was_not_published_is_not_completed(self):
        first = self.counters("first")
        candidate = SimpleNamespace(pr=7, head=HEAD)
        for _ in range(survey_mod.MAX_FIX_ATTEMPTS - 1):
            self.run_fix_stage(first, candidate)
        real_replace, failed = os.replace, []

        def replace_once(source, target, *args, **kwargs):
            if Path(target).name == FIX and not failed:
                failed.append(Path(target))
                raise OSError("no space left on device")
            return real_replace(source, target, *args, **kwargs)

        # Replacing fix-* fails once; the done-fix-* write the stage's end makes still succeeds.
        with patch.object(survey_mod.os, "replace", side_effect=replace_once), self.assertRaises(OSError):
            self.run_fix_stage(first, candidate)
        self.assertEqual(failed, [self.shared / FIX])
        second = self.counters("second")
        self.assertEqual(second.read(FIX), survey_mod.MAX_FIX_ATTEMPTS - 1)
        self.assertEqual(survey_mod.completed_attempts(second, FIX), survey_mod.MAX_FIX_ATTEMPTS - 1)
        # The failed charge is not this process's to refund either.
        first.write(FIX, max(0, first.read(FIX) - 1))
        self.assertEqual(second.read(FIX), survey_mod.MAX_FIX_ATTEMPTS - 2)

    def test_a_charge_that_fails_part_way_charges_nothing(self):
        names = per_head, per_pr = "ci-7-" + HEAD[:12], "ci-pr-7"
        limits = (survey_mod.MAX_CI_ATTEMPTS, survey_mod.MAX_CI_PR_ATTEMPTS)
        candidate = survey_mod.Candidate(7, HEAD, "build failed at head", attempts=limits[0], budget=limits[0])
        spent = survey_mod.Survey(worker_id="test")
        spent.kind("fix-ci").suppressed.append(candidate)
        sv = SimpleNamespace(open_prs=[])
        full = OSError(errno.ENOSPC, "no space left on device")
        for unreplaced, error in ((per_pr, full), (per_head, full), (per_pr, SystemExit(143))):
            with self.subTest(unreplaced=unreplaced, error=type(error).__name__):
                first, second = self.counters("first"), self.counters("second")
                repair = Mock(return_value=0)

                def stage(counters, repair=repair):
                    worker = SimpleNamespace(counters=counters, cfg=None)
                    with (
                        patch.object(work_units, "_do_fixlike", repair),
                        patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": str(self.root / "github")}),
                    ):
                        return work_units._run_github_stage(
                            "fix-ci", work_units.do_fix_ci, worker, sv, candidate, None, False
                        )

                for _ in range(limits[0] - 1):
                    self.attempt(first, *names)
                real_replace, failed = os.replace, []

                def replace_once(source, target, *, name=unreplaced, error=error, failed=failed, real=real_replace):
                    if Path(target) == self.shared / name and not failed:
                        failed.append(name)
                        raise error
                    return real(source, target)

                with patch.object(survey_mod.os, "replace", replace_once), self.assertRaises(type(error)):
                    stage(first)
                self.assertEqual(failed, [unreplaced])
                repair.assert_not_called()

                # A peer sees two attempts, both completed, records no spent budget and makes the third.
                self.assertEqual([second.read(name) for name in names], [2, 2])
                self.assertEqual(second.completions(names), dict.fromkeys(names, 2))
                self.assertEqual(work_units._spent_attempts("fix-ci", SimpleNamespace(counters=second), candidate), ())
                self.assertEqual(self.record_spent_budgets(second, spent, "fix-ci"), [])
                self.assertEqual(stage(second), 0)
                repair.assert_called_once()
                self.assertEqual(second.completions(names), dict.fromkeys(names, 3))
                self.assertEqual(
                    self.record_spent_budgets(second, spent, "fix-ci"),
                    ["3/3 attempts used at this head, 3/5 on the PR"],
                )
            for path in (*self.shared.iterdir(), *(self.root / "incidents").glob("*.json")):
                path.unlink()

    @contextlib.contextmanager
    def failing_file_operations(self, at=0, error=None, *, times=1):
        """Raise `error` instead of `times` file operations in the shared directory from the `at`-th on.
        Yields the operations tried. Nothing is synced to the disk."""
        tried, synced = [], set()
        shared, temporary_file = self.shared, tempfile.NamedTemporaryFile
        opened, replace_file, synchronize, unlink, read_text = (
            os.open,
            os.replace,
            os.fsync,
            Path.unlink,
            Path.read_text,
        )

        def attempted(operation, path):
            tried.append(f"{operation} {Path(path).name}")
            if at <= len(tried) < at + times and error is not None:
                raise error

        def open_directory(path, *args, **kwargs):
            if path != shared:
                return opened(path, *args, **kwargs)
            attempted("open", path)
            descriptor = opened(path, *args, **kwargs)
            synced.add(descriptor)
            return descriptor

        def named(*args, dir=None, **kwargs):
            if dir != shared:
                return temporary_file(*args, dir=dir, **kwargs)
            attempted("create", kwargs["prefix"])
            target = temporary_file(*args, dir=dir, **kwargs)
            synced.add(target.fileno())
            return target

        def fsync(descriptor):
            if descriptor not in synced:
                return synchronize(descriptor)
            synced.discard(descriptor)
            attempted("sync", str(descriptor))

        def replace_shared(source, target, **kwargs):
            if Path(target).parent == shared:
                attempted("replace", target)
            return replace_file(source, target, **kwargs)

        def unlink_shared(path, *args, **kwargs):
            if path.parent == shared:
                attempted("unlink", path)
            return unlink(path, *args, **kwargs)

        def read_shared(path, *args, **kwargs):
            if path.parent == shared:
                attempted("read", path)
            return read_text(path, *args, **kwargs)

        with (
            patch.object(os, "open", open_directory),
            patch.object(os, "fsync", fsync),
            patch.object(os, "replace", replace_shared),
            patch.object(tempfile, "NamedTemporaryFile", named),
            patch.object(Path, "unlink", unlink_shared),
            patch.object(Path, "read_text", read_shared),
        ):
            yield tried

    def test_no_failed_file_operation_completes_an_attempt_that_was_not_made(self):
        names = ("ci-7-" + HEAD[:12], "ci-pr-7")
        candidate = SimpleNamespace(pr=7, head=HEAD, foreign_repair_base="")
        sv = SimpleNamespace(open_prs=[])
        self.shared.mkdir()
        operations = {}
        environment = patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": str(self.root / "github")})
        for patched in (environment, patch.object(survey_mod, "log"), patch.object(work_units, "log")):
            patched.start()
            self.addCleanup(patched.stop)

        def run(outcome, before, at, error, times):
            """One fix-ci stage with a failure. Returns the worker's counters, whether its charge went
            through, and how many file operations it tried."""
            for path in self.shared.iterdir():
                path.unlink()
            for name in names:
                (self.shared / (survey_mod.COMPLETED_PREFIX + name)).write_text("2")
                if before:
                    (self.shared / name).write_text("2 2-0123456789abcdef")
            charged = []

            def repair(worker, *_args, charged_to=names, **_kwargs):
                charged.append(True)
                if outcome == "refunded":
                    work_units._refund(worker, charged_to)
                    return None
                if outcome == "paused":
                    raise GitHubUnavailable("paused")
                return 0

            worker = SimpleNamespace(counters=self.counters("first"), cfg=None)
            result = None
            with (
                patch.object(work_units, "_do_fixlike", repair),
                self.failing_file_operations(at, error, times=times) as tried,
            ):
                try:
                    result = work_units._run_github_stage(
                        "fix-ci", work_units.do_fix_ci, worker, sv, candidate, None, False
                    )
                except GitHubUnavailable:
                    result = "paused"
                except (OSError, SystemExit) as raised:
                    self.assertIs(raised, error)
                    result = error
            if charged and isinstance(error, OSError):
                # The counters' trouble does not replace the outcome of the stage.
                self.assertEqual(result, {"made": 0, "refunded": None, "paused": "paused"}[outcome])
            return worker.counters, bool(charged), len(tried)

        # "a while" is long enough for the undoing of a charge to fail as well.
        failures = {"once": 1, "a while": 5, "for good": sys.maxsize, "a signal": 1}
        for before in (2, 0):  # two completed attempts; or as many before a reset, which leaves `done-*`
            for outcome in ("made", "refunded", "paused"):
                for failure, times in failures.items():
                    at = 0
                    while True:
                        at += 1
                        error = SystemExit(143) if failure == "a signal" else OSError(errno.EIO, "input/output error")
                        first, charged, tried = run(outcome, before, at, error, times)
                        if tried < at:
                            break
                        made = int(charged and outcome == "made")
                        peer = self.counters("second")
                        counted = {name: (peer.read(name), peer.completed(name)) for name in names}
                        with self.subTest(before=before, outcome=outcome, failure=failure, at=at):
                            for count, completed in counted.values():
                                self.assertLessEqual(completed, before + made)
                                self.assertIn(count, (before + made, before + 1))
                                # Nothing stays charged for an attempt that was not made if this can be undone.
                                if failure == "once" or failure == "a signal" and not charged:
                                    self.assertEqual(count, before + made)
                                if failure == "once" and not made:
                                    self.assertEqual(completed, before)
                            # The process's next attempt counts as any other.
                            with self.failing_file_operations():
                                self.attempt(first, *names)
                            for name, (count, completed) in counted.items():
                                self.assertEqual((peer.read(name), peer.completed(name)), (count + 1, completed + 1))
                    operations[before, outcome, failure] = at - 1
        self.assertGreater(min(operations.values()), 20, operations)

    def test_an_unreadable_counter_declines_an_explicit_fork_repair(self):
        candidate = SimpleNamespace(pr=7, head=HEAD, foreign_repair_base="b" * 40, rebase_budget_key="rebase-pr-7")
        sv = SimpleNamespace(open_prs=[])
        for shared in (True, False):
            counters = self.counters("shared" if shared else "private", shared=shared)
            worker = SimpleNamespace(counters=counters, cfg=SimpleNamespace(state=self.root / "state"))
            with (
                self.subTest(shared=shared),
                patch.object(work_units, "_do_fixlike", return_value=0) as launched,
                patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": str(self.root / "github")}),
            ):
                # The stage's two checkpoints read the counter; the stage itself cannot.
                with self.unreadable("rebase-pr-7", after=2):
                    self.assertIsNone(
                        work_units._run_github_stage("rebase", work_units.do_rebase, worker, sv, candidate, None, False)
                    )
                launched.assert_not_called()
                self.assertEqual(counters.read("rebase-pr-7"), 0)
                # It gets one attempt.
                self.assertEqual(work_units.do_rebase(worker, sv, candidate, None, False), 0)
                self.assertIsNone(work_units.do_rebase(worker, sv, candidate, None, False))
                launched.assert_called_once()

    def test_a_peer_finishing_an_attempt_under_the_claim_makes_this_the_last(self):
        first, second = self.counters("first"), self.counters("second")
        candidate = SimpleNamespace(pr=7, head=HEAD, foreign_repair_base="")
        self.run_fix_stage(first, candidate)
        claims = SimpleNamespace(begin_branch_work=lambda *_args: True, held=("branch/7", "claims"))
        seen = []

        def snapshot(_w, c):
            seen.append(c.final_resolution)
            raise NoProgress("stop after the claim")

        def under_claim(counters, *, owned=True, automatic=False):
            pr = SimpleNamespace(
                number=7,
                author="me" if owned else "peer",
                automatic_bump=automatic,
                head_ref="feature",
                head_owner="me",
                head_repo="TauCeti",
            )
            sv = SimpleNamespace(open_prs=[pr], me_login="me")
            # The fresh fix check ran when fewer attempts had finished.
            candidate.final_resolution = False
            with patch.object(work_units, "_progress_snapshot", side_effect=snapshot), self.assertRaises(NoProgress):
                work_units._do_fixlike(
                    SimpleNamespace(counters=counters, claims=claims),
                    sv,
                    candidate,
                    None,
                    False,
                    prompt_file="fix.md",
                    label="fix",
                    charged=(FIX,),
                )

        # A peer finishes the second attempt before this worker reserves the third and takes the claim.
        self.run_fix_stage(first, candidate)
        self.assertTrue(second.charge({FIX: survey_mod.MAX_FIX_ATTEMPTS}))
        under_claim(second)
        under_claim(second, owned=False)
        under_claim(second, automatic=True)
        self.assertEqual(seen, [True, False, False])

        # A private counter already holds this stage's own charge: the second attempt is not the last.
        private = self.counters("private", shared=False)
        private.write(FIX, 1)
        private.incr(FIX)
        under_claim(private)
        private.incr(FIX)
        under_claim(private)
        self.assertEqual(seen[3:], [False, True])

    def test_a_pending_automatic_bump_head_gets_one_attempt(self):
        first, second = self.counters("first"), self.counters("second")
        sv = SimpleNamespace(open_prs=[SimpleNamespace(number=7, automatic_bump=True)])
        pending = SimpleNamespace(pr=7, head=HEAD, bump_pending=True)
        with patch.object(work_units, "_do_fixlike", return_value=0) as launched:
            self.assertEqual(work_units.do_bump(SimpleNamespace(counters=first), sv, pending, None, False), 0)
            # A peer selected the same pending head at zero attempts and dispatches it after that round.
            self.assertIsNone(work_units.do_bump(SimpleNamespace(counters=second), sv, pending, None, False))
            self.assertEqual(launched.call_count, 1)
            # Once its build is red, an automatic bump is retried without limit.
            red = SimpleNamespace(pr=7, head=HEAD, bump_pending=False)
            for _ in range(survey_mod.MAX_BUMP_ATTEMPTS + 1):
                self.assertEqual(work_units.do_bump(SimpleNamespace(counters=second), sv, red, None, False), 0)
            self.assertEqual(launched.call_count, survey_mod.MAX_BUMP_ATTEMPTS + 2)

    def test_a_shared_checkpoint_keeps_its_heads_build_time(self):
        first, second = self.counters("first"), self.counters("second")
        older = replace(healthy(), head_oid="a" * 40, build_status_at=100)
        newer = replace(healthy(), head_oid="b" * 40, build_status_at=None)
        second.observe_rebase_progress(newer, handoff=False)
        current = second.rebase_budget_key(7)
        for _ in range(survey_mod.MAX_REBASE_ATTEMPTS):
            second.incr(current)
        second.observe_rebase_progress(replace(newer, build_status_at=200), handoff=False)
        self.assertEqual(second.rebase_budget_key(7), current)
        checkpoint = second._rebase_checkpoint(7)
        self.assertEqual((checkpoint["head"], checkpoint["build_status_at"]), (newer.head_oid, 200))

        # A delayed survey of the previous head cannot reopen its budget.
        first.observe_rebase_progress(older, handoff=False)
        self.assertEqual(first.rebase_budget_key(7), current)
        self.assertEqual(first.read(current), survey_mod.MAX_REBASE_ATTEMPTS)
        # A later observation without a time does not erase it.
        second.observe_rebase_progress(newer, handoff=False)
        self.assertEqual(second._rebase_checkpoint(7)["build_status_at"], 200)

    def test_a_shared_checkpoint_keeps_the_latest_build_time_of_its_head(self):
        first, second = self.counters("first"), self.counters("second")
        checkpoint = replace(healthy(), head_oid="b" * 40, build_status_at=90)
        second.observe_rebase_progress(checkpoint, handoff=False)
        current = second.rebase_budget_key(7)
        for _ in range(survey_mod.MAX_REBASE_ATTEMPTS):
            second.incr(current)
        # A rerun turns the same head green again later; an earlier time does not bring it back.
        for at in (200, 150):
            second.observe_rebase_progress(replace(checkpoint, build_status_at=at), handoff=False)
            self.assertEqual(second._rebase_checkpoint(7)["build_status_at"], 200)
            self.assertEqual(second.rebase_budget_key(7), current)
        # A survey of a temporary head, read at 100 and published late, cannot reopen the budget.
        first.observe_rebase_progress(replace(healthy(), head_oid="a" * 40, build_status_at=100), handoff=False)
        self.assertEqual(first.rebase_budget_key(7), current)
        self.assertEqual(first.read(current), survey_mod.MAX_REBASE_ATTEMPTS)

    def test_a_private_checkpoint_renews_on_every_new_healthy_head(self):
        private = self.counters("private", shared=False)
        private.observe_rebase_progress(replace(healthy(), head_oid="a" * 40, build_status_at=200), handoff=False)
        spent = private.rebase_budget_key(7)
        # Built no later than the head before it: at the same time, earlier, or with no time at all.
        for head, at in (("b", 200), ("c", 100), ("d", None)):
            for _ in range(survey_mod.MAX_REBASE_ATTEMPTS):
                private.incr(spent)
            private.observe_rebase_progress(replace(healthy(), head_oid=head * 40, build_status_at=at), handoff=False)
            renewed = private.rebase_budget_key(7)
            self.assertNotEqual(renewed, spent, head)
            self.assertEqual(private.read(renewed), 0)
            spent = renewed
        self.assertFalse(self.shared.exists())

    def test_a_survey_offers_a_spent_head_for_closure_only_on_completed_attempts(self):
        first = self.counters("first")
        candidate = SimpleNamespace(pr=7, head=HEAD)
        for _ in range(survey_mod.MAX_FIX_ATTEMPTS - 1):
            self.run_fix_stage(first, candidate)
        # A stopped worker reserved the last attempt and never finished it.
        self.assertTrue(first.charge({FIX: survey_mod.MAX_FIX_ATTEMPTS}))
        meta = SimpleNamespace(data={"head_sha": HEAD, "states": {"rubric": "blocking"}}, provenance="fresh")
        rs = SimpleNamespace(
            gh_meta=lambda *_args, **_kwargs: meta,
            ledger_blocking=lambda *_args: True,
            newest_contest_reply=lambda *_args, **_kwargs: None,
        )

        def classify(*, partial):
            pr = replace(healthy(), labels=("awaiting-author",))
            sv = survey_mod.Survey(worker_id="test", me_login="me", open_prs=[pr])
            survey_mod.classify_survey(
                None,
                None,
                rs,
                self.counters("surveyor"),
                sv,
                enabled={"fix"},
                compact=[{"pr": {"number": 7}, "review": {}}] if partial else (),
                cached_only=partial,
                pending=set(),
            )
            return [(c.pr, c.final_resolution) for c in sv.needs_fix.actionable], len(sv.needs_fix.suppressed)

        for partial in (False, True):
            self.assertEqual(classify(partial=partial), ([], 1), partial)
        # Once the last attempt completes, the owned head is offered for closure.
        first.settle({FIX: (0, {})})
        for partial in (False, True):
            self.assertEqual(classify(partial=partial), ([(7, True)], 0), partial)
        # An operator resets the budget: the head is offered for repair, before and after the first one.
        (self.shared / FIX).unlink()
        for _ in range(2):
            for partial in (False, True):
                self.assertEqual(classify(partial=partial), ([(7, False)], 0), partial)
            if not self.counters("surveyor").read(FIX):
                self.run_fix_stage(first, candidate)

    def ci_worker(self, name, live, *, agent=None):
        """A worker whose fix-ci agent runs `agent`; the base branch is at `main`, the build fails throughout."""
        row = {"state": "failure", "description": survey_mod.CI_FAILURE_VERDICTS[0]}
        gh = SimpleNamespace(
            api_jq=lambda path, _jq: "c" * 40 if path.endswith("/git/ref/heads/main") else "ahead",
            pr_view=lambda *_args: dict(live),
            commit_status_detail=lambda *_args: dict(row),
        )
        return SimpleNamespace(counters=self.counters(name), cfg=None, gh=gh, agent=agent or (lambda _c: 0))

    def run_ci_stage(self, worker, head):
        """One fix-ci stage of `worker` at `head`: its result and the extra prompt its agent was given."""
        sv = survey_mod.Survey(worker_id="test", me_login="me", open_prs=[healthy()])
        prompts = []

        def fixlike(_w, _sv, c, *_args, extra_prompt="", **_kwargs):
            prompts.append(extra_prompt)
            return worker.agent(c)

        with (
            patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": str(self.root / "github")}),
            patch.object(work_units, "_do_fixlike", side_effect=fixlike),
        ):
            rc = work_units._run_github_stage(
                "fix-ci", work_units.do_fix_ci, worker, sv, survey_mod.Candidate(7, head), None, False
            )
        return rc, prompts

    def test_a_peers_attempts_decide_which_fix_ci_head_may_close_a_pr(self):
        pushed, per_pr = "d" * 40, "ci-pr-7"
        limit = survey_mod.MAX_CI_PR_ATTEMPTS
        live = {"state": "OPEN", "headRefOid": HEAD, "baseRefName": "main"}
        peer = self.counters("peer")

        def spent():
            return work_units._budget_spent("fix-ci", SimpleNamespace(counters=self.counters("closer")), candidate)

        def offered():
            pr = replace(healthy(), head_oid=pushed, build_success=False, build_failed=True, build_failure_only=True)
            sv = survey_mod.Survey(worker_id="test", me_login="me", open_prs=[pr])
            survey_mod.classify_survey(
                None,
                None,
                None,
                self.counters("surveyor"),
                sv,
                enabled={"fix-ci"},
                compact=(),
                cached_only=False,
                pending=set(),
            )
            return [c.final_resolution for c in sv.red_ci.actionable]

        candidate = survey_mod.Candidate(7, pushed)

        def push(c):
            live["headRefOid"] = pushed
            c.progress = {"published": pushed}
            self.assertFalse(spent())  # recorded or not, this attempt is still in progress
            return 0

        first = self.ci_worker("first", live, agent=push)
        for _ in range(limit - 2):
            self.attempt(peer, per_pr)
        # A peer's attempt in progress may be refunded, so the one that fills the budget beside it is not
        # the last: it gets no merge instruction and leaves no evidence.
        saved = peer.checkpoint((per_pr,))
        self.assertTrue(peer.charge({per_pr: limit}))
        rc, prompts = self.run_ci_stage(first, HEAD)
        self.assertEqual((rc, prompts), (0, [""]))
        self.assertEqual(peer.ci_main_merge_head(7), "")
        peer.restore(saved)
        self.assertEqual(offered(), [False])

        # The attempt that spends the budget in completed attempts is the last, for every worker.
        live["headRefOid"] = HEAD
        rc, prompts = self.run_ci_stage(first, HEAD)
        self.assertEqual(rc, 0)
        self.assertIn("git merge --no-edit origin/main", prompts[0])
        self.assertEqual(peer.ci_main_merge_head(7), pushed)
        self.assertTrue((self.shared / "ci-main-merge-7.json").is_file())
        self.assertTrue(spent())
        self.assertEqual(offered(), [True])
        # A candidate surveyed before that is declined, and leaves the evidence in place.
        late = self.ci_worker("late", live, agent=Mock(side_effect=AssertionError("no attempt is left")))
        self.assertEqual(self.run_ci_stage(late, pushed), (None, []))
        self.assertTrue(spent())

        # An operator gives one attempt back. The peer that makes it drops the evidence, pushing or not.
        (self.shared / per_pr).write_text(str(limit - 1))
        self.assertFalse(spent())
        self.assertEqual(offered(), [False])
        rc, _prompts = self.run_ci_stage(self.ci_worker("late", live), pushed)
        self.assertEqual(rc, 0)
        self.assertEqual(survey_mod.completed_attempts(peer, per_pr), limit)
        self.assertFalse(spent())
        self.assertEqual(offered(), [])

    def test_a_reserved_fix_ci_attempt_keeps_the_recorded_head_open(self):
        pushed, per_pr = "d" * 40, "ci-pr-7"
        first = self.counters("first")
        for _ in range(survey_mod.MAX_CI_PR_ATTEMPTS - 1):
            self.attempt(first, per_pr)
        saved = first.checkpoint((per_pr,))
        self.assertTrue(first.charge({per_pr: survey_mod.MAX_CI_PR_ATTEMPTS}))
        first.record_ci_main_merge(7, start=HEAD, head=pushed, base="main", main="c" * 40, failure="verdict")
        closer = SimpleNamespace(counters=self.counters("closer"))
        candidate = survey_mod.Candidate(7, pushed)
        self.assertFalse(work_units._budget_spent("fix-ci", closer, candidate))
        first.settle(saved)
        self.assertTrue(work_units._budget_spent("fix-ci", closer, candidate))
        # Found to fail differently by one worker, the head is declined for all of them.
        closer.counters.decline_ci_main_merge(7, pushed)
        self.assertFalse(work_units._budget_spent("fix-ci", SimpleNamespace(counters=first), candidate))

    def test_a_pushed_head_a_peer_took_up_is_not_recorded(self):
        pushed = "d" * 40
        live = {"state": "OPEN", "headRefOid": HEAD, "baseRefName": "main"}
        peer, per_head = self.counters("peer"), f"ci-7-{HEAD[:12]}"
        for _ in range(survey_mod.MAX_CI_ATTEMPTS - 1):
            self.attempt(peer, per_head)

        def push(taken_up):
            def agent(c):
                live["headRefOid"] = pushed
                c.progress = {"published": pushed}
                if taken_up:
                    self.attempt(peer, f"ci-7-{pushed[:12]}")
                return 0

            return agent

        rc, prompts = self.run_ci_stage(self.ci_worker("first", live, agent=push(True)), HEAD)
        self.assertEqual(rc, 0)
        self.assertIn("git merge --no-edit origin/main", prompts[0])
        self.assertEqual(peer.ci_main_merge_head(7), "")

    def test_a_record_that_cannot_be_dropped_or_written_charges_or_closes_nothing(self):
        pushed, per_pr = "d" * 40, "ci-pr-7"
        live = {"state": "OPEN", "headRefOid": HEAD, "baseRefName": "main"}
        full = OSError(errno.ENOSPC, "No space left on device")
        worker = self.ci_worker("first", live, agent=Mock(side_effect=AssertionError("no attempt")))
        with patch.object(worker.counters, "clear_ci_main_merge", side_effect=full):
            self.assertEqual(self.run_ci_stage(worker, HEAD), (None, []))
        self.assertEqual((worker.counters.read(per_pr), survey_mod.completed_attempts(worker.counters, per_pr)), (0, 0))

        def push(c):
            live["headRefOid"] = pushed
            c.progress = {"published": pushed}
            return 0

        worker.agent = push
        for _ in range(survey_mod.MAX_CI_PR_ATTEMPTS - 1):
            self.attempt(worker.counters, per_pr)
        with patch.object(worker.counters, "record_ci_main_merge", side_effect=full):
            self.assertEqual(self.run_ci_stage(worker, HEAD)[0], 0)
        self.assertEqual(survey_mod.completed_attempts(worker.counters, per_pr), survey_mod.MAX_CI_PR_ATTEMPTS)
        self.assertEqual(worker.counters.ci_main_merge_head(7), "")

    def test_a_reset_budget_counts_only_the_attempts_made_since(self):
        pr = SimpleNamespace(number=7, automatic_bump=False, head_ref="feature", head_owner="me", head_repo="TauCeti")
        sv = SimpleNamespace(open_prs=[pr], owns=lambda _pr: True)

        def attempt(counters, name, *, finished=True):
            saved = counters.checkpoint((name,))
            self.assertTrue(counters.charge({name: 3}))
            if finished:
                counters.settle(saved)

        for stage, name in (("fix", FIX), ("rebase", "rebase-pr-7")):
            candidate = SimpleNamespace(pr=7, head=HEAD, rebase_budget_key="rebase-pr-7", foreign_repair_base="")

            def counted(name=name):
                fresh = self.counters("fresh")
                return fresh.read(name), survey_mod.completed_attempts(fresh, name)

            def spent(stage=stage, candidate=candidate):
                return work_units._budget_spent(stage, SimpleNamespace(counters=self.counters("fresh")), candidate)

            def close(stage=stage, candidate=candidate):
                """Whether the closer goes as far as the branch claim, which a peer holds here."""
                claims = SimpleNamespace(begin_branch_work=Mock(return_value=False))
                closer = SimpleNamespace(counters=self.counters("fresh"), claims=claims)
                self.assertIsNone(work_units._close_spent_pr(closer, sv, candidate, stage=stage))
                return claims.begin_branch_work.called

            def spend(counters, name=name, spent=spent):
                for _ in range(3):
                    self.assertFalse(spent())
                    attempt(counters, name)
                self.assertTrue(spent())

            # The worker that spent the budget goes on in the same process, or another one takes over.
            for later in ("first", "second"):
                with self.subTest(stage=stage, later=later):
                    first = self.counters("first")
                    worker = first if later == "first" else self.counters(later)
                    spend(first)
                    self.assertTrue(close())

                    # Deleting the counter is the documented reset. Neither a candidate chosen for closure
                    # before it nor the first repair after it closes the PR.
                    (self.shared / name).unlink()
                    self.assertEqual((counted(), close()), ((0, 0), False))
                    attempt(worker, name)
                    self.assertEqual((counted(), close()), ((1, 1), False))
                    # A reservation in progress, or abandoned, counts as completed no more than before.
                    attempt(worker, name)
                    attempt(worker, name, finished=False)
                    self.assertEqual((counted(), close()), ((3, 2), False))

                    # Lowering its number lowers the completed count as well.
                    (self.shared / name).unlink()
                    spend(worker)
                    (self.shared / name).write_text("1")
                    self.assertEqual(counted(), (1, 1))
                    attempt(worker, name, finished=False)
                    self.assertEqual(counted(), (2, 1))

                    # An attempt that was in progress at the reset ends after it, before a new one starts.
                    (self.shared / name).unlink()
                    saved = first.checkpoint((name,))
                    self.assertTrue(first.charge({name: 3}))
                    (self.shared / name).unlink()
                    first.settle(saved)
                    self.assertEqual(counted(), (0, 0))
                    spend(worker)
                    (self.shared / name).unlink()

    def attempt(self, counters, *names):
        """One attempt charged to `names` that ran to its end."""
        saved = counters.checkpoint(names)
        self.assertTrue(counters.charge(dict.fromkeys(names)))
        counters.settle(saved)

    @contextlib.contextmanager
    def peer_acts_after_the_read_of(self, name, action):
        """Run a peer's `action` right after the next read of the file `name`: at once if the directory's
        lock is free then, else when the block ends, since the peer would have waited for the lock."""
        real, reads, acted = Path.read_text, [], []

        def act():
            acted.append(True)
            action()

        def read_text(path, *args, **kwargs):
            text = real(path, *args, **kwargs)
            if path.name == name and not reads:
                reads.append(path)
                directory = os.open(path.parent, os.O_RDONLY)
                try:
                    fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    free = True
                except BlockingIOError:
                    free = False
                finally:
                    os.close(directory)
                if free:
                    act()
            return text

        with patch.object(Path, "read_text", read_text):
            yield
        self.assertTrue(reads, name)
        if not acted:
            act()

    def test_a_charge_between_the_reads_of_a_reset_budget_does_not_make_it_spent(self):
        for stage, name in (("fix", FIX), ("rebase", "rebase-pr-7")):
            done = survey_mod.COMPLETED_PREFIX + name
            for read in (done, name):
                with self.subTest(stage=stage, read=read):
                    first, second = self.counters("first"), self.counters("second")
                    closer = SimpleNamespace(counters=self.counters("closer"))
                    candidate = SimpleNamespace(pr=7, head=HEAD, rebase_budget_key="rebase-pr-7")
                    for _ in range(3):
                        self.attempt(first, name)
                    self.assertTrue(work_units._budget_spent(stage, closer, candidate))
                    # An operator gives one attempt back, and a peer starts it: two have completed.
                    (self.shared / name).write_text("2")
                    with self.peer_acts_after_the_read_of(read, lambda second=second, name=name: second.incr(name)):
                        self.assertFalse(work_units._budget_spent(stage, closer, candidate))
                    self.assertFalse(work_units._budget_spent(stage, closer, candidate))
                    self.assertEqual([self.number(self.shared / file) for file in (name, done)], ["3", "2"])
                    for file in (name, done):
                        (self.shared / file).unlink()

        # Nor do the first charges of a new budget make the attempt in progress at its reset the last.
        first, second = self.counters("first"), self.counters("second")
        for _ in range(2):
            self.attempt(first, FIX)
        self.assertTrue(first.charge({FIX: 3}))
        self.assertEqual(survey_mod.completed_attempts(first, FIX, charged=True), 2)
        (self.shared / FIX).unlink()
        with self.peer_acts_after_the_read_of(
            survey_mod.COMPLETED_PREFIX + FIX, lambda: [second.incr(FIX) for _ in range(3)]
        ):
            self.assertEqual(survey_mod.completed_attempts(first, FIX, charged=True), 0)
        self.assertEqual(survey_mod.completed_attempts(first, FIX, charged=True), 0)

    def test_the_last_check_before_a_closure_reads_one_moment_of_the_budget(self):
        first, second = self.counters("first"), self.counters("second")
        for _ in range(survey_mod.MAX_FIX_ATTEMPTS):
            self.attempt(first, FIX)
        pr = SimpleNamespace(
            number=7, author="me", automatic_bump=False, head_ref="feature", head_owner="me", head_repo="TauCeti"
        )
        sv = SimpleNamespace(open_prs=[pr], me_login="me")
        live = {"state": "OPEN", "headRefOid": HEAD, "author": {"login": "me"}, "labels": [], "isDraft": False}
        candidate = survey_mod.Candidate(7, HEAD, final_resolution=True)

        def close(during_the_fresh_reads):
            """`_close_spent_pr`, and whether it closed the PR."""
            views = [live, {"state": "CLOSED"}]

            def pr_view(*_args):
                if len(views) == 2:
                    during_the_fresh_reads()
                return views.pop(0)

            worker = SimpleNamespace(
                counters=self.counters("closer"),
                claims=Mock(begin_branch_work=Mock(return_value=True), held=("branch/7", "claims"), lost=None),
                gh=SimpleNamespace(pr_view=pr_view, repo="TauCetiProject/TauCeti"),
                rs=Mock(),
            )
            with (
                patch.object(work_units, "_still_actionable", return_value=True),
                patch.object(work_units, "report_runtime"),
                patch.object(work_units, "gh_run") as run,
            ):
                rc = work_units._close_spent_pr(worker, sv, candidate)
            return rc, run.called

        with contextlib.ExitStack() as stack:

            def reset_and_repair():
                (self.shared / FIX).write_text("2")
                done = survey_mod.COMPLETED_PREFIX + FIX
                stack.enter_context(self.peer_acts_after_the_read_of(done, repair))

            def repair():
                self.assertTrue(second.charge({FIX: survey_mod.MAX_FIX_ATTEMPTS}))

            self.assertEqual(close(reset_and_repair), (None, False))
        # The third repair ends without a push: now three attempts have completed.
        second.settle({FIX: (0, {})})
        self.assertEqual(close(lambda: None), (0, True))

    def test_a_rebase_budget_renewed_while_it_is_checked_closes_nothing(self):
        first, second = self.counters("first"), self.counters("second")
        first.observe_rebase_progress(replace(healthy(), build_status_at=100), handoff=False)
        key = first.rebase_budget_key(7)
        for _ in range(survey_mod.MAX_REBASE_ATTEMPTS - 1):
            self.attempt(first, key)
        last = first.checkpoint((key,))
        self.assertTrue(first.charge({key: survey_mod.MAX_REBASE_ATTEMPTS}))
        closer = SimpleNamespace(counters=self.counters("closer"))
        candidate = SimpleNamespace(pr=7, head=HEAD, rebase_budget_key=key)

        def renewed():
            # The last attempt's push turns green, a peer records it, and only then does the attempt end.
            second.observe_rebase_progress(replace(healthy(), head_oid="b" * 40, build_status_at=200), handoff=False)
            first.settle(last)

        with self.peer_acts_after_the_read_of("rebase-progress-7.json", renewed):
            self.assertFalse(work_units._budget_spent("rebase", closer, candidate))
        self.assertFalse(work_units._budget_spent("rebase", closer, candidate))
        self.assertEqual(survey_mod.completed_attempts(closer.counters, key), survey_mod.MAX_REBASE_ATTEMPTS)

    def test_a_completed_count_a_charge_could_not_read_does_not_outlive_a_reset(self):
        first, second, fresh = (self.counters(name) for name in ("first", "second", "fresh"))
        done = self.shared / (survey_mod.COMPLETED_PREFIX + FIX)
        for _ in range(3):
            self.attempt(first, FIX)
        (self.shared / FIX).write_text("2")
        saved = second.checkpoint((FIX,))
        with self.unreadable(done.name):
            self.assertTrue(second.charge({FIX: 3}))
        # Readable again, the three attempts from before the reset would close the PR on the running repair.
        self.assertLess(survey_mod.completed_attempts(fresh, FIX), 3)
        second.settle(saved)
        self.assertLess(survey_mod.completed_attempts(fresh, FIX), 3)

    def record_spent_budgets(self, counters, sv, stage):
        """The attempts that `budget-spent` records of PR 7 name after a round that surveyed `sv`."""
        with patch.dict(os.environ, {"TAUCETI_INCIDENTS_DIR": str(self.root / "incidents")}):
            worker = SimpleNamespace(gh=None, counters=counters)
            work_units.note_spent_budgets(worker, sv, SimpleNamespace(dry_run=False, prs=()))
            records = incidents.find(incidents.BUDGET_SPENT, incidents.subject(stage, 7, None))
        return [record["detail"].split("; ")[-1] for record in records]

    def test_a_budget_is_recorded_as_spent_only_on_completed_attempts(self):
        per_head, per_pr = "ci-7-" + HEAD[:12], "ci-pr-7"
        for stage, names, limit, used in (
            ("fix", (FIX,), survey_mod.MAX_FIX_ATTEMPTS, "3/3 attempts used"),
            ("rebase", ("rebase-pr-7",), survey_mod.MAX_REBASE_ATTEMPTS, "3/3 attempts used"),
            (
                "fix-ci",
                (per_head, per_pr),
                survey_mod.MAX_CI_ATTEMPTS,
                "3/3 attempts used at this head, 3/5 on the PR",
            ),
            ("fix-ci", (per_pr,), survey_mod.MAX_CI_PR_ATTEMPTS, "0/3 attempts used at this head, 5/5 on the PR"),
        ):
            with self.subTest(stage=stage, counters=names):
                first, second, surveyor = (self.counters(worker) for worker in ("first", "second", "surveyor"))
                name, done = names[0], survey_mod.COMPLETED_PREFIX + names[0]
                candidate = survey_mod.Candidate(
                    7, HEAD, "suppressed", attempts=limit, budget=3, rebase_budget_key="rebase-pr-7"
                )
                # What a survey that found the last attempt charged goes on to record.
                sv = survey_mod.Survey(worker_id="test")
                sv.kind(stage).suppressed.append(candidate)

                def recorded(surveyor=surveyor, sv=sv, stage=stage):
                    return self.record_spent_budgets(surveyor, sv, stage)

                def repair(second=second, name=name):
                    second.incr(name)

                for _ in range(limit - 1):
                    self.attempt(first, *names)
                # A peer's last attempt is in progress, then handed back.
                self.assertTrue(second.charge(dict.fromkeys(names, limit)))
                self.assertEqual(recorded(), [])
                work_units._refund(SimpleNamespace(counters=second), names)
                self.assertEqual(recorded(), [])
                # The last attempt completes, an operator gives one back, and a peer starts it.
                self.attempt(second, *names)
                (self.shared / name).write_text(str(limit - 1))
                with self.peer_acts_after_the_read_of(done, repair):
                    self.assertEqual(recorded(), [])
                self.assertEqual(recorded(), [])
                second.settle({name: (0, {})})
                self.assertEqual(recorded(), [used])
            for path in (*self.shared.iterdir(), *(self.root / "incidents").glob("*.json")):
                path.unlink()

    def test_a_rebase_budget_renewed_after_the_survey_is_not_recorded_as_spent(self):
        first, surveyor = self.counters("first"), self.counters("surveyor")
        for _ in range(survey_mod.MAX_REBASE_ATTEMPTS):
            self.attempt(first, "rebase-pr-7")
        bot = {"author": "app/bot", "author_is_bot": True, "head_owner": survey_mod.TAUCETI_OWNER}
        pr = replace(healthy(), build_success=False, **bot)

        def survey(pr):
            sv = survey_mod.Survey(worker_id="test", me_login="me", open_prs=[pr])
            gh = SimpleNamespace(rebase_requested=lambda *_args: True)
            with patch.object(survey_mod, "can_push", return_value=True):
                survey_mod.classify_survey(None, gh, None, surveyor, sv, enabled={"rebase"}, pending=set())
            self.assertEqual([c.pr for c in sv.rebaseable.suppressed], [7])
            return sv

        conflicting = survey(replace(pr, mergeable="CONFLICTING"))
        first.observe_rebase_progress(replace(healthy(), head_oid="b" * 40, build_status_at=100), handoff=False)
        self.assertEqual(self.record_spent_budgets(surveyor, conflicting, "rebase"), [])
        # A requested integration repair keeps the per-PR budget, which no checkpoint renews.
        requested = survey(replace(pr, labels=("needs-rebase",)))
        self.assertEqual(self.record_spent_budgets(surveyor, requested, "rebase"), ["3/3 attempts used"])

    def test_an_attempt_in_progress_at_a_reset_stays_out_of_the_new_budget(self):
        candidate = SimpleNamespace(pr=7, head=HEAD)
        counter, done = self.shared / FIX, self.shared / (survey_mod.COMPLETED_PREFIX + FIX)

        def counted():
            fresh = self.counters("fresh")
            return fresh.read(FIX), survey_mod.completed_attempts(fresh, FIX)

        def refunded(worker):
            work_units._refund(SimpleNamespace(counters=worker), (FIX,))

        def paused(_worker):
            raise GitHubUnavailable("paused")

        def edit_the_number():
            text = counter.read_text()
            self.assertTrue(text.startswith("2 "), text)
            counter.write_text("1" + text[1:])

        resets = (
            ("deleted", 0, counter.unlink),
            ("lowered", 1, lambda: counter.write_text("1\n")),
            ("lowered beside its stamp", 1, edit_the_number),
        )
        for reset, left, change in resets:
            for end in (lambda _worker: 0, refunded, paused):
                for peer_first in (True, False):
                    with self.subTest(reset=reset, end=end.__name__, peer_first=peer_first):
                        first, second = self.counters("first"), self.counters("second")
                        self.run_fix_stage(first, candidate)
                        saved = second.checkpoint((FIX,))

                        def stage(*_args, first=first, second=second, change=change, end=end, peer_first=peer_first):
                            self.assertTrue(first.charge({FIX: survey_mod.MAX_FIX_ATTEMPTS}))
                            change()
                            if peer_first:
                                self.assertTrue(second.charge({FIX: survey_mod.MAX_FIX_ATTEMPTS}))
                            return end(first)

                        with self.assertRaises(GitHubUnavailable) if end is paused else contextlib.nullcontext():
                            self.run_fix_stage(first, candidate, stage=stage)
                        if not peer_first:
                            self.assertEqual(counted(), (left, left))
                            self.assertTrue(second.charge({FIX: survey_mod.MAX_FIX_ATTEMPTS}))
                        # The new budget holds the peer's attempt, still in progress, and nothing of the old one.
                        self.assertEqual(counted(), (left + 1, left))
                        second.settle(saved)
                        self.assertEqual(counted(), (left + 1, left + 1))

                        # The same process charges, refunds and completes attempts of the new budget.
                        def again(*_args, first=first):
                            self.assertTrue(first.charge({FIX: survey_mod.MAX_FIX_ATTEMPTS}))
                            return refunded(first)

                        self.run_fix_stage(first, candidate, stage=again)
                        self.assertEqual(counted(), (left + 1, left + 1))
                        self.run_fix_stage(first, candidate)
                        self.assertEqual(counted(), (left + 2, left + 2))
                        counter.unlink()
                        done.unlink()

        # A reset between the start of a stage and its charge: the attempt is one of the new budget.
        first = self.counters("first")
        self.run_fix_stage(first, candidate)

        def reset_before_the_charge(*_args):
            counter.unlink()
            self.assertTrue(first.charge({FIX: survey_mod.MAX_FIX_ATTEMPTS}))
            return 0

        self.run_fix_stage(first, candidate, stage=reset_before_the_charge)
        self.assertEqual(counted(), (1, 1))

        # Each counter has its own generations: resetting one of a stage's two keeps the other's refund.
        keys = {"ci-7-" + HEAD[:12]: None, "ci-pr-7": None}
        saved = first.checkpoint(keys)
        self.assertTrue(first.charge(keys))
        (self.shared / "ci-pr-7").unlink()
        self.assertTrue(self.counters("second").charge(keys))
        first.restore(saved)
        self.assertEqual([self.number(self.shared / key) for key in keys], ["1", "1"])

    def test_a_spent_rebase_budget_closes_a_pr_only_on_completed_attempts(self):
        first, surveyor = self.counters("first"), self.counters("surveyor")
        rebase = "rebase-pr-7"
        limit = {rebase: survey_mod.MAX_REBASE_ATTEMPTS}
        for _ in range(survey_mod.MAX_REBASE_ATTEMPTS - 1):
            saved = first.checkpoint((rebase,))
            self.assertTrue(first.charge(limit))
            first.settle(saved)
        # A peer has reserved the last attempt and not finished it: it may yet be refunded.
        last = first.checkpoint((rebase,))
        self.assertTrue(first.charge(limit))

        def classify():
            pr = replace(healthy(), mergeable="CONFLICTING", build_success=False)
            sv = survey_mod.Survey(worker_id="test", me_login="me", open_prs=[pr])
            survey_mod.classify_survey(None, None, None, surveyor, sv, enabled={"rebase"}, pending=set())
            return sv, [(c.pr, c.final_resolution) for c in sv.rebaseable.actionable], len(sv.rebaseable.suppressed)

        sv, offered, suppressed = classify()
        self.assertEqual((offered, suppressed), ([], 1))
        candidate = replace(sv.rebaseable.suppressed[0], final_resolution=True)
        claims = SimpleNamespace(begin_branch_work=Mock(return_value=False))
        closer = SimpleNamespace(counters=surveyor, claims=claims)
        self.assertIsNone(work_units._close_spent_pr(closer, sv, candidate, stage="rebase"))
        claims.begin_branch_work.assert_not_called()
        # Once the last attempt completes, the owned conflicting head is offered for closure.
        first.settle(last)
        sv, offered, suppressed = classify()
        self.assertEqual((offered, suppressed), ([(7, True)], 0))
        self.assertIsNone(work_units._close_spent_pr(closer, sv, sv.rebaseable.actionable[0], stage="rebase"))
        claims.begin_branch_work.assert_called_once()

    def test_another_github_repository_has_its_own_budgets(self):
        self.shared.mkdir()
        self.shared.chmod(0o2770)
        workers = {}
        for name, repository in (
            ("fork", "Fork/TauCeti"),
            ("same", "fork/tauceti"),
            ("default", "TauCetiProject/TauCeti"),
        ):
            with patch.object(survey_mod, "TAUCETI", repository):
                workers[name] = self.counters(name)
        workers["fork"].incr(FIX)
        self.assertEqual(workers["same"].incr(FIX), 2)
        self.assertEqual(workers["default"].read(FIX), 0)
        workers["fork"].observe_rebase_progress(healthy(), handoff=False)
        self.assertEqual(workers["default"].rebase_budget_key(7), "rebase-pr-7")
        self.assertNotEqual(workers["same"].rebase_budget_key(7), "rebase-pr-7")
        fork = self.shared / "github" / "fork" / "tauceti"
        self.assertEqual(self.number(fork / FIX), "2")
        self.assertTrue((fork / "rebase-progress-7.json").is_file())
        self.assertEqual(sorted(path.name for path in self.shared.iterdir()), ["github"])
        for directory in (self.shared / "github", self.shared / "github" / "fork", fork):
            self.assertEqual(directory.stat().st_mode, self.shared.stat().st_mode)

    def unreadable(self, name, *, after=0):
        """Every read of the counter `name` past the first `after` fails with an I/O error."""
        real, reads = Path.read_text, []

        def read_text(path, *args, **kwargs):
            if path.name == name:
                reads.append(path)
                if len(reads) > after:
                    raise OSError(errno.EIO, "input/output error")
            return real(path, *args, **kwargs)

        return patch.object(Path, "read_text", read_text)

    def test_an_unreadable_counter_defers_the_attempt(self):
        per_head, per_pr = "ci-7-" + HEAD[:12], "ci-pr-7"
        limits = {per_head: survey_mod.MAX_CI_ATTEMPTS, per_pr: survey_mod.MAX_CI_PR_ATTEMPTS}
        spent = str(survey_mod.MAX_CI_PR_ATTEMPTS).encode()
        candidate = SimpleNamespace(pr=7, head=HEAD)
        sv = SimpleNamespace(open_prs=[])
        self.shared.mkdir()

        def files():
            return {path.name: path.read_bytes() for path in self.shared.iterdir()}

        # A new head of a PR whose lifetime budget is spent; the second read under the lock fails, or
        # finds something that is no count.
        for content in (spent, b"", b"five", b"5 five", b"\xff", "\u00b2".encode()):
            (self.shared / per_pr).write_bytes(content)
            failure = self.unreadable(per_pr) if content == spent else contextlib.nullcontext()
            worker = SimpleNamespace(counters=self.counters("first"), cfg=None)
            with failure, patch.object(work_units, "_do_fixlike", return_value=0) as launched:
                with self.assertRaises(survey_mod.AttemptsUnavailable):
                    worker.counters.charge(limits)
                self.assertIsNone(work_units.do_fix_ci(worker, sv, candidate, None, False))
                self.assertIsNone(
                    work_units._run_github_stage("fix-ci", work_units.do_fix_ci, worker, sv, candidate, None, False)
                )
                with self.assertRaises(survey_mod.AttemptsUnavailable):
                    worker.counters.incr(per_pr)
            launched.assert_not_called()
            self.assertEqual(files(), {per_pr: content})

        # A missing counter is still an unspent budget.
        (self.shared / per_pr).unlink()
        self.assertTrue(self.counters("first").charge(limits))
        self.assertEqual({name: self.number(self.shared / name) for name in files()}, {per_head: "1", per_pr: "1"})

        # A worker's own counters read as before.
        private = self.counters("private", shared=False)
        (self.root / "private").mkdir()
        (self.root / "private" / per_pr).write_text("five")
        self.assertTrue(private.charge(limits))
        self.assertEqual(private.read(per_pr), 1)

    def test_a_survey_holds_back_a_pr_whose_attempts_cannot_be_counted(self):
        self.shared.mkdir()
        meta = SimpleNamespace(data={"head_sha": HEAD, "states": {"rubric": "blocking"}}, provenance="fresh")
        rs = SimpleNamespace(
            gh_meta=lambda *_args, **_kwargs: meta,
            ledger_blocking=lambda *_args: True,
            newest_contest_reply=lambda *_args, **_kwargs: None,
        )
        red = replace(healthy(), build_success=False, build_failed=True)
        partial = {"compact": [{"pr": {"number": 7}, "review": {}}], "cached_only": True}
        for stage, name, pr, facts in (
            ("fix", FIX, replace(healthy(), labels=("awaiting-author",)), {}),
            ("fix", FIX, replace(healthy(), labels=("awaiting-author",)), partial),
            ("fix-ci", "ci-7-" + HEAD[:12], red, {}),
            ("fix-ci", "ci-pr-7", red, {}),
            ("bump", "bump-pr-7", replace(red, head_ref=survey_mod.BUMP_HEAD_PREFIX + "x"), {}),
            ("lint-repair", "lint-repair-pr-7", replace(red, head_ref=survey_mod.LINT_REPAIR_HEAD_PREFIX + "x"), {}),
        ):
            with self.subTest(counter=name, partial=bool(facts)):

                def classify(pr=pr, stage=stage, facts=facts):
                    sv = survey_mod.Survey(worker_id="test", me_login="me", open_prs=[pr])
                    survey_mod.classify_survey(
                        None, None, rs, self.counters("surveyor"), sv, enabled={stage}, pending=set(), **facts
                    )
                    return sv.kind(stage)

                self.assertEqual([c.pr for c in classify().actionable], [7])
                (self.shared / name).write_text("garbage")
                kind = classify()
                self.assertEqual((kind.actionable, [c.pr for c in kind.suppressed]), ([], [7]))
                self.assertIn(f"{name} is malformed", kind.suppressed[0].reason)
                if stage in incidents.STAGES:
                    # An uncounted budget is not a spent one: a round leaves no `budget-spent` record.
                    records = self.root / "incidents"
                    worker = SimpleNamespace(gh=None, counters=self.counters("surveyor"))
                    sv = survey_mod.Survey(worker_id="test")
                    sv.kind(stage).suppressed = kind.suppressed
                    with patch.dict(os.environ, {"TAUCETI_INCIDENTS_DIR": str(records)}):
                        work_units.note_spent_budgets(worker, sv, SimpleNamespace(dry_run=False, prs=()))
                    self.assertFalse(records.exists())
                (self.shared / name).unlink()

    def test_a_counter_that_becomes_unreadable_after_the_survey_only_skips_its_own_record(self):
        counters = self.counters("first")
        for number in (7, 8):
            for _ in range(survey_mod.MAX_CI_PR_ATTEMPTS):
                self.attempt(counters, f"ci-pr-{number}")
        red = [replace(healthy(number), build_success=False, build_failed=True) for number in (7, 8)]
        sv = survey_mod.Survey(worker_id="test", me_login="me", open_prs=red)
        survey_mod.classify_survey(None, None, None, counters, sv, enabled={"fix-ci"}, pending=set())
        self.assertEqual([(c.pr, c.budget_unread) for c in sv.red_ci.suppressed], [(7, False), (8, False)])

        def recorded():
            work_units.note_spent_budgets(
                SimpleNamespace(gh=None, counters=counters), sv, SimpleNamespace(dry_run=False, prs=())
            )
            subjects = {number: incidents.subject("fix-ci", number, None) for number in (7, 8)}
            return [number for number in subjects if incidents.find(incidents.BUDGET_SPENT, subjects[number])]

        with patch.dict(os.environ, {"TAUCETI_INCIDENTS_DIR": str(self.root / "incidents")}):
            with self.unreadable("ci-pr-7"):
                self.assertEqual(recorded(), [8])
            # The next round that can read it records it.
            self.assertEqual(recorded(), [7, 8])

    def test_a_refund_leaves_an_unreadable_counter_charged(self):
        keys = ("ci-7-" + HEAD[:12], "ci-pr-7")
        candidate = SimpleNamespace(pr=7, head=HEAD, foreign_repair_base="")
        pr = SimpleNamespace(number=7, head_ref="feature", head_owner="me", head_repo="TauCeti")
        sv = SimpleNamespace(open_prs=[pr])
        counters = self.counters("first")

        # Losing the claim still only declines the candidate, and refunds the counter that can be read.
        self.assertTrue(counters.charge(dict.fromkeys(keys)))
        claims = SimpleNamespace(begin_branch_work=lambda *_args: False)
        worker = SimpleNamespace(counters=counters, claims=claims, cfg=None)
        with self.unreadable(keys[0]):
            self.assertIsNone(
                work_units._do_fixlike(
                    worker, sv, candidate, None, False, prompt_file="fix-ci.md", label="fix-ci", charged=keys
                )
            )
        self.assertEqual([counters.read(key) for key in keys], [1, 0])

        # So does an import repair request this worker cannot verify.
        request = f"<!--tauceti-import-repair:v1 {HEAD}-->"
        pr.labels = ["needs-rebase"]
        self.assertTrue(counters.charge({"rebase-pr-7": None}))
        worker.gh = SimpleNamespace(rebase_request_body=lambda *_args: request)
        with self.unreadable("rebase-pr-7"):
            self.assertIsNone(
                work_units._do_fixlike(
                    worker,
                    sv,
                    candidate,
                    None,
                    False,
                    prompt_file="rebase.md",
                    label="rebase",
                    charged=("rebase-pr-7",),
                )
            )
        self.assertEqual(counters.read("rebase-pr-7"), 1)

        # A GitHub pause is still raised as one.
        def interrupted(*_args):
            self.assertTrue(counters.charge(dict.fromkeys(keys)))
            raise GitHubUnavailable("paused")

        with (
            # The stage's two checkpoints and its charge read the counter; the refund cannot.
            self.unreadable(keys[0], after=3),
            patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": str(self.root / "github")}),
            self.assertRaises(GitHubUnavailable),
        ):
            work_units._run_github_stage("fix-ci", interrupted, worker, None, candidate, None, False)
        self.assertEqual([counters.read(key) for key in keys], [2, 0])

        # A refund allowance that cannot be counted grants no refund.
        (self.shared / "infra-fix-ci-7").write_text("garbage")
        agents._LAST_AGENT_FAILURE = "provider returned 529"
        self.assertIsNone(work_units._refund_infra_failure(worker, candidate, "fix-ci", keys))
        self.assertEqual([counters.read(key) for key in keys], [2, 0])
        self.assertEqual((self.shared / "infra-fix-ci-7").read_text(), "garbage")

    def test_an_unreadable_completed_count_is_kept_and_closes_nothing(self):
        first = self.counters("first")
        candidate = SimpleNamespace(pr=7, head=HEAD, foreign_repair_base="")
        for _ in range(survey_mod.MAX_FIX_ATTEMPTS - 1):
            self.run_fix_stage(first, candidate)
        done = self.shared / (survey_mod.COMPLETED_PREFIX + FIX)
        with self.unreadable(done.name):
            self.assertEqual(self.run_fix_stage(first, candidate), 0)
            self.assertEqual(survey_mod.completed_attempts(first, FIX), 0)
            claims = SimpleNamespace(begin_branch_work=Mock(return_value=True))
            closer = SimpleNamespace(counters=first, claims=claims)
            sv = SimpleNamespace(open_prs=[], owns=lambda _pr: True)
            self.assertIsNone(work_units._close_spent_pr(closer, sv, candidate))
            claims.begin_branch_work.assert_not_called()
        self.assertEqual(done.read_text(), str(survey_mod.MAX_FIX_ATTEMPTS - 1))
        self.assertEqual(first.read(FIX), survey_mod.MAX_FIX_ATTEMPTS)
        # Nor can a completed count be trusted beside a counter that cannot be read: it may have been reset.
        with self.unreadable(FIX):
            self.assertEqual(survey_mod.completed_attempts(first, FIX), 0)

    def test_the_outage_refund_allowance_is_shared(self):
        first, second = self.counters("first"), self.counters("second")
        candidate = SimpleNamespace(pr=7, head=HEAD)
        for counters in (first, second):
            counters.incr(FIX)
            agents._LAST_AGENT_FAILURE = "provider returned 529"
            with self.assertRaises(NoProgress):
                work_units._refund_infra_failure(SimpleNamespace(counters=counters), candidate, "fix", (FIX,))
        self.assertEqual(first.read(FIX), 0)
        self.assertEqual(self.number(self.shared / "infra-fix-7"), "2")


if __name__ == "__main__":
    unittest.main()
