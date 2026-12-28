"""A code upgrade must reuse worker state, credentials, recovery and cleanup ownership."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_worker import agents, config, paths, retention


def _parent(pid):
    try:
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
    except (OSError, IndexError, ValueError):
        try:
            import psutil

            return psutil.Process(pid).ppid()
        except Exception:
            return None


_REAL_PROCESSES = retention._processes  # fixtures patch the module attribute


def _own_processes(mine, *, children=True):
    """retention._processes limited to `mine` (and their children), read without touching others.

    Unrelated processes that refuse inspection (a CI runner's own helpers, or another test's
    sandboxed children) must not make these fixtures report "cannot be inspected".
    """
    if not Path("/proc/self/fd").is_dir():  # macOS: filter the full observation instead
        observed = _REAL_PROCESSES()
        if observed is None:
            return None
        kids = {pid for *_rest, pid in observed if children and _parent(pid) in mine}
        return [entry for entry in observed if entry[3] in mine | kids]
    observed = []
    for process in Path("/proc").glob("[0-9]*"):
        pid = int(process.name)
        if pid not in mine and not (children and _parent(pid) in mine):
            continue
        try:
            entry = retention._linux_process(process, os.getuid())
        except OSError:
            return None
        if entry is not None:
            observed.append(entry)
    return observed


class LegacyDataRoot(unittest.TestCase):
    def test_code_upgrade_reuses_data_and_cleanup_inventory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            data = root / "durable"
            worker = data / "state" / "existing"
            worker.mkdir(parents=True)
            (worker / "instance.lock").touch()
            checkout = data / "checkouts" / "existing" / "TauCeti"
            checkout.mkdir(parents=True)
            with patch.dict(os.environ, {"TAUCETI_LEGACY_DATA_ROOT": str(data)}):
                for revision in ["old-code", "new-code"]:
                    assets = root / revision
                    with (
                        patch.object(config, "HERE", assets),
                        patch.object(agents, "HERE", assets),
                        patch.object(retention, "HERE", assets),
                        patch("tauceti_tools.project.active", return_value=None),
                    ):
                        cfg = config.Config.resolve("existing", home=root / "login")
                        self.assertEqual(cfg.state, worker)
                        self.assertEqual(cfg.checkout, checkout)
                        self.assertEqual(cfg.logdir, data / "logs" / "existing")
                        self.assertEqual(agents._worker_iso_home("existing"), worker / "home")
                        self.assertEqual(config.HERE, assets)
                        self.assertEqual([(c.wid, c.state) for c in retention.worker_configs()], [("existing", worker)])
                child = subprocess.check_output(
                    [
                        sys.executable,
                        "-c",
                        "from tauceti_worker.paths import legacy_data_root; print(legacy_data_root())",
                    ],
                    env=paths.self_env(),
                    text=True,
                )
                self.assertEqual(child.strip(), str(data))

    def test_cleanup_discovers_current_and_newly_installed_legacy_roots(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            fleet = home / ".local/share/tauceti-fleet"
            old = fleet / "worker-data/retained/old"
            current = fleet / "worker-data/current"
            installed = fleet / "worker-runtimes/new/lib/python3.14/site-packages/tauceti_worker"
            for path in (old, current):
                (path / "state/w").mkdir(parents=True)
            (fleet / "worker-data/roots.json").write_text(json.dumps(dict(roots={"old": str(old)})))
            with (
                patch.dict(os.environ, TAUCETI_LEGACY_DATA_ROOT=str(current)),
                patch.object(retention.Config, "resolve", return_value=SimpleNamespace(home=home)),
                patch.object(retention, "legacy_project", return_value=True),
            ):
                self.assertEqual(retention.data_roots(), [current, old])
                (installed / "state/w").mkdir(parents=True)
                self.assertEqual(set(retention.data_roots()), {current, old, installed})
                seen = []
                shared = []

                def collect(**kwargs):
                    seen.append(paths.legacy_data_root())
                    shared.append(kwargs["shared"])
                    return retention.fresh_report()

                with patch.object(retention, "sweep", side_effect=collect):
                    report = retention.run_all(dry=True)
                self.assertEqual(set(seen), {current, old, installed})
                self.assertEqual(len(report["roots"]), 3)
                self.assertEqual(shared, [True, False, False])
                self.assertIsInstance(report["free_before_bytes"], int)
                self.assertIsInstance(report["free_bytes"], int)
                for item in report["roots"]:
                    self.assertIsInstance(item["free_before_bytes"], int)
                    self.assertIsInstance(item["free_bytes"], int)
                self.assertEqual(paths.legacy_data_root(), current)

    def test_the_collector_covers_every_registered_root_and_never_retires_one(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary).resolve()
            current = home / ".local/share/tauceti-fleet/worker-data/root"
            other, gone = home / "TauCetiWorker", home / "Old"
            for path in (current, other, gone):
                (path / "state/w").mkdir(parents=True)
            env = dict(TAUCETI_ACTIVITY_DIR=str(home / "activity"))
            with (
                patch.dict(os.environ, env, TAUCETI_LEGACY_DATA_ROOT=str(other)),
                patch.object(retention.Config, "resolve", return_value=SimpleNamespace(home=home)),
                patch.object(retention, "legacy_project", return_value=True),
            ):
                retention.register_root()  # the other manager's rounds record their root
                os.environ["TAUCETI_LEGACY_DATA_ROOT"] = str(gone)
                retention.register_root()
                record = home / "activity" / retention.CLEANUP_ROOTS
                rows = json.loads(record.read_text())["roots"]
                rows[str(gone)] = time.time() - retention.ROOT_REGISTRATION_LIFETIME - 1  # long unused
                record.write_text(json.dumps(dict(roots=rows)))
                os.environ["TAUCETI_LEGACY_DATA_ROOT"] = str(current)  # the unit's own root
                self.assertEqual(retention.registered_roots(), [other])
                self.assertEqual(retention.data_roots(), [current, other])
                self.assertEqual(retention.retired_roots(), [])
                seen = []

                def collect(**kwargs):
                    seen.append(paths.legacy_data_root())
                    return retention.fresh_report()

                with patch.object(retention, "sweep", side_effect=collect):
                    retention.run_all(dry=True)
                self.assertEqual(seen, [current, other])
                self.assertTrue((other / "state/w").is_dir())
                # Nor is it retired as this package's own old root, or through a link to its parts.
                alias = home / "alias"
                alias.mkdir()
                (alias / "state").symlink_to(other / "state")
                with patch.object(paths, "INSTALLED", True), patch.object(retention, "HERE", other):
                    self.assertEqual(retention.retired_roots(), [])
                with (
                    patch.object(retention, "data_roots", return_value=[current, alias]),
                ):
                    self.assertEqual(retention.retired_roots(), [])

    def test_a_registered_root_whose_parts_lead_elsewhere_is_ignored(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary).resolve()
            root, target = home / "root", home / "target"
            (target / "state").mkdir(parents=True)
            root.mkdir()
            (root / "state").symlink_to(target / "state")
            with (
                patch.dict(os.environ, TAUCETI_ACTIVITY_DIR=str(home / "activity"), TAUCETI_LEGACY_DATA_ROOT=str(root)),
                patch.object(retention, "legacy_project", return_value=True),
            ):
                retention.register_root()
                self.assertEqual(retention.registered_roots(), [root])
                real_stat = Path.stat

                def foreign(path, *args, **kwargs):
                    info = real_stat(path, *args, **kwargs)
                    if path == target / "state":
                        return os.stat_result((*info[:4], info.st_uid + 1, *info[5:]))
                    return info

                with patch.object(Path, "stat", foreign):
                    self.assertEqual(retention.registered_roots(), [])

    def test_cleanup_locks_every_root_it_collects(self):
        import fcntl
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            fleet = home / ".local/share/tauceti-fleet"
            old = fleet / "worker-data/retained/old"
            current = fleet / "worker-data/current"
            for path in (old, current):
                (path / "state/w").mkdir(parents=True)
            (fleet / "worker-data/roots.json").write_text(json.dumps(dict(roots={"old": str(old)})))
            with (
                patch.dict(os.environ, TAUCETI_LEGACY_DATA_ROOT=str(current), TAUCETI_ACTIVITY_DIR=temporary + "/a"),
                patch.object(retention.Config, "resolve", return_value=SimpleNamespace(home=home)),
                patch.object(retention, "legacy_project", return_value=True),
                patch.object(retention, "sweep", return_value=retention.fresh_report()) as sweep,
                open(old / "state/.cleanup.lock", "a") as held,
            ):
                # Another collector, selecting the old root, is collecting it right now: this run
                # leaves it and still collects its own.
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                report = retention.run_all()
                self.assertEqual(sweep.call_count, 1)
                self.assertEqual([item["path"] for item in report["roots"]], [str(current)])
                self.assertIn(f"{old}: another collector holds its state lock", report["protected"])
            with (
                patch.dict(os.environ, TAUCETI_LEGACY_DATA_ROOT=str(old), TAUCETI_ACTIVITY_DIR=temporary + "/a"),
                patch.object(retention.Config, "resolve", return_value=SimpleNamespace(home=home)),
                patch.object(retention, "legacy_project", return_value=True),
                patch.object(retention, "sweep", return_value=retention.fresh_report()),
                open(old / "state/.cleanup.lock", "a") as held,
            ):
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):  # its own root busy: the whole run waits
                    retention.run_all()

    def test_installed_root_follows_the_login_home_and_is_pinned_for_children(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ):
            base = Path(temporary).resolve()
            login, package = base / "login", base / "venv/site-packages/tauceti_worker"
            for name in ("TAUCETI_LEGACY_DATA_ROOT", "XDG_DATA_HOME"):
                os.environ.pop(name, None)
            os.environ["HOME"] = str(base / "login/data/state/w/home")  # an isolated worker's HOME
            default = (
                login / "Library/Application Support/tauceti/data"
                if sys.platform == "darwin"
                else login / ".local/share/tauceti"
            )
            with (
                patch.object(paths, "INSTALLED", True),
                patch.object(paths, "HERE", package),
                patch.object(paths, "login_home", return_value=login),
            ):
                self.assertEqual(paths.legacy_data_root(), default)
                self.assertEqual(os.environ["TAUCETI_LEGACY_DATA_ROOT"], str(default))
                child = subprocess.check_output(
                    [
                        sys.executable,
                        "-c",
                        "from tauceti_worker.paths import legacy_data_root; print(legacy_data_root())",
                    ],
                    env=paths.self_env(),
                    text=True,
                )
                self.assertEqual(child.strip(), str(default))
                os.environ.pop("TAUCETI_LEGACY_DATA_ROOT")
                os.environ["XDG_DATA_HOME"] = "relative"  # ignored, as the XDG spec requires
                self.assertEqual(paths.legacy_data_root(), default)
                os.environ.pop("TAUCETI_LEGACY_DATA_ROOT")
                os.environ["XDG_DATA_HOME"] = str(base / "xdg")
                self.assertEqual(paths.legacy_data_root(), base / "xdg/tauceti")
                self.assertEqual(paths.legacy_data_root(Path("/fixture")), base / "xdg/tauceti")
            os.environ.pop("TAUCETI_LEGACY_DATA_ROOT")
            with patch.object(paths, "INSTALLED", False), patch.object(paths, "HERE", package):
                self.assertEqual(paths.legacy_data_root(), package)
                self.assertNotIn("TAUCETI_LEGACY_DATA_ROOT", os.environ)
                self.assertEqual(paths.legacy_data_root(Path("/fixture")), Path("/fixture"))

    def test_rounds_of_an_older_loop_keep_its_package_root(self):
        import fcntl

        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ):
            base = Path(temporary).resolve()
            package = base / "venv/site-packages/tauceti_worker"
            (package / "state/w").mkdir(parents=True)
            os.environ.pop("TAUCETI_LEGACY_DATA_ROOT", None)
            os.environ["XDG_DATA_HOME"] = str(base / "xdg")
            with (
                patch.object(paths, "INSTALLED", True),
                patch.object(paths, "HERE", package),
                open(package / "state/w/instance.lock", "a") as lock,
            ):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the older loop
                self.assertEqual(paths.legacy_data_root(), package)
                fcntl.flock(lock, fcntl.LOCK_UN)
                os.environ.pop("TAUCETI_LEGACY_DATA_ROOT")
                self.assertEqual(paths.legacy_data_root(), base / "xdg/tauceti")

    def retired_fixture(self, root):
        (root / "state/w/recovery/saved").mkdir(parents=True)
        (root / "state/w/instance.lock").touch()
        (root / "state/w/recovery/saved/patch.diff").write_text("unpublished")
        build = root / "checkouts/w/TauCeti/.lake/build"
        build.mkdir(parents=True)
        (build / "A.olean").write_bytes(b"x")
        build.chmod(0o500)  # Lake and Git leave read-only directories behind
        (root / "logs/w").mkdir(parents=True)
        (root / "logs/w/round.log").write_text("log")
        (root / "prompts").mkdir(exist_ok=True)  # code beside the data is never touched

    def retiring(self, base, old, *, extra=(), units=(), mounts=None):
        """Context selecting base/selected, with ``old`` as this installation's package root."""
        selected = base / "selected"
        (selected / "state").mkdir(parents=True, exist_ok=True)
        stack = contextlib.ExitStack()
        stack.enter_context(patch.dict(os.environ, TAUCETI_LEGACY_DATA_ROOT=str(selected)))
        stack.enter_context(patch.object(paths, "INSTALLED", True))
        stack.enter_context(patch.object(retention, "HERE", old))
        stack.enter_context(patch.object(retention, "legacy_project", return_value=bool(extra)))
        stack.enter_context(patch.object(retention, "data_roots", return_value=[selected, *extra]))
        stack.enter_context(patch.object(retention, "_configured_texts", return_value=list(units)))
        if mounts is not None:
            stack.enter_context(patch.object(retention, "mount_points", return_value=mounts))
        return stack

    def protected(self, report, root):
        return any(item.startswith(str(root) + ":") for item in report["protected"])

    def test_collector_deletes_idle_retired_roots_and_keeps_locked_ones(self):
        import fcntl

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            old, busy = base / "old-install", base / "busy-runtime"
            for root in (old, busy):
                self.retired_fixture(root)
            with self.retiring(base, old, extra=[busy]):
                self.assertEqual(retention.retired_roots(), [busy, old])
                with open(busy / "state/w/instance.lock") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    report = retention.fresh_report()
                    retention.retire_roots(report, dry=True)
                    self.assertTrue((old / "state").exists())
                    report = retention.fresh_report()
                    retention.retire_roots(report)
                self.assertTrue(self.protected(report, busy))
                self.assertTrue((busy / "state/w/recovery/saved/patch.diff").exists())
                self.assertEqual(sorted(p.name for p in old.iterdir()), ["prompts"])
                self.assertEqual(report["errors"], [])
                retention.retire_roots(retention.fresh_report())  # released: now deleted too
                self.assertEqual(sorted(p.name for p in busy.iterdir()), ["prompts"])
                self.assertEqual(retention.retired_roots(), [])

    def test_collector_keeps_roots_with_any_evidence_of_use(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            used, chosen, unit, mounted, running = (base / name for name in ("used", "chosen", "unit", "mount", "rt"))
            runtime = running / "lib/python3/site-packages/tauceti_worker"
            for root in (used, chosen, unit, mounted, runtime):
                self.retired_fixture(root)
            (running / "pyvenv.cfg").write_text("")
            (running / "bin").mkdir()
            (running / "bin/python").symlink_to(sys.executable)
            sleeper = "import time; time.sleep(60)"
            children = [
                subprocess.Popen([sys.executable, "-c", sleeper], cwd=used / "logs/w"),  # holds no lock
                subprocess.Popen(
                    [sys.executable, "-c", sleeper], env={**os.environ, "TAUCETI_LEGACY_DATA_ROOT": str(chosen)}
                ),
                subprocess.Popen([str(running / "bin/python"), "-c", sleeper]),  # its runtime is running
            ]
            for child in children:
                self.addCleanup(child.wait)
                self.addCleanup(child.kill)
            time.sleep(0.2)
            from tauceti_worker.retention import mount_points

            mounts = [*(mount_points() or []), mounted / "checkouts"]
            extra = [chosen, unit, mounted, runtime]
            with self.retiring(base, used, extra=extra, units=[f"Environment=X={unit}"], mounts=mounts):
                report = retention.fresh_report()
                retention.retire_roots(report)
                for root in (used, chosen, unit, mounted, runtime):
                    self.assertTrue(self.protected(report, root), (root, report["protected"]))
                    self.assertTrue((root / "state/w/recovery/saved/patch.diff").exists())
                for child in children:
                    child.kill()
                    child.wait()
                with patch.object(retention, "_configured_texts", return_value=[]):
                    retention.retire_roots(retention.fresh_report())
            for root in (used, chosen, unit, runtime):
                self.assertEqual(sorted(p.name for p in root.iterdir()), ["prompts"], root)
            self.assertTrue((mounted / "state").exists())

    def test_retirement_stages_at_once_and_deletes_within_the_deadline(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            old = base / "old-install"
            self.retired_fixture(old)
            with self.retiring(base, old):
                report = retention.fresh_report()
                retention.retire_roots(report, deadline=time.monotonic() - 1)
                staged = sorted(p.name for p in old.iterdir() if p.name != "prompts")
                self.assertEqual(len(staged), 3)
                self.assertTrue(all(name.startswith(retention.RETIRED_TRASH) for name in staged))
                self.assertEqual(retention.retired_roots(), [old])  # still has staged trash
                retention.retire_roots(retention.fresh_report())
                self.assertEqual(sorted(p.name for p in old.iterdir()), ["prompts"])

    def purging(self, base, home, package, **env):
        from tauceti_worker import purge

        stack = contextlib.ExitStack()
        stack.enter_context(patch.dict(os.environ))
        for name in ("TAUCETI_LEGACY_DATA_ROOT", "XDG_DATA_HOME", "XDG_STATE_HOME", *purge.OVERRIDES):
            os.environ.pop(name, None)
        os.environ.update(XDG_CONFIG_HOME=str(home / ".config"), TAUCETI_RUNTIME_DIR=str(base / "run"), **env)
        for target in (paths, purge):
            stack.enter_context(patch.object(target, "login_home", return_value=home))
        stack.enter_context(patch.object(paths, "INSTALLED", True))
        stack.enter_context(patch.object(paths, "HERE", package))
        stack.enter_context(patch.object(purge, "HERE", package))
        stack.enter_context(patch.object(retention, "HERE", package))
        stack.enter_context(patch.object(retention, "legacy_project", return_value=False))
        stack.enter_context(patch.object(retention, "_configured_texts", return_value=[]))
        stack.enter_context(patch.object(purge, "VERIFY_TMP", base / "tmp"))
        stack.enter_context(patch.object(purge, "stop_services", return_value=[]))
        # Only this test's processes: real workers running on the host must not affect fixtures.
        mine = {os.getpid()}
        stack.enter_context(patch.object(retention, "_processes", side_effect=lambda: _own_processes(mine)))
        return stack

    def test_purge_removes_only_what_is_provably_ours(self):
        import io
        from contextlib import redirect_stdout
        from types import SimpleNamespace

        from tauceti_worker import purge

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            home = base / "home"
            package = base / "venv/site-packages/tauceti_worker"
            data = home / (
                "Library/Application Support/tauceti/data" if sys.platform == "darwin" else ".local/share/tauceti"
            )
            state = home / (
                "Library/Application Support/tauceti/state" if sys.platform == "darwin" else ".local/state/tauceti"
            )
            for root in (data, package):
                self.retired_fixture(root)
            shared = base / "shared-budget"  # an operator override: maybe not only ours
            for path in (state / "activity", home / ".cache/tauceti/builds", home / ".cache/tauceti-claims", shared):
                path.mkdir(parents=True)
            (base / "tmp").mkdir()
            (base / "tmp" / f"tauceti-verification-{os.getuid()}-key").mkdir()
            (home / ".config/tauceti").mkdir(parents=True)
            (home / ".config/tauceti/workers.toml").write_text("")
            (home / ".elan/toolchains").mkdir(parents=True)
            with self.purging(base, home, package, TAUCETI_BUDGET_DIR=str(shared)):
                planned, _roots, overridden, refused = purge.plan()
                for path in planned:  # nothing outside the fixture may ever be planned
                    self.assertTrue(path.is_relative_to(base), path)
                self.assertIn(data, planned)
                self.assertIn(package / "state", planned)
                self.assertNotIn(shared, planned)
                self.assertIn(f"TAUCETI_BUDGET_DIR={shared}", overridden)
                self.assertNotIn(home / ".config/tauceti", planned)
                self.assertEqual(refused, [])
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(purge.cmd_purge(SimpleNamespace(yes=False, config=False)), 0)
                self.assertTrue(data.exists())
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(purge.cmd_purge(SimpleNamespace(yes=True, config=False)), 0)
                purge.stop_services.assert_called_once()
            for gone in (
                data,
                state,
                home / ".cache/tauceti",
                home / ".cache/tauceti-claims",
                base / "tmp" / f"tauceti-verification-{os.getuid()}-key",
            ):
                self.assertFalse(gone.exists(), gone)
            self.assertEqual(sorted(p.name for p in package.iterdir()), ["prompts"])
            for kept in (shared, home / ".config/tauceti/workers.toml", home / ".elan/toolchains"):
                self.assertTrue(kept.exists(), kept)

    def stable_root(self, home):
        return home / (
            "Library/Application Support/tauceti/data" if sys.platform == "darwin" else ".local/share/tauceti"
        )

    def test_purge_refuses_symlinked_ancestors_and_busy_workers(self):
        import fcntl
        from types import SimpleNamespace

        from tauceti_worker import purge

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            home = base / "home"
            package = base / "venv/site-packages/tauceti_worker"
            (base / "elsewhere/tauceti").mkdir(parents=True)
            home.mkdir()
            (home / ".cache").symlink_to(base / "elsewhere")
            data = self.stable_root(home)
            self.retired_fixture(data)
            with self.purging(base, home, package):
                _planned, _roots, _overridden, refused = purge.plan()
                self.assertIn(f"{home / '.cache/tauceti'}: reached through a symbolic link", refused)
                with open(data / "state/w/instance.lock") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with self.assertRaisesRegex(config.Die, "uses|holds a lock"):
                        purge.cmd_purge(SimpleNamespace(yes=True, config=False))
                selector = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    env={**os.environ, "TAUCETI_LEGACY_DATA_ROOT": str(data)},
                )
                self.addCleanup(selector.wait)
                self.addCleanup(selector.kill)
                time.sleep(0.2)
                # Scan only the selector and this test's own lineage: a concurrently running test
                # module's sandboxed processes (`bwrap --unshare-pid`) refuse inspection, which
                # purge rightly reports instead of the selection this test is about.
                inspect = retention._linux_process

                def only_ours(process, uid):
                    pid = int(process.name)
                    return inspect(process, uid) if pid == selector.pid or pid in purge._lineage() else None

                with patch.object(retention, "_linux_process", only_ours):
                    with self.assertRaisesRegex(config.Die, "selects"):
                        purge.cmd_purge(SimpleNamespace(yes=True, config=False))
                    selector.kill()
                    selector.wait()
                    purge.stop_services.return_value = ["tauceti-workers.service is still active"]
                    with self.assertRaisesRegex(config.Die, "could not stop"):
                        purge.cmd_purge(SimpleNamespace(yes=True, config=False))
            self.assertTrue((data / "state/w/recovery/saved/patch.diff").exists())
            self.assertTrue((base / "elsewhere/tauceti").exists())

    def test_purge_unlinks_a_symlinked_data_root_and_lists_custom_roots(self):
        import io
        from contextlib import redirect_stdout
        from types import SimpleNamespace

        from tauceti_worker import purge

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            home = base / "home"
            package = base / "venv/site-packages/tauceti_worker"
            archive = base / "archive"
            (archive / "precious").mkdir(parents=True)
            stable = self.stable_root(home)
            stable.parent.mkdir(parents=True)
            stable.symlink_to(archive)
            custom = base / "srv/app"
            (custom / "state").mkdir(parents=True)
            with self.purging(base, home, package, TAUCETI_LEGACY_DATA_ROOT=str(custom)):
                planned, _roots, overridden, _refused = purge.plan()
                self.assertIn(stable, planned)
                self.assertNotIn(custom / "state", planned)
                self.assertIn(f"TAUCETI_LEGACY_DATA_ROOT={custom}", overridden)
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(purge.cmd_purge(SimpleNamespace(yes=True, config=False)), 0)
            self.assertFalse(stable.is_symlink() or stable.exists())
            self.assertTrue((archive / "precious").exists())
            self.assertTrue((custom / "state").exists())

    def test_configuration_evidence_includes_environment_files_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            home = base / "home"
            units = home / ".config/systemd/user"
            units.mkdir(parents=True)
            environment = base / "worker.env"
            environment.write_text("TAUCETI_LEGACY_DATA_ROOT=/srv/root-b\n")
            (units / "tauceti-workers.service").write_text(f"[Service]\nEnvironmentFile=-{environment}\n")
            workers = base / "workers.toml"
            workers.write_text('[workers.w.env]\nTAUCETI_LEGACY_DATA_ROOT = "/srv/root-c"\n')
            with (
                patch.object(paths, "login_home", return_value=home),
                patch.dict(os.environ, TAUCETI_WORKERS_CONFIG=str(workers)),
            ):
                os.environ.pop("XDG_CONFIG_HOME", None)
                texts = retention._configured_texts()
                self.assertTrue(any("/srv/root-b" in text for text in texts))
                self.assertTrue(any("/srv/root-c" in text for text in texts))
                environment.chmod(0)
                if os.access(environment, os.R_OK):
                    self.skipTest("running as a user that can read mode-0 files")
                self.assertIsNone(retention._configured_texts())

    def test_configuration_follows_home_specifiers_and_unit_config_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            home = base / "home"
            units = home / ".config/systemd/user"
            units.mkdir(parents=True)
            (home / ".config/tauceti").mkdir(parents=True)
            (home / ".config/tauceti/worker.env").write_text("TAUCETI_LEGACY_DATA_ROOT=/srv/root-d\n")
            custom = base / "custom workers.toml"
            custom.write_text('[workers.w.env]\nTAUCETI_LEGACY_DATA_ROOT = "/srv/root-e"\n')
            (units / "tauceti-workers.service").write_text(
                '[Service]\nEnvironmentFile="%h/.config/tauceti/worker.env"\n'
                f'ExecStart="/opt/tauceti" "workers" "--config" "{custom}" "manager"\n'  # as _systemd_unit writes it
            )
            agents = home / "Library/LaunchAgents"
            agents.mkdir(parents=True)
            spaced = base / "agent workers.toml"
            spaced.write_text('[workers.w.env]\nTAUCETI_LEGACY_DATA_ROOT = "/srv/root-f"\n')
            import plistlib

            (agents / "tauceti.plist").write_bytes(
                plistlib.dumps({"ProgramArguments": ["/opt/tauceti", "workers", "--config", str(spaced), "manager"]})
            )
            with patch.object(paths, "login_home", return_value=home), patch.dict(os.environ):
                for name in ("XDG_CONFIG_HOME", "TAUCETI_WORKERS_CONFIG"):
                    os.environ.pop(name, None)
                texts = retention._configured_texts()
                self.assertTrue(any("/srv/root-d" in text for text in texts))
                self.assertTrue(any("/srv/root-e" in text for text in texts))
                self.assertTrue(any("/srv/root-f" in text for text in texts))
                (units / "drop.conf").write_text("[Service]\nEnvironmentFile=%E/tauceti.env\n")
                self.assertIsNone(retention._configured_texts())  # an unresolvable specifier

    def test_purge_ignores_its_own_lineage_but_not_other_workers(self):
        from tauceti_worker import purge

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            home = base / "home"
            package = base / "venv/site-packages/tauceti_worker"
            data = self.stable_root(home)
            self.retired_fixture(data)
            with self.purging(base, home, package):
                os.environ["TAUCETI_LEGACY_DATA_ROOT"] = str(data)  # inherited by this purge
                self.assertIsNone(purge._busy([data], [data]))
                bystander = subprocess.Popen(  # merely mentions it, as an editor or a search would
                    [sys.executable, "-c", "import time; time.sleep(60)", str(package / "paths.py"), "tauceti"],
                    env={k: v for k, v in os.environ.items() if k != "TAUCETI_LEGACY_DATA_ROOT"},
                    cwd=base,
                )
                self.addCleanup(bystander.wait)
                self.addCleanup(bystander.kill)
                time.sleep(0.2)
                self.assertIsNone(purge._busy([data], [data]))
                fake = base / "bin/tauceti"
                fake.parent.mkdir()
                fake.write_text("import time; time.sleep(60)\n")
                manager = subprocess.Popen(
                    [sys.executable, str(fake), "workers", "--config", "/custom/workers.toml", "manager"],
                    env={k: v for k, v in os.environ.items() if k != "TAUCETI_LEGACY_DATA_ROOT"},
                    cwd=base,
                )
                self.addCleanup(manager.wait)
                self.addCleanup(manager.kill)
                time.sleep(0.2)
                self.assertIn("TauCetiWorker process", purge._busy([data], [data]))

    def test_worker_and_runtime_identity_come_from_the_invocation(self):
        from tauceti_worker import purge

        for argv, expected in (
            (["/opt/bin/tauceti", "workers", "manager"], True),
            (["python3", "-u", "-m", "tauceti_worker", "workers", "manager"], True),
            (["python3", "-X", "dev", "-mtauceti_worker.cli"], True),
            (["python3", "-I", "/old/runtime/bin/tauceti", "work"], True),
            (["vim", "-m", "tauceti_worker"], False),
            (["vim", "/repo/tauceti_worker/paths.py"], False),
            (["rg", "tauceti_worker", "/repo"], False),
            (["tail", "-f", "/logs/tauceti"], False),
            (["python3", "-c", "print('tauceti_worker')"], False),
        ):
            self.assertEqual(purge._runs_worker(argv), expected, argv)
        self.assertEqual(
            retention.invocation(["/usr/bin/python3", "-u", "/old/runtime/bin/tauceti", "work"]),
            ("/usr/bin/python3", ("script", "/old/runtime/bin/tauceti")),
        )

    def test_configuration_decodes_systemd_escapes(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            home = base / "home"
            units = home / ".config/systemd/user"
            units.mkdir(parents=True)
            accented = base / "café" / "workers.toml"
            accented.parent.mkdir()
            accented.write_text('[workers.w.env]\nTAUCETI_LEGACY_DATA_ROOT = "/srv/root-g"\n')
            escaped = json.dumps(str(accented))  # how _systemd_unit writes a non-ASCII path
            (units / "tauceti-workers.service").write_text(
                f'[Service]\nExecStart="/opt/tauceti" "--config" {escaped}\n'
            )
            with patch.object(paths, "login_home", return_value=home), patch.dict(os.environ):
                for name in ("XDG_CONFIG_HOME", "TAUCETI_WORKERS_CONFIG"):
                    os.environ.pop(name, None)
                self.assertTrue(any("/srv/root-g" in text for text in retention._configured_texts()))
                (units / "tauceti-workers.service").write_text('[Service]\nExecStart=/opt/tauceti --config "\\q"\n')
                self.assertIsNone(retention._configured_texts())  # an escape we cannot interpret

    def test_drain_honours_an_expired_deadline_for_directories_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            tree = Path(temporary) / "trash"
            (tree / "a/b/c").mkdir(parents=True)
            self.assertFalse(retention._drain(tree, deadline=time.monotonic() - 1))
            self.assertTrue((tree / "a/b/c").exists())
            self.assertTrue(retention._drain(tree))
            self.assertFalse(tree.exists())

    def test_liveness_probe_takes_no_lock(self):
        import fcntl

        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary) / "pkg"
            (package / "state/w").mkdir(parents=True)
            lock = package / "state/w/instance.lock"
            lock.touch()
            self.assertFalse(paths._older_generation_live(package))
            with open(lock, "a") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertTrue(paths._older_generation_live(package))
            # A worker acquiring its slot right after a probe must succeed: the probe holds nothing.
            self.assertFalse(paths._older_generation_live(package))
            with open(lock, "a") as again:
                fcntl.flock(again, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_macos_lock_observation_is_unknown_when_a_process_cannot_be_read(self):
        from types import SimpleNamespace

        with tempfile.NamedTemporaryFile() as lock:
            info = os.stat(lock.name)

            class Error(Exception):
                pass

            class Gone(Error):
                pass

            def process(exe, files=None, error=None):
                def open_files():
                    if error:
                        raise error
                    return [SimpleNamespace(path=lock.name)] if files else []

                return SimpleNamespace(
                    uids=lambda: SimpleNamespace(real=os.getuid()), open_files=open_files, exe=lambda: exe
                )

            holder = process("/opt/bin/python3", files=True)
            failed = RuntimeError("fixture proc_pidinfo(PROC_PIDLISTFDS) 2/2 syscall failed")

            def observe(*processes):
                api = SimpleNamespace(process_iter=lambda: iter(processes), Error=Error, NoSuchProcess=Gone)
                real = Path.read_text

                def no_proc_locks(path, *args, **kwargs):
                    if str(path) == "/proc/locks":
                        raise OSError("fixture: no /proc/locks")
                    return real(path, *args, **kwargs)

                with (
                    patch.dict(sys.modules, psutil=api),
                    patch.object(sys, "platform", "darwin"),
                    patch.object(Path, "read_text", no_proc_locks),
                ):
                    return paths.held_lock_files()

            self.assertEqual(observe(holder), {(info.st_dev, info.st_ino)})
            # macOS's own agents may be unreadable; they hold no worker lock.
            agent = process("/usr/libexec/UserEventAgent", error=failed)
            self.assertEqual(observe(holder, agent), {(info.st_dev, info.st_ino)})
            # Any other unreadable process may be an older worker holding its lock: unknown, not free.
            self.assertIsNone(observe(holder, process("/opt/bin/python3", error=failed)))

    def test_purge_stops_services_before_removing_their_units(self):
        from tauceti_worker import purge

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            units = base / "config/systemd/user"
            units.mkdir(parents=True)
            for name in (
                "tauceti-workers.service",
                "tauceti-workers.slice",
                "tauceti-cleanup.timer",
                "tauceti-cleanup.service",
            ):
                (units / name).write_text("")
            calls = []

            def run(argv, **kwargs):
                calls.append(argv[2:])
                return SimpleNamespace(returncode=0, stdout="inactive", stderr=b"")

            from types import SimpleNamespace

            with (
                patch.object(purge.sys, "platform", "linux"),
                patch.object(purge, "_unit_directories", return_value=[units]),
                patch.object(purge.shutil, "which", return_value="/bin/systemctl"),
                patch.object(purge.subprocess, "run", side_effect=run),
            ):
                self.assertEqual(purge.stop_services(), [])
            names = [
                "tauceti-cleanup.service",
                "tauceti-cleanup.timer",
                "tauceti-workers.service",
                "tauceti-workers.slice",
            ]
            self.assertEqual(calls[0], ["stop", *names])
            self.assertEqual(calls[1], ["disable", *names])
            self.assertEqual(list(units.iterdir()), [])

    def test_fleet_runtime_uses_the_fixed_fleet_root(self):
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ):
            home = Path(temporary).resolve()
            fleet = home / ".local/share/tauceti-fleet"
            package = fleet / "worker-runtimes/abc123/lib/python3.13/site-packages/tauceti_worker"
            fixed, user = fleet / "worker-data/root", home / ".local/share/tauceti"
            for name in ("TAUCETI_LEGACY_DATA_ROOT", "XDG_DATA_HOME"):
                os.environ.pop(name, None)
            with (
                patch.object(paths, "INSTALLED", True),
                patch.object(paths, "HERE", package),
                patch.object(paths, "login_home", return_value=home),
                patch.object(sys, "platform", "linux"),
            ):
                self.assertEqual(paths.fleet_data_root(), fixed)
                self.assertEqual(paths.legacy_data_root(), fixed)
                self.assertEqual(os.environ.pop("TAUCETI_LEGACY_DATA_ROOT"), str(fixed))
                (user / "state/w").mkdir(parents=True)  # workers that predate the fixed root
                self.assertEqual(paths.legacy_data_root(), user)
                os.environ.pop("TAUCETI_LEGACY_DATA_ROOT")
                (fixed / "state").mkdir(parents=True)  # once moved, the fixed root wins
                self.assertEqual(paths.legacy_data_root(), fixed)
                os.environ.pop("TAUCETI_LEGACY_DATA_ROOT")
            with patch.object(paths, "INSTALLED", True), patch.object(paths, "HERE", home / "uv/tools/tauceti_worker"):
                self.assertIsNone(paths.fleet_data_root())

    def test_fleet_service_unit_survives_runtime_updates(self):
        from tauceti_worker import worker_manager

        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ):
            home = Path(temporary).resolve()
            fleet = home / ".local/share/tauceti-fleet"

            def runtime(revision):
                path = fleet / "worker-runtimes" / revision
                (path / "lib/python3.13/site-packages/tauceti_worker").mkdir(parents=True)
                (path / "bin").mkdir()
                (path / "bin/tauceti").write_text(f"#!/bin/sh\necho {revision}\n")
                (path / "bin/tauceti").chmod(0o755)
                return path

            old = runtime("abc123")
            config_file = home / ".config/tauceti/workers.toml"
            os.environ["TAUCETI_LEGACY_DATA_ROOT"] = str(home / "data")
            os.environ["PATH"] = f"{old / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}"
            with (
                patch.object(paths, "INSTALLED", True),
                patch.object(paths, "HERE", old / "lib/python3.13/site-packages/tauceti_worker"),
                patch.object(paths, "login_home", return_value=home),
            ):
                # Never fall back to the running revision's console script, which an update deletes.
                with self.assertRaisesRegex(worker_manager.WorkersError, "launcher"):
                    worker_manager._service_command(config_file)
                (fleet / "bin").mkdir()
                (fleet / "bin/tauceti").symlink_to(old / "bin/tauceti")
                unit = worker_manager._systemd_unit(config_file)
                command = worker_manager._service_command(config_file)
            # The launcher Fleet repoints at each pinned revision, and a working directory that a
            # runtime update cannot delete.
            self.assertIn(f'ExecStart="{fleet}/bin/tauceti" "workers" "--config" "{config_file}" "manager"', unit)
            self.assertIn(f"WorkingDirectory={home}\n", unit)
            self.assertIn('Environment="PYTHONPATH="\n', unit)
            self.assertNotIn(str(old), unit.replace(os.environ["PATH"], ""))
            # A Fleet update repoints the launcher and deletes the old revision; the command follows.
            new = runtime("def456")
            (fleet / "bin/tauceti").unlink()
            (fleet / "bin/tauceti").symlink_to(new / "bin/tauceti")
            for path in sorted(old.rglob("*"), reverse=True):
                path.unlink() if not path.is_dir() else path.rmdir()
            old.rmdir()
            ran = subprocess.run(command[:1], capture_output=True, text=True, check=True, cwd=home)
            self.assertEqual(ran.stdout.strip(), "def456")
            with patch.object(paths, "INSTALLED", False):
                self.assertEqual(worker_manager._service_working_directory(), paths.HERE)

    def test_data_inside_a_virtualenv_is_refused_or_reported(self):
        from tauceti_worker.config import Die

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            venv = base / "runtime"
            venv.mkdir()
            (venv / "pyvenv.cfg").write_text("")
            package = venv / "lib/python3.13/site-packages/tauceti_worker"
            package.mkdir(parents=True)
            outside = base / "data"
            self.assertEqual(paths.virtualenv_data(outside), [])
            paths.refuse_virtualenv_data_root(outside)
            with self.assertRaisesRegex(Die, "inside the virtualenv"):
                paths.refuse_virtualenv_data_root(package)  # it would start new data there
            (package / "state").mkdir()  # an established root, even without the optional parts
            with patch("tauceti_worker.config.warn_red") as warned:
                paths.refuse_virtualenv_data_root(package)  # reported, not an outage
                self.assertEqual(warned.call_count, len(paths.DATA_PARTS))
                paths.refuse_virtualenv_data_root(package, warn=False)  # a loop's round
                self.assertEqual(warned.call_count, len(paths.DATA_PARTS))
            outside.mkdir()
            for part in paths.DATA_PARTS:
                (package / part).mkdir(exist_ok=True)
                (package / part).rename(outside / part)
                (package / part).symlink_to(outside / part)
            self.assertEqual(paths.virtualenv_data(package), [])
            paths.refuse_virtualenv_data_root(package)

    def test_runtime_linked_into_the_fixed_root_survives_cleanup(self):
        """The live move: each part renamed into the fixed root, a symbolic link left behind."""
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary).resolve()
            fleet = home / ".local/share/tauceti-fleet"
            runtime = fleet / "worker-runtimes/dc139e51"
            old = runtime / "lib/python3.13/site-packages/tauceti_worker"
            fixed = fleet / "worker-data/root"
            old.mkdir(parents=True)
            (runtime / "pyvenv.cfg").write_text("")
            self.retired_fixture(old)
            (old / "host-repositories/TauCeti.git").mkdir(parents=True)
            (old / "host-repositories/TauCeti.git/HEAD").write_text("ref: refs/heads/main")
            fixed.mkdir(parents=True)
            for part in paths.DATA_PARTS:
                (old / part).rename(fixed / part)
                (old / part).symlink_to(fixed / part)
            files = sorted(p.relative_to(fixed) for p in fixed.rglob("*"))
            # Another root a registry still names, also only links into the fixed root.
            alias = fleet / "worker-data/retained/alias"
            alias.mkdir(parents=True)
            for part in ("state", "checkouts"):
                (alias / part).symlink_to(fixed / part)
            (fleet / "worker-data/roots.json").write_text(json.dumps(dict(roots={"alias": str(alias)})))
            mine = {os.getpid()}

            def fixture_processes():
                return _own_processes(mine, children=False)

            for selected in (fixed, old):  # the drop-in updated; a worker not yet restarted
                seen = []

                def collect(seen=seen, **_kwargs):
                    seen.append(paths.legacy_data_root())
                    return retention.fresh_report()

                with (
                    patch.dict(os.environ, TAUCETI_LEGACY_DATA_ROOT=str(selected), TAUCETI_ACTIVITY_DIR=f"{home}/a"),
                    patch.object(retention.Config, "resolve", return_value=SimpleNamespace(home=home)),
                    patch.object(retention, "legacy_project", return_value=True),
                    patch.object(paths, "INSTALLED", True),
                    patch.object(retention, "HERE", fleet / "worker-runtimes/new/lib/python3.13/site-packages/x"),
                    patch.object(retention, "_configured_texts", return_value=[]),
                    patch.object(retention, "_processes", side_effect=fixture_processes),
                    patch.object(retention, "sweep", side_effect=collect),
                    patch.object(retention, "worker_configs", return_value=[]),
                ):
                    self.assertEqual(retention.data_roots(), [selected])
                    self.assertEqual(retention.retired_roots(), [])
                    dry = retention.run_all(dry=True)
                    self.assertEqual(dry["removed"], [])
                    report = retention.run_all()  # one lock per real state directory
                    self.assertEqual([item["path"] for item in report["roots"]], [str(selected)])
                    self.assertEqual(seen, [selected, selected])
                    self.assertEqual(report["removed"], [])
                    self.assertEqual(report["errors"], [])
                    self.assertEqual(paths.virtualenv_data(paths.legacy_data_root()), [])
                after = sorted(p.relative_to(fixed) for p in fixed.rglob("*") if p.name != ".cleanup.lock")
                self.assertEqual(after, files)
                for part in paths.DATA_PARTS:
                    self.assertEqual((old / part).readlink(), fixed / part)
            self.assertEqual((fixed / "state/w/recovery/saved/patch.diff").read_text(), "unpublished")
            # A root of its own that merely shares host-repositories is still collected.
            other = fleet / "worker-runtimes/other/lib/python3.13/site-packages/tauceti_worker"
            (other / "state/v").mkdir(parents=True)
            (other / "host-repositories").symlink_to(fixed / "host-repositories")
            with (
                patch.dict(os.environ, TAUCETI_LEGACY_DATA_ROOT=str(fixed)),
                patch.object(retention.Config, "resolve", return_value=SimpleNamespace(home=home)),
                patch.object(retention, "legacy_project", return_value=True),
            ):
                self.assertEqual(retention.data_roots(), [fixed, other])
                self.assertEqual(retention.retired_roots(), [])  # shares a real directory: kept

    def test_purge_owns_the_fleet_default_root(self):
        from tauceti_worker import purge

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary).resolve()
            home = base / "home"
            package = home / ".local/share/tauceti-fleet/worker-runtimes/r/lib/python3.13/site-packages/tauceti_worker"
            fixed = home / ".local/share/tauceti-fleet/worker-data/root"
            self.retired_fixture(fixed)
            package.mkdir(parents=True)
            with self.purging(base, home, package), patch.object(sys, "platform", "linux"):
                planned, _roots, overridden, _refused = purge.plan()
                self.assertIn(fixed, planned)
                self.assertEqual([item for item in overridden if "LEGACY" in item], [])
            with self.purging(base, home, package, TAUCETI_LEGACY_DATA_ROOT=str(base / "custom")):
                (base / "custom/state").mkdir(parents=True)
                planned, _roots, overridden, _refused = purge.plan()
                self.assertNotIn(base / "custom/state", planned)
                self.assertIn(f"TAUCETI_LEGACY_DATA_ROOT={base / 'custom'}", overridden)

    def test_default_and_invalid_override(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TAUCETI_LEGACY_DATA_ROOT", None)
            self.assertEqual(paths.legacy_data_root(Path("/old-layout")), Path("/old-layout"))
            os.environ["TAUCETI_LEGACY_DATA_ROOT"] = "relative"
            with self.assertRaisesRegex(ValueError, "absolute path"):
                paths.legacy_data_root()


if __name__ == "__main__":
    unittest.main()
