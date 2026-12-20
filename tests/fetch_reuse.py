"""A preparation answers `lake cache get` from the host's maps and archives when Lake would add nothing.

A fake `lake cache get` behaves like Lake: it walks `git rev-list HEAD -n <max-revs>` (or takes
`--rev`), uses a revision map already in LAKE_CACHE_DIR or downloads a "published" one (logging the
lookup as Lake does), writes one
mapping per row and downloads the archives it lacks. Every round's private mappings must be the same
whether Lake ran or the host answered.
"""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_worker import agents, cache_storage
from tauceti_worker import expanded_cache as cache

FAKE_LAKE = """#!/usr/bin/env python3
import json, os, shutil, subprocess, sys
from pathlib import Path
a = sys.argv[1:]
with open(os.environ["FAKE_LAKE_LOG"], "a") as log:
    log.write(" ".join(a) + "\\n")
cache = Path(os.environ["LAKE_CACHE_DIR"])
service = Path(os.environ["FAKE_SERVICE"])
maps = cache / "revisions/TauCeti"
def use(rev):
    path = maps / (rev + ".jsonl")
    if not path.is_file():
        print(f"info: TauCeti: downloading build outputs for revision {rev}")
        print(f"  local path: {path}")
        print(f"  remote URL: {os.environ['FAKE_PREFIX']}/{rev}.jsonl")
        if not (service / (rev + ".jsonl")).is_file():
            return None
        maps.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(service / (rev + ".jsonl"), path)
    return path
if "--rev" in a:
    found = use(a[a.index("--rev") + 1])
else:
    n = next(x.split("=", 1)[1] for x in a if x.startswith("--max-revs="))
    revs = subprocess.run(["git", "rev-list", "HEAD", *([] if n == "0" else ["-n", n])],
                          capture_output=True, text=True).stdout.split()
    found = next((p for p in map(use, revs) if p), None)
if found is None:
    print("error: TauCetiProject/TauCeti: no outputs found"); sys.exit(1)
for line in found.read_text().splitlines()[1:]:
    key, archive = json.loads(line)
    out = cache / "outputs/TauCeti" / (key + ".json")
    out.parent.mkdir(parents=True, exist_ok=True)
    row = {"schemaVersion": "2026-03-17", "service": "tauceti-public", "repo": "TauCetiProject/TauCeti", "data": archive}
    out.write_text(json.dumps(row, indent=2))
    art = cache / "artifacts" / archive
    if not art.exists():
        art.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(service / "artifacts" / archive, art)
"""

PREFIX = "https://cache.example/revisions/TauCetiProject/TauCeti/tc/leanprover--lean4---v4.37.0"
SHARED, BRANCH_ONLY, MAIN_ONLY = "a" * 16, "b" * 16, "c" * 16
ARCHIVES = {name: name[0] * 16 + ".ltar" for name in ("1", "2", "3", "4")}


