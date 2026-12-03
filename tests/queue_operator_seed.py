#!/usr/bin/env python3
"""`tauceti-queue seed-outputs`: an operator's verified build reaches the repair cache only when it qualifies.

The properties that matter:

* only a committed checkout (at `--revision` when given) with a platform-independent layout qualifies;
* `lake build --no-build` must pass (the build is complete and succeeded) before anything is written;
* outputs that differ from their traces or names are refused;
* a qualifying build's outputs are uploaded under its commit, then the queue is asked to record the seed;
* nothing is uploaded or recorded when a check fails, and a dry run uploads and records nothing;
* `seed.json` records who seeded what, and how far it got.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from queue_repair_upload import BASE, CURL, REPO  # noqa: E402

from tauceti_queue import operator_seed, repair_publish  # noqa: E402

# A stand-in `lake`: `build --no-build` exits $NO_BUILD_STATUS; `build --rehash -o MAP` writes a map of
# two modules and their archives into $LAKE_CACHE_DIR; `cache stage MAP STAGE` copies them, as Lake does.
LAKE = r"""#!/usr/bin/env python3
import json, os, shutil, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ["LAKE_CALLS"], "a") as log:
    log.write(" ".join(args) + "\n")
if args[:2] == ["build", "--no-build"]:
    sys.exit(int(os.environ.get("NO_BUILD_STATUS", "0")))
if args[:2] == ["build", "--rehash"]:
    cache = Path(os.environ["LAKE_CACHE_DIR"]) / "artifacts"
    cache.mkdir(parents=True, exist_ok=True)
    rows = ['"2026-03-17"']
    for i, h in enumerate(["00aa00aa00aa00aa", "11bb11bb11bb11bb"]):
        (cache / f"{h}.ltar").write_bytes(h.encode() * 4)
        rows.append(json.dumps([f"{i:016x}", f"{h}.ltar"]))
    mapping = Path(args[args.index("-o") + 1])
    mapping.parent.mkdir(parents=True, exist_ok=True)
    mapping.write_text("\n".join(rows) + "\n")
    if os.environ.get("TOUCH_TREE"):
        Path("Tracked.lean").write_text("changed while checked\n")
    sys.exit(0)
if args[:2] == ["cache", "stage"]:
    mapping, stage = Path(args[2]), Path(args[3])
    stage.mkdir(parents=True)
    shutil.copyfile(mapping, stage / "outputs.jsonl")
    for line in mapping.read_text().splitlines()[1:]:
        name = json.loads(line)[1]
        shutil.copyfile(Path(os.environ["LAKE_CACHE_DIR"]) / "artifacts" / name, stage / name)
    sys.exit(0)
