"""Offline author-side import handoff, claim and publication checks."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import importlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tauceti_tools import survey_facts

from tauceti_worker import import_repair as guard
from tauceti_worker import round as rounds
from tauceti_worker import work_units
from tauceti_worker.github import GitHub

HEAD, BASE = "a" * 40, "b" * 40
SCOPE = (10, HEAD, "work", "me/TauCeti", BASE)
BODY = (
    "Merge-queue recovery for head `aaaaaaa`: stale import after a clean merge.\n"
    f"<!--tauceti-import-repair:v1 {HEAD}-->\n"
    f"<!--tauceti-import-base:v1 {BASE}-->"
)


class ImportRepair(unittest.TestCase):
    def setUp(self):
        self.row = {"user": {"login": "tauceti-review-bot[bot]"}, "body": BODY}
        self.live = {
            "number": 10,
            "state": "open",
            "draft": False,
            "mergeable": True,
            "user": {"id": 5},
            "head": {"repo": {"owner": {"id": 5}, "fork": True, "full_name": "me/TauCeti"}, "sha": HEAD, "ref": "work"},
            "base": {"repo": {"full_name": guard.REPO}, "sha": BASE, "ref": "main"},
            "labels": [{"name": "needs-rebase"}],
        }
        self.api = {
            "user": {"login": "me", "id": 5},
            "repos/me/TauCeti": {"permissions": {"push": True}},
            f"repos/{guard.REPO}/issues/10/comments?per_page=100": [[], [self.row]],
            f"repos/{guard.REPO}/pulls/10": self.live,
        }
        self.enterContext(patch.object(guard, "_api", lambda path, *args: self.api[path]))
        self.queue = Mock(return_value=True)
        self.owns = Mock(return_value=True)
        self.enterContext(
            patch.dict(
                sys.modules, {"tauceti_tools.queue_guard": SimpleNamespace(available=self.queue, owns_label=self.owns)}
            )
        )
        # Worker CI may pin a Tools revision before the optional route exists.
        if not hasattr(survey_facts, "latest_import_request"):

            def recognized(rows):
                if rows and rows[-1]["user"]["login"] == "tauceti-review-bot[bot]" and rows[-1]["body"] == BODY:
                    return HEAD
                return None

            self.enterContext(patch.object(survey_facts, "latest_import_request", recognized, create=True))

    def test_only_live_owned_request(self):
        self.assertTrue(guard.authorized(*SCOPE))
        self.queue.assert_called_once_with(10, HEAD)
        self.owns.assert_called_once_with(10, HEAD, BASE)
        self.owns.return_value = False
        self.assertFalse(guard.authorized(*SCOPE))
        self.owns.return_value = True
        for obj, change in (
            (self.live, {"state": "closed"}),
            (self.live, {"draft": True}),
            (self.live, {"mergeable": None}),
            (self.live["user"], {"id": 7}),
            (self.live["head"], {"sha": BASE}),
            (self.live["base"], {"sha": HEAD}),
            (self.live["head"], {"ref": "unrelated"}),
            (self.live["head"]["repo"], {"owner": {"id": 4}}),
            (self.api["user"], {"login": "other"}),
            (self.api["repos/me/TauCeti"], {"permissions": {}}),
            (self.row, {"body": BODY.replace(BASE, HEAD)}),
            (self.row, {"user": {"login": "fake"}}),
        ):
            with patch.dict(obj, change):
                self.assertFalse(guard.authorized(*SCOPE), change)
        for name in guard.BLOCK:
            with patch.dict(self.live, labels=[{"name": name}, {"name": "needs-rebase"}]):
                self.assertFalse(guard.authorized(*SCOPE), name)
        self.queue.return_value = False
        self.assertFalse(guard.authorized(*SCOPE))
        with patch.dict(sys.modules, {"tauceti_tools.queue_guard": None}):
            self.assertFalse(guard.authorized(*SCOPE))

    def test_forget_evidence_does_not_downgrade(self):
        gh = GitHub()
        with patch.object(gh, "issue_comments", return_value=[self.row]):
            self.assertEqual(survey_facts.rebase_heads([self.row]), [])
            self.assertTrue(gh.rebase_requested(10, HEAD))
            self.assertEqual(gh.rebase_request_body(10, HEAD), BODY)
        p = SimpleNamespace(number=10, head_owner="me", head_repo="TauCeti", head_ref="work", labels=[])
        w = SimpleNamespace(gh=gh, claims=Mock(), counters=Mock())
        w.counters.read.return_value = 1
        c = SimpleNamespace(pr=10, head=HEAD, reason="conflicting")
        with patch.object(gh, "issue_comments", return_value=None):
            self.assertIsNone(
                work_units._do_fixlike(
                    w,
                    SimpleNamespace(open_prs=[p]),
                    c,
                    SimpleNamespace(),
                    False,
                    label="rebase",
                    prompt_file="rebase.md",
                    charged=("budget",),
                )
            )
        w.claims.begin_branch_work.assert_not_called()
        w.counters.write.assert_called_once_with("budget", 0)

    def test_mirror_cannot_downgrade_dispatch(self):
        gh = GitHub()
        generic = {
            "body": f"Merge-queue recovery for head `aaaaaaa`\n<!--tauceti-rebase:v1 {HEAD}-->",
            "user": {"login": "tauceti-queue[bot]"},
        }
        with patch.object(gh, "issue_comments", side_effect=[[self.row], [generic]]):
            self.assertTrue(gh.rebase_requested(10, HEAD))
            self.assertEqual(gh.rebase_request_body(10, HEAD), generic["body"])
            self.assertIn((10, HEAD), gh.import_requests)

    def test_import_history_does_not_veto_independent_fix_ci(self):
        gh = GitHub()
        with patch.object(gh, "issue_comments", return_value=[self.row]):
            self.assertTrue(gh.rebase_requested(10, HEAD))
        p = SimpleNamespace(number=10, head_owner="me", head_repo="TauCeti", head_ref="work", labels=[])
        w = SimpleNamespace(gh=gh, claims=Mock())
        w.claims.begin_branch_work.return_value = False
        work_units._do_fixlike(
            w,
            SimpleNamespace(open_prs=[p]),
            SimpleNamespace(pr=10, head=HEAD),
            SimpleNamespace(),
            False,
            label="fix-ci",
            prompt_file="fix-ci.md",
        )
        w.claims.begin_branch_work.assert_called_once_with(10, HEAD, "work", "me", "TauCeti")

    def test_strict_host_claim_and_recheck(self):
        gh = GitHub()
        p = SimpleNamespace(number=10, head_owner="me", head_repo="TauCeti", head_ref="work", labels=["needs-rebase"])
        claims = Mock(held=("branch/10", guard.CLAIMS), strict_owner="import-" + "0" * 32)
        claims.begin_branch_work.return_value = True
        w = SimpleNamespace(gh=gh, claims=claims)
        c = SimpleNamespace(pr=10, head=HEAD, reason="authenticated request for integration repair")
        self.queue.return_value = False
        with (
            patch.object(gh, "issue_comments", return_value=[self.row]),
            patch.object(work_units, "claims_repo", return_value=guard.CLAIMS),
        ):
            for bubble in (True, False):
                self.assertIsNone(
                    work_units._do_fixlike(
                        w,
                        SimpleNamespace(open_prs=[p]),
                        c,
                        SimpleNamespace(),
                        bubble,
                        label="rebase",
                        prompt_file="rebase.md",
                    )
                )
        claims.begin_branch_work.assert_called_once_with(10, HEAD, "work", "me", "TauCeti", strict=True)
        claims.stop_heartbeat.assert_called_once()
        claims.release.assert_called_once()

    def test_missing_claim_script_declines_and_clears_strict_claim(self):
        claims = rounds.Claims(Mock(), Mock())
        with (
            patch.object(rounds, "claims_repo", return_value=guard.CLAIMS),
            patch.object(rounds.subprocess, "run", side_effect=FileNotFoundError),
            patch("tauceti_worker.bump_push.environment", return_value={}),
            patch.dict(os.environ, {}),
        ):
            self.assertFalse(claims.begin_branch_work(10, HEAD, "work", "me", "TauCeti", strict=True))
            claims.held = ("branch/10", guard.CLAIMS)
            claims.strict_owner = "import-" + "0" * 32
            claims.release()
            self.assertIsNone(claims.held)
            self.assertFalse(claims.strict_owner)

    def test_claim_outage_never_proceeds(self):
        claims = rounds.Claims(Mock(), Mock())
        with (
            patch.object(rounds, "claims_repo", return_value=guard.CLAIMS),
            patch.object(rounds.subprocess, "run", return_value=SimpleNamespace(returncode=2)) as command,
            patch.object(rounds.claim_outage, "defer_or_proceed") as fallback,
            patch("tauceti_worker.bump_push.environment", return_value={}),
            patch.dict(os.environ, {}),
        ):
            self.assertFalse(claims.begin_branch_work(10, HEAD, "work", "me", "TauCeti", strict=True))
            self.assertRegex(command.call_args.kwargs["env"]["TAUCETI_WORKER_ID"], "^import-[0-9a-f]{32}$")
            fallback.assert_not_called()
            self.assertIsNone(claims.held)

    @unittest.skipIf(os.name == "nt", "Bash claim helper")
    def test_invalid_claim_and_failed_payload_cannot_publish(self):
        # Exercise the actual shell functions, with remote operations replaced by sentinels.
        script = (ROOT / "scripts/claim.sh").read_text().split('cmd="${1:-}"')[0]
        stub = """