class FetchReuse(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pool = self.root / "pool"
        self.service = self.root / "service"
        self.repo = self.root / "TauCeti"
        self.lake_log = self.root / "lake.log"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        (bin_dir / "lake").write_text(FAKE_LAKE)
        (bin_dir / "lake").chmod(0o755)
        isolation = patch.dict(
            os.environ,
            {
                "TAUCETI_BUILD_CACHE_ROOT": str(self.pool),
                "TAUCETI_ACTIVITY_DIR": str(self.root / "activity"),
                "TAUCETI_SHARED_MATHLIB_ROOT": str(self.root / "mathlib-builds"),
                "HOME": str(self.root / "home"),
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )
        isolation.start()
        self.addCleanup(isolation.stop)
        assert cache.root() == self.pool, "unisolated test"
        cache_storage.initialize(self.pool)
        self.path = f"{bin_dir}:{os.environ['PATH']}"
        self.logs = []
        for module in (cache, agents):
            logger = patch.object(module, "log", side_effect=self.logs.append)
            logger.start()
            self.addCleanup(logger.stop)
        # Expansion needs a real toolchain; these rounds only compare the mappings a fetch leaves.
        expansion = patch.object(cache, "expand")
        expansion.start()
        self.addCleanup(expansion.stop)
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        (self.repo / "lakefile.toml").write_text('name = "TauCeti"\n')
        (self.repo / "lean-toolchain").write_text("leanprover/lean4:v4.37.0\n")
        packages = [dict(name="batteries", rev="0" * 40, url="https://x/b")]  # no Mathlib: no shared view
        (self.repo / "lake-manifest.json").write_text(json.dumps(dict(version="1.1.0", packages=packages)))
        self.main = self.commit("main")
        self.git("update-ref", "refs/remotes/origin/main", self.main)
        self.git("switch", "-q", "-c", "branch")
        self.branch = self.commit("branch")
        # Both maps name SHARED, with different archives: main's fetch runs second and must win.
        self.publish(self.branch, {SHARED: ARCHIVES["1"], BRANCH_ONLY: ARCHIVES["2"]})
        self.publish(self.main, {SHARED: ARCHIVES["3"], MAIN_ONLY: ARCHIVES["4"]})
        for archive in ARCHIVES.values():
            (self.service / "artifacts").mkdir(parents=True, exist_ok=True)
            (self.service / "artifacts" / archive).write_bytes(archive.encode())
            # Expansion publishes every archive it verifies; this fixture's expansion is patched out.
            (self.pool / "archives").mkdir(parents=True, exist_ok=True)
            (self.pool / "archives" / archive).write_bytes(archive.encode())

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
            cwd=self.repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, content):
        (self.repo / "Main.lean").write_text(content)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", content)
        return self.git("rev-parse", "HEAD")

    def publish(self, revision, rows):
        self.service.mkdir(exist_ok=True)
        lines = ['"2026-03-17"', *(json.dumps([key, archive]) for key, archive in rows.items())]
        (self.service / f"{revision}.jsonl").write_text("\n".join(lines) + "\n")

    def lake_runs(self):
        return self.lake_log.read_text().splitlines() if self.lake_log.exists() else []

    def round(self, name, **extra):
        private = self.root / name
        env = {
            **os.environ,
            "PATH": self.path,
            "LAKE_CACHE_DIR": str(private),
            "FAKE_LAKE_LOG": str(self.lake_log),
            "FAKE_SERVICE": str(self.service),
            "FAKE_PREFIX": PREFIX,
            **extra,
        }
        report = {}
        agents.prepare_host_build_caches(self.repo, env, self.root / "logs" / name, report=report)
        folder = private / "outputs/TauCeti"
        mappings = {path.stem: json.loads(path.read_text()) for path in folder.glob("*.json")}
        return mappings, report

    def test_a_second_round_gets_lakes_mappings_without_running_lake(self):
        first, report = self.round("first")
        self.assertEqual(len(self.lake_runs()), 2)  # the branch, then main
        self.assertEqual(report["fetch_reused"], 0)
        self.assertEqual(first[SHARED]["data"], ARCHIVES["3"])  # main's fetch wrote last
        self.assertEqual(set(first), {SHARED, BRANCH_ONLY, MAIN_ONLY})

        second, report = self.round("second")
        self.assertEqual(len(self.lake_runs()), 2, "Lake ran although the host had everything")
        self.assertEqual(report["fetch_reused"], 2)
        self.assertEqual(second, first)
        artifacts = [sorted(p.name for p in (self.root / name / "artifacts").iterdir()) for name in ("first", "second")]
        self.assertEqual(artifacts[1], artifacts[0])
        self.assertEqual(artifacts[0], sorted(ARCHIVES[n] for n in "234"))  # "1" is no mapping's archive

        _, report = self.round("disabled", TAUCETI_CACHE_FETCH_REUSE="0")
        self.assertEqual(len(self.lake_runs()), 4)
        self.assertEqual(report["fetch_reused"], 0)

    def test_lake_writes_after_an_answered_fetch_still_win(self):
        expected, _ = self.round("first")
        # Only the branch fetch can be answered: main's record is gone, so Lake fetches main.
        for record in (self.pool / "fetch-reuse").glob("*.json"):
            if json.loads(record.read_text())["revision"] == self.main:
                record.unlink()
        mappings, report = self.round("second")
        self.assertEqual(report["fetch_reused"], 1)
        self.assertEqual(self.lake_runs()[-1].split()[-3:-2], [self.main])
        self.assertEqual(mappings, expected)

    def test_lake_runs_when_the_host_lacks_an_archive_or_the_workspace_changed(self):
        self.round("first")
        (self.pool / "archives" / ARCHIVES["2"]).unlink()
        _, report = self.round("missing-archive")
        self.assertEqual(report["fetch_reused"], 1)  # main's archives are all on the host
        (self.repo / "lakefile.toml").write_text('name = "TauCeti"\n# changed\n')
        _, report = self.round("changed-workspace")
        self.assertEqual(report["fetch_reused"], 0)

    def test_only_a_map_lake_would_take_is_answered_and_what_lake_would_ask_first_is_named(self):
        download = self.root / "download"
        (download / "revisions/TauCeti").mkdir(parents=True)
        shutil.copyfile(self.service / f"{self.main}.jsonl", download / "revisions/TauCeti" / f"{self.main}.jsonl")
        # HEAD (the branch) has no map here: Lake would ask the service about it first.
        walk = ["--max-revs=100"]
        self.assertEqual(cache._fetch_revision(walk, self.repo, download), (self.main, [self.branch]))
        self.assertEqual(cache._fetch_revision(["--max-revs=00"], self.repo, download), (self.main, [self.branch]))
        self.assertIsNone(cache._fetch_revision(["--max-revs=1"], self.repo, download))  # Lake: no outputs
        self.assertEqual(cache._fetch_revision(["--rev", self.main], self.repo, download), (self.main, []))
        self.assertIsNone(cache._fetch_revision(["--rev", self.branch], self.repo, download))
        with patch.object(cache, "FETCH_REUSE_PROBES", 0):
            self.assertIsNone(cache._fetch_revision(walk, self.repo, download))
        shutil.copyfile(self.service / f"{self.branch}.jsonl", download / "revisions/TauCeti" / f"{self.branch}.jsonl")
        self.assertEqual(cache._fetch_revision(walk, self.repo, download), (self.branch, []))

    def test_a_merge_walk_names_every_unmapped_commit_in_lakes_order(self):
        self.git("switch", "-q", "-c", "side", self.main)
        (self.repo / "Side.lean").write_text("side")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "side")
        side = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "branch")
        self.git("merge", "-q", "--no-edit", "-m", "merge", side)
        merge = self.git("rev-parse", "HEAD")
        download = self.root / "download"
        (download / "revisions/TauCeti").mkdir(parents=True)
        shutil.copyfile(self.service / f"{self.main}.jsonl", download / "revisions/TauCeti" / f"{self.main}.jsonl")
        order = self.git("rev-list", "HEAD").split()
        revision, above = cache._fetch_revision(["--max-revs=100"], self.repo, download)
        self.assertEqual(revision, self.main)
        self.assertEqual(above, order[: order.index(self.main)])
        self.assertEqual(set(above), {merge, side, self.branch})

    def service_answer(self, prefix, revision, cwd, env, *, timeout):
        """The fake service's answer to Lake's lookup: True for a 404, as `_unpublished`."""
        self.lookups.append((prefix, revision))
        return not (self.service / f"{revision}.jsonl").is_file()

    def fake_service(self):
        self.lookups = []
        for name, value in (("_unpublished", dict(side_effect=self.service_answer)), ("_toolchain_scope", {})):
            fake = patch.object(cache, name, **value)
            mock = fake.start()
            self.addCleanup(fake.stop)
        mock.return_value = "leanprover--lean4---v4.37.0"
        return mock

    def test_a_fix_branch_walk_resolves_to_its_nearest_mapped_ancestor(self):
        fix = self.commit("fix")  # an agent's commit on the PR branch: CI has published no map for it
        self.fake_service()
        first, report = self.round("first")
        self.assertEqual(report["fetch_reused"], 0)
        records = [json.loads(p.read_text()) for p in (self.pool / "fetch-reuse").glob("*.json")]
        walk = [r for r in records if r["revision"] == self.branch]
        self.assertEqual([r.get("revision_url") for r in walk], [PREFIX])  # the URL Lake logged

        second, report = self.round("second")
        self.assertEqual(len(self.lake_runs()), 2, "Lake ran although the service has no map above the branch's")
        self.assertEqual(report["fetch_reused"], 2)
        self.assertEqual(self.lookups, [(PREFIX, fix)])
        self.assertEqual(second, first)
        self.assertTrue(any(self.branch[:12] in line and "Lake not run" in line for line in self.logs))

        # CI publishes the fix commit's map: Lake would take it, so Lake must run.
        self.publish(fix, {SHARED: ARCHIVES["2"], BRANCH_ONLY: ARCHIVES["1"]})
        third, report = self.round("third")
        self.assertEqual(report["fetch_reused"], 1)  # main's fetch only
        self.assertEqual(self.lake_runs()[-1].split()[-1], "--max-revs=100")
        self.assertEqual(third[BRANCH_ONLY]["data"], ARCHIVES["1"])

    def test_a_walk_is_left_to_lake_without_lakes_url_for_this_toolchain_or_a_404_for_each_commit(self):
        self.commit("fix")
        scope = self.fake_service()
        self.round("first")
        self.assertEqual(len(self.lake_runs()), 2)
        scope.return_value = "leanprover--lean4---v4.38.0"  # an elan override picked another toolchain
        _, report = self.round("other-toolchain")
        self.assertEqual(report["fetch_reused"], 1)
        self.assertEqual(self.lookups, [])
        scope.return_value = "leanprover--lean4---v4.37.0"
        with patch.object(cache, "FETCH_REUSE_PROBE_SECONDS", 0):
            _, report = self.round("out-of-time")
        self.assertEqual(report["fetch_reused"], 1)
        self.assertEqual(self.lookups, [])
        for record in (self.pool / "fetch-reuse").glob("*.json"):
            value = json.loads(record.read_text())
            value.pop("revision_url", None)
            record.write_text(json.dumps(value))
        _, report = self.round("no-url")
        self.assertEqual(report["fetch_reused"], 1)
        self.assertEqual(self.lookups, [])
        self.assertFalse(cache._confirm_unpublished(PREFIX, ["1" * 40], self.repo, {}, probe=lambda *_, **__: False))

    def test_only_a_clean_404_from_lakes_curl_counts_as_unpublished(self):
        curl = self.root / "curl"
        cases = (
            ('{"response_code":404}', 0, True),
            ('{"http_code":404}', 0, True),
            ('{"response_code":200}', 0, False),
            ('{"response_code":403}', 0, False),
            ('{"response_code":404}', 7, False),  # Lake fails on curl's exit status
            ('* Trying 1.2.3.4\n{"response_code":404}', 0, False),  # Lake cannot parse a verbose trace
        )
        for stderr, status, expected in cases:
            curl.write_text(
                f"#!/bin/sh\necho \"$@\" > '{self.root}/curl.args'\nprintf '%s\\n' '{stderr}' >&2\nexit {status}\n"
            )
            curl.chmod(0o755)
            env = dict(os.environ, CURL=str(curl))
            self.assertIs(cache._unpublished(PREFIX, "1" * 40, self.repo, env, timeout=30), expected, stderr)
        args = (self.root / "curl.args").read_text().split()
        self.assertEqual(args[0], "-s")
        self.assertEqual(args[-1], f"{PREFIX}/{'1' * 40}.jsonl")
        self.assertEqual(args[1:-1], ["-L", "-w", "%{stderr}%{json}", "--retry", "3"])
        absent = dict(os.environ, CURL=str(self.root / "absent"))
        self.assertFalse(cache._unpublished(PREFIX, "1" * 40, self.repo, absent, timeout=30))
        curl.write_text("#!/bin/sh\nsleep 5\n")
        self.assertFalse(cache._unpublished(PREFIX, "1" * 40, self.repo, env, timeout=0.5))

    def test_the_toolchain_scope_is_the_named_release_elan_selects_from_lean_toolchain(self):
        bin_dir = self.root / "scope-bin"
        bin_dir.mkdir()
        elan = bin_dir / "elan"

        def show(line):
            elan.write_text(
                f"#!/bin/sh\nprintf 'installed toolchains\\n\\nactive toolchain\\n----------------\\n\\n%s\\n' \"{line}\"\n"
            )
            elan.chmod(0o755)

        (bin_dir / "lake").symlink_to(elan)  # elan's proxy
        (bin_dir / "lean").write_text(f"#!/bin/sh\necho {self.root}/lean-pressure/abc\n")  # the admission wrapper
        (bin_dir / "lean").chmod(0o755)
        env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}")
        env.pop("ELAN_TOOLCHAIN", None)
        here = f"(overridden by '{self.repo}/lean-toolchain')"
        show(f"leanprover/lean4:v4.37.0 {here}")
        self.assertEqual(cache._toolchain_scope(self.repo, env), "leanprover--lean4---v4.37.0")
        self.assertIsNone(cache._toolchain_scope(self.repo, dict(env, ELAN_TOOLCHAIN="v4.37.0")))
        show(f"leanprover/lean4:v4.38.0 {here}")  # not what lean-toolchain says
        self.assertIsNone(cache._toolchain_scope(self.repo, env))
        show("leanprover/lean4:v4.37.0 (overridden by '/elsewhere/lean-toolchain')")  # a directory override
        self.assertIsNone(cache._toolchain_scope(self.repo, env))
        show(f"/home/x/.elan/toolchains/leanprover--lean4---v4.37.0 {here}")  # a path toolchain
        self.assertIsNone(cache._toolchain_scope(self.repo, env))
        show("leanprover/lean4:v4.37.0 (default)")
        self.assertIsNone(cache._toolchain_scope(self.repo, env))
        show(f"leanprover/lean4:v4.37.0 {here}")
        standalone = self.root / "standalone"
        standalone.mkdir()
        (standalone / "lake").write_text("#!/bin/sh\n")
        (standalone / "lake").chmod(0o755)
        self.assertIsNone(cache._toolchain_scope(self.repo, dict(env, PATH=f"{standalone}:{env['PATH']}")))
        wrapper = str(Path(cache.HERE) / "scripts")
        self.assertEqual(
            cache._toolchain_scope(self.repo, dict(env, PATH=f"{wrapper}:{env['PATH']}")), "leanprover--lean4---v4.37.0"
        )
        self.assertIsNone(cache._toolchain_scope(self.repo, dict(os.environ, PATH=str(self.root / "empty"))))

    def test_lakes_lookup_url_is_read_from_its_log(self):
        rev, other = "1" * 40, "2" * 40

        def lookup(revision, url):
            return f"info: TauCeti: downloading build outputs for revision {revision}\n  local path: /x\n  remote URL: {url}\n"

        self.assertEqual(cache.lookup_prefix(lookup(rev, f"{PREFIX}/{rev}.jsonl")), PREFIX)
        both = lookup(rev, f"{PREFIX}/{rev}.jsonl") + lookup(other, f"{PREFIX}/{other}.jsonl")
        self.assertEqual(cache.lookup_prefix(both), PREFIX)
        conflicting = lookup(rev, f"{PREFIX}/{rev}.jsonl") + lookup(other, f"{PREFIX}x/{other}.jsonl")
        self.assertEqual(cache.lookup_prefix(conflicting), cache.CONFLICTING)
        self.assertEqual(cache.lookup_prefix(lookup(rev, f"{PREFIX}/{other}.jsonl")), cache.CONFLICTING)
        self.assertEqual(cache.lookup_prefix(lookup(rev, f"file:///tmp/{rev}.jsonl")), cache.CONFLICTING)
        self.assertIsNone(cache.lookup_prefix("no lookups"))
        self.assertIsNone(cache.lookup_prefix(None))

    def test_an_unclear_lake_log_drops_the_recorded_url(self):
        self.commit("fix")
        self.fake_service()
        self.round("first")
        with patch.object(cache, "lookup_prefix", return_value=cache.CONFLICTING):
            for record in (self.pool / "fetch-reuse").glob("*.json"):
                record.unlink()  # so the next real fetches record again
            self.round("unclear")
        urls = [json.loads(p.read_text()).get("revision_url") for p in (self.pool / "fetch-reuse").glob("*.json")]
        self.assertEqual(urls, [None, None])

    def test_a_missing_path_dependency_is_left_to_lake(self):
        self.round("first")
        packages = [dict(name="local", type="path", dir="../local")]
        (self.repo / "lake-manifest.json").write_text(json.dumps(dict(version="1.1.0", packages=packages)))
        self.assertFalse(cache._path_dependencies_present(self.repo))
        (self.root / "local").mkdir()
        self.assertTrue(cache._path_dependencies_present(self.repo))

    def test_unusual_maps_and_records_are_left_to_lake(self):
        path = self.root / "map.jsonl"
        path.write_text('"2026-03-17"\n["' + SHARED + '", {"o": []}]\n')
        self.assertIsNone(cache.read_revision_map(path))
        path.write_text('"2026-03-17"\n\n["' + SHARED + '", "' + ARCHIVES["1"] + '"]\n')
        self.assertEqual(cache.read_revision_map(path), {SHARED: ARCHIVES["1"]})
        row = '["' + SHARED + '", "' + ARCHIVES["1"] + '"]'
        path.write_text('"2026-03-17"\n' + row + "\r" + row + "\n")  # one line to Lake
        self.assertIsNone(cache.read_revision_map(path))
        self.round("first")
        records = list((self.pool / "fetch-reuse").glob("*.json"))
        self.assertEqual(len(records), 2)
        for record in records:
            value = json.loads(record.read_text())
            value["at"] -= cache.FETCH_REUSE_SECONDS
            record.write_text(json.dumps(value))
        _, report = self.round("expired")
        self.assertEqual(report["fetch_reused"], 0)
        self.assertEqual(len(self.lake_runs()), 4)


if __name__ == "__main__":
    unittest.main()
