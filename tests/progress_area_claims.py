#!/usr/bin/env python3
"""A progress round holds `progress` while it chooses and `progress-report/<roadmap>` while it writes."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tauceti_worker import work_units as wu

NEW = "b" * 40
FACTS = {"docs_sha": NEW, "to_sha": NEW, "declarations": []}


def plan_for(area):
    return {"roadmap": area, "from_sha": "c" * 40, "to_sha": NEW, "prs": [1]}


class Scripted:
    """claim.sh with its verdicts scripted: `calls` is every (subcommand, key), `details` the
    CLAIM_DETAIL each was given."""

    def __init__(self, verdicts=None, listing=""):
        self.verdicts, self.listing, self.calls, self.details = dict(verdicts or {}), listing, [], []

    def __call__(self, argv, **kwargs):
        sub, key = argv[1], argv[2] if len(argv) > 2 else ""
        if argv[0] != wu.CLAIM_SH:
            return subprocess.CompletedProcess(argv, 0)  # the roadmap clone's fetch
        self.calls.append((sub, key))
        self.details.append(kwargs["env"].get("CLAIM_DETAIL"))
        if sub == "list":
            return subprocess.CompletedProcess(argv, self.verdicts.get("list", 0), self.listing, "")
        verdict = self.verdicts.get((sub, key), 0)
        if isinstance(verdict, list):  # one verdict per call, then 0
            verdict = verdict.pop(0) if verdict else 0
        return subprocess.CompletedProcess(argv, verdict)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    with contextlib.suppress(OSError):  # a zombie is dead, whoever reaps it
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    return True


@contextlib.contextmanager
def scripted(script):
    """`script` answers claim.sh, and the roadmap clone's fetch."""
    with patch.object(wu.subprocess, "run", side_effect=script), patch.object(wu, "_claim_call", side_effect=script):
        yield


class ExchangeTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"CLAIM_REPO": "fixture/claims"})
        env.start()
        self.addCleanup(env.stop)

    def choosing(self, **kwargs):
        script = Scripted(**kwargs)
        self.enterContext(scripted(script))
        claim = wu._ProgressClaim()
        self.assertEqual(claim.acquire("progress"), 0)
        script.calls.clear()
        script.details.clear()
        return claim, script

    def test_the_roadmaps_lease_is_taken_before_progress_is_released(self):
        claim, script = self.choosing()
        self.assertEqual(claim.narrow("Alpha"), 0)
        self.assertEqual(script.calls, [("acquire", "progress-report/Alpha"), ("release", "progress")])
        self.assertEqual(claim.narrow("Alpha"), 0)  # a replan that names the same roadmap asks again
        self.assertEqual(script.calls[2:], [("renew", "progress-report/Alpha")])
        claim.release()
        self.assertEqual(script.calls[-1], ("release", "progress-report/Alpha"))

    def test_a_replan_that_names_another_roadmap_moves_the_lease(self):
        claim, script = self.choosing()
        claim.narrow("Alpha")
        self.assertEqual(claim.narrow("Beta"), 0)
        self.assertEqual(script.calls[-2:], [("acquire", "progress-report/Beta"), ("release", "progress-report/Alpha")])

    def test_a_roadmap_held_elsewhere_or_unregistrable_keeps_the_lease_as_it_was(self):
        for verdict in (1, 2):
            claim, script = self.choosing(verdicts={("acquire", "progress-report/Alpha"): verdict})
            self.assertFalse(wu._progress_narrow_claim(claim, "Alpha"))
            self.assertEqual(script.calls, [("acquire", "progress-report/Alpha")])
            self.assertEqual(claim.held, ["progress"])

    def test_a_lease_another_worker_took_over_is_no_longer_held(self):
        claim, script = self.choosing(verdicts={("renew", "progress-report/Alpha"): 1})
        claim.narrow("Alpha")
        self.assertFalse(claim.renew())
        self.assertEqual(claim.held, [])
        self.assertEqual(script.calls.count(("acquire", "progress-report/Alpha")), 1)  # never taken anew
        claim.release()
        self.assertNotIn(("release", "progress-report/Alpha"), script.calls)

    def test_a_lease_that_cannot_be_read_stays_held_and_unrenewed(self):
        claim, script = self.choosing(verdicts={("renew", "progress-report/Alpha"): 2})
        claim.narrow("Alpha")
        self.assertFalse(claim.renew())
        self.assertEqual(claim.held, ["progress-report/Alpha"])

    def test_a_name_that_is_no_claim_key_is_written_under_progress(self):
        claim, script = self.choosing()
        self.assertTrue(wu._progress_narrow_claim(claim, "../Alpha"))
        self.assertEqual((script.calls, claim.held), ([], ["progress"]))

    def test_the_round_releases_whichever_lease_it_ended_with(self):
        script = Scripted()

        def inner(w, opts, claim):
            claim.narrow("Alpha")
            return 7

        with (
            scripted(script),
            patch.object(wu, "_do_progress_inner", inner),
            patch.object(wu, "me", return_value="author"),
        ):
            self.assertEqual(wu._do_progress_claimed(None, None), 7)
        self.assertEqual(
            script.calls,
            [
                ("acquire", "progress"),
                ("acquire", "progress-report/Alpha"),
                ("release", "progress"),
                ("release", "progress-report/Alpha"),
            ],
        )

    def test_the_rounds_leases_name_its_account(self):
        self.assertTrue(wu._ProgressClaim("Author").env["TAUCETI_WORKER_ID"].endswith("@author"))
        self.assertNotIn("@", wu._ProgressClaim().env["TAUCETI_WORKER_ID"])

    def test_each_report_lease_names_the_report_it_is_for(self):
        claim, script = self.choosing()
        alpha = "progress/ccccccc-bbbbbbb/Alpha"
        self.assertEqual(wu._progress_report_branch(plan_for("Alpha")), alpha)
        self.assertIsNone(wu._progress_report_branch({"roadmap": "Alpha"}))
        self.assertTrue(wu._progress_narrow_claim(claim, "Alpha", alpha))
        claim.renew()
        self.assertTrue(wu._progress_narrow_claim(claim, "Alpha", "progress/bbbbbbb-ddddddd/Alpha"))  # a replan
        claim.narrow("Beta")
        claim.release()
        self.assertEqual(
            list(zip(script.calls, script.details, strict=True)),
            [
                (("acquire", "progress-report/Alpha"), alpha),
                (("release", "progress"), None),
                (("renew", "progress-report/Alpha"), alpha),
                (("renew", "progress-report/Alpha"), "progress/bbbbbbb-ddddddd/Alpha"),
                (("acquire", "progress-report/Beta"), None),
                (("release", "progress-report/Alpha"), "progress/bbbbbbb-ddddddd/Alpha"),
                (("release", "progress-report/Beta"), None),
            ],
        )
        self.assertEqual((claim.held, claim.reports), ([], {}))

    def test_reports_being_written_by_this_account(self):
        live, old = 2**40, 5
        listing = "".join(
            f"{key}\t{json.dumps({'owner': owner, 'expires_at': expires, **extra})}\n"
            for key, owner, expires, extra in (
                ("progress-report/Alpha", "worker1.1@author", live, {"detail": "progress/a-b/Alpha"}),
                ("progress-report/Beta", "worker1.2@author", old, {}),
                ("progress-report/Gamma", "worker1.3@peer", live, {}),
                ("progress-report/Delta", "worker1.4", live, {}),
                ("progress-report/Mine", "worker1.5@author", live, {}),
                ("progress-report/Zeta", "worker1.6@author", live, {"detail": ["not", "a", "branch"]}),
                ("branch/7", "worker1.7@author", live, {}),
            )
        )
        script = Scripted(listing=listing)
        with scripted(script):
            claim = wu._ProgressClaim("author")
            claim.held.append("progress-report/Mine")
            self.assertEqual(claim.written_by_account(), {"Alpha": "progress/a-b/Alpha", "Zeta": None})
            self.assertEqual(claim.written_elsewhere(), ["Alpha", "Delta", "Gamma", "Zeta"])
            self.assertIsNone(wu._ProgressClaim().written_by_account(), "a round without an account")
            script.listing += "progress-report/Epsilon\t\n"  # a lease whose body could not be fetched
            self.assertIsNone(claim.written_by_account())
            self.assertEqual(claim.written_elsewhere(), ["Alpha", "Delta", "Gamma", "Zeta"])
            script.verdicts["list"] = 2
            self.assertIsNone(claim.written_by_account())
            self.assertEqual(claim.written_elsewhere(), [])

    def test_held_leases_are_renewed_while_the_report_is_written(self):
        claim, script = self.choosing()
        claim.narrow("Alpha")
        script.calls.clear()
        with patch.object(wu, "CLAIM_TTL_S", 3):  # whole seconds, as claim.sh's leases: renewed every second
            with claim.renewing():
                time.sleep(2.5)
            renewed = len(script.calls)
            time.sleep(1.2)
        self.assertGreaterEqual(renewed, 2)
        self.assertEqual(set(script.calls), {("renew", "progress-report/Alpha")})
        self.assertEqual(len(script.calls), renewed, "no renewal once the writer is done")
        self.assertFalse(claim.lapsed)

    def frozen_clock(self):
        self.now = 1_000_000.0
        clock = patch.object(wu.time, "time", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def test_a_lease_is_kept_until_its_term_may_have_run_out(self):
        """A renewal that fails costs nothing within the lease's term. Once the term may have run out,
        other rounds may have stopped counting the lease, and a later renewal does not undo that."""
        self.frozen_clock()
        ttl = wu.CLAIM_TTL_S
        claim, script = self.choosing(verdicts={("renew", "progress-report/Alpha"): [2, 0, 2, 0]})
        claim.narrow("Alpha")
        self.now += ttl * 2 / 3
        self.assertFalse(claim.renew())  # claims unreachable
        self.now += ttl / 4
        self.assertTrue(claim.kept())
        self.now += ttl + 1
        self.assertFalse(claim.renew())
        self.assertFalse(claim.kept())  # renewed, but after its term
        self.assertEqual(claim.held, ["progress-report/Alpha"])
        self.assertFalse(claim.kept(), "a lease that may have run out stays so")

    def test_progress_that_ran_out_under_the_plan_or_a_lost_lease_is_not_kept(self):
        self.frozen_clock()
        claim, script = self.choosing()
        self.now += wu.CLAIM_TTL_S + 1  # a long `plan`
        claim.narrow("Alpha")
        self.assertFalse(claim.kept())
        claim, script = self.choosing(verdicts={("renew", "progress-report/Alpha"): 1})
        claim.narrow("Alpha")
        self.assertFalse(claim.kept())
        self.assertEqual(claim.held, [])

    def test_a_round_whose_claim_ran_out_counts_again_under_progress(self):
        full = "2 report(s) of this account open (#1, #2), the limit is 2; waiting for one to land or close"
        claim, script = self.choosing()
        claim.narrow("Alpha")
        counted = []
        for verdict, expected in ((full, f"this round's claim ran out, and {full}"), (None, None)):
            claim.lapsed = True
            script.calls.clear()
            counted.clear()

            def count(_w, c, verdict=verdict):
                counted.append(sorted(c.held))
                return verdict

            with patch.object(wu, "_progress_reports_held", count):
                self.assertEqual(wu._progress_place_lost(None, claim, "Alpha"), expected)
            self.assertEqual(counted, [["progress", "progress-report/Alpha"]], "counted under `progress`")
            self.assertEqual(
                script.calls, [("acquire", "progress"), ("renew", "progress-report/Alpha"), ("release", "progress")]
            )
            self.assertEqual((claim.held, claim.lapsed), (["progress-report/Alpha"], bool(verdict)))
        self.assertTrue(claim.kept(), "a place found again is kept from then on")

    def test_a_round_whose_claim_ran_out_does_not_count_without_its_claims(self):
        alpha = ["progress-report/Alpha"]
        cases = (
            # verdicts, whether Alpha's lease was already lost, the leases held after, the reason
            ({("renew", alpha[0]): 1}, True, [], "claim on Alpha's report ran out, and another worker took it"),
            ({("acquire", "progress"): [0, 1]}, False, alpha, "the progress claim is held by another worker"),
            ({("acquire", "progress"): [0, 2]}, False, alpha, "the progress claim is unavailable (rc=2)"),
            ({("renew", alpha[0]): 2}, False, alpha, "Alpha's report claim is unavailable (rc=2)"),
            ({("renew", alpha[0]): 1}, False, [], "Alpha's report claim is held by another worker"),
        )
        for verdicts, lost, held, reason in cases:
            claim, script = self.choosing(verdicts=verdicts)
            claim.narrow("Alpha")
            claim.lapsed = True
            if lost:
                self.assertFalse(claim.kept())
            with patch.object(wu, "_progress_reports_held", side_effect=AssertionError("counted")):
                self.assertIn(reason, wu._progress_place_lost(None, claim, "Alpha"))
            self.assertEqual(claim.held, held, reason)


class PlanTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for name, value in (
            ("TAUCETI_PROGRESS_HOST_DIR", str(root / "progress-host")),
            ("CLAIM_REPO", "fixture/claims"),
        ):
            env = patch.dict(os.environ, {name: value})
            env.start()
            self.addCleanup(env.stop)
        self.roadmap, self.work = root / "progress/roadmap", root / "progress/work"
        (self.roadmap / ".git").mkdir(parents=True)
        self.work.mkdir(parents=True)
        values = {}
        self.worker = SimpleNamespace(
            cfg=SimpleNamespace(state=root, logdir=root / "logs", checkout=root / "code"),
            counters=SimpleNamespace(
                read=lambda key: values.get(key, 0),
                write=lambda key, value: values.__setitem__(key, value),
                incr=lambda key: values.__setitem__(key, values.get(key, 0) + 1),
            ),
        )
        self.stages = []

    def run_tool(self, stage, *args, capture=False, docs_cache=None):
        self.stages.append((stage, args))
        out = Path(args[args.index("--out") + 1])
        if stage == "plan":
            skipped = [a.split("=", 1)[1] for a in args if a.startswith("--skip-area=")]
            out.write_text(json.dumps(plan_for(next(a for a in ("Alpha", "Beta") if a not in skipped))))
        else:
            out.write_text(json.dumps(FACTS))
        return subprocess.CompletedProcess([], 0, "", "")

    def prepare(self, **kwargs):
        script = Scripted(**kwargs)
        with scripted(script):
            claim = wu._ProgressClaim()
            claim.acquire("progress")
            result = wu._prepare_progress(self.worker, self.run_tool, self.roadmap, self.work, claim)
        return result, claim, script

    def test_roadmaps_being_written_are_set_aside_and_the_plans_choice_is_claimed_before_facts(self):
        live, old = 2**40, 5
        listing = "".join(
            f"{key}\t{json.dumps({'owner': 'peer', 'expires_at': expires})}\n"
            for key, expires in (("progress-report/Alpha", live), ("progress-report/Gamma", old), ("branch/7", live))
        )
        result, claim, script = self.prepare(listing=listing)
        self.assertIsNotNone(result)
        stage, args = self.stages[0]
        self.assertEqual([a for a in args if a.startswith("--skip-area")], ["--skip-area=Alpha"])
        self.assertEqual([stage for stage, _ in self.stages], ["plan", "facts"])
        self.assertEqual(claim.held, ["progress-report/Beta"])
        self.assertEqual(
            script.calls.index(("release", "progress")), script.calls.index(("acquire", "progress-report/Beta")) + 1
        )

    def test_a_roadmap_taken_since_the_listing_ends_the_round_before_facts(self):
        result, claim, script = self.prepare(verdicts={("acquire", "progress-report/Alpha"): 1})
        self.assertIsNone(result)
        self.assertEqual([stage for stage, _ in self.stages], ["plan"])
        self.assertEqual(claim.held, ["progress"])
        self.assert_due_soon()

    def assert_due_soon(self):
        """The round ended on another worker's claim: due again as after a plan with nothing to write."""
        wait = self.worker.counters.read("progress-mechanical-retry-at") - time.time()
        self.assertTrue(0 < wait <= wu.PROGRESS_TTL < wu.PROGRESS_ATTEMPT_GAP, wait)

    def stale_facts_once(self, stage, *args, **kwargs):
        proc = self.run_tool(stage, *args, **kwargs)
        if stage == "facts" and [s for s, _ in self.stages].count("facts") == 1:
            out = Path(args[args.index("--out") + 1])
            out.write_text(json.dumps({**FACTS, "docs_sha": "d" * 40}))  # not the plan's: replan
        return proc

    def test_a_replan_takes_progress_again_and_ends_the_round_while_another_worker_chooses(self):
        for verdict in (1, 2):
            self.stages.clear()
            script = Scripted(verdicts={("acquire", "progress"): [0, verdict]})
            with scripted(script):
                claim = wu._ProgressClaim()
                claim.acquire("progress")
                result = wu._prepare_progress(self.worker, self.stale_facts_once, self.roadmap, self.work, claim)
            self.assertIsNone(result)
            self.assertEqual([stage for stage, _ in self.stages], ["plan", "facts"])  # no second plan
            self.assertEqual(claim.held, ["progress-report/Alpha"])
            self.assert_due_soon()

    def test_a_plan_that_asks_to_be_run_again_does_so_only_while_progress_is_still_this_rounds(self):
        def plan_again_once(stage, *args, **kwargs):
            if stage == "plan" and not self.stages:
                self.stages.append((stage, args))
                return subprocess.CompletedProcess([], 76, "", "mixed probe builds")
            return self.run_tool(stage, *args, **kwargs)

        for verdict, stages in ((1, ["plan"]), (0, ["plan", "plan", "facts"])):
            self.stages.clear()
            script = Scripted(verdicts={("renew", "progress"): verdict})
            with scripted(script):
                claim = wu._ProgressClaim()
                claim.acquire("progress")
                result = wu._prepare_progress(self.worker, plan_again_once, self.roadmap, self.work, claim)
            self.assertEqual([stage for stage, _ in self.stages], stages)
            self.assertEqual(
                (result is None, claim.held), (True, []) if verdict else (False, ["progress-report/Alpha"])
            )

    def test_a_replan_chooses_under_progress_and_gives_it_up_again(self):
        script = Scripted()
        with scripted(script):
            claim = wu._ProgressClaim()
            claim.acquire("progress")
            result = wu._prepare_progress(self.worker, self.stale_facts_once, self.roadmap, self.work, claim)
        self.assertIsNotNone(result)
        self.assertEqual([stage for stage, _ in self.stages], ["plan", "facts", "plan", "facts"])
        claims = [call for call in script.calls if call[0] != "list"]
        self.assertEqual(
            claims,
            [
                ("acquire", "progress"),
                ("acquire", "progress-report/Alpha"),
                ("release", "progress"),
                ("renew", "progress-report/Alpha"),  # before the replan
                ("acquire", "progress"),
                ("renew", "progress-report/Alpha"),  # and again as the replan's choice
                ("release", "progress"),
            ],
        )
        self.assertEqual(claim.held, ["progress-report/Alpha"])

    def test_a_replan_sets_aside_the_roadmap_another_worker_took_over_during_facts(self):
        script = Scripted(verdicts={("renew", "progress-report/Alpha"): 1})

        def run_tool(stage, *args, **kwargs):
            if stage == "facts":  # the lease lapsed while facts ran, and a peer is now writing Alpha
                script.listing = f"progress-report/Alpha\t{json.dumps({'owner': 'peer', 'expires_at': 2**40})}\n"
            return self.stale_facts_once(stage, *args, **kwargs)

        with scripted(script):
            claim = wu._ProgressClaim()
            claim.acquire("progress")
            result = wu._prepare_progress(self.worker, run_tool, self.roadmap, self.work, claim)
        self.assertIsNotNone(result)
        plans = [args for stage, args in self.stages if stage == "plan"]
        self.assertEqual(
            [[a for a in args if a.startswith("--skip-area")] for args in plans], [[], ["--skip-area=Alpha"]]
        )
        self.assertEqual(json.loads(result[0].read_text())["roadmap"], "Beta")
        self.assertEqual(claim.held, ["progress-report/Beta"])
        self.assertNotIn(("release", "progress-report/Alpha"), script.calls)

    def test_a_round_whose_lease_lapsed_while_it_prepared_does_not_write(self):
        from tauceti_worker import progress_publication as publication

        for verdict in (1, 2, 0):
            script = Scripted(verdicts={("renew", "progress-report/Alpha"): verdict})

            def prepared(w, run_tool, roadmap_dir, work, claim):
                claim.narrow("Alpha")
                (work / "plan.json").write_text(json.dumps(plan_for("Alpha")))
                return work / "plan.json", work / "facts.json"

            with (
                scripted(script),
                patch.object(wu, "_progress_mechanical_delay") as delay,
                patch.object(wu, "prepare_checkout", return_value=True),
                patch.object(wu, "_prepare_progress", prepared),
                patch.object(publication, "retained", return_value=None),
                patch.object(publication, "begin_writing", side_effect=RuntimeError("writing")) as writing,
            ):
                claim = wu._ProgressClaim()
                claim.acquire("progress")
                if verdict:
                    self.assertIsNone(wu._do_progress_inner(self.worker, None, claim))
                    self.assertEqual(delay.call_args.args, (self.worker,))  # the short wait, last
                else:
                    self.assertRaisesRegex(RuntimeError, "writing", wu._do_progress_inner, self.worker, None, claim)
                self.assertEqual(writing.called, not verdict)

    def locked_round(self, on_facts=None):
        """A round that holds the host lock, whose first facts ask for a replan: the stages it ran,
        each with whether the lock was held then."""
        lock, seen = wu._HostLock(wu._progress_host_lock()), []

        def run_tool(stage, *args, **kwargs):
            if stage == "facts" and on_facts:
                on_facts()
            seen.append((stage, lock.fd is not None))
            return self.stale_facts_once(stage, *args, **kwargs)

        script = Scripted()
        with scripted(script):
            claim = wu._ProgressClaim(host_lock=lock)
            claim.acquire("progress")
            result = wu._prepare_progress(self.worker, run_tool, self.roadmap, self.work, claim)
        return result, seen, script, lock

    def test_the_host_lock_is_held_for_each_plan_and_given_up_for_facts_and_the_writing(self):
        result, seen, script, lock = self.locked_round()
        self.assertIsNotNone(result)
        self.assertEqual(seen, [("plan", True), ("facts", False), ("plan", True), ("facts", False)])
        sibling = wu._progress_host_lock()  # another worker on this host can choose meanwhile
        self.assertIsNotNone(sibling)
        os.close(sibling)

    def test_a_replan_ends_the_round_while_a_sibling_on_this_host_is_choosing(self):
        sibling = []
        result, seen, script, lock = self.locked_round(
            on_facts=lambda: sibling or sibling.append(wu._progress_host_lock())
        )
        self.addCleanup(os.close, sibling[0])
        self.assertIsNone(result)
        self.assertEqual([stage for stage, _ in seen], ["plan", "facts"])
        self.assertEqual(
            script.calls.count(("acquire", "progress")), 1
        )  # the refusal is local: `progress` is not asked for again
        self.assert_due_soon()

    def test_a_retained_report_whose_roadmap_is_taken_is_not_charged_an_attempt(self):
        from tauceti_worker import progress_publication as publication

        (self.work / "plan.json").write_text(json.dumps(plan_for("Alpha")))
        receipt = {"actor": "author", "attempts": publication.MAX_ATTEMPTS - 1}
        script = Scripted(verdicts={("acquire", "progress-report/Alpha"): [1, 2, 0]})
        with (
            scripted(script),
            patch.object(wu, "me", return_value="author"),
            patch.object(wu, "bust_progress_cache"),
            patch.object(publication, "retained", return_value=receipt),
            patch.object(publication, "defer", side_effect=lambda cfg, value: value) as charged,
            patch.object(wu, "_apply_prepared_progress", return_value=5) as apply,
        ):
            for expected in (None, None, 5):
                claim = wu._ProgressClaim()
                claim.acquire("progress")
                self.assertEqual(wu._do_progress_inner(self.worker, None, claim), expected)
                self.assertEqual(charged.call_count, apply.call_count)
            self.assertEqual((charged.call_count, apply.call_count), (1, 1))
            self.assertEqual(claim.held, ["progress-report/Alpha"])

    def test_without_a_claim_the_plan_is_as_before(self):
        with scripted(Scripted()):
            self.assertIsNotNone(wu._prepare_progress(self.worker, self.run_tool, self.roadmap, self.work))
        self.assertFalse([a for a in self.stages[0][1] if a.startswith("--skip-area")])


class NamespaceTests(unittest.TestCase):
    """`claim.sh list [--full] [prefix]` and the listing a round reads, on a real bare repository."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        remote = root / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        self.env = {
            **os.environ,
            "CLAIM_REPO": "alice/tauceti-claims",
            "CLAIM_GITDIR_BASE": str(root / "scratch"),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.file://{remote}.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://github.com/alice/tauceti-claims",
            "TAUCETI_WORKER_ID": "worker-B",
        }
        for key, ttl in (
            ("progress", 600),
            ("progress-report/Alpha", 600),
            ("progress-report/Beta", -5),
            ("progress-reports/Gamma", 600),
            ("branch/7", 600),
        ):
            self.assertEqual(self.claim("acquire", key, str(ttl)).returncode, 0, key)

    def claim(self, *args):
        return subprocess.run([wu.CLAIM_SH, *args], env=self.env, capture_output=True, text=True)

    def test_list_takes_a_prefix(self):
        listed = self.claim("list", "--full", "progress-report")
        self.assertEqual(
            sorted(line.split("\t")[0] for line in listed.stdout.splitlines()),
            ["progress-report/Alpha", "progress-report/Beta"],
            listed.stderr,
        )
        self.assertEqual(len(self.claim("list").stdout.splitlines()), 5)
        refused = self.claim("list", "../x")
        self.assertTrue(refused.returncode and not refused.stdout)

    def test_a_key_under_progress_cannot_exist_beside_it(self):
        self.assertNotEqual(self.claim("acquire", "progress/Alpha", "600").returncode, 0)

    def test_the_round_reads_unexpired_report_leases_other_than_its_own(self):
        with patch.dict(os.environ, self.env):
            claim = wu._ProgressClaim()
            self.assertEqual(claim.written_elsewhere(), ["Alpha"])
            claim.held.append("progress-report/Alpha")
            self.assertEqual(claim.written_elsewhere(), [])
        # worker-A's lease on Alpha lapsed and worker-B's is the one in the repository
        with patch.dict(os.environ, {**self.env, "TAUCETI_WORKER_ID": "worker-A"}):
            claim = wu._ProgressClaim()
            claim.held.append("progress-report/Alpha")
            self.assertFalse(claim.renew())
            self.assertEqual((claim.held, claim.written_elsewhere()), ([], ["Alpha"]))

    def test_a_lease_renewed_while_the_listing_runs_is_counted(self):
        """claim.sh lists the refs first and then reads each lease in turn, so a lease read early can
        be renewed before the listing ends, by when the term the listing read is over. Its holder
        never let it run out: it counts, as one that was live when the listing began."""
        writer_env, report = {**self.env, "TAUCETI_WORKER_ID": "worker-A"}, "progress/ccccccc-bbbbbbb/Zeta"
        with patch.dict(os.environ, writer_env):
            writer = wu._ProgressClaim("author")
            self.assertEqual(writer.narrow("Zeta", report), 0)
        self.now = time.time()
        run, renewed = wu._ProgressClaim._run, []

        def slow_listing(claim, *args, **kwargs):
            proc = run(claim, *args, **kwargs)
            if args[0] == "list" and not renewed:
                line = next(line for line in proc.stdout.splitlines() if line.startswith("progress-report/Zeta\t"))
                with patch.dict(os.environ, writer_env):
                    renewed.append(writer.renew())  # within its term
                self.now = json.loads(line.partition("\t")[2])["expires_at"] + 1  # the listing ends after it
            return proc

        with (
            patch.dict(os.environ, self.env),
            patch.object(wu._ProgressClaim, "_run", slow_listing),
            patch.object(wu.time, "time", lambda: self.now),
        ):
            self.assertEqual(wu._ProgressClaim("author").written_by_account(), {"Zeta": report})
        self.assertEqual(renewed, [True])
        self.assertEqual(json.loads(self.claim("read", "progress-report/Zeta").stdout)["detail"], report)  # renewed

    def test_a_lease_renewed_once_its_whole_second_term_is_over_has_lapsed(self):
        """claim.sh's lease runs from the whole second it was taken in (`date +%s`) for its term, and
        peers count it as run out from that time on. A round taken at T+0.9 whose renewals failed
        until T+term+0.2 holds a lease that peers stopped counting at T+term: it has lapsed, as has
        one renewed or released at the very second its term ends."""
        clock_dir = Path(self.env["CLAIM_GITDIR_BASE"]) / "clock"
        clock_dir.mkdir(parents=True)
        (clock_dir / "date").write_text('#!/bin/sh\ncat "$CLAIM_TEST_CLOCK"\n')  # claim.sh's only `date +%s`
        (clock_dir / "date").chmod(0o755)
        env = {
            **self.env,
            "PATH": f"{clock_dir}{os.pathsep}{os.environ['PATH']}",
            "CLAIM_TEST_CLOCK": str(clock_dir / "now"),
        }
        start, ttl = 2_000_000_000, wu.CLAIM_TTL_S

        def at(offset):
            self.now = start + offset
            (clock_dir / "now").write_text(f"{int(self.now)}\n")

        with patch.dict(os.environ, env), patch.object(wu.time, "time", lambda: self.now):
            with patch.dict(os.environ, {"TAUCETI_WORKER_ID": "worker-A"}):
                at(0.9)
                late = wu._ProgressClaim("author")
                self.assertEqual(late.narrow("Eta", "progress/ccccccc-bbbbbbb/Eta"), 0)
                at(0)
                exact = wu._ProgressClaim("author")
                self.assertEqual(exact.narrow("Theta"), 0)
                at(0.5)
                released = wu._ProgressClaim("author")
                self.assertEqual(released.acquire("progress"), 0)
            for area in ("Eta", "Theta"):
                self.assertEqual(
                    json.loads(self.claim("read", f"progress-report/{area}").stdout)["expires_at"], start + ttl
                )
            at(ttl + 0.1)
            self.assertEqual(wu._ProgressClaim("author").written_by_account(), {}, "a peer counts neither")
            with patch.dict(os.environ, {"TAUCETI_WORKER_ID": "worker-A"}):
                at(ttl + 0.2)
                self.assertTrue(late.renew())
                self.assertFalse(late.kept(), "renewed after its term")
                at(ttl)
                self.assertTrue(exact.renew())
                self.assertFalse(exact.kept(), "renewed at the second its term ends")
                self.assertEqual(released.narrow("Iota"), 0)  # releases `progress` at that second
                self.assertTrue(released.lapsed, "`progress` ran out under the plan")

    def test_a_claim_call_that_hangs_is_stopped_with_its_children(self):
        """A claim.sh call that outlasts its time, or that is cancelled (a renewal still running when
        the writer is done), is killed with the Git processes it started, and reads as an error."""
        script = Path(self.env["CLAIM_GITDIR_BASE"]) / "hang.sh"
        script.write_text('#!/usr/bin/env bash\nsleep 30 & echo $! > "$0.pid"; wait\n')
        script.chmod(0o755)
        pid = Path(f"{script}.pid")
        for timeout, cancel in ((0.5, None), (30, threading.Event())):
            pid.unlink(missing_ok=True)
            if cancel:
                threading.Timer(0.5, cancel.set).start()
            started = time.monotonic()
            proc = wu._claim_call([str(script)], env=self.env, timeout=timeout, text=True, cancel=cancel)
            self.assertEqual((proc.returncode, proc.stdout), (2, ""))
            self.assertLess(time.monotonic() - started, 5)
            child, deadline = int(pid.read_text()), time.monotonic() + 5
            while time.monotonic() < deadline and alive(child):
                time.sleep(0.05)
            self.assertFalse(alive(child), "its `sleep` was killed with it")
        pid.unlink()
        self.assertEqual(wu._claim_call([str(script)], env=self.env, timeout=30, cancel=cancel).returncode, 2)
        self.assertFalse(pid.exists(), "a call cancelled before it began does not start")
        self.assertEqual(wu._claim_call(["true"], env=self.env, timeout=30).returncode, 0)

    def test_a_lease_a_peer_took_and_released_is_lost_not_taken_anew(self):
        with patch.dict(os.environ, self.env), patch.object(wu, "CLAIM_TTL_S", -5):
            mine = wu._ProgressClaim()
            self.assertEqual(mine.narrow("Delta"), 0)  # lapses at once, as after a long `facts`
        for step in ("acquire", "release"):  # the peer writes Delta's report and is done
            self.assertEqual(self.claim(step, "progress-report/Delta", "600").returncode, 0)
        self.assertNotIn("progress-report/Delta", self.claim("list", "progress-report").stdout)
        with patch.dict(os.environ, self.env):
            self.assertFalse(mine.renew())
            self.assertEqual(mine.held, [])
        self.assertNotIn("progress-report/Delta", self.claim("list", "progress-report").stdout)

    def test_two_rounds_under_one_worker_id_do_not_share_a_lease(self):
        with patch.dict(os.environ, {**self.env, "TAUCETI_WORKER_ID": "worker1"}):
            first, second = wu._ProgressClaim(), wu._ProgressClaim()  # `worker1` on two hosts
            self.assertEqual(first.narrow("Delta"), 0)
            self.assertEqual(second.narrow("Delta"), 1)
            second._run("release", "progress-report/Delta")
            self.assertTrue(first.renew())
        with patch.dict(os.environ, {**self.env, "GIT_CONFIG_KEY_0": "url.file:///absent.git.insteadOf"}):
            self.assertEqual(wu._ProgressClaim().written_elsewhere(), [])


# A progress round as the loop runs it: in a session of its own, ended by RoundContext's SIGTERM
# handler. Its claim.sh call named by $HANG hangs, with a child, until something stops it.
ROUND = """
import signal, sys, time
sys.path.insert(0, sys.argv[1])
from tauceti_worker import work_units as wu
signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
wu.CLAIM_SH, wu.me = sys.argv[2], lambda: "author"

def writing(w, opts, claim):
    open(sys.argv[3], "w").close()
    time.sleep(60)

wu._do_progress_inner = writing
wu._do_progress_claimed(None, None)
"""


class TeardownTests(unittest.TestCase):
    """A round torn down by the loop (kill_round_group, then reap_round_group) leaves no claim.sh
    call running: one in flight when the round is killed, or one its cleanup started on SIGTERM."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.claim_sh = self.root / "claim.sh"
        self.claim_sh.write_text(
            "#!/usr/bin/env bash\n"
            '[[ $1 == "$HANG" ]] && { sleep 60 & echo "$$ $!" > "$PIDS.tmp"; mv "$PIDS.tmp" "$PIDS"; wait; }\n'
            "exit 0\n"
        )
        self.claim_sh.chmod(0o755)
        self.pids, self.writing = self.root / "pids", self.root / "writing"

    def wait_for(self, path):
        deadline = time.monotonic() + 20
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(path.exists(), path.name)

    def round(self, hang):
        repo = str(Path(__file__).resolve().parent.parent)
        p = subprocess.Popen(
            [sys.executable, "-c", ROUND, repo, str(self.claim_sh), str(self.writing)],
            env={**os.environ, "CLAIM_REPO": "fixture/claims", "HANG": hang, "PIDS": str(self.pids)},
            start_new_session=True,  # as spawn_round
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        def stop():
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)
            p.wait()

        self.addCleanup(stop)
        return p

    def assert_stopped(self, teardown):
        self.assertTrue(self.pids.exists(), f"{teardown}: the claim.sh call had started")
        pids = [int(pid) for pid in self.pids.read_text().split()]
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and any(alive(pid) for pid in pids):
            time.sleep(0.05)
        survivors = [pid for pid in pids if alive(pid)]
        for pid in survivors:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        self.assertEqual(survivors, [], f"{teardown}: claim.sh and its child outlived the round")

    def test_a_round_killed_during_a_claim_call_leaves_none_running(self):
        from tauceti_worker.round import reap_round_group

        p = self.round("acquire")
        self.wait_for(self.pids)
        os.killpg(p.pid, signal.SIGKILL)  # kill_round_group's last step, or the OOM killer
        p.wait()
        reap_round_group(p.pid)
        self.assert_stopped("killed in `acquire`")

    def test_a_release_that_outlasts_the_rounds_grace_is_stopped_with_the_round(self):
        """kill_round_group's steps, each once the round has reached the point under test: SIGTERM
        unwinds the round into claim.release(), which hangs past the grace, and the group is killed."""
        from tauceti_worker.round import reap_round_group, signal_group

        p = self.round("release")
        self.wait_for(self.writing)
        self.assertEqual(signal_group(p.pid, signal.SIGTERM), "sent")
        self.wait_for(self.pids)
        self.assertIsNone(p.poll(), "the round is in its release, within its grace")
        self.assertEqual(signal_group(p.pid, signal.SIGKILL), "sent")
        p.wait()
        reap_round_group(p.pid)
        self.assert_stopped("killed in the release its SIGTERM started")


if __name__ == "__main__":
    unittest.main()