ensure_repo() { :; }
remote_oid() { echo old; }
lease_json() { echo '{}'; }
g() { return 0; }
push_cas() { exit 91; }
"""
        for more in (
            "",
            "remote_oid() { :; }; payload() { return 1; }",
            "jq() { return 127; }",
            "ensure_repo() { return 1; }; remote_oid() { :; }; build_oid() { echo new; }",
        ):
            proc = subprocess.run(
                ["bash", "-c", script + stub + more + "\ncmd_acquire branch/10 1500"],
                env=dict(PATH=os.environ["PATH"], HOME="/tmp", TAUCETI_WORKER_ID="import-" + "0" * 32),
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 2, proc.stderr)

    @unittest.skipIf(os.name == "nt", "Bash claim helper")
    def test_holds_checks_resource_and_clock_after_read(self):
        script = (ROOT / "scripts/claim.sh").read_text().split('cmd="${1:-}"')[0]
        stub = """
ensure_repo() { :; }
remote_oid() { touch fetched; echo old; }
now() { if [[ -f fetched ]]; then echo 102; else echo 100; fi; }
lease_json() { payload "$RESOURCE" "$EXPIRY"; }
cmd_holds branch/10
"""
        for resource, expiry, rc in [("branch/10", "103", 0), ("branch/10", "101", 1), ("branch/11", "103", 1)]:
            with tempfile.TemporaryDirectory() as cwd:
                env = dict(PATH=os.environ["PATH"], HOME=cwd, TAUCETI_WORKER_ID="import-" + "0" * 32)
                env.update(RESOURCE=resource, EXPIRY=expiry)
                proc = subprocess.run(["bash", "-c", script + stub], cwd=cwd, env=env, capture_output=True)
                self.assertEqual(proc.returncode, rc, proc.stderr)

    @unittest.skipIf(os.name == "nt", "Bash claim helper")
    def test_claim_target_rejects_rewrites_even_with_explicit_pushurl(self):
        script = (ROOT / "scripts/claim.sh").read_text().split('cmd="${1:-}"')[0]
        with tempfile.TemporaryDirectory() as cwd:
            env = dict(PATH=os.environ["PATH"], HOME=cwd, TAUCETI_WORKER_ID="import-" + "0" * 32)
            env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="")
            for setup, rc in [
                ("", 0),
                # Origin is right, but a strict owner must also be able to write it.
                ('touch "$GITDIR/config.lock"', 2),
                ('rm "$GITDIR/config.lock"; g config url.file:///example/.pushInsteadOf https://github.com/', 2),
                ('g config remote.origin.pushurl "$URL"', 2),
            ]:
                result = subprocess.run(
                    ["bash", "-c", script + setup + "\nensure_repo"], cwd=cwd, env=env, capture_output=True
                )
                self.assertEqual(result.returncode, rc, result.stderr)

    def test_lease_rechecked_before_launch(self):
        claims = rounds.Claims(Mock(), Mock())
        claims.strict_owner = "import-" + "0" * 32
        claims.held = ("branch/10", guard.CLAIMS)
        claims.lost = Mock()
        claims.lost.is_set.return_value = False
        with patch.object(rounds.subprocess, "run", return_value=SimpleNamespace(returncode=1)) as check:
            self.assertFalse(claims.holds_import_lease(10))
            self.assertEqual(check.call_args.kwargs["env"]["TAUCETI_WORKER_ID"], claims.strict_owner)
            check.return_value.returncode = 0
            self.assertTrue(claims.holds_import_lease(10))
            self.assertFalse(claims.holds_import_lease(11))

    def test_import_never_self_tests(self):
        self.assertFalse(work_units._can_self_test("rebase", SimpleNamespace(import_repair=True)))
        self.assertTrue(work_units._can_self_test("rebase", SimpleNamespace()))

    def test_select_with_old_complete_compact_record(self):
        survey = importlib.import_module("tauceti_worker.survey")
        gh = GitHub()
        raw = {
            "number": 10,
            "headRefOid": HEAD,
            "headRefName": "work",
            "headRepositoryOwner": {"login": "me"},
            "headRepository": {"name": "TauCeti"},
            "author": {"login": "me"},
            "statusCheckRollup": [],
            "mergeable": "MERGEABLE",
            "labels": [{"name": "needs-rebase"}],
        }
        rs = SimpleNamespace(observe=lambda _: None, _survey_facts={10: {"issue_complete": True, "rebase_heads": []}})
        with (
            patch.object(survey, "me", return_value="me"),
            patch.object(gh, "open_prs", return_value=[raw]),
            patch.object(gh, "issue_comments", return_value=[self.row]) as calls,
        ):
            sv = survey.survey(SimpleNamespace(wid="test"), gh, rs, SimpleNamespace(read=lambda _: 0), deep=False)
            self.assertEqual([c.pr for c in sv.rebaseable.actionable], [10])
            calls.assert_called_once_with(10)
            calls.reset_mock()
            compact = [{"pr": raw, "review": {**rs._survey_facts[10], "review_complete": True}}]
            with (
                patch("tauceti_worker.github_state.read_survey", return_value=(True, compact)),
                patch("tauceti_worker.review_runtime.pending_reviews", return_value=set()),
            ):
                cached = survey.survey(
                    SimpleNamespace(wid="test"),
                    gh,
                    rs,
                    SimpleNamespace(read=lambda _: 0),
                    stages=["rebase"],
                    selected_roadmap="auto",
                    cached_only=True,
                )
            calls.assert_not_called()
            (candidate,) = cached.rebaseable.actionable
            self.assertEqual(candidate.reason, "check integration repair request")
            live = {**raw, "state": "OPEN", "isDraft": False, "baseRefName": "main"}
            w = SimpleNamespace(gh=gh, claims=Mock())
            with patch.object(gh, "pr_view", return_value=live):
                calls.return_value = []
                self.assertFalse(work_units._still_actionable("rebase", w, cached, candidate))
                calls.return_value = [self.row]
                self.assertTrue(work_units._still_actionable("rebase", w, cached, candidate))
                self.assertFalse(candidate.live_conflict)
                self.assertIn((10, HEAD), gh.import_requests)
                live["mergeable"] = "CONFLICTING"
                self.assertTrue(work_units._still_actionable("rebase", w, cached, candidate))
                self.assertTrue(candidate.live_conflict)
                w.claims.begin_branch_work.return_value = False
                work_units._do_fixlike(
                    w, cached, candidate, SimpleNamespace(), True, label="rebase", prompt_file="rebase.md"
                )
                w.claims.begin_branch_work.assert_called_once_with(10, HEAD, "work", "me", "TauCeti")
                live["mergeable"] = "MERGEABLE"
                self.assertTrue(work_units._still_actionable("rebase", w, cached, candidate))
                self.assertFalse(candidate.live_conflict)

    def test_later_bors_request_takes_over(self):
        gh = GitHub()
        replacement = {
            "user": {"login": "tau-ceti-bors[bot]"},
            "body": BODY.splitlines()[0] + f"\n<!--tauceti-rebase:v1 {HEAD}-->",
        }
        with patch.object(gh, "issue_comments", return_value=[self.row]) as rows:
            self.assertTrue(gh.rebase_requested(10, HEAD))
            self.assertIn((10, HEAD), gh.import_requests)
            rows.return_value = [self.row, replacement]
            self.assertTrue(gh.rebase_requested(10, HEAD))
            self.assertEqual(gh.rebase_request_body(10, HEAD), replacement["body"])
            self.assertNotIn((10, HEAD), gh.import_requests)

    def test_push_refuses_swapped_branch_or_stolen_queue_slot(self):
        env = guard.push_environment(SCOPE, "import-" + "0" * 32)
        env.update(TAUCETI_CLAIM_KEY="branch/10", TAUCETI_CLAIM_REPO=guard.CLAIMS)
        remote = "https://github.com/me/TauCeti"
        with patch.dict(os.environ, env, clear=True), patch.object(guard.subprocess, "run") as git:
            git.return_value.returncode = 0
            self.assertTrue(guard.before_push("work", HEAD, remote, HEAD))
            self.assertEqual([x.args[0][-2] for x in git.call_args_list], [HEAD, BASE])
            self.assertFalse(guard.before_push("other", HEAD, remote, HEAD))
            self.assertFalse(guard.before_push("work", BASE, remote, HEAD))
            self.assertFalse(guard.before_push("work", HEAD, "origin", HEAD))
            self.queue.return_value = False
            self.assertFalse(guard.before_push("work", HEAD, remote, HEAD))

    @unittest.skipIf(os.name == "nt", "Bash wrapper")
    def test_checkout_push_rewrite_rejected_without_transport(self):
        env = guard.push_environment(SCOPE, "import-" + "0" * 32)
        env.update(PATH=os.environ["PATH"], TAUCETI_CLAIM_KEY="branch/10", TAUCETI_CLAIM_SH="/bin/true")
        env.update(GIT_ALLOW_PROTOCOL="", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        env.update(TAUCETI_PUSH_REMOTE="https://github.com/me/TauCeti")
        with tempfile.TemporaryDirectory() as cwd:
            subprocess.run(["git", "init", "-q", "--template="], cwd=cwd, env=env, check=True)
            # The normal URL must get past the destination check. The empty
            # repository deliberately stops the helper before any transport.
            clean = subprocess.run(
                ["bash", ROOT / "scripts/git-safe-push", "work"], cwd=cwd, env=env, capture_output=True
            )
            self.assertEqual(clean.returncode, 80, clean.stderr)
            self.assertIn(b"publication does not name a commit", clean.stderr)
            subprocess.run(
                ["git", "config", "url.file:///mirror/.pushInsteadOf", "https://github.com/"],
                cwd=cwd,
                env=env,
                check=True,
            )
            proc = subprocess.run(
                ["bash", ROOT / "scripts/git-safe-push", "work"], cwd=cwd, env=env, capture_output=True
            )
            self.assertEqual(proc.returncode, 77)
            self.assertIn(b"destination was rewritten", proc.stderr)

    @unittest.skipIf(os.name == "nt", "Bash wrapper")
    def test_script_requires_live_lease(self):
        env = guard.push_environment(SCOPE, "import-" + "0" * 32)
        env.update(PATH=os.environ["PATH"], TAUCETI_CLAIM_KEY="branch/10", TAUCETI_CLAIM_SH="/bin/false")
        proc = subprocess.run(["bash", ROOT / "scripts/git-safe-push", "work"], env=env, capture_output=True)
        self.assertEqual(proc.returncode, 77)
        self.assertIn(b"live branch lease", proc.stderr)


if __name__ == "__main__":
    unittest.main()
