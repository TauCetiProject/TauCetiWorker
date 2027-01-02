#!/usr/bin/env python3
"""Audit rounds over local git repositories, a fake forge, a fake model and a fake audit command
(TAUCETI_AUDIT_TOOL): no network, no model CLI. Needs tauceti_tools.section_state for the queue."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from tauceti_worker import (
    agents,  # noqa: E402
    worker_sources,  # noqa: E402
)
from tauceti_worker import audit_queue as aq  # noqa: E402
from tauceti_worker import audit_round as ar  # noqa: E402
from tauceti_worker import credits as cr  # noqa: E402
from tauceti_worker import work_units as wu  # noqa: E402
from tauceti_worker.config import Die, NoProgress  # noqa: E402
from tauceti_worker.constants import AUDIT_ATTEMPT_KEY, AUDIT_ERROR_KEY, CLAIM_TTL_S, TAUCETI  # noqa: E402
from tauceti_worker.github import GitHub, GitHubError  # noqa: E402

try:
    from tauceti_tools import section_state  # noqa: F401
except ImportError:
    section_state = None
NEEDS_STATE = unittest.skipIf(section_state is None, "tauceti_tools.section_state is not importable")

FP, OLD = "aaaaaaaaaaaa", "bbbbbbbbbbbb"
REVISION = "1234567" + "0" * 33
GOAL = f"""<!-- tauceti-targets:v1 -->
<!-- fingerprint-rule: 1 -->
# Goal

## Alg
- [ ] `Alg.1.1` — first (fp: {FP}; needs: none)
- [ ] `Alg.1.2` — second (fp: {FP}; needs: none)
- [ ] `Alg.1.3` — third (fp: {FP}; needs: none)
""" + "".join(f"- [ ] `Alg.2.{n}` — more (fp: {FP}; needs: none)\n" for n in range(1, 11))
GIT = ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid"]

MATERIAL = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["AUDIT_LOG"], "a") as log:
    log.write(json.dumps({"argv": sys.argv, "cwd": os.getcwd()}) + "\\n")
print(json.dumps({"schema": "tauceti-section-material/v1", "key": sys.argv[2]}))
"""

# The audit command's boundary: each stage logs its argv and writes what the real one writes.
TOOL = """
import hashlib, json, os, sys
argv = sys.argv[1:]
with open(os.environ["AUDIT_LOG"], "a") as log:
    log.write(json.dumps({"argv": sys.argv}) + "\\n")
stage = argv[1]
def arg(name):
    return argv[argv.index(name) + 1]
if stage == "statements":
    mode = os.environ.get("FAKE_STATEMENTS", "ok")
    if mode == "ok":
        print("source_commit: " + "5" * 40)
        print("statements_sha256: " + "0" * 64)
        print("path: " + os.environ["FAKE_STATEMENTS_PATH"])
    elif mode == "redeploying":
        sys.exit(76)
    else:
        sys.stderr.write("audit statements: the export is unreadable\\n")
        sys.exit(1)
elif stage == "plan":
    refuse = os.environ.get("FAKE_PLAN_REFUSE")
    if refuse:
        sys.stderr.write("audit plan: " + refuse + "\\n")
        sys.exit(1)
    entry = json.load(open(arg("--queue")))["entries"][0]
    json.dump({"revision": os.environ["FAKE_REVISION"], "section": {"id": entry["key"]},
               "evidence": entry["evidence"]},
              open(arg("--out"), "w"))
elif stage == "facts":
    json.dump({}, open(arg("--out"), "w"))
elif stage == "prompt":
    print("PROMPT for the section")
elif stage == "check":
    if "BAD" in open(arg("--answer")).read():
        print("FAIL: the verdict is not one of the four")
        sys.exit(1)
    print("ok: confirms")
elif stage == "apply":
    plan = json.load(open(arg("--plan")))
    key = plan["section"]["id"]
    area = key.split(".")[0]
    record = {"id": hashlib.sha256(key.encode()).hexdigest(), "section": {"focus": area, "id": key}, "fp": "aaaaaaaaaaaa",
              "fp_rule": 1, "revision": plan["revision"], "evidence": plan["evidence"],
              "verdict": os.environ.get("FAKE_VERDICT", "confirms"),
              "auditor": arg("--auditor"), "at": os.environ["FAKE_AT"]}
    path = os.path.join(arg("--roadmap-dir"), "TauCetiRoadmap", area, "ASSESSMENTS.md")
    with open(path, "a") as f:
        f.write("\\n<!--tauceti-assessment:v1 " + json.dumps(record, sort_keys=True, separators=(",", ":"))
                + "-->\\n## x\\n\\nreason\\n")
    print("record ffffffffffff: confirms, independent true")
    print("branch: assess/" + plan["revision"][:7] + "/" + area)
    print("path: TauCetiRoadmap/" + area + "/ASSESSMENTS.md")
"""


def marker_body(key, fp=FP):
    data = json.dumps({"focus": key.split(".")[0], "id": key, "fp": fp, "fp_rule": 1}, separators=(",", ":"))
    return f"Work.\n\n<!--tauceti-target:v1 {data}-->\n"


def write_statements(path, commit):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"schema": aq.STATEMENTS_SCHEMA, "source_commit": commit, "declarations": {}}
    path.write_bytes(gzip.compress(json.dumps(data).encode()))
    return path