sys.exit(2)
"""


class Seed(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.build = self.root / "tc-bump-lead"
        self.build.mkdir()
        (self.build / "lakefile.toml").write_text('name = "TauCeti"\nplatformIndependent = true\n')
        (self.build / "lean-toolchain").write_text("leanprover/lean4:v4.37.0-rc1\n")
        (self.build / "Tracked.lean").write_text("def x := 1\n")
        (self.build / ".gitignore").write_text(".lake/\n")
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "build")
        self.revision = self.git("rev-parse", "HEAD").strip()
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for name, text in (("lake", LAKE), ("curl", CURL)):
            path = bin_dir / name
            path.write_text(text)
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        self.bucket = self.root / "bucket"
        self.bucket.mkdir()
        self.saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self.saved)))
        os.environ.update(LAKE_CALLS=str(self.root / "lake-calls"), CURL=str(bin_dir / "curl"), BUCKET=str(self.bucket))
        key = self.root / "key"
        key.write_text("id:secret\n")
        self.settings = repair_publish.Settings(
            url="https://repair-cache.example", upload_url=BASE, key_file=key, upload_record="off"
        )
        self.registered: list[dict] = []
        self.answer = {"seeded": True, "operator": "kim-em"}

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.build), *args], capture_output=True, text=True, check=True).stdout

    def register(self, body):
        self.registered.append(body)
        return self.answer

    def seed(self, logdir="log", damaged=lambda build, env: [], **options):
        return operator_seed.run(
            self.build,
            batch_id=1492,
            logdir=self.root / logdir,
            settings=self.settings,
            register=self.register,
            operator="kim",
            lake=(str(self.root / "bin/lake"),),
            damaged=damaged,
            **options,
        )

    def record(self, logdir="log"):
        return json.loads((self.root / logdir / "seed.json").read_text())

    def uploaded(self):
        return sorted(
            str(p.relative_to(self.bucket)) for p in self.bucket.rglob("*") if p.is_file() and p.name != "requests.log"
        )

    def test_a_qualifying_build_is_uploaded_under_its_commit_and_recorded(self):
        record = self.seed(revision=self.revision, note="bump lead")
        self.assertEqual(record["staged"]["revision"], self.revision)
        self.assertEqual((record["staged"]["artifacts"], record["staged"]["modules"]), (2, 2))
        self.assertEqual(
            self.uploaded(),
            [
                f"artifacts/{REPO}/00aa00aa00aa00aa.art",
                f"artifacts/{REPO}/11bb11bb11bb11bb.art",
                f"revisions/{REPO}/tc/leanprover--lean4---v4.37.0-rc1/{self.revision}.jsonl",
            ],
        )
        self.assertEqual(
            self.registered,
            [
                {
                    "batch_id": 1492,
                    "revision": self.revision,
                    "toolchain": "leanprover/lean4:v4.37.0-rc1",
                    "artifacts": 2,
                    "note": "bump lead",
                }
            ],
        )
        saved = self.record()
        self.assertEqual(
            (saved["operator"], saved["batch_id"], saved["registered"]["operator"]), ("kim", 1492, "kim-em")
        )
        self.assertIn("seeded batch 1492", saved["result"])
        calls = (self.root / "lake-calls").read_text().splitlines()
        self.assertEqual(
            [c.split()[:2] for c in calls], [["build", "--no-build"], ["build", "--rehash"], ["cache", "stage"]]
        )
        # The private cache and stage are not kept.
        self.assertFalse((self.root / "log/cache").exists() or (self.root / "log/stage").exists())

    def refused(self, message, logdir="log", **options):
        with self.assertRaises(operator_seed.SeedError) as caught:
            self.seed(logdir=logdir, **options)
        self.assertIn(message, str(caught.exception))
        self.assertEqual(self.uploaded(), [])
        self.assertEqual(self.registered, [])
        self.assertIn(message, self.record(logdir)["error"])

    def test_an_incomplete_or_failed_build_is_refused_before_anything_is_written(self):
        os.environ["NO_BUILD_STATUS"] = "1"
        self.refused("`lake build --no-build` failed")
        self.assertEqual(len((self.root / "lake-calls").read_text().splitlines()), 1)

    def test_uncommitted_or_other_commits_and_unsupported_layouts_are_refused(self):
        self.refused("is at", logdir="a", revision="0" * 40)
        (self.build / "Tracked.lean").write_text("edited\n")
        self.refused("tracked changes", logdir="b")
        self.git("checkout", "-q", "--", "Tracked.lean")
        (self.build / "lakefile.toml").write_text('name = "TauCeti"\n')
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "layout")
        self.refused("not platform-independent", logdir="c")

    def test_a_tree_that_changes_while_checked_is_refused(self):
        os.environ["TOUCH_TREE"] = "1"
        self.refused("changed while it was checked")

    def test_outputs_that_differ_from_their_traces_are_refused(self):
        self.refused("differ from their traces", damaged=lambda build, env: [{"module": "TauCeti.A"}])

    def test_a_queue_that_does_not_record_the_seed_fails_the_command_before_any_upload(self):
        # The seed is recorded first, so no pool can restore the outputs before the controller keeps them
        # out of attestations.
        self.answer = {"seeded": False, "reason": "batch 1492 is landed"}
        with self.assertRaises(operator_seed.SeedError) as caught:
            self.seed()
        self.assertIn("batch 1492 is landed", str(caught.exception))
        self.assertEqual(self.uploaded(), [])

    def test_archives_another_build_left_are_removed_so_lake_packs_them_afresh(self):
        stale = [self.build / ".lake/build/ir/TauCeti/A.ltar", self.build / ".lake/build/ir/TauCeti/A.ltar.hash"]
        for path in stale:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("from another build")
        self.seed()
        self.assertFalse(any(path.exists() for path in stale))

    def test_a_dry_run_uploads_and_records_nothing(self):
        record = self.seed(dry_run=True)
        self.assertIn("dry run", record["result"])
        self.assertEqual((self.uploaded(), self.registered), ([], []))

    def test_a_used_log_directory_is_refused_and_left_alone(self):
        (self.root / "log/cache").mkdir(parents=True)
        (self.root / "log/cache/keep").write_text("x")
        with self.assertRaises(operator_seed.SeedError):
            self.seed()
        self.assertTrue((self.root / "log/cache/keep").exists())
        with self.assertRaises(operator_seed.SeedError):
            operator_seed.verify_and_stage(self.build, self.root / "log", lake=(str(self.root / "bin/lake"),))
        self.assertEqual(self.registered, [])


if __name__ == "__main__":
    unittest.main()
