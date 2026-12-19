#!/usr/bin/env python3
"""Credit records: their format, what a set of them amounts to, and the Git store, against local bare
repositories standing in for the shared claims repository. No forge is contacted."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import io
import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from tauceti_worker import credits as cr  # noqa: E402
from tauceti_worker import credits_cli  # noqa: E402
from tauceti_worker.config import Die  # noqa: E402

DAY = 86400
PAIR = cr.Pair("Probability", "P.2.2", 1, "cdef01234567")
SHA = "a" * 40
EVIDENCE = {
    "pulls": [{"number": 41, "url": "https://forge.example.test/org/lib/pulls/41"}],
    "declarations": [{"name": "Lib.Prob.strongLaw", "in": "TauCeti", "checked": True}],
    "coverage": "strongLaw is the section's statement; its hypotheses are the section's.",
}


def credit(oid, author="alice", created=1000, lifetime=30 * DAY, pair=PAIR):
    data = cr.credit_record(
        pair, repository="org/lib", revision=SHA, evidence=EVIDENCE, author=author, now=created, lifetime=lifetime
    )
    return cr.Record(oid.ljust(40, "0"), data)


def confirmation(oid, of, reviewer="bob", at=5000):
    return cr.Record(oid.ljust(40, "0"), cr.confirmation_record(of.oid, reviewer, now=at))


def withdrawal(oid, of, by="carol", at=6000):
    return cr.Record(oid.ljust(40, "0"), cr.withdrawal_record(of.oid, by, "the lemma is weaker", now=at))


class Records(unittest.TestCase):
    def test_a_credit_names_its_pair_inspected_revision_evidence_author_and_expiry(self):
        data = credit("c1").data
        self.assertEqual((data["focus"], data["id"], data["fp_rule"], data["fp"]), ("Probability", "P.2.2", 1, PAIR.fp))
        self.assertEqual(data["content"], {"repository": "org/lib", "revision": SHA})
        self.assertEqual((data["author"], data["created_at"], data["expires_at"]), ("alice", 1000, 1000 + 30 * DAY))
        self.assertIsNone(cr.check(PAIR, data))

    def test_a_record_cannot_be_moved_to_another_section_or_fingerprint(self):
        data = credit("c1").data
        for other in (
            cr.Pair("Probability", "P.2.3", 1, PAIR.fp),
            cr.Pair("Probability", "P.2.2", 2, PAIR.fp),
            cr.Pair("Probability", "P.2.2", 1, "000000000000"),
        ):
            self.assertIn("another section or fingerprint", cr.check(other, data))

    def test_malformed_records_are_named(self):
        cases = {
            "lifetime": lambda d: d.update(expires_at=d["created_at"] + 31 * DAY),
            "revision": lambda d: d["content"].update(revision="main"),
            "evidence": lambda d: d.update(evidence={"coverage": "everything"}),
            "coverage": lambda d: d["evidence"].pop("coverage"),
            "pulls": lambda d: d["evidence"].update(pulls=[{"number": 41, "url": "#41"}]),
            "author": lambda d: d.update(author="two words"),
            "extra": lambda d: d.update(state="done"),
        }
        for name, change in cases.items():
            data = json.loads(json.dumps(credit("c1").data))
            change(data)
            with self.subTest(name):
                self.assertIsNotNone(cr.check(PAIR, data))
        statement = cr.confirmation_record("b" * 40, "bob", now=5)
        self.assertIsNone(cr.check(PAIR, statement))
        self.assertIn("compared", cr.check(PAIR, {**statement, "statement": "looks fine"}))

    def test_items_without_a_fingerprint_have_no_pair(self):
        item = SimpleNamespace(area="A", slug="a-1", fp=None, fp_rule=None)
        self.assertIsNone(cr.Pair.of(item))
        self.assertEqual(cr.Pair.of(SimpleNamespace(area="A", slug="a-1", fp="0123456789ab", fp_rule=1)).fp_rule, 1)
        self.assertEqual(cr.Pair.from_ref(PAIR.ref), PAIR)
        self.assertIsNone(cr.Pair.from_ref("refs/tauceti-credits/v1/A/a-1/1"))


class State(unittest.TestCase):
    def state(self, records, now):
        return cr.pair_state(PAIR, records, now)

    def test_a_credit_holds_until_it_expires_and_never_counts_as_done(self):
        first = credit("c1")
        live = self.state([first], 2000)
        self.assertEqual((live.state, live.holds, live.done), ("live", True, False))
        lapsed = self.state([first], 1000 + 30 * DAY)
        self.assertEqual((lapsed.state, lapsed.holds, lapsed.done), ("expired", False, False))
        self.assertEqual(self.state([], 2000).state, "none")

    def test_one_automatic_credit_per_pair(self):
        first, again = credit("c1"), credit("c2", author="dave", created=1000 + 31 * DAY)
        later = self.state([first, again], 1000 + 32 * DAY)
        self.assertEqual(later.state, "expired")
        self.assertEqual([c.state for c in later.credits], ["expired", "unconfirmed"])
        self.assertFalse(later.holds)
        overlapping = credit("c3", author="erin", created=1000 + 20 * DAY)
        window = self.state([first, overlapping], 1000 + 31 * DAY)
        self.assertEqual((window.state, window.window_end), ("expired", 1000 + 30 * DAY))
        withdrawn_first = self.state([first, withdrawal("w1", first), again], 1000 + 32 * DAY)
        self.assertEqual([c.state for c in withdrawn_first.credits], ["withdrawn", "unconfirmed"])

    def test_a_confirmation_by_another_account_is_done_and_does_not_expire(self):
        first = credit("c1")
        for reviewer, state in (("bob", "confirmed"), ("Alice", "live")):
            with self.subTest(reviewer=reviewer):
                self.assertEqual(self.state([first, confirmation("k1", first, reviewer)], 2000).state, state)
        late = self.state([first, confirmation("k1", first, at=1000 + 40 * DAY)], 1000 + 400 * DAY)
        self.assertTrue(late.done)
        again = credit("c2", author="dave", created=1000 + 31 * DAY)
        second = self.state([first, again, confirmation("k2", again)], 1000 + 32 * DAY)
        self.assertEqual([c.state for c in second.credits], ["expired", "confirmed"])
        self.assertTrue(second.done)

    def test_a_withdrawal_outranks_a_confirmation_in_either_order(self):
        first = credit("c1")
        records = [first, confirmation("k1", first, at=5000), withdrawal("w1", first, at=4000)]
        for order in itertools.permutations(records):
            with self.subTest(order=[r.kind for r in order]):
                self.assertEqual(self.state(list(order), 9000).state, "withdrawn")

    def test_the_state_does_not_depend_on_the_order_records_arrive_in(self):
        first, again = credit("c1"), credit("c2", author="dave", created=1000 + 31 * DAY)
        records = [first, again, confirmation("k1", again), withdrawal("w1", first)]
        seen = {self.state(list(order), 1000 + 32 * DAY).state for order in itertools.permutations(records)}
        self.assertEqual(seen, {"confirmed"})

    def test_an_unreadable_record_holds_without_completing(self):
        first = credit("c1")
        for bad in (
            cr.Record("b" * 40, {"unreadable": "x"}),
            cr.Record("b" * 40, {**cr.confirmation_record("f" * 40, "bob", now=5)}),
            cr.Record("b" * 40, {**credit("c2").data, "fp": "000000000000"}),
        ):
            state = self.state([first, bad], 1000 + 40 * DAY)
            self.assertEqual((state.state, state.holds, state.done), ("malformed", True, False))
            self.assertIn("bbbbbbbbbbbb", state.problem)


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


class Store(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="credits-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.remote = self.tmp / "claims.git"
        git("init", "--quiet", "--bare", str(self.remote))

    def store(self, account="alice", writable=None, name="cache"):
        return cr.Store(str(self.remote), self.tmp / f"{name}.git", account=account, writable=writable)

    def data(self, author="alice", now=None):
        return cr.credit_record(PAIR, repository="org/lib", revision=SHA, evidence=EVIDENCE, author=author, now=now)

    def test_an_empty_store_reads_as_no_credits(self):
        self.assertEqual(self.store().read(), {})

    def test_records_chain_under_their_own_prefix(self):
        store = self.store()
        first = cr.record_credit(store, PAIR, self.data())
        again = cr.record_credit(self.store(name="other"), PAIR, self.data(author="dave"))
        chain = store.read()[PAIR]
        self.assertEqual([r.oid for r in chain.records], [first, again])
        self.assertEqual(chain.tip, again)
        refs = git("--git-dir", str(self.remote), "for-each-ref", "--format=%(refname)").split()
        self.assertEqual(refs, ["refs/tauceti-credits/v1/Probability/P.2.2/1/cdef01234567"])

    def test_a_write_over_a_record_it_never_read_is_refused(self):
        store = self.store()
        first = cr.record_credit(store, PAIR, self.data())
        cr.record_credit(self.store(name="other"), PAIR, self.data(author="dave"))
        with self.assertRaises(cr.StoreConflict):
            store.append(PAIR, first, cr.withdrawal_record(first, "alice", "mistaken"))
        with self.assertRaises(cr.StoreConflict):
            store.append(PAIR, "", self.data(author="erin"))
        self.assertEqual(len(store.read()[PAIR].records), 2)

    def test_a_lost_response_is_reconciled_from_the_remote(self):
        store = self.store()
        real = store._git

        def push_then_fail(*args, **kwargs):
            result = real(*args, **kwargs)
            if args[0] == "push":
                return SimpleNamespace(returncode=1, stdout="", stderr="connection reset")
            return result

        with patch.object(store, "_git", side_effect=push_then_fail):
            oid = cr.record_credit(store, PAIR, self.data())
        self.assertEqual(store.read()[PAIR].tip, oid)

    def test_a_lost_response_is_reconciled_after_another_writer_appends(self):
        alice, bob, reader = self.store(name="alice"), self.store(account="bob", name="bob"), self.store(name="reader")
        real = alice._git

        def lose_one_response(peer_record):
            lost = []

            def git(*args, **kwargs):
                result = real(*args, **kwargs)
                if args[0] == "push" and result.returncode == 0 and not lost:
                    lost.append(peer_record())
                    return SimpleNamespace(returncode=1, stdout="", stderr="connection reset")
                return result

            return patch.object(alice, "_git", side_effect=git)

        with lose_one_response(lambda: cr.record_credit(bob, PAIR, self.data("bob"))):
            oid = cr.record_credit(alice, PAIR, self.data())
        records = reader.read()[PAIR].records
        self.assertEqual([(r.oid == oid, r.data["author"]) for r in records], [(True, "alice"), (False, "bob")])
        with lose_one_response(lambda: cr.record_credit(bob, PAIR, self.data("carol"))):
            cr.withdraw(alice, oid[:12], "superseded")
        self.assertEqual([r.kind for r in reader.read()[PAIR].records], ["credit", "credit", "withdrawal", "credit"])

    def test_a_worker_that_leases_elsewhere_writes_nothing(self):
        store = self.store(writable="this worker leases in alice/lib")
        with self.assertRaisesRegex(cr.NotWritable, "leases in alice/lib"):
            cr.record_credit(store, PAIR, self.data())
        self.assertEqual(self.store().read(), {})

    def test_an_unreachable_store_is_an_error_never_no_credits(self):
        store = cr.Store(str(self.tmp / "missing.git"), self.tmp / "cache.git")
        with self.assertRaises(cr.StoreUnavailable):
            store.read()

    def test_confirm_and_withdraw(self):
        first = cr.record_credit(self.store(), PAIR, self.data())
        with self.assertRaisesRegex(cr.Refused, "another account must confirm"):
            cr.confirm(self.store(account="ALICE", name="a"), first[:8])
        pair, confirmed = cr.confirm(self.store(account="bob", name="b"), first[:8], note="checked §2.2")
        self.assertEqual(pair, PAIR)
        state = cr.pair_state(PAIR, self.store().read()[PAIR].records, 0)
        self.assertEqual(state.state, "confirmed")
        self.assertEqual(state.credits[0].confirmed_by[0].data["note"], "checked §2.2")
        cr.withdraw(self.store(account="carol", name="c"), first[:8], "the hypotheses differ")
        with self.assertRaisesRegex(cr.Refused, "was withdrawn"):
            cr.confirm(self.store(account="dave", name="d"), first[:8])
        records = self.store().read()[PAIR].records
        self.assertEqual([r.kind for r in records], ["credit", "confirmation", "withdrawal"])
        self.assertEqual(confirmed, records[1].oid)
        self.assertEqual(cr.pair_state(PAIR, records, 0).state, "withdrawn")
        with self.assertRaisesRegex(cr.Refused, "no credit"):
            cr.confirm(self.store(account="bob", name="b"), "1234567")

    @unittest.skipUnless(shutil.which("jq"), "claim.sh needs jq")
    def test_lease_clean_up_leaves_credits_alone(self):
        cr.record_credit(self.store(), PAIR, self.data())
        env = {
            **os.environ,
            "CLAIM_REPO": "org/claims",
            "CLAIM_GIT_URL": str(self.remote),
            "CLAIM_GITDIR": str(self.tmp / "lease.git"),
            "TAUCETI_WORKER_ID": "w1",
        }
        from tauceti_tools.claims import script_path

        script = str(script_path())
        subprocess.run(["bash", script, "acquire", "author/A/x", "1"], env=env, check=True, capture_output=True)
        subprocess.run(["sleep", "2"], check=True)
        subprocess.run(["bash", script, "gc"], env=env, check=True, capture_output=True)
        refs = git("--git-dir", str(self.remote), "for-each-ref", "--format=%(refname)").split()
        self.assertEqual(refs, [PAIR.ref])


class Location(unittest.TestCase):
    def test_github_credits_are_written_only_by_workers_that_lease_in_the_shared_repository(self):
        with (
            patch("tauceti_worker.worker_sources.shared_github_environment", lambda **_: contextlib.nullcontext()),
            patch("tauceti_worker.github._github_me", return_value="alice"),
        ):
            store = cr.github_store(Path("/nonexistent"))
            self.assertEqual(store.url, f"https://github.com/{cr_claims()}")
            with patch("tauceti_worker.github.claims_repo", return_value=cr_claims().upper()):
                self.assertIsNone(store.why_not_writable())
            with patch("tauceti_worker.github.claims_repo", return_value="alice/Lib"):
                self.assertIn("leases in alice/Lib", store.why_not_writable())
            self.assertEqual(store.account(), "alice")

    def test_forgejo_credits_live_in_the_sources_shared_lease_repository(self):
        from tauceti_tools.ci_candidate import RepositoryIdentity
        from tauceti_tools.forge import Forge, RepositoryRef

        forge = Forge("forgejo", "https://forge.example.test")
        content = RepositoryIdentity(RepositoryRef(forge, "Org/Lib"), 7)
        claims = RepositoryIdentity(RepositoryRef(forge, "Org/claims"), 9)
        source = SimpleNamespace(
            identity=content,
            repository=content.repository,
            api=SimpleNamespace(_token="synthetic-token"),
            authenticated_actor=lambda: SimpleNamespace(login="bob"),
        )
        for lease_repository, writable in ((claims, True), (content, False)):
            with (
                patch("tauceti_tools.claims.forgejo_lease_repository", return_value=lease_repository),
                patch.dict(os.environ, {cr.FORGE_ENV: "forgejo"}),
            ):
                store = cr.store_for(Path("/nonexistent"), source)
            self.assertEqual(store.url, lease_repository.repository.clone_url)
            self.assertEqual(store.why_not_writable() is None, writable)
            self.assertEqual(store.account(), "bob")
            self.assertNotIn("synthetic-token", store.url)
        with patch.dict(os.environ, {cr.FORGE_ENV: "gitlab"}), self.assertRaises(Die):
            cr.store_for(Path("/nonexistent"), source)


def cr_claims():
    from tauceti_worker.constants import CLAIMS

    return CLAIMS


class Command(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="credits-cli-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.remote = self.tmp / "claims.git"
        git("init", "--quiet", "--bare", str(self.remote))
        self.account = "bob"
        for item in (
            patch.object(credits_cli.cr, "store_for", side_effect=lambda _state: self.store()),
            patch("tauceti_worker.config.Config.resolve", return_value=SimpleNamespace(state=self.tmp)),
        ):
            item.start()
            self.addCleanup(item.stop)

    def store(self):
        return cr.Store(str(self.remote), self.tmp / "cache.git", account=self.account)

    def run_cli(self, *argv):
        from tauceti_worker.cli import build_parser

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = credits_cli.command(build_parser().parse_args(["credits", *argv]))
        return rc, out.getvalue()

    def test_list_show_confirm(self):
        data = cr.credit_record(PAIR, repository="org/lib", revision=SHA, evidence=EVIDENCE, author="alice")
        oid = cr.record_credit(self.store(), PAIR, data)
        rc, out = self.run_cli("list")
        self.assertEqual(rc, 0)
        self.assertRegex(out, rf"^live +Probability/P.2.2  fp 1:{PAIR.fp}  credit {oid[:12]} by alice, holds until ")
        rc, out = self.run_cli("show", "Probability/P.2.2")
        self.assertIn("declaration Lib.Prob.strongLaw in TauCeti", out)
        self.assertIn("pull request https://forge.example.test/org/lib/pulls/41", out)
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                self.run_cli("confirm", oid[:8])
        rc, out = self.run_cli("confirm", oid[:8], "--compared-whole-section", "--note", "same statement")
        self.assertIn(f"confirmed {oid[:8]} for Probability/P.2.2", out)
        rc, out = self.run_cli("--json", "list")
        self.assertEqual(json.loads(out)[0]["credits"][0]["confirmed_by"], ["bob"])
        self.account = "alice"
        with self.assertRaisesRegex(Die, "another account"):
            self.run_cli("confirm", oid[:8], "--compared-whole-section")

    def test_credit_commands_act_as_the_selected_github_account(self):
        from tauceti_worker import cli, github

        pins = []

        def pin(account, **_):
            pins.append(account)
            os.environ.update(GH_TOKEN=f"synthetic-{account}", TAUCETI_GITHUB_ACCOUNT=account)
            os.environ.update(
                _TAUCETI_PINNED_GITHUB_ACCOUNT=account, _TAUCETI_PINNED_GITHUB_SCOPE=github.transport.scope()
            )
            return account

        def run(*argv):
            github._github_me.cache_clear()
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(list(argv)), 0)

        data = cr.credit_record(PAIR, repository="org/lib", revision=SHA, evidence=EVIDENCE, author="alice")
        first = cr.record_credit(self.store(), PAIR, data)
        self.account = github._github_me
        active = subprocess.CompletedProcess([], 0, "bob\n", "")
        for name in ("TAUCETI_GITHUB_ACCOUNT", "_TAUCETI_PINNED_GITHUB_ACCOUNT", cr.FORGE_ENV):
            os.environ.pop(name, None)
        with (
            patch.dict(os.environ),
            patch.object(github, "pin_github_account", side_effect=pin),
            patch.object(github, "gh_run", return_value=active),
        ):
            run("--github-account", "carol", "credits", "confirm", first[:8], "--compared-whole-section")
            os.environ["TAUCETI_GITHUB_ACCOUNT"] = "dave"
            os.environ.pop("_TAUCETI_PINNED_GITHUB_ACCOUNT", None)
            run("credits", "withdraw", first[:8], "--reason", "duplicate")
            with patch.object(credits_cli.cr, "store_for", side_effect=cr.StoreUnavailable("no Forgejo source")):
                with self.assertRaisesRegex(cr.StoreUnavailable, "no Forgejo source"):
                    credits_cli.command(cli.build_parser().parse_args(["credits", "--forge", "forgejo", "list"]))
        self.assertEqual(pins, ["carol", "dave"])
        (credit,) = cr.states(self.store().read())[PAIR].credits
        self.assertEqual(credit.confirmed_by[0].data["reviewer"], "carol")
        self.assertEqual(credit.withdrawn_by[0].data["by"], "dave")

    def test_list_for_a_target_list(self):
        data = cr.credit_record(PAIR, repository="org/lib", revision=SHA, evidence=EVIDENCE, author="alice")
        cr.record_credit(self.store(), PAIR, data)
        listed = self.tmp / "items.md"
        listed.write_text(
            "<!-- tauceti-targets:v1 -->\n<!-- fingerprint-rule: 1 -->\n## Probability\n"
            "- [ ] `P.2.2` — the strong law (needs: none; fp: 999999999999)\n"
            "- [ ] `P.2.3` — the law of the iterated logarithm (needs: none; fp: 888888888888)\n"
        )
        rc, out = self.run_cli("list", "--targets", str(listed))
        self.assertEqual(
            out.strip(), "none       Probability/P.2.2  fp 1:999999999999  (records exist only for other fingerprints)"
        )

    def test_list_names_an_unreadable_chain(self):
        data = cr.credit_record(PAIR, repository="org/lib", revision=SHA, evidence=EVIDENCE, author="alice")
        cr.record_credit(self.store(), PAIR, data)
        store = self.store()
        store.append(PAIR, store.read()[PAIR].tip, cr.confirmation_record("f" * 40, "bob"))
        rc, out = self.run_cli("list")
        self.assertRegex(
            out.strip(),
            rf"^malformed +Probability/P.2.2  fp 1:{PAIR.fp}  \(record [0-9a-f]{{12}}: names no credit of this pair; "
            r"holds the item until the chain is repaired\)$",
        )
        self.assertNotIn("awaiting", out)


GOAL = """# Goal: the strong law
<!-- tauceti-targets:v1 -->
<!-- fingerprint-rule: 1 -->

