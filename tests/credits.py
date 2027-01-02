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
import time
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


def day(stamp):
    return time.strftime("%Y-%m-%d", time.gmtime(stamp))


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

    def test_a_goals_list_shows_the_credits_that_count_for_its_texts(self):
        now = int(time.time())
        two = cr.Pair(PAIR.area, PAIR.slug, 2, "9" * 12)
        for pair, author, created in ((PAIR, "alice", now - 40 * DAY), (two, "dave", now)):
            data = cr.credit_record(
                pair, repository="org/lib", revision=SHA, evidence=EVIDENCE, author=author, now=created
            )
            cr.record_credit(self.store(), pair, data)
        goals = self.tmp / "roadmap" / "goals"
        goals.mkdir(parents=True)
        listed = goals / "LLN-items.md"
        listed.write_text(
            "<!-- tauceti-targets:v1 -->\n<!-- fingerprint-rule: 2 -->\n## Probability\n"
            f"- [ ] `P.2.2` — the strong law (needs: none; fp: {two.fp})\n"
        )

        def states():
            rows = json.loads(self.run_cli("--json", "list", "--targets", str(listed))[1])
            return [(row["fp_rule"], row["state"]) for row in rows]

        self.assertEqual(states(), [(2, "live")])
        write_change(goals, conversion(PAIR, two))
        # The two texts share one window, which the earlier credit has spent.
        self.assertEqual(states(), [(1, "expired"), (2, "expired")])
        self.assertNotIn("holds until", self.run_cli("list", "--targets", str(listed))[1])
        listed.write_text(listed.read_text().replace(two.fp, "8" * 12))
        self.assertEqual(states(), [(2, "none")])
        write_change(goals, conversion(PAIR, two).replace("to_rule = 2", "to_rule = 1"))
        with self.assertRaisesRegex(Die, r"rule-2.toml: \[\[conversion\]\] #1"):
            states()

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


def conversion(was, now):
    """The `[[conversion]]` entry that gives the text of pair `was` its fingerprint in pair `now`."""
    return (
        f'[[conversion]]\nkey = "{now.slug}"\nfrom_rule = {was.fp_rule}\nfrom_fp = "{was.fp}"\n'
        f'to_rule = {now.fp_rule}\nto_fp = "{now.fp}"\ncontext = "o/l"\nroadmap_commit = "{SHA}"\n'
    )


def write_change(goals, text):
    (goals / "fingerprint-changes").mkdir(exist_ok=True)
    (goals / "fingerprint-changes" / "rule-2.toml").write_text(text)


def forge(open_bodies=(), merged=()):
    return SimpleNamespace(
        open_prs=lambda: [{"number": 900 + i, "body": body} for i, body in enumerate(open_bodies)],
        merged_prs=lambda search, limit: [{"number": n, "body": b, "baseRefName": "main"} for n, b in merged],
    )


class RoundFixture:
    """A goal round against a local claims repository, with the agent and the forge stubbed."""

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

    def break_chain(self, pair):
        self.credit(pair)
        self.decide(pair, cr.confirmation_record("f" * 40, "bob"))

    def empty_store(self):
        shutil.rmtree(self.remote)
        git("init", "--quiet", "--bare", str(self.remote))
        for cache in ("reader.git", "writer.git", "check.git"):
            shutil.rmtree(self.tmp / cache, ignore_errors=True)

    def effective(self, listed):
        return self.work.goal_view(self.w, listed, self.tmp / "refs" / "roadmap").targets()

    def author(self):
        opts = SimpleNamespace(agent_name="Claude Code", work_model="claude", source=None)
        self.work.do_roadmap(self.w, None, SimpleNamespace(reason="auto", pr=0, head=""), opts, bubble=False)
        return self.prompts[-1]


