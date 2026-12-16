"""Shared review resolution works without installed Review/Worker metadata."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_worker import review_runtime, work_units
from tauceti_worker.config import NoProgress


class ReviewRuntime(unittest.TestCase):
    def setUp(self):
        review_runtime.settle_recovery_status(complete=False)  # no fields raised by another test

    def engine(self, root):
        (root / "runner").mkdir(parents=True)
        (root / "runner/cli.py").write_text('print("engine")')
        (root / "rubrics").mkdir()
        return root

    def test_source_override_needs_no_distribution_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = self.engine(Path(directory) / "engine")
            with (
                patch.dict(os.environ, {"TAUCETI_REVIEW_ENGINE_DIR": str(root), "TAUCETI_REVIEW_REF": ""}),
                patch("importlib.metadata.distribution", side_effect=AssertionError("installed distribution assumed")),
                patch("tauceti_worker.agents.fetch_ref", side_effect=AssertionError("override was ignored")),
            ):
                runtime = review_runtime.resolve(SimpleNamespace(state=Path(directory)))
            command = runtime.command("7", "--post")
            self.assertEqual(command[:2], [sys.executable, str(root / "runner/cli.py")])
            self.assertIn("--repo-dir", command)
            self.assertEqual(command[-2:], ["7", "--post"])

    def test_public_engine_resolution_does_not_inherit_native_git_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)
            self.engine(state / "refs/review-engine")
            inherited = dict(
                TAUCETI_SOURCE_BINDING="native",
                TAUCETI_FORGEJO_TOKEN_FILE="/private/token",
                GIT_NO_LAZY_FETCH="1",
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="protocol.allow",
                GIT_CONFIG_VALUE_0="never",
            )

            def fetch(repo, path):
                self.assertNotIn("TAUCETI_SOURCE_BINDING", os.environ)
                self.assertNotIn("TAUCETI_FORGEJO_TOKEN_FILE", os.environ)
                settings = {
                    os.environ.get(f"GIT_CONFIG_KEY_{i}"): os.environ.get(f"GIT_CONFIG_VALUE_{i}")
                    for i in range(int(os.environ.get("GIT_CONFIG_COUNT", "0")))
                }
                self.assertNotEqual(settings.get("protocol.allow"), "never")
                self.assertNotEqual(os.environ.get("GIT_NO_LAZY_FETCH"), "1")
                return True

            with (
                patch.dict(os.environ, {**inherited, "TAUCETI_REVIEW_REF": "", "TAUCETI_REVIEW_ENGINE_DIR": ""}),
                patch("tauceti_worker.agents.fetch_ref", side_effect=fetch),
                patch("subprocess.run", return_value=SimpleNamespace(returncode=1, stdout="")),
            ):
                review_runtime.resolve(SimpleNamespace(state=state))
                self.assertEqual(os.environ["TAUCETI_SOURCE_BINDING"], "native")

    def test_invalid_configured_revision_is_rejected_before_fetch(self):
        with patch.dict(os.environ, {"TAUCETI_REVIEW_REF": "floating-branch"}), self.assertRaises(NoProgress):
            review_runtime.resolve(SimpleNamespace(state=Path("/unused")))

    def test_archive_uses_the_same_resolved_runtime_and_preserves_failed_outbox(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outbox = root / "store/outbox"
            outbox.mkdir(parents=True)
            record = outbox / "record.json"
            record.write_text("{}")
            runtime = review_runtime.ReviewRuntime(root / "engine", "a" * 40)
            worker = SimpleNamespace(
                cfg=SimpleNamespace(store_dir=root / "store", logdir=root / "logs"), review_runtime=runtime
            )
            with (
                patch("tauceti_worker.review_runtime.resolve", side_effect=AssertionError("engine resolved twice")),
                patch.object(work_units, "can_push", return_value=True),
                patch("tauceti_worker.worker_sources.shared_github_environment") as environment,
                patch.object(
                    work_units.subprocess,
                    "run",
                    return_value=SimpleNamespace(returncode=1, stdout="", stderr="offline"),
                ) as run,
            ):
                self.assertEqual(work_units._sync_review_outbox(worker, 7), 1)
            self.assertEqual(run.call_args.args[0][:2], runtime.command()[:2])
            self.assertIn("--sync-only", run.call_args.args[0])
            environment.assert_called_once()
            self.assertTrue(record.exists())

    def test_pending_work_recognizes_both_plan_names_and_unchanged_completion(self):
        import json

        with tempfile.TemporaryDirectory() as directory:
            cfg = SimpleNamespace(state=Path(directory))
            for name in ("plan.json", "post_plan.json"):
                work = cfg.state / "review-work" / name
                work.mkdir(parents=True)
                (work / "review-context.json").write_text(json.dumps(dict(pr=7, head="a" * 40)))
                (work / name).write_text(json.dumps(dict(head_sha="a" * 40)))
                self.assertEqual(review_runtime.pending_reviews(cfg), {(7, "a" * 40)})
                (work / "publication.json").write_text("{unreadable")
                self.assertEqual(review_runtime.pending_reviews(cfg), {(7, "a" * 40)})
                (work / "publication.json").unlink()
                (work / name).write_text(json.dumps(dict(head_sha="a" * 40, review_changed=False)))
                self.assertEqual(review_runtime.pending_reviews(cfg), set())

    def test_archive_permission_check_uses_shared_forge_context(self):
        import contextlib

        from tauceti_worker import worker_sources

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outbox = root / "outbox"
            outbox.mkdir()
            (outbox / "record.json").write_text("{}")
            worker = SimpleNamespace(cfg=SimpleNamespace(store_dir=root))
            selected = SimpleNamespace(
                validate_binding=lambda: (_ for _ in ()).throw(
                    AssertionError("archive permission queried on content source")
                )
            )
            marker = worker_sources._selected.set(selected)
            try:

                @contextlib.contextmanager
                def shared(**kwargs):
                    self.assertFalse(kwargs["required"])
                    unselect = worker_sources._selected.set(None)
                    try:
                        yield
                    finally:
                        worker_sources._selected.reset(unselect)

                def permission(repo):
                    self.assertIsNone(worker_sources.current())
                    return False

                with (
                    patch.object(worker_sources, "shared_github_environment", shared),
                    patch.object(work_units, "can_push", side_effect=permission),
                ):
                    self.assertEqual(work_units._sync_review_outbox(worker, 7), 0)
                self.assertIs(worker_sources.current(), selected)
                self.assertTrue((outbox / "record.json").exists())
            finally:
                worker_sources._selected.reset(marker)

    def test_recovery_reports_publication_outcomes_without_private_context(self):
        import json

        from tauceti_worker import live_use, review_app

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cfg = SimpleNamespace(state=root, store=root / "ledger.json", store_dir=root)
            worker = SimpleNamespace(cfg=cfg, gh=SimpleNamespace(repo="team/project"))
            for actor in ("account", "fixture-app"):
                work = root / "review-work" / actor
                work.mkdir(parents=True)
                record = dict(
                    source=dict(forge=dict(kind="github", url="https://github.com"), name="team/project"),
                    ledger=str(cfg.store),
                    state="prepared",
                    actor=actor,
                    pr=7,
                    head="a" * 40,
                )
                (work / "publication.json").write_text(json.dumps(record))
                (work / "review-context.json").write_text(json.dumps(dict(lifecycle=2)))
            with (
                patch.object(live_use, "live_users", return_value=[]),
                patch.object(review_app, "app_login", return_value="fixture-app"),
                patch.object(review_app, "engine_overrides", return_value={}),
                patch.object(review_runtime, "resolve", return_value=review_runtime.ReviewRuntime(root, "a" * 40)),
                patch.object(review_runtime, "report_runtime") as report,
                patch("subprocess.run") as run,
            ):
                run.side_effect = [SimpleNamespace(returncode=85), SimpleNamespace(returncode=86)]
                with self.assertRaises(NoProgress):
                    review_runtime.recover(worker)
                self.assertEqual(
                    [c.kwargs for c in report.call_args_list],
                    [dict(review_recovery_retry=True), dict(review_recovery_blocked=True)],
                )
                report.reset_mock()
                for code in (0, 82, 84, 87):
                    run.side_effect = [SimpleNamespace(returncode=code)] * 2
                    self.assertEqual(review_runtime.recover(worker), code == 0)
                report.assert_not_called()
                for code in (71, -9, 85):
                    run.side_effect = [SimpleNamespace(returncode=0), SimpleNamespace(returncode=code)]
                    with self.assertRaises(NoProgress):
                        review_runtime.recover(worker)
                    report.assert_called_once_with(review_recovery_retry=True)
                    report.reset_mock()
                run.side_effect = [SimpleNamespace(returncode=86)]
                with (
                    # The App's token could not be minted: recovery never ran for its work.
                    patch.object(review_app, "engine_overrides", side_effect=NoProgress("App unavailable")),
                    self.assertRaises(NoProgress) as unavailable,
                ):
                    review_runtime.recover(worker)
                self.assertNotIsInstance(unavailable.exception, review_runtime.RecoveryWithheld)
                report.assert_called_once_with(review_recovery_blocked=True)

    def test_saved_review_warning_survives_unrelated_work_until_recovery_runs_clean(self):
        import json

        from tauceti_worker import cli, live_use, review_app, worker_manager, worker_sources
        from tauceti_worker.runtime_status import STATUS_ENV, read_json, report_runtime

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            status = root / "status.json"
            cfg = SimpleNamespace(state=root, store=root / "ledger.json", store_dir=root)
            work = root / "review-work" / "saved"
            work.mkdir(parents=True)
            (work / "publication.json").write_text(
                json.dumps(
                    dict(
                        source=dict(forge=dict(kind="github", url="https://github.com"), name="team/project"),
                        ledger=str(cfg.store),
                        state="prepared",
                        actor="account",
                        pr=7,
                        head="a" * 40,
                    )
                )
            )
            (work / "review-context.json").write_text(json.dumps(dict(lifecycle=2)))
            github = SimpleNamespace(repo="team/project")

            def flags():
                value = read_json(status)
                # An absent field reads as false: workers that never raised one do not write it.
                return value.get("review_recovery_blocked", False), value.get("review_recovery_retry", False)

            def shown():
                item = dict(read_json(status), id="w1", desired="running", actual="idle", spec={"id": "w1"})
                lines = worker_manager._worker_status_lines(Path("/tmp/workers.toml"), [item], True, width=100)
                return [line.strip() for line in lines if "saved review" in line]

            def round_(code, prs=(), native=False):
                run.side_effect = [SimpleNamespace(returncode=code)]
                with patch.object(worker_sources, "enabled", return_value=native):
                    return cli._recover_saved_reviews(cfg, prs)

            with (
                patch.dict(os.environ, {STATUS_ENV: str(status)}),
                patch.object(cli, "GitHub", return_value=github) as connect,
                patch.object(live_use, "live_users", return_value=[]),
                patch.object(review_app, "app_login", return_value="fixture-app"),
                patch.object(review_runtime, "resolve", return_value=review_runtime.ReviewRuntime(root, "a" * 40)),
                patch("tauceti_worker.multi_source.publish_native_reviews", return_value=False) as native,
                patch("subprocess.run") as run,
            ):
                # The publisher is unavailable: recovery withholds the head and the round goes on.
                self.assertFalse(round_(86))
                self.assertEqual(flags(), (True, False))
                # Unrelated work succeeds in between and rewrites the worker's state and activity.
                report_runtime("running", phase="fix", target="PR #9  https://github.com/team/project/pull/9")
                report_runtime("idle", detail="round finished", phase=None, target=None)
                self.assertEqual(flags(), (True, False))
                self.assertEqual(
                    shown(),
                    ["reviews:  saved review needs its original publisher or a record repair (operator action)"],
                )
                # Recovery that could not start, or ran for only some PRs, proves nothing about the rest.
                connect.side_effect = OSError("GitHub unavailable")
                self.assertFalse(round_(0))
                connect.side_effect = None
                self.assertEqual(flags(), (True, False))
                with patch.object(review_runtime, "resolve", side_effect=NoProgress("engine could not be prepared")):
                    self.assertFalse(round_(0))
                self.assertEqual(flags(), (True, False))
                with (
                    patch.object(review_app, "app_login", return_value="account"),
                    patch.object(review_app, "engine_overrides", side_effect=NoProgress("App unavailable")),
                ):
                    self.assertFalse(round_(0))
                self.assertEqual(flags(), (True, False))
                self.assertFalse(round_(85, prs=(7,)))
                self.assertEqual(flags(), (True, True))
                # A complete round replaces the earlier verdict with its own.
                self.assertFalse(round_(85))
                self.assertEqual(flags(), (False, True))
                self.assertEqual(
                    shown(), ["reviews:  saved review publication failed or is unconfirmed; retried each round"]
                )
                # Publishing on GitHub ends the round before native sources are tried.
                self.assertTrue(round_(0, native=True))
                native.assert_not_called()
                self.assertEqual(flags(), (False, True))
                self.assertTrue(round_(0))
                self.assertEqual(flags(), (False, False))
                self.assertEqual(shown(), [])

    def test_recovery_processes_good_work_before_deferring_an_unreadable_receipt(self):
        import json

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cfg = SimpleNamespace(state=root, store=root / "ledger.json", store_dir=root)
            worker = SimpleNamespace(cfg=cfg, gh=SimpleNamespace(repo="team/project"))
            bad = root / "review-work/a-unreadable"
            good = bad.with_name("z-good")
            bad.mkdir(parents=True)
            (bad / "publication.json").write_text("{invalid")
            with patch.object(review_runtime, "report_runtime") as report:
                with self.assertRaisesRegex(NoProgress, "publication record is unreadable"):
                    review_runtime.recover(worker)
                report.assert_called_once_with(review_recovery_blocked=True)
            good.mkdir()
            (good / "publication.json").write_text(
                json.dumps(
                    dict(
                        source=dict(forge=dict(kind="github", url="https://github.com"), name="team/project"),
                        ledger=str(cfg.store),
                        state="prepared",
                        pr=7,
                        head="a" * 40,
                    )
                )
            )
            (good / "review-context.json").write_text(json.dumps(dict(lifecycle=2)))
            foreign = bad.with_name("a-foreign")
            foreign.mkdir()
            record = json.loads((good / "publication.json").read_text())
            record["source"]["name"] = "other/repository"
            (foreign / "publication.json").write_text(json.dumps(record))
            runtime = review_runtime.ReviewRuntime(root / "engine", "a" * 40)
            from tauceti_worker import live_use

            with (
                patch.object(review_runtime, "resolve", return_value=runtime),
                patch("subprocess.run", return_value=SimpleNamespace(returncode=0)) as run,
                patch.object(review_runtime, "report_runtime") as report,
                # Liveness scans every process of the user, which concurrent test modules share; this
                # test is about receipt ordering, so no process holds the workspaces.
                patch.object(live_use, "live_users", return_value=[]),
            ):
                self.assertTrue(review_runtime.recover(worker))
                report.assert_called_once_with(review_recovery_blocked=True)
                run.return_value.returncode = 86
                self.assertFalse(review_runtime.recover(worker))
            self.assertIn("z-good", run.call_args.args[0])
            self.assertNotIn("a-unreadable", run.call_args.args[0])
            self.assertNotIn("a-foreign", run.call_args.args[0])
            self.assertEqual((bad / "publication.json").read_text(), "{invalid")


if __name__ == "__main__":
    unittest.main()