## MeasureTheory
- [x] `MT.1.1` — Borel–Cantelli (needs: none; fp: 0123456789ab)
- [ ] `MT.1.2` — zero-one law (needs: `MT.1.1`; fp: 89abcdef0123)

## Probability
- [~] `P.2.1` — truncation (needs: none; fp: 456789abcdef; held: route choice between §2.1 and §2.2)
- [ ] `P.2.2` — the strong law (needs: `MT.1.2`, `P.2.1`; fp: cdef01234567)
"""
ZERO_ONE = cr.Pair("MeasureTheory", "MT.1.2", 1, "89abcdef0123")
TRUNCATION = cr.Pair("Probability", "P.2.1", 1, "456789abcdef")


def forge(open_bodies=(), merged=()):
    return SimpleNamespace(
        open_prs=lambda: [{"number": 900 + i, "body": body} for i, body in enumerate(open_bodies)],
        merged_prs=lambda search, limit: [{"number": n, "body": b, "baseRefName": "main"} for n, b in merged],
    )


class Hold(unittest.TestCase):
    """Reading credits when a round takes work from a list or goal."""

    def setUp(self):
        from tauceti_worker import work_units as work

        self.work = work
        tmp = tempfile.TemporaryDirectory(prefix="credits-hold-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.remote = self.tmp / "claims.git"
        git("init", "--quiet", "--bare", str(self.remote))
        goals = self.tmp / "refs" / "roadmap" / "goals"
        goals.mkdir(parents=True)
        (goals / "LLN-items.md").write_text(GOAL)
        self.prompts = []
        self.reads = 0

        def store(_state, _source=None):
            self.reads += 1
            return cr.Store(str(self.remote), self.tmp / "reader.git")

        def fetch(repo, dest):
            Path(dest).mkdir(parents=True, exist_ok=True)
            return True

        env = {
            "TAUCETI_GOAL": "LLN",
            "TAUCETI_GOAL_ONLY": "1",
            "TAUCETI_ROADMAP_TARGETS": "",
            "TAUCETI_RUNTIME_STATUS": str(self.tmp / "status.json"),
            "TAUCETI_RESPECT_CLAIMS": "false",
            "TAUCETI_ROADMAP_SKIP": "",
        }
        for item in (
            patch.dict(os.environ, env),
            patch.object(work, "ensure_fork", return_value="alice/Lib"),
            patch.object(work, "avoid_list", return_value="none"),
            patch.object(work, "fetch_ref", side_effect=fetch),
            patch.object(work, "prepare_checkout", return_value=True),
            patch.object(work, "claims_repo", return_value="org/claims"),
            patch.object(work, "roadmap_areas", return_value=["MeasureTheory", "Probability"]),
            patch.object(cr, "store_for", side_effect=store),
            patch.object(
                work, "run_agent_host", side_effect=lambda cwd, prompt, *a, **k: self.prompts.append(prompt) or 0
            ),
        ):
            item.start()
            self.addCleanup(item.stop)
        self.claims = SimpleNamespace(begin_target_work=unittest.mock.Mock(return_value=0))
        cfg = SimpleNamespace(state=self.tmp, wid="worker3", checkout=self.tmp / "checkout", logdir=self.tmp / "logs")
        self.w = SimpleNamespace(cfg=cfg, gh=forge(), claims=self.claims)

    def credit(self, pair, author="alice", now=None, lifetime=30 * DAY):
        writer = cr.Store(str(self.remote), self.tmp / "writer.git")
        data = cr.credit_record(
            pair, repository="org/lib", revision=SHA, evidence=EVIDENCE, author=author, now=now, lifetime=lifetime
        )
        return cr.record_credit(writer, pair, data)

    def decide(self, pair, record):
        writer = cr.Store(str(self.remote), self.tmp / "writer.git")
        writer.append(pair, writer.read()[pair].tip, record)

    def author(self):
        opts = SimpleNamespace(agent_name="Claude Code", work_model="claude", source=None)
        self.work.do_roadmap(self.w, None, SimpleNamespace(reason="auto", pr=0, head=""), opts, bubble=False)
        return self.prompts[-1]

    def test_a_live_credit_hands_the_item_to_nobody_and_its_dependents_wait(self):
        self.credit(ZERO_ONE)
        with self.assertRaisesRegex(Exception, "1 item\\(s\\) held by a credit awaiting confirmation") as ended:
            self.author()
        self.assertEqual(type(ended.exception).__name__, "NoEligibleTarget")
        self.claims.begin_target_work.assert_not_called()

    def test_a_confirmed_credit_counts_as_done(self):
        oid = self.credit(ZERO_ONE)
        self.decide(ZERO_ONE, cr.confirmation_record(oid, "bob"))
        oid = self.credit(TRUNCATION)
        self.decide(TRUNCATION, cr.confirmation_record(oid, "bob"))
        prompt = self.author()
        self.claims.begin_target_work.assert_called_once_with("Probability", "P.2.2")
        self.assertIn(
            "  - [x] `P.2.1` — truncation (fp: 456789abcdef; held: route choice between §2.1 and §2.2; needs: none; "
            "credit: confirmed)",
            prompt,
        )

    def test_expired_withdrawn_and_second_credits_hold_nothing(self):
        old = int(__import__("time").time()) - 40 * DAY
        cases = (
            ("expired", lambda: self.credit(ZERO_ONE, now=old)),
            ("withdrawn", lambda: self.decide(ZERO_ONE, cr.withdrawal_record(self.credit(ZERO_ONE), "bob", "no"))),
            ("second", lambda: (self.credit(ZERO_ONE, now=old), self.credit(ZERO_ONE, author="dave"))),
        )
        for name, write in cases:
            with self.subTest(name):
                shutil.rmtree(self.remote)
                git("init", "--quiet", "--bare", str(self.remote))
                for cache in ("reader.git", "writer.git"):
                    shutil.rmtree(self.tmp / cache, ignore_errors=True)
                write()
                self.claims.begin_target_work.reset_mock()
                self.author()
                self.claims.begin_target_work.assert_called_once_with("MeasureTheory", "MT.1.2")

    def test_a_credit_for_another_fingerprint_holds_nothing(self):
        self.credit(cr.Pair("MeasureTheory", "MT.1.2", 1, "000000000000"))
        self.credit(cr.Pair("MeasureTheory", "MT.1.2", 2, ZERO_ONE.fp))
        self.author()
        self.claims.begin_target_work.assert_called_once_with("MeasureTheory", "MT.1.2")

    def test_an_unreadable_store_ends_the_round(self):
        shutil.rmtree(self.remote)
        with self.assertRaisesRegex(Exception, "cannot read the credit store") as ended:
            self.author()
        self.assertEqual(type(ended.exception).__name__, "NoProgress")
        self.claims.begin_target_work.assert_not_called()
        self.assertEqual(self.prompts, [])

    def test_a_target_list_with_fingerprints_reads_credits_as_a_goal_does(self):
        listed = self.tmp / "umbrella-targets.md"
        listed.write_text(GOAL)
        self.credit(ZERO_ONE)
        with patch.dict(os.environ, {"TAUCETI_GOAL": "", "TAUCETI_ROADMAP_TARGETS": str(listed)}):
            with self.assertRaisesRegex(Exception, "1 item\\(s\\) held by a credit awaiting confirmation") as ended:
                self.author()
        self.assertEqual(type(ended.exception).__name__, "NoEligibleTarget")
        self.assertEqual(self.reads, 1)
        self.claims.begin_target_work.assert_not_called()

    def break_chain(self, pair):
        self.credit(pair)
        self.decide(pair, cr.confirmation_record("f" * 40, "bob"))

    def test_a_goal_held_only_by_an_unreadable_chain_starts_no_agent(self):
        self.break_chain(ZERO_ONE)
        with patch.dict(os.environ, {"TAUCETI_GOAL_ONLY": "0"}):
            with self.assertRaisesRegex(
                Exception, "MeasureTheory/MT.1.2: record [0-9a-f]{12}: names no credit"
            ) as ended:
                self.author()
        self.assertEqual(type(ended.exception).__name__, "NoProgress")
        self.assertNotIn("awaiting confirmation", str(ended.exception))
        self.claims.begin_target_work.assert_not_called()
        self.assertEqual(self.prompts, [])

    def test_an_unreadable_chain_holds_only_its_own_item(self):
        self.break_chain(TRUNCATION)
        self.author()
        self.claims.begin_target_work.assert_called_once_with("MeasureTheory", "MT.1.2")
        from tauceti_worker import targets as t

        listed = self.work.with_credits(self.w, t.parse_targets(GOAL))
        held = listed.find("P.2.1")
        self.assertEqual((held.status, held.credit), ("inflight", "malformed"))
        self.assertIn("names no credit of this pair", held.credit_problem)
        self.assertTrue(t.render_item(listed, held).endswith("credit: record unreadable, held until repaired)"))

    def test_an_unreadable_prerequisite_in_another_area_stops_a_narrowed_round(self):
        from tauceti_worker import targets as t

        self.break_chain(ZERO_ONE)
        self.decide(TRUNCATION, cr.confirmation_record(self.credit(TRUNCATION), "bob"))
        listed = self.work.with_credits(self.w, t.parse_targets(GOAL))
        for only, skip, within in (
            ("Probability", [], None),
            ("auto", ["MeasureTheory"], None),
            ("U", [], ["Probability"]),
        ):
            with self.subTest(only=only, skip=skip, within=within):
                with self.assertRaisesRegex(t.NoProgress, "MeasureTheory/MT.1.2: record [0-9a-f]{12}") as ended:
                    t.candidates(listed, only, skip, within)
                self.assertNotIsInstance(ended.exception, t.NoEligibleTarget)
        with patch.dict(os.environ, {"TAUCETI_GOAL_ONLY": "0", "TAUCETI_ROADMAP_ONLY": "Probability"}):
            with self.assertRaisesRegex(Exception, "MeasureTheory/MT.1.2") as ended:
                self.author()
        self.assertEqual(type(ended.exception).__name__, "NoProgress")
        self.assertEqual(self.prompts, [])
        apart = (
            GOAL.replace("needs: `MT.1.2`, `P.2.1`", "needs: `P.2.3`")
            + "- [~] `P.2.3` — maximal inequality (needs: none)\n"
        )
        unrelated = self.work.with_credits(self.w, t.parse_targets(apart))
        with self.assertRaisesRegex(t.NoEligibleTarget, "1 open item\\(s\\) wait on needs"):
            t.candidates(unrelated, "Probability", [])

    def test_a_list_without_fingerprints_never_reads_the_store(self):
        from tauceti_worker import targets as t

        plain = t.parse_targets(GOAL.replace("<!-- fingerprint-rule: 1 -->\n", "").replace("; fp: 89abcdef0123", ""))
        shutil.rmtree(self.remote)
        listed = self.work.with_credits(self.w, plain)
        self.assertIs(listed, plain)
        self.assertEqual(self.reads, 0)
        unruled = t.parse_targets(GOAL.replace("<!-- fingerprint-rule: 1 -->\n", ""))
        self.assertIs(self.work.with_credits(self.w, unruled), unruled)
        self.assertEqual(self.reads, 0)

    def test_the_overlay_is_by_section_and_fingerprint(self):
        from tauceti_worker import targets as t

        listed = t.parse_targets(GOAL)
        live = cr.PairState(ZERO_ONE, "live")
        done = cr.PairState(TRUNCATION, "confirmed")
        other = cr.PairState(cr.Pair("Probability", "P.2.2", 1, "000000000000"), "live")
        overlaid = t.overlay_credits(listed, {ZERO_ONE: live, TRUNCATION: done, other.pair: other})
        self.assertEqual(
            {it.slug: (it.status, it.credit) for it in overlaid.items()},
            {
                "MT.1.1": ("done", None),
                "MT.1.2": ("inflight", "live"),
                "P.2.1": ("done", "confirmed"),
                "P.2.2": ("open", None),
            },
        )
        self.assertIn("credit: awaiting confirmation)", t.render_item(overlaid, overlaid.find("MT.1.2")))
        self.assertEqual(t.credited(overlaid), {"live": ["MT.1.2"], "confirmed": ["P.2.1"]})


if __name__ == "__main__":
    unittest.main()