def git(*args, cwd=None):
    return subprocess.run([*GIT, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class Counters(dict):
    def read(self, key):
        return self.get(key, 0)

    def write(self, key, value):
        self[key] = value

    def incr(self, key):
        self[key] = self.get(key, 0) + 1
        return self[key]


class Source:
    """The round's forge source: listings, landing proof and pull request projections."""

    repo = TAUCETI

    def __init__(self, open_rows=(), merged_rows=(), views=None):
        self.open_rows, self.merged_rows, self.views, self.viewed = list(open_rows), list(merged_rows), views or {}, []

    def open_prs(self):
        return list(self.open_rows)

    def merged_prs(self, search, *, limit):
        return list(self.merged_rows)

    def target_queue_landed(self, number, branch):
        return False

    def pr_view(self, number, fields):
        self.viewed.append((number, tuple(fields)))
        row = self.views.get(number)
        return {f: row[f] for f in fields if f in row} if row else None


class History(Source):
    """A source whose closed pull requests, `history` in order of last update, are read two a page; the
    cursor is the place (`positions`, by default the number) of the last row read."""

    def __init__(self, history, **kwargs):
        super().__init__(**{"views": history, **kwargs})
        self.history, self.positions, self.turned, self.broken = history, {}, [], set()

    def closed_prs_after(self, cursor, *, before):
        self.turned.append(cursor)
        if cursor in self.broken:
            raise GitHubError("HTTP 502")
        place = {n: self.positions.get(n, n) for n in self.history}
        left = sorted((n for n in place if place[n] > int(cursor or 0)), key=place.get)
        page = left[:2]
        return [self.history[n] for n in page], str(place[page[-1]]) if page else cursor, len(left) > 2


class Repeating(Source):
    """A source whose closed pull requests, `history` with the time each was updated in `at`, are read by
    time. The cursor includes the last time read, as Forgejo's `since` does, or with `settled` false
    stays where it was, as while the rows are too recent to pass: either way rows come up again."""

    settled = True

    def __init__(self, history, at, **kwargs):
        super().__init__(**{"views": history, **kwargs})
        self.history, self.at, self.proven = history, at, {}

    def closed_prs_after(self, cursor, *, before):
        page = sorted((n for n in self.history if self.at[n] >= (cursor or "")), key=lambda n: (self.at[n], n))
        rows = [{**self.history[n], "updatedAt": self.at[n]} for n in page]
        return rows, self.at[page[-1]] if page and self.settled else cursor, False

    def target_queue_landing(self, number, branch):
        return self.proven.get(number)


class NativeSource(Source):
    """A source on another forge: its pull requests are not the GitHub content repository's."""

    repository = SimpleNamespace(url="https://forge.invalid/org/lib", key="forgejo:https://forge.invalid/org/lib")


class ForgejoQueueSource(Source):
    """A source on the Forgejo queue, which lands on the content repository's mainline."""

    repository = SimpleNamespace(
        url="https://git.taucetiproject.org/TauCetiProject/TauCeti",
        key="forgejo:https://git.taucetiproject.org/taucetiproject/tauceti",
    )


def pull(number, author="other", created=None, commit="c" * 40):
    """An open assessment pull request as `open_assessments` gives it."""
    return {"number": number, "author": author, "created": created, "commit": commit}


class Roadmap:
    """The roadmap repository: who publishes, its open assessment pull requests, and publication."""

    def __init__(self, url, open_areas=None):
        self.clone_url, self.open_areas, self.published = url, dict(open_areas or {}), []
        self.on_listing = lambda: None
        self.contended, self.leases, self.fail, self.pulls = "", set(), "", {}

    def login(self):
        return "auditor"

    def open_assessments(self):
        listed = dict(self.open_areas)
        self.on_listing()
        return listed

    def find_published(self, branch, commit):
        return self.pulls.get((branch, commit))

    def publish(self, clone, branch, title, body, login):
        if self.fail:
            raise Die(self.fail)
        if self.contended:
            raise ar.Contended(self.contended)
        self.leases = set(Claim.live)
        head = git("rev-parse", "--abbrev-ref", "HEAD", cwd=clone)
        changed = git("show", "--name-only", "--format=", "HEAD", cwd=clone)
        self.published.append({"branch": branch, "head": head, "changed": changed, "title": title, "body": body})
        return "https://forge.invalid/roadmap/pull/1"


class ListingRoadmap(Roadmap):
    """A roadmap repository whose published assessments are open pull requests from then on."""

    def publish(self, clone, branch, title, body, login):
        url = super().publish(clone, branch, title, body, login)
        commit = git("rev-parse", "HEAD", cwd=clone)
        self.open_areas[branch.rpartition("/")[2]] = [pull(len(self.published), login, time.time(), commit)]
        return url


class Claim:
    """A claim on one namespace: `live` maps each lease to its owner, another worker holds `busy`, and
    no lease under the prefix `lapse` can be renewed."""

    busy: set = set()
    live: dict = {}
    lapse = ""

    def __init__(self, owner=None):
        self.env, self.held, self.lapsed = {"TAUCETI_WORKER_ID": owner or uuid.uuid4().hex}, [], False

    def acquire(self, key, ttl=None):
        me = self.env["TAUCETI_WORKER_ID"]
        if key in Claim.busy or Claim.live.setdefault(key, me) != me:
            return 1
        if key not in self.held:
            self.held.append(key)
        return 0

    def renew(self):
        return not (Claim.lapse and any(key.startswith(Claim.lapse) for key in self.held))

    def kept(self):
        return self.renew() and not self.lapsed

    def release(self):
        for key in self.held:
            Claim.live.pop(key, None)
        self.held = []

    def _run(self, *args, **_):
        lines = [
            f"{key}\t{json.dumps({'owner': owner, 'expires_at': int(time.time()) + 60})}\n"
            for key, owner in Claim.live.items()
            if key.startswith(args[2] + "/")
        ]
        return subprocess.CompletedProcess(args, 0, "".join(lines), "")


REAL_CLAIM = ar._claim


class Model:
    """The auditing agent: writes the answers given, one per run, to the file the prompt names."""

    def __init__(self, answers):
        self.answers, self.prompts = list(answers), []

    def __call__(self, cwd, prompt, profile, logdir, **_):
        self.prompts.append(prompt)
        path = re.search(r"to the file `([^`]+)`", prompt).group(1)
        self.assert_inside = Path(path).parent == Path(cwd)
        Path(path).write_text(self.answers.pop(0))
        return 0


@NEEDS_STATE
class Round(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="audit-round-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.log = self.tmp / "calls.jsonl"
        # The roadmap repository: a goal, one roadmap and the material script.
        source = self.tmp / "roadmap-src"
        (source / "goals").mkdir(parents=True)
        (source / "goals" / "G-items.md").write_text(GOAL)
        (source / "TauCetiRoadmap" / "Alg").mkdir(parents=True)
        (source / "TauCetiRoadmap" / "Alg" / "README.md").write_text("# Alg\n")
        (source / ".github" / "scripts").mkdir(parents=True)
        (source / ".github" / "scripts" / "gen_goals.py").write_text(MATERIAL)
        git("init", "-q", "-b", "main", str(source))
        git("add", "-A", cwd=source)
        git("commit", "-q", "-m", "roadmap", cwd=source)
        self.remote = self.tmp / "roadmap.git"
        git("clone", "-q", "--bare", str(source), str(self.remote))
        # The content checkout, whose first-parent history places library revisions.
        self.content = self.tmp / "content"
        git("init", "-q", "-b", "main", str(self.content))
        git("commit", "-q", "--allow-empty", "-m", "library", cwd=self.content)
        # The claims repository: a live credit for Alg.1.2 by another account.
        claims = self.tmp / "claims.git"
        git("init", "-q", "--bare", str(claims))
        self.store = cr.Store(str(claims), self.tmp / "state" / "credits" / "github.git")
        pair = cr.Pair("Alg", "Alg.1.2", 1, FP)
        data = cr.credit_record(
            pair,
            repository="org/lib",
            revision=REVISION,
            evidence={"declarations": [{"name": "Lib.thm", "in": "TauCeti"}], "coverage": "Lib.thm is it."},
            author="writer",
        )
        self.credit = cr.record_credit(self.store, pair, data)
        self.credit_data = data
        fetched = write_statements(self.tmp / "docs" / "statements.json.gz", "5" * 40)
        tool = self.tmp / "fake-tool.py"
        tool.write_text(TOOL)
        self.tool = f"{sys.executable} {tool}"
        environment = patch.dict(
            os.environ,
            {
                "TAUCETI_AUDITS": "1",
                "TAUCETI_AUDITS_PER_DAY": "5",
                "TAUCETI_AUDIT_GOALS": "G",
                "TAUCETI_AUDIT_TOOL": self.tool,
                "AUDIT_LOG": str(self.log),
                "FAKE_REVISION": REVISION,
                "FAKE_STATEMENTS_PATH": str(fetched),
                "FAKE_AT": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("FAKE_PLAN_REFUSE", None)
        os.environ.pop("FAKE_STATEMENTS", None)
        os.environ.pop("FAKE_VERDICT", None)
        os.environ.pop("TAUCETI_CREDIT_FORGE", None)

        def fetch(repo, directory):
            shutil.rmtree(directory, ignore_errors=True)
            return subprocess.run(["git", "clone", "-q", str(self.remote), str(directory)]).returncode == 0

        for target, value in (
            (agents, {"fetch_ref": fetch, "prepare_checkout": lambda cfg, **_: True}),
            (cr, {"store_for": lambda state, source=None: self.store}),
            (worker_sources, {"current": lambda: None}),
            (ar, {"_claim": Claim}),
        ):
            for name, replacement in value.items():
                patcher = patch.object(target, name, replacement)
                patcher.start()
                self.addCleanup(patcher.stop)
        Claim.busy, Claim.live, Claim.lapse = set(), {}, ""
        self.source = Source(
            merged_rows=[
                {"number": 10, "state": "MERGED", "baseRefName": "main", "body": marker_body("Alg.1.1")},
                {"number": 11, "state": "MERGED", "baseRefName": "main", "body": "no marker"},
            ],
            views={
                10: {
                    "mergedAt": "2026-12-01T00:00:00Z",
                    "mergeCommit": {"oid": "9" * 40},
                    "author": {"login": "writer"},
                    "title": "Alg 1.1",
                    "body": marker_body("Alg.1.1"),
                }
            },
        )
        self.counters = Counters()
        cfg = SimpleNamespace(
            state=self.tmp / "state", logdir=self.tmp / "logs", checkout=self.content, wid="w1", home=self.tmp
        )
        self.worker = SimpleNamespace(cfg=cfg, counters=self.counters, gh=self.source)
        self.roadmap = Roadmap(str(self.remote))

    def run_round(self, answers):
        model = Model(answers)
        with patch.object(agents, "run_agent_host", model):
            try:
                rc = ar.do_audit(
                    self.worker, None, None, SimpleNamespace(work_model="claude"), False, roadmap=self.roadmap
                )
            finally:
                self.calls = (
                    [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
                )
                self.log.unlink(missing_ok=True)
        return rc, model

    def stages(self):
        return [call["argv"][2] if call["argv"][1] == "audit" else "material" for call in self.calls]

    def test_a_round_audits_the_first_entry_and_opens_its_pull_request(self):
        rc, model = self.run_round(["GOOD answer"])
        self.assertEqual(rc, 0)
        self.assertEqual(self.stages(), ["statements", "material", "plan", "facts", "prompt", "check", "apply"])
        statements, material, plan, facts, prompt, check, apply = self.calls
        clone = ar.clone_dir(self.worker.cfg)
        self.assertEqual(material["argv"], [".github/scripts/gen_goals.py", "--material", "Alg.1.2"])
        self.assertEqual(Path(material["cwd"]).resolve(), clone.resolve())
        self.assertEqual(
            ar.material_argv("Alg.1.2"), [sys.executable, ".github/scripts/gen_goals.py", "--material", "Alg.1.2"]
        )
        work = Path(plan["argv"][plan["argv"].index("--queue") + 1]).parent
        tool = self.tool.split()
        code = str(self.content)
        self.assertEqual(statements["argv"], [*tool[1:], "audit", "statements"])
        self.assertEqual(ar.tool_argv(Path("/state"), "statements"), [*tool, "audit", "statements"])
        self.assertEqual(
            plan["argv"],
            [
                *tool[1:],
                "audit",
                "plan",
                "--queue",
                str(work / "queue.json"),
                "--key",
                "Alg.1.2",
                "--material",
                str(work / "material.json"),
                "--evidence-file",
                str(work / "evidence.json"),
                "--code-dir",
                code,
                "--ref",
                "origin/main",
                "--out",
                str(work / "plan.json"),
            ],
        )
        self.assertEqual(
            facts["argv"],
            [
                *tool[1:],
                "audit",
                "facts",
                "--plan",
                str(work / "plan.json"),
                "--code-dir",
                code,
                "--out",
                str(work / "facts.json"),
            ],
        )
        self.assertEqual(
            prompt["argv"],
            [*tool[1:], "audit", "prompt", "--plan", str(work / "plan.json"), "--facts", str(work / "facts.json")],
        )
        answer = check["argv"][check["argv"].index("--answer") + 1]
        self.assertEqual(Path(answer).name, ar.ANSWER)
        self.assertEqual(
            check["argv"],
            [
                *tool[1:],
                "audit",
                "check",
                "--plan",
                str(work / "plan.json"),
                "--facts",
                str(work / "facts.json"),
                "--answer",
                answer,
            ],
        )
        self.assertEqual(
            apply["argv"],
            [
                *tool[1:],
                "audit",
                "apply",
                "--plan",
                str(work / "plan.json"),
                "--facts",
                str(work / "facts.json"),
                "--answer",
                answer,
                "--roadmap-dir",
                str(clone),
                "--auditor",
                "auditor",
            ],
        )
        # The entry alone, and each credit with its record.
        queue = json.loads((work / "queue.json").read_text())
        self.assertEqual([e["key"] for e in queue["entries"]], ["Alg.1.2"])
        self.assertEqual(queue["entries"][0]["reason"], "unconfirmed-credit")
        self.assertEqual(
            json.loads((work / "evidence.json").read_text()),
            {
                "schema": "tauceti-audit-evidence/v1",
                "evidence": [{"kind": "credit", "ref": self.credit, "record": self.credit_data}],
                "context": [],
            },
        )
        # The model is given the command's prompt and where to write, inside its own directory.
        (only,) = model.prompts
        self.assertTrue(only.startswith("PROMPT for the section\n"))
        self.assertIn(f"to the file `{answer}`", only)
        self.assertTrue(model.assert_inside)
        (published,) = self.roadmap.published
        self.assertEqual(
            {k: published[k] for k in ("branch", "head", "changed", "title")},
            {
                "branch": "assess/1234567/Alg",
                "head": "assess/1234567/Alg",
                "changed": "TauCetiRoadmap/Alg/ASSESSMENTS.md",
                "title": "Assess Alg.1.2 at 1234567",
            },
        )
        self.assertIn("unconfirmed-credit", published["body"])
        self.assertIn("record ffffffffffff: confirms, independent true", published["body"])
        # The record on the local branch counts toward the day's audits; the counters are settled.
        self.assertEqual(aq.audits_used(ar.records(clone), "auditor", time.time()), 1)
        self.assertEqual(self.counters[AUDIT_ERROR_KEY], 0)
        self.assertGreater(self.counters[AUDIT_ATTEMPT_KEY], 0)
        # Landing facts were read for the marker of a queued section only.
        self.assertEqual(self.source.viewed, [(10, ("mergedAt", "mergeCommit"))])

    def test_a_refused_answer_is_retried_once_with_the_refusal(self):
        rc, model = self.run_round(["BAD answer", "GOOD answer"])
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.stages(), ["statements", "material", "plan", "facts", "prompt", "check", "check", "apply"]
        )
        first, second = model.prompts
        self.assertNotIn("previous answer was refused", first)
        self.assertIn("-----BEGIN REFUSAL-----\nthe verdict is not one of the four\n-----END REFUSAL-----", second)

    def test_a_second_refusal_gives_the_entry_up_and_the_next_round_takes_the_next_entry(self):
        with self.assertRaisesRegex(NoProgress, "gave up on Alg.1.2 for 24 h: the answer was refused twice"):
            self.run_round(["BAD", "BAD again"])
        self.assertEqual(self.stages(), ["statements", "material", "plan", "facts", "prompt", "check", "check"])
        clone = ar.clone_dir(self.worker.cfg)
        self.assertEqual(ar.local_branches(clone), [])
        self.assertEqual(aq.audits_used(ar.records(clone), "auditor", time.time()), 0)
        self.assertEqual(set(ar.given_up(self.worker.cfg)), {"Alg.1.2"})
        self.assertFalse(self.counters.get(AUDIT_ERROR_KEY))
        # The given-up entry does not hold back the queue.
        with patch.object(ar, "log") as log:
            rc, _ = self.run_round(["GOOD"])
        self.assertEqual(rc, 0)
        lines = " ".join(str(call.args[0]) for call in log.call_args_list)
        self.assertIn("skipped 1: Alg.1.2 (given up until", lines)
        evidence = json.loads(
            (
                Path(self.calls[2]["argv"][self.calls[2]["argv"].index("--queue") + 1]).parent / "evidence.json"
            ).read_text()
        )
        self.assertEqual(
            evidence["evidence"],
            [{"kind": "marker", "ref": "10", "author": "writer", "title": "Alg 1.1", "body": marker_body("Alg.1.1")}],
        )
        self.assertEqual(self.roadmap.published[-1]["title"], "Assess Alg.1.1 at 1234567")

    def test_an_area_another_worker_holds_or_an_open_pull_request_covers_is_passed_over(self):
        self.run_round(["GOOD"])
        # The area's lease and the account's audit slot are held through publication and released after.
        self.assertEqual(self.roadmap.leases, {"audit-area/Alg", "audit-slot/auditor/Alg"})
        self.assertEqual(Claim.live, {})
        Claim.busy = {"audit-area/Alg"}
        with patch.object(ar, "log") as log, self.assertRaisesRegex(NoProgress, "nothing to audit among 2"):
            self.run_round(["GOOD"])
        self.assertIn("Alg.1.1 (another worker is auditing Alg)", " ".join(str(c.args[0]) for c in log.call_args_list))
        Claim.busy = set()
        self.roadmap.open_areas = {"Alg": [pull(7)]}
        Claim.busy = set()
        with self.assertRaisesRegex(NoProgress, "nothing to audit among 2"):
            self.run_round([])
        self.assertEqual(self.stages(), ["statements"])

    def test_entries_that_cannot_be_audited_do_not_starve_the_queue(self):
        # Ten malformed chains without citable evidence rank first, ahead of the live credit and
        # the landed marker; the candidate limit is ten.
        ledger = self.store.read()
        for n in range(1, 11):
            oid = f"{n:040x}"
            ledger[cr.Pair("Alg", f"Alg.2.{n}", 1, FP)] = cr.Chain(oid, (cr.Record(oid, {"unreadable": "x"}),))
        store = SimpleNamespace(read=lambda: dict(ledger))
        with patch.object(cr, "store_for", lambda state, source=None: store), patch.object(ar, "log") as log:
            rc, _ = self.run_round(["GOOD"])
        self.assertEqual(rc, 0)
        self.assertEqual(self.roadmap.published[-1]["title"], "Assess Alg.1.2 at 1234567")
        lines = [str(c.args[0]) for c in log.call_args_list]
        self.assertTrue(any(line.startswith("audit: 12 section(s) due, 2 auditable now") for line in lines), lines)
        (skips,) = [line for line in lines if line.startswith("audit: skipped")]
        self.assertTrue(skips.startswith("audit: skipped 10: Alg.2.1 (only unreadable credit chains (1)"), skips)
        self.assertTrue(skips.endswith("; and 5 more"), skips)

    def test_a_lost_publication_spends_nothing_and_gives_nothing_up(self):
        for lost in ("audit-area/", "audit-slot/", "publisher"):
            Claim.lapse = "" if lost == "publisher" else lost
            self.roadmap.contended = "assess/1234567/Alg was written by another publisher" if not Claim.lapse else ""
            with self.assertRaisesRegex(NoProgress, "Alg.1.2 was not published"):
                self.run_round(["GOOD"])
            clone = ar.clone_dir(self.worker.cfg)
            self.assertEqual(ar.local_branches(clone), [], lost)
            self.assertEqual(aq.audits_used(ar.records(clone), "auditor", time.time()), 0, lost)
            self.assertEqual(ar.given_up(self.worker.cfg), {}, lost)
            self.assertFalse(self.counters.get(AUDIT_ERROR_KEY), lost)
            self.assertEqual(self.roadmap.published, [], lost)
            self.assertEqual(Claim.live, {}, lost)

    def test_the_audit_commands_refusal_of_an_entry_gives_it_up_without_an_error(self):
        os.environ["FAKE_PLAN_REFUSE"] = "the queue entry is at fp 1:bbbbbbbbbbbb; rebuild it"
        with self.assertRaisesRegex(NoProgress, "plan: the queue entry is at fp"):
            self.run_round([])
        self.assertEqual(self.stages(), ["statements", "material", "plan"])
        self.assertFalse(self.counters.get(AUDIT_ERROR_KEY))

    def test_no_audits_left_ends_the_round_before_any_work(self):
        os.environ["TAUCETI_AUDITS_PER_DAY"] = "1"
        self.run_round(["GOOD"])
        self.assertEqual(len(self.roadmap.published), 1)
        with self.assertRaisesRegex(NoProgress, "no audits left today"):
            self.run_round([])
        self.assertEqual(self.calls, [])

    def test_a_failed_publication_is_finished_later_without_a_model_run(self):
        self.roadmap.fail = "audit: opening the pull request failed"
        with self.assertRaisesRegex(Die, "opening the pull request failed"):
            self.run_round(["GOOD"])
        self.assertEqual(self.counters[AUDIT_ERROR_KEY], 1)
        clone = ar.clone_dir(self.worker.cfg)
        self.assertEqual(ar.local_branches(clone), ["assess/1234567/Alg"])
        self.assertEqual(set(Claim.live), {"audit-slot/auditor/Alg"})
        # The area is leased elsewhere: the assessment waits.
        self.roadmap.fail, Claim.busy = "", {"audit-area/Alg"}
        with self.assertRaisesRegex(NoProgress, "nothing to audit"):
            self.run_round([])
        Claim.busy = set()
        rc, model = self.run_round([])
        self.assertEqual((rc, model.prompts, self.calls), (0, [], []))
        (made,) = self.roadmap.published
        self.assertEqual((made["branch"], made["head"]), ("assess/1234567/Alg", "assess/1234567/Alg"))
        self.assertEqual(made["changed"], "TauCetiRoadmap/Alg/ASSESSMENTS.md")
        self.assertEqual(self.roadmap.leases, {"audit-area/Alg", "audit-slot/auditor/Alg"})
        self.assertEqual((list(ar._pending_dir(self.worker.cfg).iterdir()), Claim.live), ([], {}))

    def test_an_unpublished_assessment_is_dropped_when_it_was_published_or_cannot_merge(self):
        clone, now = ar.clone_dir(self.worker.cfg), time.time()

        def fail():
            self.roadmap.fail = "push failed"
            with self.assertRaises(Die):
                self.run_round(["GOOD"])
            self.roadmap.fail = ""
            return ar._read_json(ar._pending_dir(self.worker.cfg) / "Alg.json")

        saved = fail()
        # Its pull request was opened after all, and may be closed by now: it is not opened again.
        self.roadmap.pulls = {(saved["branch"], saved["commit"]): "https://forge.invalid/roadmap/pull/8"}
        self.assertFalse(ar.resume(self.worker, self.roadmap, clone, "auditor", now))
        self.assertEqual((self.roadmap.published, list(ar._pending_dir(self.worker.cfg).iterdir())), ([], []))
        self.assertEqual(Claim.live, {})
        self.roadmap.pulls = {}
        for change in ("login", "age", "landed"):
            saved = fail()
            if change == "landed":
                work = self.tmp / "landing"
                git("clone", "-q", str(self.remote), str(work))
                (work / saved["path"]).write_text("another assessment\n")
                git("add", "-A", cwd=work)
                git("commit", "-q", "-m", "landed", cwd=work)
                git("push", "-q", "origin", "main", cwd=work)
                git("fetch", "-q", "origin", cwd=clone)
            login = "other" if change == "login" else "auditor"
            at = now + 2 * aq.DAY_S if change == "age" else now
            git("checkout", "-q", "-f", "main", cwd=clone)
            self.assertFalse(ar.resume(self.worker, self.roadmap, clone, login, at), change)
            self.assertEqual(self.roadmap.published, [], change)
            self.assertEqual(ar.local_branches(clone), [], change)
            self.assertEqual((list(ar._pending_dir(self.worker.cfg).iterdir()), Claim.live), ([], {}), change)

    def test_audits_of_this_accounts_other_workers_count_while_their_pull_requests_are_open(self):
        os.environ["TAUCETI_AUDITS_PER_DAY"] = "1"
        now = time.time()
        self.roadmap.open_areas = {"Num": [pull(9, "Auditor", now - 60)]}
        with self.assertRaisesRegex(NoProgress, "no audits left today"):
            self.run_round([])
        for other in (pull(9, "someone", now), pull(9, "auditor", now - 2 * aq.DAY_S)):
            self.assertEqual(ar.spent_elsewhere({"Num": [other]}, self.tmp, "auditor", now), 0)

    def test_an_open_audit_on_a_branch_named_like_a_local_one_counts_unless_it_is_that_one(self):
        self.roadmap = ListingRoadmap(str(self.remote))
        self.run_round(["GOOD"])
        clone, now = ar.clone_dir(self.worker.cfg), time.time()
        self.assertEqual(ar.local_branches(clone), ["assess/1234567/Alg"])
        self.assertEqual(ar.spent_elsewhere(self.roadmap.open_areas, clone, "auditor", now), 0)
        # Another worker's audit of the area at the same revision, opened once this one had merged.
        self.assertEqual(ar.spent_elsewhere({"Alg": [pull(2, "auditor", now)]}, clone, "auditor", now), 1)

    def second_area(self):
        """Add the roadmap Num, whose section Num.1.1 has a landed marker, to the goal."""
        work = self.tmp / "second-area"
        git("clone", "-q", str(self.remote), str(work))
        with open(work / "goals" / "G-items.md", "a") as goal:
            goal.write(f"\n## Num\n- [ ] `Num.1.1` — other (fp: {FP}; needs: none)\n")
        (work / "TauCetiRoadmap" / "Num").mkdir()
        (work / "TauCetiRoadmap" / "Num" / "README.md").write_text("# Num\n")
        git("add", "-A", cwd=work)
        git("commit", "-q", "-m", "second area", cwd=work)
        git("push", "-q", "origin", "main", cwd=work)
        body = marker_body("Num.1.1")
        self.source.merged_rows.append({"number": 20, "state": "MERGED", "baseRefName": "main", "body": body})
        self.source.views[20] = {
            "mergedAt": "2026-12-01T00:00:00Z",
            "mergeCommit": {"oid": "8" * 40},
            "author": {"login": "writer"},
            "title": "Num 1.1",
            "body": body,
        }

    @contextlib.contextmanager
    def real_claims(self):
        """Take leases with the real claim.sh, in a local bare repository, which this yields."""
        claims = self.tmp / "claims-repo.git"
        git("init", "-q", "--bare", str(claims))
        environment = {
            "CLAIM_REPO": "alice/tauceti-claims",
            "CLAIM_GITDIR_BASE": str(self.tmp / "claims-scratch"),
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.file://{claims}.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://github.com/alice/tauceti-claims",
        }
        with patch.dict(os.environ, environment), patch.object(ar, "_claim", REAL_CLAIM):
            yield claims

    @contextlib.contextmanager
    def suspendable(self):
        """Yields `suspend(seconds)`, which moves the wall clock of this process and of claim.sh on, as a
        host that was asleep finds it."""
        late, real, date = self.tmp / "late", time.time, shutil.which("date")
        late.write_text("0")
        shim = self.tmp / "clock" / "date"
        shim.parent.mkdir()
        shim.write_text(f'#!/bin/sh\n[ "$*" = +%s ] || exit 64\necho $(($({date} +%s) + $(cat "{late}")))\n')
        shim.chmod(0o755)
        with (
            patch.dict(os.environ, {"PATH": f"{shim.parent}{os.pathsep}{os.environ['PATH']}"}),
            patch.object(time, "time", lambda: real() + int(late.read_text())),
        ):
            yield lambda seconds: late.write_text(str(int(late.read_text()) + seconds))

    def another_worker(self):
        """A worker of the same account with a state directory of its own."""
        cfg = SimpleNamespace(**{**vars(self.worker.cfg), "state": self.tmp / "state-2", "wid": "w2"})
        return SimpleNamespace(cfg=cfg, counters=Counters(), gh=self.source)

    def race(self):
        """Two workers of one account, each with its own state, run a round at once over the real
        claim.sh. Both have counted the audits left before either reserves one, and a model run ends only
        when the other round has ended or both are in one. What each round did, and the sections judged."""
        self.second_area()
        self.roadmap = ListingRoadmap(str(self.remote))
        ledger = self.store.read()
        counted, ended = threading.Barrier(2), threading.Event()
        judged, outcomes, build = [], {}, aq.entries

        def entries(chosen, inputs):
            counted.wait(60)
            return build(chosen, inputs)

        def model(cwd, prompt, profile, logdir, **_):
            judged.append(ar._read_json(Path(cwd).parent / "queue.json")["entries"][0]["key"])
            deadline = time.time() + 60
            while not ended.is_set() and len(judged) < 2 and time.time() < deadline:
                time.sleep(0.01)
            Path(re.search(r"to the file `([^`]+)`", prompt).group(1)).write_text("GOOD")
            return 0

        def run(name, worker):
            try:
                opts = SimpleNamespace(work_model="claude")
                outcomes[name] = ar.do_audit(worker, None, None, opts, False, roadmap=self.roadmap)
            except Exception as error:  # noqa: BLE001 - the outcome under test
                outcomes[name] = error
            finally:
                ended.set()

        with (
            self.real_claims() as claims,
            patch.object(ar, "BUDGET_WAITS", (0.2,) * 300),
            patch.object(ar.aq, "entries", entries),
            patch.object(agents, "run_agent_host", model),
            patch.object(cr, "store_for", lambda state, source=None: SimpleNamespace(read=lambda: dict(ledger))),
        ):
            threads = [
                threading.Thread(target=run, args=(name, worker))
                for name, worker in (("first", self.worker), ("second", self.another_worker()))
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(120)
        self.assertEqual(git("--git-dir", str(claims), "for-each-ref"), "")
        return list(outcomes.values()), judged

    def test_two_workers_in_different_areas_cannot_both_take_the_last_audit(self):
        os.environ["TAUCETI_AUDITS_PER_DAY"] = "1"
        outcomes, judged = self.race()
        self.assertEqual((len(judged), len(self.roadmap.published)), (1, 1), outcomes)
        (refused,) = [o for o in outcomes if o != 0]
        self.assertIsInstance(refused, NoProgress)
        self.assertRegex(str(refused), r"no audits left today \(1 a day for auditor; under way: Alg\)")

    def test_two_workers_in_different_areas_audit_at_once_while_two_audits_are_left(self):
        os.environ["TAUCETI_AUDITS_PER_DAY"] = "2"
        outcomes, judged = self.race()
        self.assertEqual((outcomes, sorted(judged)), ([0, 0], ["Alg.1.2", "Num.1.1"]))
        self.assertEqual(len(self.roadmap.published), 2)

    def test_leases_that_ran_out_are_not_held_though_their_owner_can_still_renew_them(self):
        """With one audit left, a worker suspended past its leases' term finds them unclaimed and renews
        them, but another worker has counted without its slot and taken the audit."""
        os.environ["TAUCETI_AUDITS_PER_DAY"] = "1"

        def reserve(worker, area):
            clone = ar.clone_dir(worker.cfg)
            self.assertTrue(ar.refresh_clone(clone, self.roadmap.clone_url))
            return ar._reserve(worker.cfg, self.roadmap, clone, "auditor", [area])[0]

        with self.real_claims() as claims, self.suspendable() as suspend:
            first = reserve(self.worker, "Alg")
            self.assertTrue(ar._held(first))
            suspend(CLAIM_TTL_S)
            second = reserve(self.another_worker(), "Num")
            self.assertTrue(ar._held(second))
            self.assertTrue(first.renew(), "the leases were still there to renew")
            self.assertFalse(ar._held(first))
            for lease, slot in ((True, False), (False, True)):
                first.lease.lapsed, first.slot.lapsed = lease, slot
                self.assertFalse(ar._held(first), (lease, slot))
            self.assertTrue(ar._held(second))
            for claim in (first, second):
                claim.release()
            # The lease the audits are counted under runs out during the count.
            self.roadmap.on_listing = lambda: suspend(CLAIM_TTL_S)
            with self.assertRaisesRegex(NoProgress, "the lease to count the audits auditor has left lapsed"):
                reserve(self.worker, "Alg")
            self.assertEqual(git("--git-dir", str(claims), "for-each-ref"), "")

    @contextlib.contextmanager
    def suspended(self, at):
        """The first worker's rounds audit Alg, and are suspended once, `at` a step, for as long as a lease
        lasts; another worker of the account then runs a round, which audits Num. Yields `(audit, judged)`:
        a function that runs a round of the first worker, and the sections a model has judged."""
        self.second_area()
        self.roadmap = ListingRoadmap(str(self.remote))
        ledger, judged, area, others = self.store.read(), [], ["Alg"], []
        build, run_tool, write_json, run_git = aq.entries, ar.run_tool, ar._write_json, ar._git

        def audit(worker):
            return ar.do_audit(worker, None, None, SimpleNamespace(work_model="claude"), False, roadmap=self.roadmap)

        def reach(step):
            if step == at and not others:
                others.append(self.another_worker())
                suspend(CLAIM_TTL_S)
                area[0] = "Num"
                self.assertEqual(audit(others[0]), 0)
                area[0] = "Alg"

        def tool(cfg, *args):
            reach(args[0])
            return run_tool(cfg, *args)

        def write(path, data):
            reach("receipt" if path.parent.name == "pending" else "")
            return write_json(path, data)

        def in_clone(clone, *args):
            reach(args[0])
            return run_git(clone, *args)

        def model(cwd, prompt, profile, logdir, **_):
            judged.append(ar._read_json(Path(cwd).parent / "queue.json")["entries"][0]["key"])
            reach("model")
            Path(re.search(r"to the file `([^`]+)`", prompt).group(1)).write_text("GOOD")
            return 0

        with (
            self.real_claims() as claims,
            self.suspendable() as suspend,
            patch.object(ar, "run_tool", tool),
            patch.object(ar, "_write_json", write),
            patch.object(ar, "_git", in_clone),
            patch.object(ar.aq, "entries", lambda *a: [e for e in build(*a) if e["key"].startswith(area[0])]),
            patch.object(agents, "run_agent_host", model),
            patch.object(cr, "store_for", lambda state, source=None: SimpleNamespace(read=lambda: dict(ledger))),
        ):
            yield lambda: audit(self.worker), judged
            self.assertTrue(others, f"no round reached {at}")
            self.assertEqual(git("--git-dir", str(claims), "for-each-ref"), "")

    def titles(self):
        return [made["title"] for made in self.roadmap.published]

    def overtaken(self, at):
        """The sections judged when the last audit goes to another worker while a round is suspended `at`."""
        os.environ["TAUCETI_AUDITS_PER_DAY"] = "1"
        with self.suspended(at) as (audit, judged):
            with self.assertRaisesRegex(NoProgress, "Alg.1.2 was not published: this round's .* lapsed"):
                audit()
        self.assertEqual(self.titles(), ["Assess Num.1.1 at 1234567"])
        self.assertEqual(ar.local_branches(ar.clone_dir(self.worker.cfg)), [])
        self.assertEqual(list(ar._pending_dir(self.worker.cfg).glob("*")), [])
        return judged

    def test_a_round_suspended_before_its_model_run_does_not_start_it_once_the_last_audit_is_taken(self):
        self.assertEqual(self.overtaken("plan"), ["Num.1.1"])

    def test_a_round_suspended_in_its_model_run_publishes_nothing_once_the_last_audit_is_taken(self):
        self.assertEqual(self.overtaken("model"), ["Alg.1.2", "Num.1.1"])

    def test_a_round_suspended_before_its_slot_is_extended_publishes_nothing_once_the_last_audit_is_taken(self):
        self.assertEqual(self.overtaken("receipt"), ["Alg.1.2", "Num.1.1"])

    def test_a_round_whose_slot_cannot_be_extended_publishes_nothing_once_the_last_audit_is_taken(self):
        """The round is suspended before it extends its slot, and then cannot read the claim repository:
        claim.sh's 2 does not tell it that its slot ran out and the last audit went to another worker."""
        os.environ["TAUCETI_AUDITS_PER_DAY"] = "1"
        claims, away, codes = self.tmp / "claims-repo.git", self.tmp / "unreachable.git", []
        acquire = wu._ProgressClaim.acquire

        def unreachable_once(claim, key, ttl=None):
            if codes or key != "audit-slot/auditor/Alg" or ttl != ar.PENDING_S:
                return acquire(claim, key, ttl)
            claims.rename(away)
            codes.append(acquire(claim, key, ttl))
            away.rename(claims)
            return codes[0]

        with (
            self.suspended("receipt") as (audit, judged),
            patch.object(wu._ProgressClaim, "acquire", unreachable_once),
        ):
            with self.assertRaisesRegex(NoProgress, r"Alg waits .* could not be extended \(claim rc=2\)"):
                audit()
            self.assertEqual((codes, self.titles()), ([2], ["Assess Num.1.1 at 1234567"]))
            with self.assertRaisesRegex(NoProgress, "no audits left today"):
                audit()
            self.assertEqual(self.titles(), ["Assess Num.1.1 at 1234567"])
            os.environ["TAUCETI_AUDITS_PER_DAY"] = "2"
            self.assertEqual(audit(), 0)
        self.assertEqual(self.titles(), ["Assess Num.1.1 at 1234567", "Assess Alg.1.2 at 1234567"])
        self.assertEqual(judged, ["Alg.1.2", "Num.1.1"])

    def test_an_assessment_is_published_only_once_its_slot_is_extended_without_a_lapse(self):
        acquire, clone = Claim.acquire, ar.clone_dir(self.worker.cfg)
        # claim.sh's exit code for the extension, whether the slot had lapsed, whether the assessment is kept
        for code, lapsed, kept in ((0, True, False), (1, True, False), (2, False, True)):

            def extend(claim, key, ttl=None, code=code, lapsed=lapsed):
                if ttl != ar.PENDING_S:
                    return acquire(claim, key, ttl)
                claim.lapsed = lapsed
                return code

            why = "its audit slot could not be extended" if kept else "this round's audit slot lapsed"
            with patch.object(Claim, "acquire", extend), self.assertRaisesRegex(NoProgress, why):
                self.run_round(["GOOD"])
            self.assertEqual(self.roadmap.published, [], code)
            self.assertEqual(ar.local_branches(clone), ["assess/1234567/Alg"] if kept else [], code)
            self.assertEqual(len(list(ar._pending_dir(self.worker.cfg).glob("*.json"))), kept, code)
            self.assertEqual(set(Claim.live), {"audit-slot/auditor/Alg"} if kept else set(), code)
            self.assertFalse(self.counters.get(AUDIT_ERROR_KEY), code)
        rc, model = self.run_round([])  # the next round publishes the one kept
        self.assertEqual((rc, model.prompts, self.titles()), (0, [], ["Assess Alg.1.2 at 1234567"]))
        self.assertEqual(Claim.live, {})

    def test_an_unpublished_assessment_waits_when_the_last_audit_is_taken_as_it_is_published(self):
        os.environ["TAUCETI_AUDITS_PER_DAY"] = "1"
        with self.suspended("checkout") as (audit, judged):
            self.roadmap.fail = "push failed"
            with self.assertRaises(Die):
                audit()
            self.roadmap.fail = ""
            with self.assertRaisesRegex(NoProgress, "no audits left today"):
                audit()
            self.assertEqual(self.titles(), ["Assess Num.1.1 at 1234567"])
            os.environ["TAUCETI_AUDITS_PER_DAY"] = "2"
            self.assertEqual(audit(), 0)
        self.assertEqual(self.titles(), ["Assess Num.1.1 at 1234567", "Assess Alg.1.2 at 1234567"])
        self.assertEqual(judged, ["Alg.1.2", "Num.1.1"])

    def test_a_round_that_cannot_resume_an_assessment_does_not_build_on_its_branch(self):
        self.second_area()
        self.roadmap = ListingRoadmap(str(self.remote))
        self.roadmap.fail = "push failed"
        with self.assertRaises(Die):
            self.run_round(["GOOD"])
        self.roadmap.fail = ""
        held, unrenewed = ar._held, []

        def held_from_then_on(claim):
            if not unrenewed and isinstance(claim, ar._Reservation):
                unrenewed.append(claim)
                return False
            return held(claim)

        with patch.object(ar, "_held", held_from_then_on):
            self.run_round(["GOOD"])
        self.assertEqual(self.titles(), ["Assess Num.1.1 at 1234567"])
        clone = ar.clone_dir(self.worker.cfg)
        self.assertEqual(git("log", "--format=%s", "origin/main..HEAD", cwd=clone), "Assess Num.1.1 at 1234567")
        self.run_round([])
        self.assertEqual(self.titles(), ["Assess Num.1.1 at 1234567", "Assess Alg.1.2 at 1234567"])
        self.assertEqual(git("log", "--format=%s", "origin/main..HEAD", cwd=clone), "Assess Alg.1.2 at 1234567")

    def test_an_area_with_an_unpublished_assessment_does_not_starve_the_queue(self):
        # Ten due sections of Alg come before Num.1.1; the candidate limit is ten.
        self.second_area()
        for n in range(1, 9):
            body = marker_body(f"Alg.2.{n}")
            self.source.merged_rows.append({"number": 30 + n, "state": "MERGED", "baseRefName": "main", "body": body})
        self.roadmap.fail = "push failed"
        with self.assertRaises(Die):
            self.run_round(["GOOD"])
        self.roadmap.fail, Claim.lapse = "", "audit-area/Alg"
        with patch.object(ar, "log") as log:
            rc, _ = self.run_round(["GOOD"])
        self.assertEqual((rc, self.titles()), (0, ["Assess Num.1.1 at 1234567"]))
        lines = [str(c.args[0]) for c in log.call_args_list]
        self.assertIn("audit: the unpublished assessment of Alg waits: its lease or its audit slot lapsed", lines)
        self.assertTrue(any(line.startswith("audit: 11 section(s) due, 1 auditable now") for line in lines), lines)
        (skips,) = [line for line in lines if line.startswith("audit: skipped")]
        self.assertTrue(skips.startswith("audit: skipped 10: Alg."), skips)
        self.assertIn("(this worker's last audit of Alg is not published yet)", skips)
        # The reservation refuses the area too.
        cfg = self.worker.cfg
        self.assertEqual(
            ar._reserve(cfg, self.roadmap, ar.clone_dir(cfg), "auditor", ["Alg"]),
            (None, ["this worker's last audit of Alg is not published yet"]),
        )

    def land_another(self, answers=("GOOD",)):
        """Another worker audits an entry, and its pull request merges."""
        me, self.worker = self.worker, self.another_worker()
        try:
            self.run_round(list(answers))
            git("push", "-q", str(self.remote), "HEAD:main", cwd=ar.clone_dir(self.worker.cfg))
        finally:
            self.worker, self.roadmap.open_areas = me, {}

    def test_a_section_assessed_while_the_queue_was_built_is_not_audited_again(self):
        self.roadmap = ListingRoadmap(str(self.remote))
        read, landed = self.source.open_prs, []

        def open_prs():
            if not landed:
                landed.append(True)
                self.land_another()
            return read()

        with patch.object(self.source, "open_prs", open_prs):
            with self.assertRaisesRegex(NoProgress, "nothing to audit"):
                self.run_round([])
        self.assertEqual(len(self.titles()), 1)

    def test_an_assessment_is_not_published_once_another_of_its_area_landed(self):
        self.roadmap = ListingRoadmap(str(self.remote))
        work = self.tmp / "landing"

        def model(cwd, prompt, profile, logdir, **_):
            Path(re.search(r"to the file `([^`]+)`", prompt).group(1)).write_text("GOOD")
            git("clone", "-q", str(self.remote), str(work))
            with open(work / "TauCetiRoadmap" / "Alg" / "ASSESSMENTS.md", "a") as records:
                records.write("\nanother\n")
            git("add", "-A", cwd=work)
            git("commit", "-q", "-m", "another", cwd=work)
            git("push", "-q", "origin", "main", cwd=work)
            return 0

        with patch.object(agents, "run_agent_host", model):
            with self.assertRaisesRegex(NoProgress, "another assessment of Alg landed since"):
                ar.do_audit(self.worker, None, None, SimpleNamespace(work_model="claude"), False, roadmap=self.roadmap)
        self.assertEqual(self.titles(), [])
        self.assertEqual(ar.local_branches(ar.clone_dir(self.worker.cfg)), [])
        self.assertEqual(list(ar._pending_dir(self.worker.cfg).glob("*")), [])

    def test_another_accounts_pull_request_does_not_hide_an_audit_under_way(self):
        os.environ["TAUCETI_AUDITS_PER_DAY"] = "1"
        self.second_area()
        self.roadmap = ListingRoadmap(str(self.remote))
        run = SimpleNamespace(work_model="claude")

        def model(cwd, prompt, profile, logdir, **_):
            Path(re.search(r"to the file `([^`]+)`", prompt).group(1)).write_text("GOOD")
            self.roadmap.open_areas["Alg"] = [pull(77, "someone", time.time())]
            with self.assertRaisesRegex(NoProgress, "no audits left today .*under way: Alg"):
                ar.do_audit(self.another_worker(), None, None, run, False, roadmap=self.roadmap)
            del self.roadmap.open_areas["Alg"]
            return 0

        with patch.object(agents, "run_agent_host", model):
            ar.do_audit(self.worker, None, None, run, False, roadmap=self.roadmap)
        self.assertEqual(self.titles(), ["Assess Alg.1.2 at 1234567"])

    def test_every_open_pull_request_of_an_area_is_counted(self):
        now = time.time()
        rows = {"Alg": [pull(5, "someone", now), pull(9, "auditor", now)]}
        self.assertEqual(ar.spent_elsewhere(rows, self.tmp, "auditor", now), 1)

    def test_a_slot_renewed_while_the_slots_are_listed_counts(self):
        """claim.sh reads the leases after it has listed them, so the term it read may be over by the end
        though the holder renewed the lease in time."""
        now = [1_000_000.0]

        def listing(claim, *args, **_):
            slots = {"Num": 5, "Old": 0}
            lines = [
                f"audit-slot/auditor/{area}\t{json.dumps({'owner': area, 'expires_at': int(now[0]) + left})}\n"
                for area, left in slots.items()
            ]
            now[0] += 10
            return subprocess.CompletedProcess(args, 0, "".join(lines), "")

        with patch.object(Claim, "_run", listing), patch.object(time, "time", lambda: now[0]):
            self.assertEqual(ar._slots("auditor"), {"Num": "Num"})

    def test_an_unpublished_assessment_keeps_its_audit_from_the_accounts_other_workers(self):
        self.second_area()
        os.environ["TAUCETI_AUDITS_PER_DAY"] = "1"
        self.roadmap = ListingRoadmap(str(self.remote))
        self.roadmap.fail = "push failed"
        with self.assertRaises(Die):
            self.run_round(["GOOD"])
        first, self.worker, self.roadmap.fail = self.worker, self.another_worker(), ""
        with self.assertRaisesRegex(NoProgress, "no audits left today .*under way: Alg"):
            self.run_round([])
        # With an audit to spare, the area whose assessment is unpublished is passed over.
        os.environ["TAUCETI_AUDITS_PER_DAY"] = "2"
        with patch.object(ar, "log") as log:
            self.run_round(["GOOD"])
        self.assertIn("this account's last audit of Alg is not published", str(log.call_args_list))
        # Its own worker publishes it: it is one of the two, and is not counted against itself.
        self.worker = first
        self.assertEqual(self.run_round([])[0], 0)
        titles = [made["title"] for made in self.roadmap.published]
        self.assertEqual(titles, ["Assess Num.1.1 at 1234567", "Assess Alg.1.2 at 1234567"])
        self.assertEqual(Claim.live, {})

    def test_audits_that_cannot_be_counted_start_no_model_run(self):
        with (
            patch.object(ar, "BUDGET_WAITS", (0,)),
            self.assertRaisesRegex(NoProgress, "another worker of the account"),
        ):
            Claim.busy = {"audit-budget/auditor"}
            self.run_round([])
        Claim.busy, Claim.lapse = set(), "audit-budget/"
        with self.assertRaisesRegex(NoProgress, "the lease to count the audits auditor has left lapsed"):
            self.run_round([])
        Claim.lapse = ""
        failed = subprocess.CompletedProcess([], 128, "", "")
        with patch.object(Claim, "_run", lambda *_, **__: failed), self.assertRaisesRegex(NoProgress, "claim rc=128"):
            self.run_round([])
        # A slot whose lease could not be read may be another worker's audit.
        os.environ["TAUCETI_AUDITS_PER_DAY"] = "1"
        unread = subprocess.CompletedProcess([], 0, "audit-slot/auditor/Num\t\n", "")
        with patch.object(Claim, "_run", lambda *_, **__: unread), self.assertRaisesRegex(NoProgress, "under way: Num"):
            self.run_round([])
        self.assertEqual((Claim.live, self.roadmap.published), ({}, []))

    def test_a_lease_lost_during_a_model_run_ends_the_round_before_the_next(self):
        class Lost(Claim):
            def renew(self):
                self.held = []
                return True  # _ProgressClaim renews nothing successfully once its lease is dropped

        with patch.object(ar, "_claim", Lost), self.assertRaisesRegex(NoProgress, "its audit slot lapsed"):
            _, model = self.run_round(["BAD", "GOOD"])
            self.assertEqual(len(model.prompts), 1)
        self.assertEqual(self.roadmap.published, [])

    def test_the_lease_is_renewed_while_the_model_runs(self):
        renewed = threading.Event()
        claim = Claim()
        claim.held = ["audit-area/Alg"]
        with patch.object(claim, "renew", lambda: renewed.set() or True), patch.object(ar, "RENEW_S", 0.01):
            with ar._renewing(claim):
                self.assertTrue(renewed.wait(5))

    def test_a_marker_that_cannot_be_read_is_passed_over_for_an_hour(self):
        self.source.views[10].pop("body")
        self.store.read = lambda: {}
        with patch.object(cr, "store_for", lambda state, source=None: SimpleNamespace(read=dict)):
            with self.assertRaisesRegex(NoProgress, "gave up on Alg.1.1 for 1 h: marker 10 could not be read"):
                self.run_round([])
        self.assertEqual(self.stages(), ["statements"])

    def test_evidence_newer_than_the_documented_library_waits(self):
        documented = git("rev-parse", "HEAD", cwd=self.content)
        git("commit", "-q", "--allow-empty", "-m", "newer", cwd=self.content)
        self.source.views[10]["mergeCommit"] = {"oid": git("rev-parse", "HEAD", cwd=self.content)}
        os.environ["FAKE_STATEMENTS_PATH"] = str(write_statements(self.tmp / "s.json.gz", documented))
        with patch.object(cr, "store_for", lambda state, source=None: SimpleNamespace(read=dict)):
            with patch.object(ar, "log") as log, self.assertRaisesRegex(NoProgress, "nothing to audit among 1"):
                self.run_round([])
        self.assertIn(
            "marker 10 landed after the documented library", " ".join(str(c.args[0]) for c in log.call_args_list)
        )
        facts = {"evidence": [{"kind": "marker", "ref": "10", "pulls": [{"status": "not-landed"}]}]}
        self.assertEqual(ar._not_landed(facts), ["10"])
        facts["evidence"][0]["pulls"].append({"status": "expanded"})
        self.assertEqual(ar._not_landed(facts), [])

    def test_an_unavailable_documentation_file_is_a_wait_and_any_other_fault_an_error(self):
        real = ar.run_tool

        def tool(cfg, *args):
            return subprocess.CompletedProcess(args, 77, "", "audit: 404\n") if args[0] == "plan" else real(cfg, *args)

        with (
            patch.object(ar, "run_tool", tool),
            self.assertRaisesRegex(NoProgress, "waits for the documentation: audit"),
        ):
            self.run_round([])
        self.assertFalse(self.counters.get(AUDIT_ERROR_KEY))
        with patch.object(ar, "records", side_effect=OSError("disk")), self.assertRaises(OSError):
            self.run_round([])
        self.assertEqual(self.counters[AUDIT_ERROR_KEY], 1)

    def test_goals_that_are_not_work_lists_are_left_out_unless_named(self):
        lists = self.tmp / "lists"
        (lists / "goals").mkdir(parents=True)
        (lists / "goals" / "G-items.md").write_text(GOAL)
        (lists / "goals" / "Draft-items.md").write_text(GOAL.split("\n", 1)[1])
        os.environ["TAUCETI_AUDIT_GOALS"] = ""
        self.assertEqual(len(ar.round_goals(lists)), 1)
        (lists / "goals" / "G-items.md").unlink()
        with self.assertRaisesRegex(NoProgress, "no goal's items file is a work list"):
            ar.round_goals(lists)
        os.environ["TAUCETI_AUDIT_GOALS"] = "Draft"
        with self.assertRaisesRegex(Die, "not a target list"):
            ar.round_goals(lists)

    def test_apply_naming_a_file_of_another_roadmap_is_refused(self):
        real = ar.run_tool

        def tool(cfg, *args):
            out = real(cfg, *args)
            if args[0] == "apply":
                out.stdout = out.stdout.replace("path: TauCetiRoadmap/Alg/", "path: TauCetiRoadmap/Num/")
            return out

        with patch.object(ar, "run_tool", tool), self.assertRaisesRegex(Die, "file of one roadmap"):
            self.run_round(["GOOD"])

    def test_a_not_assessed_section_does_not_hold_back_the_queue_or_repeat(self):
        def chosen():
            newest = max((ar.audit_dir(self.worker.cfg) / "rounds").glob("*/queue.json"), key=os.path.getmtime)
            return ar._read_json(newest)["entries"][0]["key"]

        os.environ["FAKE_VERDICT"] = "not-assessed"
        self.run_round(["GOOD"])
        self.assertEqual(chosen(), "Alg.1.2")
        clone, (made,) = ar.clone_dir(self.worker.cfg), self.roadmap.published
        # Its pull request is open: the whole roadmap waits.
        self.roadmap.open_areas = {"Alg": [pull(1)]}
        with self.assertRaisesRegex(NoProgress, "nothing to audit"):
            self.run_round([])

        # It merges just after the listing, and another worker, with no local branch, runs then.
        def merge():
            self.roadmap.on_listing = lambda: None
            git("push", "-q", "origin", f"{made['branch']}:main", cwd=clone)
            git("checkout", "-q", "-f", "--detach", cwd=clone)
            git("branch", "-q", "-D", made["branch"], cwd=clone)

        self.roadmap.open_areas, self.roadmap.on_listing = {}, merge
        self.run_round(["GOOD"])
        self.assertEqual(chosen(), "Alg.1.1")
        with patch.object(ar, "log") as log, self.assertRaisesRegex(NoProgress, "nothing to audit among 2"):
            self.run_round([])
        self.assertIn("Alg.1.2 (answered not-assessed", " ".join(str(c.args[0]) for c in log.call_args_list))

    def test_a_not_assessed_answer_counts_when_its_pull_request_was_closed(self):
        os.environ["FAKE_VERDICT"] = "not-assessed"
        self.run_round(["GOOD"])
        self.run_round(["GOOD"])
        keys = [published["title"].split()[1] for published in self.roadmap.published]
        self.assertEqual(keys, ["Alg.1.2", "Alg.1.1"])

    def test_other_landings_of_the_section_are_sent_as_context_and_not_queued(self):
        def land(message):
            git("commit", "-q", "--allow-empty", "-m", message, cwd=self.content)
            return git("rev-parse", "HEAD", cwd=self.content)

        partial = marker_body("Alg.1.1").replace('"fp_rule":1', '"fp_rule":1,"partial":true')
        for number, body in ((12, partial), (13, partial), (14, marker_body("Alg.1.2")), (15, partial)):
            self.source.merged_rows.append({"number": number, "state": "MERGED", "baseRefName": "main", "body": body})
            commit = land(str(number))
            self.source.views[number] = {"mergeCommit": {"oid": commit}, "mergedAt": "2026-12-02T00:00:00Z"}
            if number == 14:
                documented = commit
        os.environ["FAKE_STATEMENTS_PATH"] = str(write_statements(self.tmp / "s.json.gz", documented))
        with patch.object(cr, "store_for", lambda state, source=None: SimpleNamespace(read=dict)):
            os.environ["TAUCETI_AUDITS_PER_DAY"] = "1"
            self.source.views[14]["body"] = marker_body("Alg.1.2")
            self.run_round(["GOOD"])
        (work,) = (ar.audit_dir(self.worker.cfg) / "rounds").iterdir()
        self.assertEqual(
            ar._read_json(work / "queue.json")["entries"][0]["evidence"], [{"kind": "marker", "ref": "10"}]
        )
        self.assertNotIn("context", (work / "queue.json").read_text())
        context = ar._read_json(work / "evidence.json")["context"]
        self.assertEqual(context, [{"kind": "marker", "ref": "13"}, {"kind": "marker", "ref": "12"}])

    def test_only_the_newest_planned_round_keeps_its_documentation_files(self):
        rounds = ar.audit_dir(self.worker.cfg) / "rounds"
        for n in range(3):
            write_statements(rounds / f"r{n}" / "plan.json.statements-1.json.gz", "6" * 40)
            (rounds / f"r{n}" / "plan.json").write_text("{}")
            os.utime(rounds / f"r{n}", (n, n))
        (rounds / "r3").mkdir()  # ended before its plan
        ar._round_dir(self.worker.cfg, "Alg.1.1")
        self.assertEqual([p.parent.name for p in rounds.glob("*/plan.json.*.json.gz")], ["r2"])
        self.assertEqual(len(list(rounds.glob("r*/plan.json"))), 3)

    def test_the_plan_reads_docgen_where_the_content_repository_has_it(self):
        self.assertEqual(ar.content_ref(self.content), "origin/main")
        git("update-ref", "refs/remotes/origin/docgen", "HEAD", cwd=self.content)
        self.assertEqual(ar.content_ref(self.content), "origin/docgen")

    def test_a_round_bound_to_forgejo_reads_both_forges_and_publishes_on_github(self):
        key = "forgejo:https://git.taucetiproject.org/taucetiproject/tauceti@1#42"
        native = ForgejoQueueSource(
            merged_rows=[
                {
                    "number": 42,
                    "state": "MERGED",
                    "baseRefName": "main",
                    "body": marker_body("Alg.1.3"),
                    "url": "https://git.taucetiproject.org/TauCetiProject/TauCeti/pulls/42",
                }
            ],
            views={
                42: {
                    "mergedAt": "2026-12-02T00:00:00Z",
                    "mergeCommit": {"oid": "8" * 40},
                    "author": {"login": "native", "id": "forgejo:https://git.taucetiproject.org/users/7"},
                    "title": "Alg 1.3",
                    "body": marker_body("Alg.1.3"),
                }
            },
        )
        native.direct_source = True
        self.worker.gh = native
        canonical = self.tmp / "Owner" / "Roadmap"
        canonical.parent.mkdir()
        git("clone", "-q", "--bare", str(self.remote), str(canonical))
        seen, wrapper = [], self.tmp / "state" / "bin"

        def ambient(step):
            source = worker_sources.current()
            environment = {k for k in os.environ if k.startswith("TAUCETI_SOURCE_")}
            seen.append(
                (step, source, environment, str(wrapper) in os.environ["PATH"], "TAUCETI_CLAIM_SH" in os.environ)
            )

        github = self.source

        class GitHub(Source):
            def __init__(self, repo=TAUCETI):
                super().__init__(merged_rows=github.merged_rows, views=github.views)
                self.repo = repo

            def merged_prs(self, search, *, limit):
                ambient("listing")
                return super().merged_prs(search, limit=limit)

            def closed_prs_after(self, cursor, *, before):
                ambient("history")
                return [], cursor, False

            def pr_view(self, number, fields):
                ambient("view")
                return super().pr_view(number, fields)

            def _gh(self, args):
                ambient(" ".join(args[:2]))
                out = "https://github.com/Owner/Roadmap/pull/5\n" if args[1] == "create" else "[]"
                return subprocess.CompletedProcess(args, 0, out, "")

        class Leased(Claim):
            def __init__(self, owner=None):
                ambient("lease")
                super().__init__(owner)

        def login():
            ambient("login")
            return "auditor"

        cli = self.tmp / "gh"
        cli.write_text("#!/bin/sh\necho 'no GitHub in this test' >&2\nexit 1\n")
        cli.chmod(0o755)
        bound = {
            "GH_TOKEN": "github-token",
            "TAUCETI_REAL_GH": str(cli),
            "TAUCETI_WORKER_FORGES": "forgejo",
            "TAUCETI_SOURCE_BINDING": "{}",
            "TAUCETI_SOURCE_STATE": str(self.tmp / "state"),
            "TAUCETI_CLAIM_SH": str(wrapper / "claim-source"),
            "GIT_AUTHOR_NAME": "native",
            "GIT_AUTHOR_EMAIL": "native@noreply.git.taucetiproject.org",
            "GIT_COMMITTER_NAME": "native",
            "GIT_COMMITTER_EMAIL": "native@noreply.git.taucetiproject.org",
            "PATH": f"{wrapper}{os.pathsep}{os.environ['PATH']}",
        }
        os.environ.pop("TAUCETI_GITHUB_ACCOUNT", None)
        marker = worker_sources._selected.set(native)
        self.addCleanup(worker_sources._selected.reset, marker)
        self.roadmap = ar.GitHubRoadmap("Owner/Roadmap", base_url=f"file://{self.tmp}")
        with (
            patch.dict(os.environ, bound),
            patch.object(worker_sources, "current", worker_sources._selected.get),
            patch.object(ar, "_claim", Leased),
            patch("tauceti_worker.github.GitHub", GitHub),
            patch("tauceti_worker.github._github_me", login),
            patch("tauceti_worker.github.can_push", lambda repo: worker_sources.current() is None),
            patch.object(cr, "store_for", lambda state, source=None: SimpleNamespace(read=dict)),
        ):
            self.assertEqual(self.run_round(["GOOD"])[0], 0)
            # GitHub's marker is the older one, so it is audited first; the round read both forges.
            queue = ar._read_json(sorted((ar.audit_dir(self.worker.cfg) / "rounds").glob("*/queue.json"))[-1])
            self.assertEqual(queue["entries"][0]["evidence"], [{"kind": "marker", "ref": "10"}])
            kept = ar._read_json(ar._landings_file(self.worker.cfg))["kept"]
            self.assertEqual(len(kept), 2)
            ctx = ar.Context(login="auditor")
            entry = {"key": "Alg.1.3", "evidence": [{"kind": "marker", "ref": key}, {"kind": "marker", "ref": "10"}]}
            evidence = ar.evidence_file(entry, ctx, ar.round_sources(self.worker))["evidence"]
            self.assertEqual([e["author"] for e in evidence], ["native", "writer"])
        self.assertEqual(
            {s for s, *_ in seen}, {"login", "pr list", "listing", "history", "view", "lease", "pr create"}
        )
        self.assertEqual({(source, *map(bool, rest)) for _, source, *rest in seen}, {(None, False, False, False)})
        branch = "assess/1234567/Alg"
        self.assertEqual(
            git("--git-dir", str(canonical), "log", "-1", "--format=%an %ae %cn", branch),
            "auditor auditor@users.noreply.github.com auditor",
        )

    def validity_round(self):
        """Run a round; the statements commit the queue was built with (None without) and the log."""
        used, build = [], aq.entries

        def entries(chosen, inputs):
            used.append(inputs.validity[0].statements.commit if inputs.validity else None)
            return build(chosen, inputs)

        with patch.object(ar.aq, "entries", entries), patch.object(ar, "log") as log:
            rc, _ = self.run_round(["GOOD"])
        self.assertEqual(rc, 0)
        (commit,) = used
        line = next(str(c.args[0]) for c in log.call_args_list if "declaration validity" in str(c.args[0]))
        return commit, line

    def test_a_round_on_another_forge_queues_no_marker_and_names_the_landings_it_leaves_out(self):
        queued, build = {}, aq.entries

        def entries(chosen, inputs):
            due = build(chosen, inputs)
            queued[type(self.worker.gh).__name__] = {e["key"]: [x["kind"] for x in e["evidence"]] for e in due}
            return due

        for source in (self.source, NativeSource(merged_rows=self.source.merged_rows, views=self.source.views)):
            self.worker.gh = source
            with patch.object(ar.aq, "entries", entries), patch.object(ar, "log") as log:
                self.assertEqual(self.run_round(["GOOD"])[0], 0)
            line = next(str(c.args[0]) for c in log.call_args_list if "declaration validity" in str(c.args[0]))
        self.assertEqual(queued["Source"]["Alg.1.1"], ["marker"])
        self.assertEqual(queued["NativeSource"], {"Alg.1.2": ["credit"]})
        self.assertTrue(line.endswith(f"; {aq.left_out_note(1)}"), line)

    def test_the_statements_export_is_fetched_each_round(self):
        commit, line = self.validity_round()
        self.assertEqual(commit, "5" * 40)
        self.assertTrue(line.endswith("declaration validity: the fetched statements at 555555555555"), line)

    def test_without_a_fetched_export_the_copy_a_plan_kept_is_used_or_none(self):
        rounds = ar.audit_dir(self.worker.cfg) / "rounds"
        os.environ["FAKE_STATEMENTS"] = "fail"
        commit, line = self.validity_round()
        self.assertIsNone(commit)
        self.assertTrue(
            line.endswith(
                "declaration validity: not checked (fetching failed: audit statements: the export is unreadable;"
                " no copy a plan kept)"
            ),
            line,
        )
        write_statements(rounds / "old" / "plan.json.statements-1.json.gz", "6" * 40)
        time.sleep(0.01)
        write_statements(rounds / "new" / "plan.json.statements-2.json.gz", "7" * 40)
        commit, line = self.validity_round()
        self.assertEqual(commit, "7" * 40)
        self.assertTrue(
            line.endswith(
                "the statements a plan kept at 777777777777 (fetching failed: audit statements: the export is"
                " unreadable)"
            ),
            line,
        )
        # Mid-deploy is not the round's NoProgress here: the round goes on with the kept copy.
        os.environ["FAKE_STATEMENTS"] = "redeploying"
        commit, line = self.validity_round()
        self.assertEqual(commit, "7" * 40)
        self.assertTrue(line.endswith("(fetching failed: the documentation is redeploying)"), line)

    def test_the_survey_verdict(self):
        cfg = self.worker.cfg
        counters = Counters()
        self.assertEqual(ar.audit_due(cfg, counters), (True, "section audit (5 a day)"))
        with patch.dict(os.environ, {"TAUCETI_AUDITS": "0"}):
            self.assertFalse(ar.audit_due(cfg, counters)[0])
            self.assertFalse(wu.want([], "audit"))
            self.assertTrue(wu.want(["audit"], "audit"))
        self.assertTrue(wu.want([], "audit"))
        self.assertFalse(wu.want(["review"], "audit"))
        counters[AUDIT_ATTEMPT_KEY] = int(time.time()) - 60
        due, reason = ar.audit_due(cfg, counters)
        self.assertFalse(due)
        self.assertIn("5 a day are one per 288 min", reason)
        counters[AUDIT_ATTEMPT_KEY] = int(time.time()) - 6 * 3600
        counters[AUDIT_ERROR_KEY] = 3
        self.assertTrue(ar.audit_due(cfg, counters)[0])
        counters[AUDIT_ATTEMPT_KEY] = int(time.time()) - 3600
        self.assertIn("the last 3 audit rounds failed", ar.audit_due(cfg, counters)[1])


@NEEDS_STATE
class QueueLandings(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="audit-landings-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        content = self.tmp / "content"
        git("init", "-q", "-b", "main", str(content))
        for n in (1, 2, 3):
            git("commit", "-q", "--allow-empty", "-m", f"library {n}", cwd=content)
        self.positions = aq.content_positions(content)
        self.landed, self.assessed, self.checked = sorted(self.positions, key=self.positions.get)
        from tauceti_worker.targets import parse_targets

        self.chosen, _ = aq.sections([parse_targets(GOAL)], self.tmp)
        self.memory = self.tmp / "state" / "audit" / "landings.json"

    def closed(self, number, key="Alg.1.1"):
        return {
            "number": number,
            "state": "CLOSED",
            "title": "[Merged by Bors] - x",
            "baseRefName": "main",
            "body": marker_body(key),
        }

    def state(self, facts):
        section = next(s for s in self.chosen if s.key == "Alg.1.1")
        confirms = {
            "id": "a" * 64,
            "section": {"focus": "Alg", "id": "Alg.1.1"},
            "fp": FP,
            "fp_rule": 1,
            "revision": self.assessed,
            "verdict": "confirms",
            "evidence": [{"kind": "marker", "ref": "12"}],
        }
        inputs = aq.Inputs(
            now=time.time(), assessments=[confirms], landings=facts, revisions=self.positions, base="main"
        )
        return section_state.effective(section.spec(), aq.gather(section, inputs).records)

    def test_a_queue_landing_keeps_its_landing_commit_and_an_assessment_settles_it(self):
        landed = self.landed

        class Proving(Source):
            def target_queue_landing(self, number, branch):
                self.asked = (number, branch)
                return {"revision": landed, "at": "2026-12-01T00:00:00Z"}

        source = Proving(merged_rows=[self.closed(12)])
        facts = ar.landings(source, self.chosen, self.memory)
        (fact,) = facts
        self.assertEqual((fact["verified"], fact["revision"]), (True, landed))
        self.assertEqual(source.asked, (12, "main"))
        state = self.state(facts)
        self.assertEqual((state.status, state.due_for_audit), ("done", False))
        # Proof reduced to a yes leaves the landing at no revision, which no assessment can settle.
        boolean = Source(merged_rows=[self.closed(12)])
        boolean.target_queue_landed = lambda number, branch: True
        state = self.state(aq.landing_facts(boolean.merged_rows, boolean))
        self.assertEqual((state.status, state.reason), ("provisional", "unreviewed-marker"))

        # A later round takes the proven landing from the round's state without asking again.
        class Silent(Source):
            def target_queue_landing(self, number, branch):
                raise AssertionError("asked again")

        (again,) = ar.landings(Silent(merged_rows=[self.closed(12)]), self.chosen, self.memory)
        self.assertEqual(again["revision"], landed)
        # Out of the listing, the kept queue landing keeps its landing commit.
        (kept,) = ar.landings(Silent(), self.chosen, self.memory)
        self.assertEqual((kept["number"], kept["verified"], kept["revision"]), (12, True, landed))
        self.assertEqual(self.state([kept]).status, "done")

    def test_landing_commits_beyond_one_rounds_reads_are_resolved_in_later_rounds(self):
        count = ar.MAX_ENRICHED + 5
        rows = [
            {"number": n, "state": "MERGED", "baseRefName": "main", "body": marker_body("Alg.1.1")}
            for n in range(1, count + 1)
        ]
        views = {
            n: {"mergedAt": "2026-12-01T00:00:00Z", "mergeCommit": {"oid": f"{n:040x}"}} for n in range(1, count + 1)
        }
        first = Source(merged_rows=rows, views=views)
        facts = ar.landings(first, self.chosen, self.memory)
        self.assertEqual(len(first.viewed), ar.MAX_ENRICHED)
        self.assertEqual(sum("revision" in f for f in facts), ar.MAX_ENRICHED)
        second = Source(merged_rows=rows, views=views)
        facts = ar.landings(second, self.chosen, self.memory)
        self.assertEqual(sorted(n for n, _ in second.viewed), list(range(ar.MAX_ENRICHED + 1, count + 1)))
        self.assertEqual([f["revision"] for f in facts], [f"{n:040x}" for n in range(1, count + 1)])
        third = Source(merged_rows=rows, views=views)
        ar.landings(third, self.chosen, self.memory)
        self.assertEqual(third.viewed, [])

    def merged(self, number, key="Alg.1.1", focus="Alg", **marker):
        data = json.dumps({"focus": focus, "id": key, "fp": FP, "fp_rule": 1, **marker}, separators=(",", ":"))
        body = f"Work.\n\n<!--tauceti-target:v1 {data}-->\n"
        return {"number": number, "state": "MERGED", "baseRefName": "main", "body": body}

    def view(self, number, key="Alg.1.1", focus="Alg", **extra):
        return {
            **self.merged(number, key, focus),
            "title": "x",
            "url": f"https://github.com/{TAUCETI}/pull/{number}",
            "author": {"login": "writer"},
            "mergedAt": "2026-12-01T00:00:00Z",
            "mergeCommit": {"oid": self.landed},
            **extra,
        }

    def confirms(self, ref, digest):
        return {
            "id": "c" * 64,
            "section": {"focus": "Alg", "id": "Alg.1.1"},
            "fp": FP,
            "fp_rule": 1,
            "revision": self.assessed,
            "verdict": "confirms",
            "evidence": [{"kind": "marker", "ref": str(ref)}],
            "declarations": [{"name": "Lib.thm", "in": "TauCeti", "statement_sha256": digest}],
        }

    def judged(self, facts, ref, digest_now):
        section = next(s for s in self.chosen if s.key == "Alg.1.1")
        validity = aq.StatementsValidity(aq.Statements(self.checked, {"Lib.thm": digest_now}))
        inputs = aq.Inputs(
            now=time.time(),
            assessments=[self.confirms(ref, "1" * 64)],
            landings=facts,
            revisions=self.positions,
            validity=(validity,),
            base="main",
        )
        state = section_state.effective(section.spec(), aq.gather(section, inputs).records)
        return state.status, state.reason, state.due_for_audit

    def test_an_assessed_marker_that_leaves_the_listing_is_still_due_when_its_declaration_changes(self):
        from tauceti_worker.targets import MERGED_LIMIT, MergedPRs

        first = Source(merged_rows=MergedPRs([self.merged(42)], complete=False), views={42: self.view(42)})
        facts = ar.landings(first, self.chosen, self.memory)
        self.assertEqual(self.judged(facts, 42, "1" * 64), ("done", None, False))
        self.assertEqual(self.judged(facts, 42, "2" * 64), ("open", "declaration-changed", True))
        # Newer target pull requests of another roadmap push #42 out of the cut listing.
        newer = [self.merged(1000 + n, key=f"Geo.1.{n}", focus="Geo") for n in range(MERGED_LIMIT)]
        later = Source(merged_rows=MergedPRs(newer, complete=False))
        facts = ar.landings(later, self.chosen, self.memory)
        self.assertEqual(later.viewed, [])
        (kept,) = [f for f in facts if f["number"] == 42]
        self.assertEqual((kept["verified"], kept["revision"]), (True, self.landed))
        self.assertEqual(self.judged(facts, 42, "2" * 64), ("open", "declaration-changed", True))
        self.assertEqual(self.judged(facts, 42, "1" * 64), ("done", None, False))

    def test_a_cited_marker_absent_from_the_listing_is_rebuilt_by_a_targeted_read(self):
        from tauceti_worker.targets import MergedPRs

        cited = ar.cited_markers([self.confirms(42, "1" * 64)], self.chosen)
        self.assertEqual(cited, {"42"})
        source = Source(merged_rows=MergedPRs([], complete=False), views={42: self.view(42)})
        facts = ar.landings(source, self.chosen, self.memory, cited)
        self.assertEqual(source.viewed, [(42, tuple(ar._VIEW_FIELDS))])
        self.assertEqual(self.judged(facts, 42, "2" * 64), ("open", "declaration-changed", True))
        kept = json.loads(self.memory.read_text())["kept"][f"{TAUCETI}#42"]
        self.assertEqual(kept["author"], "writer")
        self.assertEqual([m["id"] for m in kept["markers"]], ["Alg.1.1"])
        # Kept from then on: a later round reads nothing for it.
        again = Source(merged_rows=MergedPRs([], complete=False))
        facts = ar.landings(again, self.chosen, self.memory, cited)
        self.assertEqual(again.viewed, [])
        self.assertEqual(self.judged(facts, 42, "1" * 64), ("done", None, False))

    def test_another_forges_landings_name_it_and_read_no_cited_github_number(self):
        from tauceti_worker.targets import MergedPRs

        native = NativeSource(merged_rows=[self.merged(42)], views={42: self.view(42)})
        facts = ar.landings(native, self.chosen, self.memory, {"43"})
        self.assertNotIn(43, [n for n, _ in native.viewed])
        self.assertEqual({f["source"] for f in facts}, {"forge.invalid/org/lib"})
        # Rebuilt out of the listing, a kept landing still names its forge.
        again = NativeSource(merged_rows=MergedPRs([], complete=False))
        (kept,) = ar.landings(again, self.chosen, self.memory)
        self.assertEqual((kept["number"], kept["source"]), (42, "forge.invalid/org/lib"))
        section = next(s for s in self.chosen if s.key == "Alg.1.1")
        inputs = aq.Inputs(now=time.time(), landings=[kept], revisions=self.positions, base="main")
        self.assertEqual(aq.gather(section, inputs).records["markers"], [])
        self.assertEqual(aq.left_out(self.chosen, [kept]), 1)

    def test_the_forgejo_queues_landings_are_cited_by_qualified_key(self):
        """The Forgejo queue lands on the content repository's mainline, so its pull requests are
        cited as Progress's facts name them; a cited one out of the listing is read by its number."""
        from tauceti_worker.targets import MergedPRs

        ref = "forgejo:https://git.taucetiproject.org/taucetiproject/tauceti@1#42"
        forgejo = ForgejoQueueSource(merged_rows=[self.merged(42)], views={42: self.view(42)})
        facts = ar.landings(forgejo, self.chosen, self.memory)
        section = next(s for s in self.chosen if s.key == "Alg.1.1")
        inputs = aq.Inputs(now=time.time(), landings=facts, revisions=self.positions, base="main")
        self.assertEqual([m["ref"] for m in aq.gather(section, inputs).records["markers"]], [ref])
        self.assertEqual(aq.left_out(self.chosen, facts), 0)
        self.assertEqual(aq.ref_number(aq.source_of(forgejo), ref), 42)
        self.assertIsNone(aq.ref_number(aq.CONTENT_SOURCE, ref))
        self.assertIsNone(aq.ref_number(aq.source_of(forgejo), "42"))
        # A record citing it brings it back by a targeted read on the Forgejo source only.
        self.memory.unlink(missing_ok=True)
        cited = ar.cited_markers(
            [dict(self.confirms(42, "1" * 64), evidence=[{"kind": "marker", "ref": ref}])], self.chosen
        )
        self.assertEqual(cited, {ref})
        github = Source(merged_rows=MergedPRs([], complete=False), views={42: self.view(42)})
        ar.landings(github, self.chosen, self.memory, cited)
        self.assertEqual(github.viewed, [])
        self.memory.unlink(missing_ok=True)
        again = ForgejoQueueSource(merged_rows=MergedPRs([], complete=False), views={42: self.view(42)})
        ar.landings(again, self.chosen, self.memory, cited)
        self.assertEqual(again.viewed, [(42, tuple(ar._VIEW_FIELDS))])

    def test_commit_sources_follow_progress_variable(self):
        with patch.dict(os.environ, {aq.COMMIT_SOURCES_ENV: ""}):
            self.assertIsNone(aq.marker_ref("git.taucetiproject.org/taucetiproject/tauceti", 7))
        with patch.dict(os.environ, {aq.COMMIT_SOURCES_ENV: "forgejo:https://forge.invalid/Org/Lib@3"}):
            self.assertEqual(aq.marker_ref("forge.invalid/org/lib", 7), "forgejo:https://forge.invalid/org/lib@3#7")
        with patch.dict(os.environ, {aq.COMMIT_SOURCES_ENV: "forgejo:https://forge.invalid/Org/Lib"}):
            with self.assertRaises(aq.AuditQueueError):
                aq.marker_ref("forge.invalid/org/lib", 7)

    def test_a_kept_landing_seen_open_again_is_forgotten(self):
        from tauceti_worker.targets import MergedPRs

        ar.landings(Source(merged_rows=[self.merged(42)], views={42: self.view(42)}), self.chosen, self.memory)
        reopened = dict(self.merged(42), state="OPEN")
        (fact,) = ar.landings(Source(open_rows=[reopened]), self.chosen, self.memory)
        self.assertEqual(fact["state"], "OPEN")
        self.assertEqual(ar.landings(Source(merged_rows=MergedPRs([])), self.chosen, self.memory), [])

    def aged_out(self, cited=()):
        """A round whose cut listing holds only newer target pull requests of another roadmap."""
        from tauceti_worker.targets import MERGED_LIMIT, MergedPRs

        newer = [self.merged(1000 + n, key=f"Geo.1.{n}", focus="Geo") for n in range(MERGED_LIMIT)]
        source = Source(merged_rows=MergedPRs(newer, complete=False))
        return ar.landings(source, self.chosen, self.memory, cited), source

    # --- landings older than the listing -----------------------------------------------------------

    def test_landings_older_than_the_listing_are_found_a_few_pages_a_round_and_once(self):
        source = History({n: self.view(n, key="Alg.1.1" if n % 2 else "Geo.1.1") for n in range(1, 11)})
        with patch.object(ar, "HISTORY_PAGES", 2):  # of two rows each
            self.assertEqual([f["number"] for f in ar.landings(source, self.chosen, self.memory)], [1, 3])
            self.assertEqual(source.turned, [None, "2"])
            facts = ar.landings(source, self.chosen, self.memory)
            self.assertEqual(sorted(f["number"] for f in facts), [1, 3, 5, 7])
            facts = ar.landings(source, self.chosen, self.memory)
            self.assertEqual(sorted(f["number"] for f in facts), [1, 3, 5, 7, 9])
            self.assertEqual(source.turned, [None, "2", "4", "6", "8"])
            again = ar.landings(source, self.chosen, self.memory)
        self.assertEqual(source.turned[5:], ["10"])
        self.assertEqual([n for n, _ in source.viewed], [1, 3, 5, 7, 9])
        self.assertEqual(sorted(f["number"] for f in again), [1, 3, 5, 7, 9])
        # Kept in the form a listed row is kept in, and judged as one.
        kept = json.loads(self.memory.read_text())["kept"][f"{TAUCETI}#1"]
        other = self.tmp / "other.json"
        ar.landings(Source(merged_rows=[self.merged(1)], views={1: self.view(1)}), self.chosen, other)
        listed = json.loads(other.read_text())["kept"][f"{TAUCETI}#1"]
        self.assertEqual({k: v for k, v in kept.items() if k not in ("url", "author")}, listed)
        first = [f for f in again if f["number"] == 1]
        self.assertEqual(self.judged(first, 1, "1" * 64), ("done", None, False))

    def test_a_section_a_goal_adds_later_needs_no_second_pass(self):
        source = History({7: self.view(7, key="Geo.1.1", focus="Geo")})
        self.assertEqual(ar.landings(source, self.chosen, self.memory), [])
        self.assertEqual(source.viewed, [])
        added = [*self.chosen, aq.Section("Geo.1.1", "Geo", FP, 1, False)]
        self.assertEqual([f["number"] for f in ar.landings(source, added, self.memory)], [7])
        self.assertEqual(source.turned, [None, "7"])

    def test_an_unreadable_page_moves_no_cursor_and_loses_nothing(self):
        source = History({n: self.view(n) for n in range(1, 7)})
        source.broken = {"2"}
        self.assertEqual([f["number"] for f in ar.landings(source, self.chosen, self.memory)], [1, 2])
        saved = json.loads(self.memory.read_text())
        self.assertEqual(saved["history"], {TAUCETI: "2"})
        source.broken = set()
        facts = ar.landings(source, self.chosen, self.memory)
        self.assertEqual(sorted(f["number"] for f in facts), [1, 2, 3, 4, 5, 6])
        self.assertEqual(source.turned, [None, "2", "2", "4"])

    def test_a_round_that_ends_after_the_pages_does_not_read_them_again(self):
        class Dying(History):
            def pr_view(self, number, fields):
                raise KeyboardInterrupt

        views = {n: self.view(n) for n in range(1, 4)}
        with self.assertRaises(KeyboardInterrupt):
            ar.landings(Dying(views), self.chosen, self.memory)
        source = History(views)
        self.assertEqual(sorted(f["number"] for f in ar.landings(source, self.chosen, self.memory)), [1, 2, 3])
        self.assertEqual(source.turned, ["3"])

    def test_a_queue_closure_found_in_the_history_needs_the_queues_proof(self):
        landed = self.landed

        class Queue(History):
            answer, asked = GitHubError("unavailable"), 0

            def target_queue_landing(self, number, branch):
                self.asked += 1
                if isinstance(self.answer, Exception):
                    raise self.answer
                return self.answer

        closed = self.view(12, state="CLOSED", title="[Merged by Bors] - x", mergedAt=None, mergeCommit=None)
        source = Queue({12: closed})
        self.assertEqual(ar.landings(source, self.chosen, self.memory), [])
        source.answer = None
        with patch.object(ar, "REREAD_S", 0):
            (fact,) = ar.landings(source, self.chosen, self.memory)
        self.assertFalse(fact["verified"])
        self.assertEqual(ar.landings(source, self.chosen, self.memory), [])  # asked for once a day
        self.assertEqual(source.asked, 2)
        self.assertEqual(json.loads(self.memory.read_text())["kept"], {})
        source.answer = {"revision": landed, "at": "2026-12-01T00:00:00Z"}
        with patch.object(ar, "REREAD_S", 0):
            (fact,) = ar.landings(source, self.chosen, self.memory)
        self.assertEqual((fact["verified"], fact["revision"]), (True, landed))
        saved = json.loads(self.memory.read_text())
        self.assertTrue(saved["resolved"][f"{TAUCETI}#12"]["queue"])
        (fact,) = ar.landings(source, self.chosen, self.memory)
        self.assertEqual((source.asked, fact["revision"]), (3, landed))

    def test_the_history_never_replaces_a_correction_a_listing_showed(self):
        ar.landings(Source(merged_rows=[self.merged(42)]), self.chosen, self.memory)
        ar.landings(Source(merged_rows=[self.merged(42, partial=True)]), self.chosen, self.memory)
        source = History({42: self.view(42)})  # an older copy, with the full marker
        facts = ar.landings(source, self.chosen, self.memory)
        self.assertEqual(self.judged(facts, 42, "1" * 64)[0], "open")
        self.assertNotIn((42, tuple(ar._VIEW_FIELDS)), source.viewed)

    def kept_for_another_section(self, **extra):
        """#42 as a listing showed it, its marker naming a section no goal queues; observed days ago."""
        row = {**self.merged(42, key="Geo.1.1", focus="Geo"), **extra}
        ar.landings(Source(merged_rows=[row]), self.chosen, self.memory)
        saved = json.loads(self.memory.read_text())
        self.assertEqual([m["id"] for m in saved["kept"][f"{TAUCETI}#42"]["markers"]], ["Geo.1.1"])
        saved["seen"][f"{TAUCETI}#42"] -= 3 * ar.REREAD_S
        self.memory.write_text(json.dumps(saved))

    def noted(self):
        saved = json.loads(self.memory.read_text())
        return [m["id"] for m in saved["kept"][f"{TAUCETI}#42"]["markers"]], saved["found"]

    def test_a_kept_marker_corrected_to_a_queued_section_out_of_the_listing_is_read_again(self):
        self.kept_for_another_section()
        source = History({42: self.view(42)})
        for _ in range(2):
            facts = ar.landings(source, self.chosen, self.memory)
            self.assertEqual(self.judged(facts, 42, "1" * 64), ("done", None, False))
            self.assertEqual(source.viewed, [(42, tuple(ar._VIEW_FIELDS))])
            self.assertEqual(self.noted(), (["Alg.1.1"], {}))

    def test_a_correction_waits_for_the_goal_and_for_a_read_that_works(self):
        self.kept_for_another_section()
        source = History({42: self.view(42)}, views={})
        waiting = {f"{TAUCETI}#42": [["Alg", "Alg.1.1"]]}
        ar.landings(source, [s for s in self.chosen if s.key != "Alg.1.1"], self.memory)
        self.assertEqual((source.viewed, self.noted()), ([], (["Geo.1.1"], waiting)))
        for _ in range(2):  # the failed read is not repeated within a day
            facts = ar.landings(source, self.chosen, self.memory)
            self.assertEqual(aq.landed_markers(self.chosen[0], facts, "main"), [])
            self.assertEqual((len(source.viewed), self.noted()), (1, (["Geo.1.1"], waiting)))
        source.views = source.history
        with patch.object(ar, "REREAD_S", 0):
            facts = ar.landings(source, self.chosen, self.memory)
        self.assertEqual(self.judged(facts, 42, "1" * 64)[0], "done")
        self.assertEqual((source.turned, self.noted()), ([None, "42", "42", "42"], (["Alg.1.1"], {})))

    def test_the_body_read_decides_over_the_row_that_asked_for_it(self):
        self.kept_for_another_section()
        source = History({42: self.view(42)}, views={42: self.view(42, key="Geo.1.1", focus="Geo")})
        with patch.object(ar, "REREAD_S", 0):
            for _ in range(2):
                facts = ar.landings(source, self.chosen, self.memory)
                self.assertEqual(aq.landed_markers(self.chosen[0], facts, "main"), [])
                self.assertEqual((len(source.viewed), self.noted()), (1, (["Geo.1.1"], {})))

    def test_a_corrected_queue_closure_is_read_and_its_proof_asked_for_once_a_day(self):
        class Queue(History):
            answer, asked = True, 0

            def target_queue_landed(self, number, branch):
                self.asked += 1
                return self.answer

        closed = {"state": "CLOSED", "title": "[Merged by Bors] - x"}
        with patch.object(Source, "target_queue_landed", lambda *_: True, create=True):
            self.kept_for_another_section(**closed)
        source = Queue({42: self.view(42, **closed, mergedAt=None, mergeCommit=None)})
        source.answer = False
        for _ in range(2):
            facts = ar.landings(source, self.chosen, self.memory)
            self.assertEqual(aq.landed_markers(self.chosen[0], facts, "main"), [])
            self.assertEqual(source.asked, 1)
            self.assertEqual(self.noted(), (["Geo.1.1"], {f"{TAUCETI}#42": [["Alg", "Alg.1.1"]]}))
        source.answer = True
        with patch.object(ar, "REREAD_S", 0):
            facts = ar.landings(source, self.chosen, self.memory)
        self.assertEqual(len(aq.landed_markers(self.chosen[0], facts, "main")), 1)
        self.assertEqual((source.asked, self.noted()), (2, (["Alg.1.1"], {})))

    def test_a_row_found_and_edited_since_is_kept_as_it_reads_now(self):
        source = History({42: self.view(42)})
        source.views = {42: self.view(42, body="Work.\n")}
        facts = ar.landings(source, self.chosen, self.memory)
        self.assertEqual(aq.landed_markers(self.chosen[0], facts, "main"), [])
        saved = json.loads(self.memory.read_text())
        self.assertEqual((saved["kept"], saved["found"]), ({}, {}))
        # The edit moved it to the end of the history, where a marker put back is seen.
        source.history = {43: self.view(43, key="Geo.1.1"), 42: self.view(42)}
        source.views = source.history
        source.positions = {43: 43, 42: 44}
        facts = ar.landings(source, self.chosen, self.memory)
        self.assertEqual([f["number"] for f in facts], [42])

    def test_older_landings_wait_behind_cited_markers_and_landing_commits(self):
        views = {n: self.view(n) for n in range(1, 4)}
        views |= {50: self.view(50), 60: self.view(60)}
        source = History({n: views[n] for n in range(1, 4)}, merged_rows=[self.merged(60)], views=views)
        with patch.object(ar, "MAX_ENRICHED", 3):
            ar.landings(source, self.chosen, self.memory, {"50"})
        self.assertEqual([n for n, _ in source.viewed], [50, 60, 1])

    def reads(self, source, rounds=3):
        source.viewed = []
        for _ in range(rounds):
            facts = ar.landings(source, self.chosen, self.memory)
        return len(source.viewed), facts

    def test_a_row_that_comes_up_again_is_asked_for_again_only_once_updated(self):
        for settled in (True, False):
            with self.subTest(settled=settled):
                self.memory.unlink(missing_ok=True)
                source = Repeating({12: self.closed(12)}, {12: "2026-12-01T00:00:01Z"})
                source.settled = settled
                self.assertEqual(self.reads(source)[0], 1)
                source.at[12] = "2026-12-01T00:00:02Z"  # as after a comment
                self.assertEqual(self.reads(source)[0], 1)
                source.history[12]["body"] = marker_body("Alg.1.2")  # edited within that second
                self.assertEqual(self.reads(source)[0], 1)
                source.history[12]["body"] = marker_body("Alg.1.3")
                source.at[12] = "2026-12-01T00:00:03Z"
                source.proven[12] = {"revision": self.landed, "at": "2026-12-01T00:00:00Z"}
                count, facts = self.reads(source)
                self.assertEqual((count, [f["verified"] for f in facts]), (1, [True]))
                (section,) = [s for s in self.chosen if s.key == "Alg.1.3"]
                self.assertEqual(len(aq.landed_markers(section, facts, "main")), 1)
                saved = json.loads(self.memory.read_text())
                self.assertEqual((saved["found"], saved["updated"]), ({}, {}))

    def test_unproven_closures_that_come_up_again_do_not_hold_up_an_older_landing(self):
        older = ar.MAX_ENRICHED + 1
        at = {n: "2026-12-01T00:00:02Z" for n in range(1, older)} | {older: "2026-12-01T00:00:01Z"}
        source = Repeating({n: self.closed(n) for n in at}, at)
        source.proven[older] = {"revision": self.landed, "at": "2026-12-01T00:00:00Z"}
        ar.landings(source, self.chosen, self.memory)
        self.assertEqual([n for n, _ in source.viewed], list(range(1, older)))
        facts = ar.landings(source, self.chosen, self.memory)
        self.assertEqual([n for n, _ in source.viewed][older - 1 :], [older])
        self.assertEqual([f["number"] for f in facts if f["verified"]], [older])

    def test_a_backlog_of_older_landings_and_the_other_reads_do_not_hold_each_other_up(self):
        # Kept by an earlier round and due to be read again; the markers of #1 and #502 were corrected since.
        kept = (1, 501, 502)
        listing = Source(merged_rows=map(self.merged, kept), views={n: self.view(n) for n in kept})
        ar.landings(listing, self.chosen, self.memory)
        saved = json.loads(self.memory.read_text())
        saved["seen"] = {k: at - 3 * ar.REREAD_S for k, at in saved["seen"].items()}
        self.memory.write_text(json.dumps(saved))
        views = {n: self.view(n) for n in (*range(2, 4 * ar.MAX_ENRICHED), 501)}
        views |= {n: self.view(n, key="Alg.1.2") for n in (1, 502)}
        source = Repeating(views, dict.fromkeys(views, "2026-12-01T00:00:01Z"))
        source.settled = False
        cited = {str(n) for n in range(601, 601 + ar.MAX_ENRICHED // 4)}  # none of which can be read yet
        ar.landings(source, self.chosen, self.memory, cited)
        first = {n for n, _ in source.viewed}
        self.assertEqual((len(source.viewed), len(first)), (ar.MAX_ENRICHED, ar.MAX_ENRICHED))
        self.assertLessEqual({*kept, *map(int, cited)}, first)
        # A read that failed once does not wait for the end of the backlog.
        source.views = views | {int(n): self.view(int(n)) for n in cited}
        facts = ar.landings(source, self.chosen, self.memory, cited)
        self.assertLessEqual({*kept, *map(int, cited)}, {f["number"] for f in facts})
        # Nor does the backlog wait for reads that keep failing, however many.
        cited, source.viewed = {str(n) for n in range(701, 701 + 2 * ar.MAX_ENRICHED)}, []
        ar.landings(source, self.chosen, self.memory, cited)
        self.assertEqual(sum(n > 700 for n, _ in source.viewed), ar.MAX_ENRICHED // 2)
        self.assertEqual(sum(n < 500 for n, _ in source.viewed), ar.MAX_ENRICHED // 2)

    def test_a_marker_corrected_to_partial_stays_partial_after_it_leaves_the_listing(self):
        ar.landings(Source(merged_rows=[self.merged(42)], views={42: self.view(42)}), self.chosen, self.memory)
        facts = ar.landings(Source(merged_rows=[self.merged(42)]), self.chosen, self.memory)
        self.assertEqual(self.judged(facts, 42, "1" * 64)[0], "done")
        # The pull request's body is edited to a partial marker; the next listing shows it.
        corrected = self.merged(42, partial=True)
        facts = ar.landings(Source(merged_rows=[corrected]), self.chosen, self.memory)
        self.assertEqual(self.judged(facts, 42, "1" * 64)[0], "open")
        facts, source = self.aged_out({42})
        self.assertEqual(source.viewed, [])
        self.assertEqual(self.judged(facts, 42, "1" * 64)[0], "open")
        (kept,) = [f for f in facts if f["number"] == 42]
        self.assertEqual(kept["revision"], self.landed)

    def test_a_marker_corrected_to_full_stays_due_after_it_leaves_the_listing(self):
        partial = self.merged(42, partial=True)
        ar.landings(Source(merged_rows=[partial], views={42: self.view(42)}), self.chosen, self.memory)
        facts = ar.landings(Source(merged_rows=[partial]), self.chosen, self.memory)
        self.assertFalse(self.judged(facts, 42, "2" * 64)[2])
        facts = ar.landings(Source(merged_rows=[self.merged(42)]), self.chosen, self.memory)
        self.assertEqual(self.judged(facts, 42, "2" * 64), ("open", "declaration-changed", True))
        facts, _ = self.aged_out()
        self.assertEqual(self.judged(facts, 42, "2" * 64), ("open", "declaration-changed", True))

    def test_a_removed_marker_is_no_evidence_after_it_leaves_the_listing(self):
        ar.landings(Source(merged_rows=[self.merged(42)], views={42: self.view(42)}), self.chosen, self.memory)
        removed = dict(self.merged(42), body="Work.\n")
        facts = ar.landings(Source(merged_rows=[removed]), self.chosen, self.memory)
        self.assertNotEqual(self.judged(facts, 42, "1" * 64)[0], "done")
        facts, source = self.aged_out({42})
        self.assertEqual(source.viewed, [])
        self.assertEqual([f for f in facts if f["number"] == 42], [])
        self.assertNotEqual(self.judged(facts, 42, "1" * 64)[0], "done")
        self.assertEqual(json.loads(self.memory.read_text())["kept"][f"{TAUCETI}#42"]["markers"], [])

    def test_a_kept_landing_is_reread_when_stale_and_a_failed_read_leaves_it_as_kept(self):
        ar.landings(Source(merged_rows=[self.merged(42)], views={42: self.view(42)}), self.chosen, self.memory)
        before = json.loads(self.memory.read_text())["kept"][f"{TAUCETI}#42"]
        with patch.object(ar, "REREAD_S", 0):
            facts, source = self.aged_out({42})  # no view of #42: the read fails
            self.assertEqual(source.viewed, [(42, tuple(ar._VIEW_FIELDS))])
            self.assertEqual(json.loads(self.memory.read_text())["kept"][f"{TAUCETI}#42"], before)
            self.assertEqual(self.judged(facts, 42, "1" * 64)[0], "done")
            # A view without a body is no observation either.
            source = Source(views={42: {"number": 42, "state": "MERGED"}})
            facts = ar.landings(source, self.chosen, self.memory, {42})
            self.assertEqual(json.loads(self.memory.read_text())["kept"][f"{TAUCETI}#42"], before)
            self.assertEqual(self.judged(facts, 42, "1" * 64)[0], "done")
            # Edited while out of the listing, the body is seen on the next read.
            edited = self.view(42, body=self.merged(42, partial=True)["body"], mergeCommit=None)
            source = Source(views={42: edited})
            facts = ar.landings(source, self.chosen, self.memory, {42})
            self.assertEqual(self.judged(facts, 42, "1" * 64)[0], "open")
            (kept,) = [f for f in facts if f["number"] == 42]
            self.assertEqual(kept["revision"], self.landed)
        facts, source = self.aged_out({42})
        self.assertEqual(source.viewed, [])
        self.assertEqual(self.judged(facts, 42, "1" * 64)[0], "open")

    def test_rebuilds_and_landing_commits_share_one_read_budget_across_rounds(self):
        listed = [self.merged(n) for n in (10, 11, 12)]
        views = {n: self.view(n) for n in (1, 2, 3, 10, 11, 12)}
        cited = {1, 2, 3, 4}  # 4 cannot be read

        def round_reads():
            source = Source(merged_rows=listed, views=views)
            facts = ar.landings(source, self.chosen, self.memory, cited)
            return [n for n, _ in source.viewed], sorted(f["number"] for f in facts if f.get("revision"))

        with patch.object(ar, "MAX_ENRICHED", 4):
            self.assertEqual(round_reads(), ([1, 2, 3, 4], [1, 2, 3]))
            self.assertEqual(round_reads(), ([10, 11, 12, 4], [1, 2, 3, 10, 11, 12]))
            self.assertEqual(round_reads(), ([4], [1, 2, 3, 10, 11, 12]))

    def test_stale_rows_that_keep_failing_do_not_crowd_out_a_readable_one(self):
        from tauceti_worker.targets import MERGED_LIMIT, MergedPRs

        count = ar.MAX_ENRICHED + 1
        # #1–#40 land work on another section of the goal, #41 on the judged one.
        rows = [self.merged(n, key="Alg.1.2") for n in range(1, count)] + [self.merged(count)]
        views = {n: self.view(n) for n in range(1, count + 1)}
        newer = [self.merged(1000 + n, key=f"Geo.1.{n}", focus="Geo") for n in range(MERGED_LIMIT)]
        start = 1_800_000_000

        def round_at(at, merged_rows, views):
            source = Source(merged_rows=merged_rows, views=views)
            with patch.object(ar.time, "time", return_value=at):
                facts = ar.landings(source, self.chosen, self.memory)
            return facts, sorted(n for n, _ in source.viewed)

        # Two listed rounds resolve every landing commit; then the listing moves on.
        round_at(start, rows, views)
        facts, _ = round_at(start + 60, rows, views)
        self.assertTrue(all("revision" in f for f in facts))
        self.assertEqual(self.judged(facts, count, "1" * 64)[0], "done")
        # #1–#40 cannot be read any more; #41's body was corrected to a partial marker.
        corrected = {count: self.view(count, body=self.merged(count, partial=True)["body"])}
        aged = MergedPRs(newer, complete=False)
        facts, viewed = round_at(start + 2 * ar.REREAD_S, aged, corrected)
        self.assertEqual(viewed, list(range(1, count)))
        self.assertEqual(self.judged(facts, count, "1" * 64)[0], "done")
        facts, viewed = round_at(start + 4 * ar.REREAD_S, aged, corrected)
        self.assertEqual(viewed, [*range(1, count - 1), count])
        self.assertEqual(self.judged(facts, count, "1" * 64)[0], "open")
        # The failed reads kept every row as last observed.
        kept = json.loads(self.memory.read_text())["kept"]
        self.assertEqual(sum(bool(kept[f"{TAUCETI}#{n}"]["markers"]) for n in range(1, count)), count - 1)
        self.assertEqual(sum("revision" in f for f in facts if f["number"] < count), count - 1)


class Choosing(unittest.TestCase):
    def ctx(self, **extra):
        pair = cr.Pair("Alg", "Alg.1.1", 1, FP)
        old = cr.Pair("Alg", "Alg.1.1", 1, OLD)
        credits = {
            "c" * 40: (pair, cr.Record("c" * 40, {"author": "writer"})),
            "d" * 40: (old, cr.Record("d" * 40, {"author": "writer"})),
            "e" * 40: (pair, cr.Record("e" * 40, {"author": "Auditor"})),
        }
        return ar.Context(login="auditor", credits=credits, area_of={"Alg.1.1": "Alg"}, **extra)

    def entry(self, *evidence, key="Alg.1.1", reason="unconfirmed-credit", **extra):
        return {
            "key": key,
            "fp": FP,
            "fp_rule": 1,
            "reason": reason,
            "evidence": [{"kind": k, "ref": r} for k, r in evidence],
            **extra,
        }

    def test_entries_the_audit_command_cannot_take_are_named(self):
        ctx, now = self.ctx(), time.time()
        self.assertIsNone(ar.skip_reason(self.entry(("credit", "c" * 40), ("marker", "10")), ctx, now))
        self.assertIn("only unreadable credit chains (1)", ar.skip_reason(self.entry(chains=["refs/x"]), ctx, now))
        self.assertEqual(ar.skip_reason(self.entry(marks=["m"]), ctx, now), "no evidence an assessment can cite")
        many = self.entry(*(("marker", str(n)) for n in range(21)))
        self.assertIn("21 pieces of evidence", ar.skip_reason(many, ctx, now))
        # A credit recorded at an earlier fingerprint of the section is cited like any other.
        self.assertIsNone(ar.skip_reason(self.entry(("credit", "d" * 40)), ctx, now))
        self.assertIn("not in the claims clone", ar.skip_reason(self.entry(("credit", "f" * 40)), ctx, now))
        self.assertEqual(
            ar.skip_reason(self.entry(("marker", "1")), self.ctx(open_areas={"Alg": [pull(7)]}), now),
            "an assessment pull request for Alg is open (#7)",
        )
        # A malformed chain with readable evidence is audited on that evidence, without its chains.
        chained = self.entry(("marker", "10"), chains=["refs/x"], marks=["m"])
        self.assertIsNone(ar.skip_reason(chained, ctx, now))
        self.assertEqual(
            set(ar.queue_entry_file(chained)["entries"][0]), {"key", "fp", "fp_rule", "reason", "evidence"}
        )

    def test_a_given_up_entry_waits_a_day_unless_its_evidence_changes(self):
        tmp = Path(tempfile.mkdtemp(prefix="audit-give-up-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg, now = SimpleNamespace(state=tmp), time.time()
        entry = self.entry(("marker", "10"))
        ar.record_give_up(cfg, entry, "refused", now)
        ctx = self.ctx(given_up=ar.given_up(cfg))
        self.assertIn("given up until", ar.skip_reason(entry, ctx, now))
        self.assertIsNone(ar.skip_reason(self.entry(("marker", "10"), ("marker", "11")), ctx, now))
        self.assertIsNone(ar.skip_reason(entry, ctx, now + ar.GIVE_UP_S + 1))

    def not_assessed(self, *refs, at, revision="1" * 40, verdict="not-assessed", ident="a"):
        return {
            "id": ident * 64,
            "section": {"focus": "Alg", "id": "Alg.1.1"},
            "fp": FP,
            "fp_rule": 1,
            "revision": revision,
            "evidence": [{"kind": "marker", "ref": r} for r in refs],
            "verdict": verdict,
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)),
        }

    def held(self, now, records, *refs, landed=(), fp=FP):
        section = aq.Section(key="Alg.1.1", area="Alg", fp=fp, fp_rule=1, archived=False)
        ctx = self.ctx(
            unanswered=ar.unanswered_assessments([section], records),
            landed={"Alg.1.1": list(landed)},
            positions={"1" * 40: 5, "2" * 40: 8},
        )
        why = ar.skip_reason(self.entry(*(("marker", r) for r in refs)), ctx, now)
        self.assertTrue(why is None or why.startswith("answered not-assessed on this evidence"), why)
        return why is not None

    def test_a_not_assessed_section_waits_until_its_question_changes(self):
        now = time.time()
        one = [self.not_assessed("10", "11", at=now - aq.DAY_S)]
        self.assertTrue(self.held(now, one, "11", "10"))
        for refs in (("10", "11", "12"), ("10",), ("10", "12")):
            self.assertFalse(self.held(now, one, *refs), refs)
        # Context: a landing after the revision judged at, not one before it or of unknown position.
        self.assertTrue(self.held(now, one, "10", "11", landed=[("9", 5), ("8", None)]))
        self.assertFalse(self.held(now, one, "10", "11", landed=[("9", 6)]))
        self.assertTrue(self.held(now + ar.NOT_ASSESSED_HOLD_S - 2 * aq.DAY_S, one, "10", "11"))
        self.assertFalse(self.held(now + ar.NOT_ASSESSED_HOLD_S, one, "10", "11"))
        self.assertFalse(self.held(now, one, "10", "11", fp="b" * 12))

    def test_a_later_verdict_ends_the_wait_and_workers_with_different_views_do_not_alternate(self):
        now = time.time()
        first = self.not_assessed("10", at=now - 3 * aq.DAY_S)
        decided = self.not_assessed("10", at=now - 2 * aq.DAY_S, verdict="rejects", ident="b")
        self.assertFalse(self.held(now, [decided, first], "10"))
        second = self.not_assessed("10", "11", at=now - aq.DAY_S, revision="2" * 40, ident="c")
        for refs in (("10",), ("10", "11")):
            self.assertTrue(self.held(now, [second, first], *refs, landed=[("9", 8)]), refs)

    def test_context_is_bounded_newest_first_without_the_evidence(self):
        section = aq.Section(key="Alg.1.1", area="Alg", fp=FP, fp_rule=1, archived=False)
        rows = [
            {"number": n, "state": "MERGED", "baseRefName": "main", "verified": True, "revision": f"{n:040x}"}
            | {"body": marker_body("Alg.1.1")}
            for n in range(1, 41)
        ]
        rows[0]["state"] = "OPEN"
        positions = {f"{n:040x}": n for n in range(1, 40)}
        documented = f"{35:040x}"
        undocumented = ar.undocumented_evidence(rows, {}, positions, documented)
        landed = ar.section_landings([section], rows, "main", positions, undocumented, documented)
        sent = ar.evidence_file({"key": "Alg.1.1", "evidence": []}, self.ctx(landed=landed), [])["context"]
        self.assertEqual([e["ref"] for e in sent], [str(n) for n in range(35, 35 - ar.MAX_CONTEXT, -1)])
        self.assertEqual(landed["Alg.1.1"][-2:], [("2", 2), ("40", None)])
        source = SimpleNamespace(pr_view=lambda n, fields: {"title": "t", "body": "b"}, repo=TAUCETI)
        cited = {"key": "Alg.1.1", "evidence": [{"kind": "marker", "ref": "35"}]}
        sent = ar.evidence_file(cited, self.ctx(landed=landed), [source])["context"]
        self.assertEqual([e["ref"] for e in sent], [str(n) for n in range(34, 34 - ar.MAX_CONTEXT, -1)])

    def test_within_a_reason_entries_citing_this_accounts_credits_come_last(self):
        own = self.entry(("credit", "e" * 40), key="A")
        other = self.entry(("credit", "c" * 40), key="B")
        marker = self.entry(("marker", "1"), key="C", reason="unreviewed-marker")
        self.assertEqual([e["key"] for e in ar.prefer_independent([own, other, marker], self.ctx())], ["B", "A", "C"])
        self.assertEqual([e["key"] for e in ar.prefer_independent([marker, own], self.ctx())], ["C", "A"])


class CommandLines(unittest.TestCase):
    def test_the_pinned_progress_build_runs_the_audit_command(self):
        from tauceti_worker.survey import progress_argv

        with patch.dict(os.environ, {"TAUCETI_AUDIT_TOOL": ""}):
            self.assertEqual(
                ar.tool_argv(Path("/state"), "check", "--plan", "p"),
                progress_argv(Path("/state"), "audit", "check", "--plan", "p"),
            )
        with patch.dict(os.environ, {"TAUCETI_AUDIT_TOOL": "/opt/progress/bin/tauceti-progress --flag"}):
            self.assertEqual(
                ar.tool_argv(Path("/state"), "check"),
                ["/opt/progress/bin/tauceti-progress", "--flag", "audit", "check"],
            )


def fork_pages(fork=None, login="auditor"):
    """GitHub's answer to `github_forks.discover`: the account's repositories and the upstream."""
    node = {
        "id": "R_fork",
        "name": (fork or "/").split("/")[1],
        "nameWithOwner": fork,
        "isFork": True,
        "isArchived": False,
        "isLocked": False,
        "viewerPermission": "ADMIN",
        "owner": {"login": login},
        "parent": {"id": "R_up", "nameWithOwner": "Owner/Roadmap", "parent": None},
    }
    repositories = {"nodes": [node] if fork else [], "pageInfo": {"hasNextPage": False, "endCursor": None}}
    repository = {"id": "R_up", "nameWithOwner": "Owner/Roadmap", "isPrivate": False}
    return [{"data": {"viewer": {"login": login, "repositories": repositories}, "repository": repository}}]


class Publication(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="audit-publish-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.fork = self.tmp / "auditor" / "Roadmap-1"
        self.fork.parent.mkdir()
        git("init", "-q", "--bare", str(self.fork))
        self.clone = self.tmp / "clone"
        git("init", "-q", "-b", "assess/1234567/Alg", str(self.clone))
        git("commit", "-q", "--allow-empty", "-m", "Assess", cwd=self.clone)
        self.calls = []
        self.forks = [fork_pages("auditor/Roadmap-1")]

    def gh(self, rows=None):
        def run(args):
            self.calls.append(args)
            out = {
                "api": json.dumps(self.forks.pop(0) if len(self.forks) > 1 else self.forks[0]),
                "pr list": json.dumps(rows or []),
                "pr create": "https://github.com/Owner/Roadmap/pull/5\n",
            }
            key = "api" if args[0] == "api" else " ".join(args[:2])
            return subprocess.CompletedProcess(args, 0, out.get(key, ""), "")

        return run

    def test_a_branch_is_pushed_to_the_accounts_fork_and_its_pull_request_opened(self):
        roadmap = ar.GitHubRoadmap("Owner/Roadmap", base_url=f"file://{self.tmp}")
        with (
            patch.object(roadmap, "_gh", self.gh()),
            patch("tauceti_worker.github.can_push", lambda repo: False),
        ):
            url = roadmap.publish(self.clone, "assess/1234567/Alg", "Assess Alg.1.1 at 1234567", "body", "auditor")
        self.assertEqual(url, "https://github.com/Owner/Roadmap/pull/5")
        # The account's renamed fork is found by ancestry, and none is made.
        found, listing, create = self.calls
        self.assertEqual(found[:2], ["api", "graphql"])
        self.assertEqual(listing[:2], ["pr", "list"])
        body_file = create[-1]
        self.assertEqual(
            create,
            [
                "pr",
                "create",
                "--repo",
                "Owner/Roadmap",
                "--base",
                "main",
                "--head",
                "auditor:assess/1234567/Alg",
                "--title",
                "Assess Alg.1.1 at 1234567",
                "--body-file",
                body_file,
            ],
        )
        self.assertFalse(Path(body_file).exists())
        self.assertEqual(
            git("--git-dir", str(self.fork), "rev-parse", "assess/1234567/Alg"),
            git("rev-parse", "HEAD", cwd=self.clone),
        )

    def test_of_two_publishers_of_one_area_the_second_push_fails_and_the_first_stays(self):
        # Both pass the open pull request check before either pushes: the reviewer's interleaving,
        # as when the area lease is not shared.
        canonical = self.tmp / "Owner" / "Roadmap"
        canonical.parent.mkdir()
        git("init", "-q", "--bare", str(canonical))
        branch, prs = "assess/1234567/Alg", []

        def gh(args):
            self.calls.append(args)
            if args[:2] == ["pr", "list"]:
                return subprocess.CompletedProcess(args, 0, json.dumps(prs), "")
            if args[:2] == ["pr", "create"]:
                head = args[args.index("--head") + 1].split(":")[1]
                prs.append({"number": len(prs) + 1, "headRefName": head, "title": args[args.index("--title") + 1]})
                return subprocess.CompletedProcess(args, 0, f"https://forge.invalid/pull/{len(prs)}\n", "")
            return subprocess.CompletedProcess(args, 1, "", "unexpected")

        clones = {}
        for name in ("a", "b"):
            clones[name] = self.tmp / f"clone-{name}"
            git("init", "-q", "-b", branch, str(clones[name]))
            git("commit", "-q", "--allow-empty", "-m", f"Assess by {name}", cwd=clones[name])
        a = ar.GitHubRoadmap("Owner/Roadmap", base_url=f"file://{self.tmp}")
        b = ar.GitHubRoadmap("Owner/Roadmap", base_url=f"file://{self.tmp}")
        read, waiting = a._remote_oid, [b]

        def interleaved(url, ref):
            expected = read(url, ref)
            while waiting:
                waiting.pop().publish(clones["b"], branch, "Assess Alg.1.2 at 1234567", "body", "auditor")
            return expected

        with (
            patch.object(a, "_gh", gh),
            patch.object(b, "_gh", gh),
            patch.object(a, "_remote_oid", interleaved),
            patch("tauceti_worker.github.can_push", lambda repo: True),
            self.assertRaisesRegex(ar.Contended, "written by another publisher"),
        ):
            a.publish(clones["a"], branch, "Assess Alg.1.1 at 1234567", "body", "auditor")
        self.assertEqual(
            git("--git-dir", str(canonical), "rev-parse", branch), git("rev-parse", "HEAD", cwd=clones["b"])
        )
        self.assertEqual([(p["headRefName"], p["title"]) for p in prs], [(branch, "Assess Alg.1.2 at 1234567")])
        # Under the lease, a publisher that comes second sees the open pull request and pushes nothing.
        with (
            patch.object(a, "_gh", gh),
            patch("tauceti_worker.github.can_push", lambda repo: True),
            self.assertRaisesRegex(ar.Contended, "pull request for Alg is open"),
        ):
            a.publish(clones["a"], branch, "Assess Alg.1.1 at 1234567", "body", "auditor")
        self.assertEqual(
            git("--git-dir", str(canonical), "rev-parse", branch), git("rev-parse", "HEAD", cwd=clones["b"])
        )

    def test_a_missing_fork_is_made_once_and_waited_for(self):
        roadmap = ar.GitHubRoadmap("Owner/Roadmap")
        self.forks = [fork_pages(), fork_pages(), fork_pages("auditor/Roadmap")]
        with (
            patch.object(roadmap, "_gh", self.gh()),
            patch("tauceti_worker.github.can_push", lambda repo: None),
            patch.object(ar.time, "sleep"),
        ):
            self.assertEqual(roadmap.push_repository("Auditor"), "auditor/Roadmap")
            self.assertEqual(
                [c for c in self.calls if c[0] == "repo"], [["repo", "fork", "Owner/Roadmap", "--clone=false"]]
            )
            with self.assertRaisesRegex(Die, "no fork of Owner/Roadmap under someone"):
                roadmap.push_repository("someone")

    def test_a_pull_request_is_published_by_its_head_commit(self):
        roadmap = ar.GitHubRoadmap("Owner/Roadmap")
        rows = [
            {"number": 4, "url": "https://github.com/Owner/Roadmap/pull/4", "headRefOid": "a" * 40},
            {"number": 5, "url": "https://github.com/Owner/Roadmap/pull/5", "headRefOid": "b" * 40},
        ]
        with patch.object(roadmap, "_gh", self.gh(rows)):
            self.assertEqual(roadmap.find_published("assess/1234567/Alg", "b" * 40), rows[1]["url"])
            self.assertIsNone(roadmap.find_published("assess/1234567/Alg", "c" * 40))
        self.assertIn("all", self.calls[0])

    def test_open_assessment_pull_requests_of_any_account_are_read_by_area(self):
        roadmap = ar.GitHubRoadmap("Owner/Roadmap")
        rows = [
            {"number": 9, "headRefName": "assess/1234567/Alg"},
            {
                "number": 3,
                "headRefName": "assess/abc1234/Alg",
                "headRefOid": "c" * 40,
                "author": {"login": "other"},
                "createdAt": "2026-12-20T00:00:00Z",
            },
            {"number": 4, "headRefName": "progress/x"},
            {"number": 5, "headRefName": "assess/Num"},
        ]
        with patch.object(roadmap, "_gh", self.gh(rows)):
            self.assertEqual(
                roadmap.open_assessments(), {"Alg": [pull(3, created=1797724800), pull(9, "", commit=None)]}
            )
        self.assertEqual(
            self.calls,
            [
                [
                    "pr",
                    "list",
                    "--repo",
                    "Owner/Roadmap",
                    "--state",
                    "open",
                    "--limit",
                    "1000",
                    "--json",
                    "number,headRefName,headRefOid,author,createdAt",
                ]
            ],
        )

    def test_another_accounts_open_assessment_skips_its_area_only(self):
        roadmap = ar.GitHubRoadmap("Owner/Roadmap")
        # Opened by another account from its fork: the listing carries the head branch without the owner.
        rows = [{"number": 12, "headRefName": "assess/abc1234/Alg"}]
        with patch.object(roadmap, "_gh", self.gh(rows)):
            ctx = ar.Context(
                login="auditor",
                area_of={"Alg.1.1": "Alg", "Num.2.1": "Num"},
                open_areas=roadmap.open_assessments(),
            )
        now = time.time()

        def entry(key):
            return {
                "key": key,
                "fp": FP,
                "fp_rule": 1,
                "reason": "unreviewed-marker",
                "evidence": [{"kind": "marker", "ref": "1"}],
            }

        self.assertEqual(ar.skip_reason(entry("Alg.1.1"), ctx, now), "an assessment pull request for Alg is open (#12)")
        self.assertIsNone(ar.skip_reason(entry("Num.2.1"), ctx, now))

    def test_a_cut_listing_of_open_pull_requests_fails_the_round(self):
        roadmap = ar.GitHubRoadmap("Owner/Roadmap")
        rows = [{"number": n, "headRefName": f"x/{n}"} for n in range(ar.OPEN_LIST_LIMIT)]
        with patch.object(roadmap, "_gh", self.gh(rows)), self.assertRaisesRegex(Die, "the listing is cut"):
            roadmap.open_assessments()


class Configuration(unittest.TestCase):
    def test_workers_toml_keys_reach_the_worker_command_line(self):
        from tauceti_worker.worker_manager import WorkersError, WorkerSpec

        spec = WorkerSpec.from_dict({"id": "w", "audits": True, "audits_per_day": 12, "only": ["audit"]}, 0)
        self.assertEqual(spec.as_dict()["audits"], True)
        self.assertEqual(spec.as_dict()["audits_per_day"], 12)
        argv = spec.work_argv()
        self.assertIn("--audits", argv)
        self.assertEqual(argv[argv.index("--audits-per-day") + 1], "12")
        self.assertNotIn("audits", WorkerSpec.from_dict({"id": "w"}, 0).as_dict())
        for bad in (-1, "3", True):
            with self.assertRaises(WorkersError):
                WorkerSpec.from_dict({"id": "w", "audits_per_day": bad}, 0)

    def test_the_cli_takes_audit_as_a_task(self):
        from tauceti_worker.cli import parse_only, resolve_tasks

        self.assertEqual(parse_only(["review,audit"]), ["review", "audit"])
        self.assertEqual(resolve_tasks(["audit,review"], ["review"]), ["audit"])

    def test_audit_goals(self):
        from tauceti_worker.config import audit_goals

        with patch.dict(os.environ, {"TAUCETI_AUDIT_GOALS": " B, A ,,A "}):
            self.assertEqual(audit_goals(), ["A", "B"])
        with patch.dict(os.environ, {"TAUCETI_AUDIT_GOALS": " "}):
            self.assertIsNone(audit_goals())


class ClosedPages(unittest.TestCase):
    """`GitHub.closed_prs_after` on GraphQL answers."""

    def page(self, rows, more=True):
        edges = [
            {"cursor": f"c{n}", "node": {"number": n, "title": title, "body": "", "state": state, "updatedAt": at}}
            for n, title, state, at in rows
        ]
        connection = {"pageInfo": {"hasNextPage": more}, "edges": edges}
        return json.dumps({"data": {"repository": {"pullRequests": connection}}})

    def read(self, stdout, cursor=None, returncode=0):
        self.calls = []

        def gh(args):
            self.calls.append(args)
            return subprocess.CompletedProcess(args, returncode, stdout, "HTTP 502")

        source = GitHub(TAUCETI)
        with patch.object(source, "_gh", gh):
            return source.closed_prs_after(cursor, before=ar.aq._epoch("2026-12-02T00:00:00Z"))

    def test_the_cursor_stops_at_the_last_settled_row(self):
        old, new = "2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z"
        rows = [(1, "a", "MERGED", old), (2, "[Merged by Bors] - b", "CLOSED", old), (3, "c", "CLOSED", old)]
        landed, cursor, more = self.read(self.page(rows), "c0")
        self.assertEqual(([d["number"] for d in landed], cursor, more), ([1, 2], "c3", True))
        self.assertIn("cursor=c0", self.calls[0])
        landed, cursor, more = self.read(self.page([*rows, (4, "d", "MERGED", new)]))
        self.assertEqual(([d["number"] for d in landed], cursor, more), ([1, 2, 4], "c3", False))
        self.assertEqual([d["updatedAt"] for d in landed], [old, old, new])
        self.assertEqual(self.read(self.page([], more=False), "c3"), ([], "c3", False))

    def test_a_page_that_cannot_be_read_raises(self):
        for stdout, rc in (("", 1), ("{}", 0), ('{"errors": [1], "data": {}}', 0), ("<html>", 0)):
            with self.subTest(stdout), self.assertRaises(GitHubError):
                self.read(stdout, returncode=rc)


if __name__ == "__main__":
    unittest.main()