class Hold(RoundFixture, unittest.TestCase):
    """Reading credits when a round takes work from a list or goal."""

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

        listed = self.effective(t.parse_targets(GOAL))
        held = listed.find("P.2.1")
        self.assertEqual((held.status, held.credit), ("inflight", "malformed"))
        self.assertIn("names no credit of this pair", held.credit_problem)
        self.assertTrue(t.render_item(listed, held).endswith("credit: record unreadable, held until repaired)"))

    def test_an_unreadable_prerequisite_in_another_area_stops_a_narrowed_round(self):
        from tauceti_worker import targets as t

        self.break_chain(ZERO_ONE)
        self.decide(TRUNCATION, cr.confirmation_record(self.credit(TRUNCATION), "bob"))
        listed = self.effective(t.parse_targets(GOAL))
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
        unrelated = self.effective(t.parse_targets(apart))
        with self.assertRaisesRegex(t.NoEligibleTarget, "1 open item\\(s\\) wait on needs"):
            t.candidates(unrelated, "Probability", [])

    def test_a_list_without_fingerprints_never_reads_the_store(self):
        from tauceti_worker import goal_state
        from tauceti_worker import targets as t

        plain = t.parse_targets(GOAL.replace("<!-- fingerprint-rule: 1 -->\n", "").replace("; fp: 89abcdef0123", ""))
        shutil.rmtree(self.remote)
        unruled = t.parse_targets(GOAL.replace("<!-- fingerprint-rule: 1 -->\n", ""))
        for listed in (plain, unruled):
            self.assertFalse(goal_state.fingerprinted(listed))
            live, item = self.work.assign_target(self.w, self.tmp / "list.md", "auto", [], listed=listed)
            self.assertEqual((live, item.slug), (listed, "MT.1.2"))
        self.assertEqual(self.reads, 0)

    def test_credits_apply_by_section_and_fingerprint(self):
        from tauceti_worker import targets as t

        self.credit(ZERO_ONE)
        self.decide(TRUNCATION, cr.confirmation_record(self.credit(TRUNCATION), "bob"))
        self.credit(cr.Pair("Probability", "P.2.2", 1, "000000000000"))
        live = self.effective(t.parse_targets(GOAL))
        self.assertEqual(
            {it.slug: (it.status, it.credit) for it in live.items()},
            {
                "MT.1.1": ("done", None),
                "MT.1.2": ("inflight", "live"),
                "P.2.1": ("done", "confirmed"),
                "P.2.2": ("open", None),
            },
        )
        self.assertIn("credit: awaiting confirmation)", t.render_item(live, live.find("MT.1.2")))
        self.assertEqual(t.credited(live), {"live": ["MT.1.2"], "confirmed": ["P.2.1"]})


class ListsBranch(RoundFixture, unittest.TestCase):
    """A goal round under TAUCETI_ROADMAP_LISTS_REF assigns only from a snapshot of that branch."""

    def attach(self, source):
        from tauceti_worker import shared_repositories as shared

        def fetch(repo, dest):
            Path(dest).mkdir(parents=True, exist_ok=True)
            if source is not None:
                shared._SOURCES[str(Path(dest).resolve())] = ("lists", source)
            return True

        fetching = patch.object(self.work, "fetch_ref", side_effect=fetch)
        fetching.start()
        self.addCleanup(fetching.stop)
        lists = patch.dict(os.environ, {"TAUCETI_ROADMAP_LISTS_REF": "lists"})
        lists.start()
        self.addCleanup(lists.stop)

    def test_a_goal_only_round_ends_without_an_assignment(self):
        from tauceti_worker.config import NoProgress

        self.attach("unavailable")
        with self.assertRaisesRegex(NoProgress, "branch lists could not be fetched and no earlier snapshot"):
            self.author()
        self.assertEqual(self.prompts, [])
        self.claims.begin_target_work.assert_not_called()

    def test_a_goal_round_falls_back_to_an_ordinary_round(self):
        self.attach("unavailable")
        with patch.dict(os.environ, {"TAUCETI_GOAL_ONLY": "0"}):
            prompt = self.author()
        self.claims.begin_target_work.assert_not_called()
        self.assertNotIn("MT.1.", prompt)
        self.assertNotIn("P.2.", prompt)

    def test_a_checkout_this_process_did_not_attach_is_refused(self):
        from tauceti_worker.config import NoProgress

        self.attach(None)
        with self.assertRaisesRegex(NoProgress, "was not taken from the branch lists"):
            self.author()
        self.claims.begin_target_work.assert_not_called()

    def test_the_branch_or_its_documented_absence_assigns(self):
        for source in ("branch", "default"):
            with self.subTest(source=source):
                self.attach(source)
                self.author()
                self.claims.begin_target_work.assert_called_with("MeasureTheory", "MT.1.2")


class Findings(RoundFixture, unittest.TestCase):
    """A round that finds its section already in the library names the evidence; the worker checks
    it and records a credit."""

    def setUp(self):
        super().setUp()
        self.checkout = self.tmp / "checkout"
        self.checkout.mkdir()
        git("init", "--quiet", cwd=self.checkout)
        (self.checkout / "Lib").mkdir()
        (self.checkout / "Lib" / "ZeroOne.lean").write_text(
            "namespace Lib.Prob\n\n/-- The zero-one law. -/\ntheorem zeroOne_law : True := trivial\n\nend Lib.Prob\n"
        )
        self.revision = self.commit()
        content = self.tmp / "content.git"
        git("init", "--quiet", "--bare", str(content))
        git("remote", "add", "origin", str(content), cwd=self.checkout)
        git("push", "--quiet", "origin", "HEAD:refs/heads/main", cwd=self.checkout)
        self.w.cfg.checkout = self.checkout
        url = patch("tauceti_worker.agents.checkout_url", return_value=str(content))
        url.start()
        self.addCleanup(url.stop)
        self.pulls = {41: {"merged": True, "state": "closed", "base": {"ref": "main"}, "title": "feat: zero-one"}}
        self.w.gh.live_pull = lambda n: self.pulls.get(n)
        self.w.gh.target_queue_landed = unittest.mock.Mock(return_value=True)
        self.finding = None
        self.c = SimpleNamespace(reason="auto", pr=0, head="")
        os.environ["TAUCETI_GOAL_ONLY"] = "1"
        from tauceti_worker import work_units as work

        def agent(cwd, prompt, *a, **k):
            self.prompts.append(prompt)
            if self.finding is not None:
                path = prompt.split("Instead write `", 1)[1].split("`", 1)[0]
                Path(path).write_text(json.dumps(self.finding))
            return 0

        runner = patch.object(work, "run_agent_host", side_effect=agent)
        runner.start()
        self.addCleanup(runner.stop)
        self.writable = None
        real = cr.Store

        def store(_state, _source=None):
            return real(str(self.remote), self.tmp / "reader.git", account="worker-account", writable=self.writable)

        writer = patch.object(cr, "store_for", side_effect=store)
        writer.start()
        self.addCleanup(writer.stop)

    def commit(self, files=None):
        for relative, text in (files or {}).items():
            (self.checkout / relative).write_text(text)
        git("add", ".", cwd=self.checkout)
        git(
            "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "--quiet", "-m", "x", cwd=self.checkout
        )
        return git("rev-parse", "HEAD", cwd=self.checkout).strip()

    def evidence(self, **change):
        finding = {
            "revision": self.revision,
            "pulls": [41],
            "declarations": [{"name": "Lib.Prob.zeroOne_law", "in": "TauCeti"}],
            "coverage": "zeroOne_law is §1.2's statement under its hypotheses.",
        }
        finding.update(change)
        return finding

    def run_round(self):
        opts = SimpleNamespace(agent_name="Claude Code", work_model="claude", source=None)
        self.work.do_roadmap(self.w, None, self.c, opts, bubble=False)
        return self.c.credit_finding

    def recorded(self):
        chain = cr.Store(str(self.remote), self.tmp / "check.git").read().get(ZERO_ONE)
        return [] if chain is None else [r.data for r in chain.records]

    def test_the_prompt_offers_a_finding_only_for_an_item_with_a_fingerprint(self):
        from tauceti_worker import targets as t

        self.run_round()
        self.assertIn("**If `MT.1.2` is already in the library in full**, open no pull request.", self.prompts[-1])
        self.assertIn(str(self.tmp / "refs" / "credit-finding" / "finding.json"), self.prompts[-1])
        self.assertIsNone(self.c.credit_finding)
        plain = t.parse_targets(GOAL.replace("<!-- fingerprint-rule: 1 -->\n", ""))
        text = t.render_assignment(plain, plain.find("MT.1.2"), "", "/opt/credit-finding/finding.json")
        self.assertNotIn("already in the library in full", text)

    def test_a_bubble_round_writes_its_finding_through_a_mount(self):
        captured = {}

        def bubble(w, repo, prompt, opts, mounts, allow_push):
            captured.update(prompt=prompt, mounts=mounts)
            (self.tmp / "refs" / "credit-finding" / "finding.json").write_text(json.dumps(self.evidence()))
            return 0

        with (
            patch.object(self.work, "run_in_bubble", side_effect=bubble),
            patch.object(self.work, "stage_rubrics", return_value=None),
        ):
            opts = SimpleNamespace(agent_name="Claude Code", work_model="claude", source=None)
            self.work.do_roadmap(self.w, None, self.c, opts, bubble=True)
        self.assertIn(f"{self.tmp / 'refs' / 'credit-finding'}:/opt/credit-finding:rw", captured["mounts"])
        self.assertIn("Instead write `/opt/credit-finding/finding.json`", captured["prompt"])
        self.assertTrue(self.c.credit_finding.recorded)

    def test_a_bubble_round_settles_in_a_clone_the_host_fetched(self):
        shutil.rmtree(self.checkout)
        self.w.cfg.checkout = self.tmp / "no-checkout"

        def bubble(w, repo, prompt, opts, mounts, allow_push):
            (self.tmp / "refs" / "credit-finding" / "finding.json").write_text(json.dumps(self.evidence()))
            return 0

        with (
            patch.object(self.work, "run_in_bubble", side_effect=bubble),
            patch.object(self.work, "stage_rubrics", return_value=None),
        ):
            opts = SimpleNamespace(agent_name="Claude Code", work_model="claude", source=None)
            self.work.do_roadmap(self.w, None, self.c, opts, bubble=True)
        self.assertTrue(self.c.credit_finding.recorded, self.c.credit_finding.text)
        self.assertFalse(self.w.cfg.checkout.exists())
        evidence = self.tmp / "refs" / "content-evidence"
        self.assertEqual(git("config", "remote.origin.pushurl", cwd=evidence).strip(), "no_push")
        self.assertEqual([r["content"]["revision"] for r in self.recorded()], [self.revision])

    def test_a_bubble_finding_off_the_published_base_records_nothing(self):
        shutil.rmtree(self.checkout)
        self.w.cfg.checkout = self.tmp / "no-checkout"
        forged = self.tmp / "forged"
        git("clone", "--quiet", "--branch", "main", str(self.tmp / "content.git"), str(forged))
        (forged / "Lib" / "Other.lean").write_text("theorem other : True := trivial\n")
        git("add", ".", cwd=forged)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "--quiet", "-m", "y", cwd=forged)
        local = git("rev-parse", "HEAD", cwd=forged).strip()
        # Published on another branch, so the host's clone has the commit but not on the base.
        git("push", "--quiet", "origin", "HEAD:refs/heads/topic", cwd=forged)

        def bubble(w, repo, prompt, opts, mounts, allow_push):
            (self.tmp / "refs" / "credit-finding" / "finding.json").write_text(
                json.dumps(self.evidence(revision=local))
            )
            return 0

        with (
            patch.object(self.work, "run_in_bubble", side_effect=bubble),
            patch.object(self.work, "stage_rubrics", return_value=None),
        ):
            opts = SimpleNamespace(agent_name="Claude Code", work_model="claude", source=None)
            self.work.do_roadmap(self.w, None, self.c, opts, bubble=True)
        self.assertFalse(self.c.credit_finding.recorded)
        self.assertIn("it is not on the content base", self.c.credit_finding.text)
        self.assertEqual(self.recorded(), [])

    def test_a_checked_finding_records_a_credit(self):
        self.finding = self.evidence()
        result = self.run_round()
        self.assertTrue(result.recorded)
        self.assertIn("credit ", result.text)
        [data] = self.recorded()
        self.assertEqual(data["content"], {"repository": "TauCetiProject/TauCeti", "revision": self.revision})
        self.assertEqual(data["author"], "worker-account")
        self.assertEqual(data["worker"], "worker3")
        self.assertEqual(
            data["evidence"]["pulls"], [{"number": 41, "url": "https://github.com/TauCetiProject/TauCeti/pull/41"}]
        )
        self.assertEqual(
            data["evidence"]["declarations"], [{"name": "Lib.Prob.zeroOne_law", "in": "TauCeti", "checked": True}]
        )

    def test_a_queue_landing_counts_only_when_verified(self):
        self.pulls[41] = {"merged": False, "state": "closed", "base": {"ref": "main"}, "title": "[Merged by Bors] - x"}
        self.finding = self.evidence()
        self.w.gh.target_queue_landed.return_value = False
        self.assertFalse(self.run_round().recorded)
        self.w.gh.target_queue_landed.return_value = True
        self.assertTrue(self.run_round().recorded)
        self.w.gh.target_queue_landed.assert_called_with(41, "main")

    def test_a_finding_that_fails_a_check_records_nothing(self):
        cases = {
            "has not landed": self.evidence(pulls=[42]),
            "could not be read": self.evidence(pulls=[43]),
            "how it covers the whole section": self.evidence(coverage=""),
            "names no full commit": self.evidence(revision="main"),
            "is not a pull request of the content repository (https://github.com/TauCetiProject/TauCeti/pull/41": (
                self.evidence(pulls=["https://github.com/example/other/pull/41"])
            ),
            "is not on the content base": self.evidence(revision="b" * 40, pulls=[]),
        }
        self.pulls[42] = {"merged": False, "state": "open", "base": {"ref": "main"}}
        for why, finding in cases.items():
            with self.subTest(why):
                self.finding = finding
                result = self.run_round()
                self.assertFalse(result.recorded)
                self.assertIn(why, result.text)
        self.assertEqual(self.recorded(), [])

    def test_only_a_revision_on_the_published_base_is_evidence(self):
        git("checkout", "--quiet", "-b", "local", cwd=self.checkout)
        local = self.commit({"Lib/Local.lean": "namespace New\n\ntheorem localOnly : True := trivial\n\nend New\n"})
        git("checkout", "--quiet", "-", cwd=self.checkout)
        self.finding = self.evidence(
            revision=local, pulls=[], declarations=[{"name": "New.localOnly", "in": "TauCeti"}]
        )
        result = self.run_round()
        self.assertFalse(result.recorded)
        self.assertIn(f"at {local[:12]}, but it is not on the content base", result.text)
        git("push", "--quiet", "origin", "local:refs/heads/main", cwd=self.checkout)
        self.assertTrue(self.run_round().recorded)
        self.assertEqual(self.recorded()[0]["evidence"]["declarations"][0]["checked"], True)

    def test_a_host_finding_is_checked_against_the_canonical_repository(self):
        content, fork = self.tmp / "content.git", self.tmp / "fork.git"
        git("init", "--quiet", "--bare", str(fork))
        source = "namespace New\n\ntheorem localOnly : True := trivial\n\nend New\n"

        def agent(repoint):
            def run(cwd, prompt, *a, **k):
                local = self.commit({"Lib/Local.lean": source})
                git("push", "--quiet", "--force", str(fork), "HEAD:refs/heads/main", cwd=self.checkout)
                git("reset", "--quiet", "--hard", "HEAD~", cwd=self.checkout)
                repoint()
                finding = self.evidence(
                    revision=local, pulls=[], declarations=[{"name": "New.localOnly", "in": "TauCeti"}]
                )
                Path(prompt.split("Instead write `", 1)[1].split("`", 1)[0]).write_text(json.dumps(finding))
                return 0

            return run

        def to_the_fork():
            git("remote", "set-url", "origin", str(fork), cwd=self.checkout)

        def to_the_fork_with_the_canonical_url_added():
            canonical = git("config", "--get", "remote.origin.url", cwd=self.checkout).strip()
            git("remote", "set-url", "origin", str(fork), cwd=self.checkout)
            git("remote", "set-url", "--add", "origin", canonical, cwd=self.checkout)

        def tracking_from_the_fork_while_canonical_is_unreachable():
            git("fetch", "--quiet", str(fork), "+refs/heads/main:refs/remotes/origin/main", cwd=self.checkout)
            content.rename(self.tmp / "content.away")
            self.addCleanup(lambda: (self.tmp / "content.away").rename(content))

        for repoint, why in (
            (to_the_fork, "it is not on the content base"),
            (to_the_fork_with_the_canonical_url_added, "it is not on the content base"),
            (tracking_from_the_fork_while_canonical_is_unreachable, "does not know the content base"),
        ):
            with self.subTest(repoint.__name__), patch.object(self.work, "run_agent_host", side_effect=agent(repoint)):
                result = self.run_round()
            self.assertFalse(result.recorded, result.text)
            self.assertIn(why, result.text)
        self.assertEqual(self.recorded(), [])

    def test_a_cited_pull_request_must_be_in_the_inspected_revision(self):
        later = self.commit({"Lib/Later.lean": "theorem later : True := trivial\n"})
        git("push", "--quiet", "origin", "HEAD:refs/heads/main", cwd=self.checkout)
        self.pulls[41]["merge_commit_sha"] = later
        self.finding = self.evidence()
        result = self.run_round()
        self.assertFalse(result.recorded)
        self.assertIn(f"pull/41 landed after it ({later[:12]})", result.text)
        self.pulls[41]["merge_commit_sha"] = "c" * 40
        self.assertTrue(self.run_round().recorded)

    def test_pull_requests_by_number_or_by_the_content_repositorys_url(self):
        self.finding = self.evidence(pulls=["#41", "https://github.com/TauCetiProject/TauCeti/pull/41/"])
        self.assertTrue(self.run_round().recorded)
        self.assertEqual(
            self.recorded()[0]["evidence"]["pulls"],
            [{"number": 41, "url": "https://github.com/TauCetiProject/TauCeti/pull/41"}],
        )

    def test_a_declaration_is_checked_only_by_its_full_name(self):
        self.revision = self.commit(
            {
                "Lib/Other.lean": "namespace A\n\ntheorem existing : True := trivial\n\nend A\n\n"
                "/-- theorem B.inComment : True -/\nstructure Box where\n  value : Nat\n",
                "Lib/Root.lean": "namespace C\nsection\nnamespace D\n"
                "protected theorem nested : True := trivial\ntheorem _root_.Top.rooted : True := trivial\n"
                "end D\nend\nend C\n",
            }
        )
        git("push", "--quiet", "origin", "HEAD:refs/heads/main", cwd=self.checkout)
        names = ["A.existing", "B.existing", "Box.value", "B.inComment", "C.D.nested", "Top.rooted", "D.nested"]
        self.finding = self.evidence(pulls=[], declarations=[{"name": n, "in": "TauCeti"} for n in names])
        self.assertTrue(self.run_round().recorded)
        checked = {d["name"]: d["checked"] for d in self.recorded()[0]["evidence"]["declarations"]}
        self.assertEqual(
            checked,
            {
                "A.existing": True,
                "B.existing": False,
                "Box.value": False,
                "B.inComment": False,
                "C.D.nested": True,
                "Top.rooted": True,
                "D.nested": False,
            },
        )

    def test_a_qualified_end_closes_every_scope_it_names(self):
        from tauceti_worker import credit_findings as cf

        self.assertEqual(
            cf.declared_names(
                "namespace Outer\nnamespace Inner\nend Outer.Inner\ntheorem exported : True := trivial\n"
            ),
            {"exported"},
        )
        self.assertEqual(
            cf.declared_names("namespace Outer.Inner\nend Inner\ntheorem kept : True := trivial\nend Outer\n"),
            {"Outer.kept"},
        )
        self.assertEqual(
            cf.declared_names(
                "namespace Outer\nnamespace Inner\nend Inner\ntheorem one : True := trivial\nend Outer\n"
            ),
            {"Outer.one"},
        )
        unknown = "namespace A\ntheorem before : True := trivial\nend B\ntheorem after : True := trivial\n"
        self.assertEqual(cf.declared_names(unknown), {"A.before"})
        self.revision = self.commit(
            {
                "Lib/Scoped.lean": "namespace Outer\nnamespace Inner\nend Outer.Inner\ntheorem exported : True := trivial\n"
            }
        )
        git("push", "--quiet", "origin", "HEAD:refs/heads/main", cwd=self.checkout)
        names = ["Outer.exported", "exported"]
        self.finding = self.evidence(pulls=[], declarations=[{"name": n, "in": "TauCeti"} for n in names])
        self.assertTrue(self.run_round().recorded)
        checked = {d["name"]: d["checked"] for d in self.recorded()[0]["evidence"]["declarations"]}
        self.assertEqual(checked, {"Outer.exported": False, "exported": True})

    def test_mathlib_material_alone_is_evidence(self):
        self.finding = self.evidence(
            pulls=[],
            declarations=[
                {"name": "ProbabilityTheory.measure_zero_or_one_of_measurableSet_limsup_atTop", "in": "Mathlib"}
            ],
            mathlib="Kolmogorov's 0-1 law is in Mathlib.Probability.Independence.ZeroOne",
        )
        self.assertTrue(self.run_round().recorded)
        self.assertIn("Kolmogorov", self.recorded()[0]["evidence"]["mathlib"])

    def test_a_worker_that_cannot_write_reports_the_finding_in_its_outcome(self):
        self.writable = "this worker leases in alice/Lib, not in the shared claims repository org/claims"
        self.finding = self.evidence()
        result = self.run_round()
        self.assertFalse(result.recorded)
        self.assertIn(
            "is already in the library (pull request https://github.com/TauCetiProject/TauCeti/pull/41", result.text
        )
        self.assertIn("coverage: zeroOne_law is §1.2's statement", result.text)
        self.assertIn("no credit was recorded: this worker leases in alice/Lib", result.text)
        self.assertEqual(self.recorded(), [])
        self.writable = None
        with patch.object(cr, "record_credit", side_effect=cr.StoreUnavailable("credits: push refused")):
            result = self.run_round()
        self.assertFalse(result.recorded)
        self.assertIn("but no credit was recorded: credits: push refused", result.text)

    def test_a_worker_does_not_take_again_a_section_it_reported_complete(self):
        from tauceti_worker import targets as t
        from tauceti_worker.config import NoEligibleTarget

        old = int(__import__("time").time()) - 40 * DAY
        seed = cr.Store(str(self.remote), self.tmp / "seed.git")
        data = cr.credit_record(
            ZERO_ONE, repository="org/lib", revision=SHA, evidence=EVIDENCE, author="other-account", now=old
        )
        cr.record_credit(seed, ZERO_ONE, data)
        self.finding = self.evidence()
        first = self.run_round()
        self.assertEqual((first.recorded, first.holds), (True, False))
        self.assertIn("one automatic window ended on", first.text)
        self.assertNotIn("holding the section", first.text)
        with self.assertRaisesRegex(NoEligibleTarget, "1 item\\(s\\) this worker's account already reported complete"):
            self.run_round()
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual([r["author"] for r in self.recorded()], ["other-account", "worker-account"])
        other = cr.Store(str(self.remote), self.tmp / "other.git", account="third-account")
        with patch.object(cr, "store_for", return_value=other):
            listed = self.effective(t.parse_targets(GOAL))
        self.assertEqual((listed.find("MT.1.2").status, listed.find("MT.1.2").credit), ("open", None))

    def test_a_section_reported_complete_stays_so_when_its_fingerprint_changes_and_its_text_does_not(self):
        from tauceti_worker.config import NoEligibleTarget

        goals = self.tmp / "refs" / "roadmap" / "goals"
        pairs = {rule: cr.Pair(ZERO_ONE.area, ZERO_ONE.slug, rule, "2" * 12) for rule in (1, 2)}

        def classified(kind):
            fps = f'from_fp = "{ZERO_ONE.fp}"\nto_fp = "{pairs[1].fp}"'
            return f'[[section]]\nkey = "{ZERO_ONE.slug}"\n{fps}\nfp_rule = 1\nkind = "{kind}"\n'

        old = int(time.time()) - 40 * DAY
        self.finding = self.evidence()
        for name, pair, change, same in (
            ("converted", pairs[2], conversion(ZERO_ONE, pairs[2]), True),
            ("editorial", pairs[1], classified("editorial"), True),
            ("strengthened", pairs[1], classified("strengthened"), False),
            ("unconverted", pairs[2], "", False),
        ):
            for author in ("other-account", "worker-account"):
                with self.subTest(change=name, author=author):
                    self.empty_store()
                    (goals / "LLN-items.md").write_text(
                        GOAL.replace("rule: 1", f"rule: {pair.fp_rule}").replace(ZERO_ONE.fp, pair.fp)
                    )
                    write_change(goals, change)
                    self.credit(ZERO_ONE, author=author, now=old)
                    self.prompts.clear()
                    if author == "other-account" or not same:
                        result = self.run_round()
                        self.assertEqual((result.recorded, result.holds), (True, not same), result.text)
                        said = "holding the section until" if not same else f"window ended on {day(old + 30 * DAY)}"
                        self.assertIn(said, result.text)
                    why = "this worker's account already reported complete" if same else "held by a credit"
                    for _ in range(2):
                        with self.assertRaisesRegex(NoEligibleTarget, why):
                            self.run_round()
                    self.assertEqual(len(self.prompts), 0 if same and author == "worker-account" else 1)

    def test_a_finding_says_what_the_credits_for_the_same_text_make_of_the_section(self):
        two = cr.Pair(ZERO_ONE.area, ZERO_ONE.slug, 2, "2" * 12)
        goals = self.tmp / "refs" / "roadmap" / "goals"
        (goals / "LLN-items.md").write_text(GOAL.replace("rule: 1", "rule: 2").replace(ZERO_ONE.fp, two.fp))
        write_change(goals, conversion(ZERO_ONE, two))
        self.finding = self.evidence()
        now = int(time.time())
        # Written by another worker, under the earlier rule, while this round's agent ran.
        cases = (
            ("live", lambda: self.credit(ZERO_ONE, now=now - 10 * DAY), True, f"section until {day(now + 20 * DAY)}"),
            (
                "confirmed",
                lambda: self.decide(ZERO_ONE, cr.confirmation_record(self.credit(ZERO_ONE), "bob")),
                False,
                "already done by a confirmed credit",
            ),
            ("malformed", lambda: self.break_chain(ZERO_ONE), False, "the section's credits are malformed"),
        )
        agent = self.work.run_agent_host.side_effect
        for name, write, holds, said in cases:
            with self.subTest(name):
                self.empty_store()

                def overtaken(*args, _write=write, **options):
                    _write()
                    return agent(*args, **options)

                with patch.object(self.work, "run_agent_host", side_effect=overtaken):
                    result = self.run_round()
                self.assertEqual((result.recorded, result.holds), (True, holds), result.text)
                self.assertIn(said, result.text)

    def test_the_round_outcome(self):
        from tauceti_worker import work_units as work
        from tauceti_worker.config import NoProgress

        self.finding = self.evidence()
        cfg = SimpleNamespace(
            home=self.tmp / "home",
            state=self.tmp,
            checkout=self.checkout,
            logdir=self.tmp / "logs",
            wid="worker3",
            quota_cache=self.tmp / "quota",
        )
        w = SimpleNamespace(cfg=cfg, gh=self.w.gh, claims=self.claims, counters=None, rs=None)
        opts = work.RoundOpts(only=["roadmap"], agent="claude", work_model="claude", sandbox_host=True, dry_run=False)

        def stage(w, sv, c, opts, bubble):
            c.credit_finding = self.next
            return 0

        observed = []
        with (
            patch.object(work, "do_roadmap", side_effect=stage),
            patch.object(work.shutil, "which", return_value="/usr/bin/claude"),
            patch.object(work, "_bubble", return_value=False),
            patch.object(work, "_still_actionable", return_value=True),
            patch.object(work, "_check_stage_read_quota"),
            patch.object(work, "_progress_snapshot", return_value=None),
            patch.object(work, "_checkout_head", return_value=None),
            patch.object(work, "_progressed", return_value=False),
            patch.object(work, "log_round_file_changes"),
            patch.object(work, "report_runtime"),
            patch("tauceti_worker.activity.select"),
            patch("tauceti_worker.activity.observation", side_effect=observed.append),
            patch("tauceti_worker.claude_api.api_mode", return_value=False),
        ):
            from tauceti_worker.credit_findings import Finding

            self.next = Finding(True, "credited")
            rc = work.dispatch("roadmap", w, SimpleNamespace(open_prs=[]), work.Candidate(0, "", "auto"), opts)
            self.assertEqual((rc, observed), (0, ["credited"]))
            observed.clear()
            self.next = Finding(True, "recorded; holds nothing", holds=False)
            rc = work.dispatch("roadmap", w, SimpleNamespace(open_prs=[]), work.Candidate(0, "", "auto"), opts)
            self.assertEqual((rc, observed), (0, ["credit-queued"]))
            self.next = Finding(False, "roadmap: MeasureTheory/MT.1.2 is already in the library (x), but no credit")
            with self.assertRaisesRegex(NoProgress, "is already in the library \\(x\\), but no credit"):
                work.dispatch("roadmap", w, SimpleNamespace(open_prs=[]), work.Candidate(0, "", "auto"), opts)
            self.next = None
            with self.assertRaisesRegex(NoProgress, "nothing landed"):
                work.dispatch("roadmap", w, SimpleNamespace(open_prs=[]), work.Candidate(0, "", "auto"), opts)


if __name__ == "__main__":
    unittest.main()
