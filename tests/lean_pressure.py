#!/usr/bin/env python3
"""Lean pressure gating and compiler handoff; no installed toolchain is modified."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/tauceti-lean"
loader = importlib.machinery.SourceFileLoader("lean_pressure", str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
gate = importlib.util.module_from_spec(spec)
loader.exec_module(gate)


class LeanPressure(unittest.TestCase):
    def test_spare_capacity_never_sleeps_even_with_cold_cpu_history(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, XDG_CACHE_HOME=directory),
            patch.object(gate, "cpu_sample", return_value=(100, 20)),
            patch.object(gate, "memory", return_value=(100 * 1024**3, 90 * 1024**3)),
            patch.object(gate, "limit_headroom", return_value=None),
            patch.object(gate.time, "sleep", side_effect=AssertionError("unconditional sleep")),
        ):
            gate.wait_for_capacity()
            gate.wait_for_capacity()

    def test_cpu_history_measures_across_invocations_and_reuses_recent_samples(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, XDG_CACHE_HOME=directory),
            patch.object(gate.time, "monotonic", side_effect=[100, 100.5, 100.6, 101, 120]),
            patch.object(gate, "cpu_sample", side_effect=[(100, 20), (200, 25), (210, 30), (300, 100), (400, 200)]),
            patch.object(gate.time, "sleep", side_effect=AssertionError("CPU sampling slept")),
        ):
            self.assertEqual(gate.cpu_usage(), 0)  # Cold start seeds counters.
            self.assertEqual(gate.cpu_usage(), 95)
            self.assertEqual(gate.cpu_usage(), 95)  # No noisy near-zero interval.
            self.assertEqual(gate.cpu_usage(), 25)
            self.assertEqual(gate.cpu_usage(), 0)  # Stale baseline starts afresh.

    def test_busy_cached_cpu_waits_then_resumes_after_pressure_clears(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, XDG_CACHE_HOME=directory),
            patch.object(gate.time, "monotonic", side_effect=[100, 100.5, 103]),
            patch.object(gate, "cpu_sample", side_effect=[(100, 20), (200, 25), (700, 525)]),
            patch.object(gate, "memory", return_value=(100 * 1024**3, 90 * 1024**3)),
            patch.object(gate, "limit_headroom", return_value=None),
            patch.object(gate.random, "uniform", return_value=2.5),
            patch.object(gate.time, "sleep") as sleep,
        ):
            gate.cpu_usage()
            gate.wait_for_capacity()
            sleep.assert_called_once_with(2.5)

    def test_bad_cpu_history_does_not_delay_or_fail_compilation(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, XDG_CACHE_HOME=directory),
            patch.object(gate, "cpu_sample", return_value=(100, 20)),
        ):
            cache = Path(directory) / "lean-throttle/cpu.json"
            cache.parent.mkdir()
            for text in ("", "{", "null", "[]", '{"at": "bad"}', '{"at": 0, "sample": null, "percent": 95}'):
                cache.write_text(text)
                self.assertEqual(gate.cpu_usage(), 0)

    def test_optional_observer_permissions_do_not_fail_compilation(self):
        with patch.object(gate, "Path", side_effect=PermissionError("inaccessible observer")):
            self.assertIsNone(gate.Trace().client)

    def test_language_server_does_not_pollute_compilation_timings(self):
        with (
            patch.object(gate, "real_lean", return_value=Path("/real/lean")),
            patch.object(gate, "Trace") as trace,
            patch.object(gate, "wait_for_capacity") as wait,
            patch.object(gate, "exec_lean", side_effect=SystemExit(0)),
        ):
            with self.assertRaises(SystemExit):
                gate.main(["--server"])
            trace.assert_not_called()
            wait.assert_called_once()

    def setUp(self):
        for name in ("SIGPIPE", "SIGXFSZ"):
            if number := getattr(gate.signal, name, None):
                self.addCleanup(gate.signal.signal, number, gate.signal.getsignal(number))

    def test_non_linux_alias_forwards_probes_and_compilation_without_procfs(self):
        with (
            patch.object(gate.sys, "platform", "darwin"),
            patch.object(gate, "real_lean", return_value=Path("/real/lean")),
            patch.object(gate, "wait_for_capacity") as wait,
            patch.object(gate.os, "execv", side_effect=SystemExit(0)) as execute,
        ):
            for args in (["--print-prefix"], ["Main.lean"]):
                with self.assertRaises(SystemExit):
                    gate.main(args)
                execute.assert_called_with("/real/lean", ["/real/lean", *args])
            wait.assert_not_called()

    def test_headroom_is_more_than_twice_worst_rss_and_floor_is_explicit(self):
        with patch.object(gate, "WORST_FILE_RSS_BYTES", 8 * 1024**3):
            for gib in (64, 128, 256):
                total = gib * 1024**3
                threshold = gate.memory_limit(total)
                self.assertGreater((100 - threshold) * total / 100, 2 * gate.WORST_FILE_RSS_BYTES)
            self.assertEqual(gate.memory_limit(16 * 1024**3), 60)

    def test_cpu_uses_recent_busy_ticks(self):
        self.assertEqual(gate.cpu_percent((100, 10), (200, 20)), 90)
        self.assertEqual(gate.cpu_percent((100, 10), (200, 110)), 0)
        with self.assertRaises(ValueError):
            gate.cpu_percent((100, 10), (100, 10))

    def test_memory_respects_ancestor_pressure_and_reclaims_clean_inactive_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            proc = root / "proc"
            (proc / "self").mkdir(parents=True)
            (proc / "meminfo").write_text("MemTotal: 67108864 kB\nMemAvailable: 50331648 kB\n")
            (proc / "self/cgroup").write_text("0::/user/worker\n")
            cg = root / "sys/fs/cgroup"
            (cg / "user/worker").mkdir(parents=True)
            (cg / "memory.max").write_text("max\n")
            gib = 1024**3
            for name, maximum, used, cold, dirty in (
                ("user", 8, 7, 0, 0),
                ("user/worker", 6, 5, 2, 0.5),
            ):
                group = cg / name
                (group / "memory.max").write_text(str(maximum * gib))
                (group / "memory.current").write_text(str(used * gib))
                (group / "memory.stat").write_text(
                    f"inactive_file {cold * gib}\nfile {cold * gib}\nfile_dirty {int(dirty * gib)}\n"
                )
            # /proc values and cgroup files come from an isolated fixture.
            with patch.object(gate, "Path", side_effect=lambda path: root / str(path).lstrip("/")):
                total, available = gate.memory()
            self.assertEqual(total, 6 * gib)
            self.assertEqual(available, gib)
            (cg / "user/memory.stat").write_text(f"inactive_file 0\nfile {3 * gib}\nfile_dirty 0\n")
            with patch.object(gate, "Path", side_effect=lambda path: root / str(path).lstrip("/")):
                _, available = gate.memory()
            self.assertEqual(available, int(2.5 * gib))
            (cg / "user/worker/memory.high").write_text(str(4 * gib))
            with patch.object(gate, "Path", side_effect=lambda path: root / str(path).lstrip("/")):
                self.assertEqual(gate.memory(), (6 * gib, int(2.5 * gib)))
            (proc / "self/cgroup").write_text("1:memory:/legacy\n")
            with patch.object(gate, "Path", side_effect=lambda path: root / str(path).lstrip("/")):
                self.assertEqual(gate.memory(), (64 * gib, 48 * gib))

    def slab_fixture(self, root, stat_extra, current, maximum, host_available_kib=10800332):
        """Host and cgroup files shaped like this box: /agent unlimited, /agent/workload capped."""
        proc = root / "proc"
        (proc / "self").mkdir(parents=True)
        (proc / "meminfo").write_text(
            f"MemTotal: 16386408 kB\nMemAvailable: {host_available_kib} kB\nSReclaimable: 7340032 kB\n"
        )
        (proc / "self/cgroup").write_text("0::/agent/workload\n")
        cg = root / "sys/fs/cgroup"
        (cg / "agent/workload").mkdir(parents=True)
        (cg / "agent/memory.max").write_text("max\n")
        (cg / "agent/memory.high").write_text("max\n")
        workload = cg / "agent/workload"
        (workload / "memory.max").write_text(f"{maximum}\n")
        (workload / "memory.high").write_text("max\n")
        (workload / "memory.current").write_text(f"{current}\n")
        (workload / "memory.stat").write_text(
            "anon 2131193856\nfile 1212928000\nshmem 0\nfile_dirty 344064\nfile_writeback 0\n" + stat_extra
        )
        return workload

    def test_reclaimable_slab_is_not_counted_as_used_cgroup_memory(self):
        # 2026-12-21: /agent/workload held about 6.9 GiB of reclaimable dentry/inode slab and no Lean
        # was running, yet every wrapper computed over 60% used and waited indefinitely.
        maximum, current = 15169069056, 10372546560
        host_available = 10800332 * 1024
        slab = "kernel 7009714176\nslab_reclaimable 6935440816\nslab_unreclaimable 74273360\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workload = self.slab_fixture(root, slab, current, maximum)
            with patch.object(gate, "Path", side_effect=lambda path: root / str(path).lstrip("/")):
                total, available = gate.memory()
                headroom = gate.limit_headroom()
            self.assertEqual(total, maximum)
            clean_file = 1212928000 - 344064
            cgroup_available = maximum - (current - clean_file - 6935440816)
            # The host figure (MemAvailable about 10.3 GiB) is the tighter bound here, and it is fine.
            self.assertEqual(available, min(host_available, cgroup_available))
            self.assertLessEqual(100 * (1 - available / total), gate.memory_limit(total))
            self.assertEqual(headroom, cgroup_available)
            # Without the slab figure (older kernels), the same cgroup reads as over the 60% floor.
            (workload / "memory.stat").write_text(
                "anon 2131193856\nfile 1212928000\nshmem 0\nfile_dirty 344064\nfile_writeback 0\n"
            )
            with patch.object(gate, "Path", side_effect=lambda path: root / str(path).lstrip("/")):
                total, available = gate.memory()
            self.assertEqual(available, maximum - (current - clean_file))
            self.assertLess(available, host_available)
            used = 100 * (1 - available / total)
            self.assertGreater(used, 60)
            self.assertGreater(used, gate.memory_limit(total))

    def test_slab_stalled_wrapper_starts_once_reclaimable_slab_counts_as_free(self):
        maximum, current = 15169069056, 10372546560
        slab = "slab_reclaimable 6935440816\nslab_unreclaimable 74273360\n"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.slab_fixture(root, slab, current, maximum)
            with (
                tempfile.TemporaryDirectory() as cache,
                patch.dict(os.environ, XDG_CACHE_HOME=cache),
                patch.object(gate, "Path", side_effect=lambda path: root / str(path).lstrip("/")),
                patch.object(gate, "cpu_sample", return_value=(100, 20)),
                patch.object(gate.time, "sleep", side_effect=AssertionError("waited on reclaimable slab")),
            ):
                gate.wait_for_capacity()

    def test_unreclaimable_slab_and_anonymous_memory_still_count_as_used(self):
        maximum = 15169069056
        # Mostly anonymous memory plus unreclaimable slab: genuinely over the floor, so Lean waits.
        current = 12 * 1024**3
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workload = self.slab_fixture(root, "", current, maximum)
            (workload / "memory.stat").write_text(
                f"anon {10 * 1024**3}\nfile {1024**3}\nshmem 0\nfile_dirty 0\nfile_writeback 0\n"
                f"slab_reclaimable {256 * 1024**2}\nslab_unreclaimable {1024**3}\n"
            )
            with patch.object(gate, "Path", side_effect=lambda path: root / str(path).lstrip("/")):
                total, available = gate.memory()
            self.assertEqual(available, maximum - (current - 1024**3 - 256 * 1024**2))
            self.assertGreater(100 * (1 - available / total), gate.memory_limit(total))

    def test_host_meminfo_path_uses_mem_available_without_adding_slab_again(self):
        # MemAvailable already includes SReclaimable; with no cgroup-v2 hierarchy nothing is added.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            proc = root / "proc"
            (proc / "self").mkdir(parents=True)
            (proc / "meminfo").write_text(
                "MemTotal: 16386408 kB\nMemAvailable: 10800332 kB\nSReclaimable: 7340032 kB\n"
            )
            (proc / "self/cgroup").write_text("1:memory:/legacy\n")
            with patch.object(gate, "Path", side_effect=lambda path: root / str(path).lstrip("/")):
                self.assertEqual(gate.memory(), (16386408 * 1024, 10800332 * 1024))
                self.assertIsNone(gate.limit_headroom())

    def test_waits_for_either_pressure_source_then_exec_can_proceed(self):
        # First interval is CPU-bound; the next is memory-bound; the third is safe.
        with (
            patch.object(gate, "cpu_usage", side_effect=[95, 55, 50]),
            patch.object(gate, "memory", side_effect=[(100, 50), (100, 5), (100, 50)]),
            patch.object(gate, "memory_limit", return_value=80),
            patch.object(gate, "limit_headroom", return_value=None),
            patch.object(gate.random, "uniform", side_effect=[2.1, 4.7]),
            patch.object(gate.time, "sleep") as sleep,
            patch.dict(os.environ, TAUCETI_LEAN_PRESSURE_DEBUG="1"),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            gate.wait_for_capacity()
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [2.1, 4.7])
        self.assertIn("waiting", stderr.getvalue())
        self.assertIn("starting Lean", stderr.getvalue())

    def test_waits_while_the_slice_is_near_its_memory_high_despite_free_host_memory(self):
        # The fleet controller held the repair slice's memory.high a few GiB above its use while the
        # host had room: Lean must wait for the limit to rise or use to fall, not throttle the slice.
        gib = 1024**3
        with (
            patch.object(gate, "cpu_usage", return_value=10),
            patch.object(gate, "memory", return_value=(128 * gib, 100 * gib)),
            patch.object(gate, "limit_headroom", side_effect=[gib, gib // 2, 3 * gib]),
            patch.object(gate.random, "uniform", side_effect=[1.5, 3.5]),
            patch.object(gate, "pause", wraps=gate.pause) as pause,
            patch.object(gate.time, "sleep") as sleep,
            patch.dict(os.environ, TAUCETI_LEAN_PRESSURE_DEBUG="1"),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            gate.wait_for_capacity()
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1.5, 3.5])
        self.assertEqual([c.args[1] for c in pause.call_args_list], ["ram", "ram"])
        self.assertIn("cgroup headroom 1.0 GiB", stderr.getvalue())
        # A limit far above use, or none at all, never delays a compiler.
        for headroom in (None, 60 * gib, gate.LIMIT_HEADROOM_BYTES):
            with (
                patch.object(gate, "cpu_usage", return_value=10),
                patch.object(gate, "memory", return_value=(128 * gib, 100 * gib)),
                patch.object(gate, "limit_headroom", return_value=headroom),
                patch.object(gate.time, "sleep", side_effect=AssertionError("waited")),
            ):
                gate.wait_for_capacity()

    def test_limit_headroom_reads_the_nearest_ancestor_high_or_max(self):
        gib = 1024**3
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            proc = root / "proc"
            (proc / "self").mkdir(parents=True)
            (proc / "meminfo").write_text("MemTotal: 134217728 kB\nMemAvailable: 100663296 kB\n")
            (proc / "self/cgroup").write_text("0::/tauceti.slice/repair.slice/worker.service\n")
            cg = root / "sys/fs/cgroup"
            for name, high, current, file in (
                ("tauceti.slice", "max", 90, 10),
                ("tauceti.slice/repair.slice", 6 * gib, 5 * gib, 2 * gib),
                ("tauceti.slice/repair.slice/worker.service", None, 2 * gib, 0),
            ):
                group = cg / name
                group.mkdir(parents=True)
                if high is not None:
                    (group / "memory.high").write_text(f"{high}\n")
                (group / "memory.max").write_text("max\n")
                (group / "memory.current").write_text(f"{current}\n")
                (group / "memory.stat").write_text(f"file {file}\nshmem 0\nfile_dirty {gib // 2}\n")
            slice_ = cg / "tauceti.slice/repair.slice"

            def headroom():
                with patch.object(gate, "Path", side_effect=lambda path: root / str(path).lstrip("/")):
                    return gate.limit_headroom()

            # 6 GiB high, 5 GiB charged of which 1.5 GiB is clean cache: 2.5 GiB left.
            self.assertEqual(headroom(), int(2.5 * gib))
            # memory.high leaves the hard-limit capacity figure alone.
            with patch.object(gate, "Path", side_effect=lambda path: root / str(path).lstrip("/")):
                self.assertEqual(gate.memory(), (128 * gib, 96 * gib))
            (slice_ / "memory.max").write_text(f"{5 * gib}\n")
            self.assertEqual(headroom(), int(1.5 * gib), "a lower memory.max is nearer")
            (slice_ / "memory.max").write_text("max\n")
            (slice_ / "memory.stat").write_text("garbage\n")
            self.assertEqual(headroom(), gib, "unreadable memory.stat: all charged memory counts")
            (slice_ / "memory.stat").unlink()
            self.assertEqual(headroom(), gib)
            (slice_ / "memory.current").unlink()
            self.assertIsNone(headroom(), "no memory.current: no figure")
            (slice_ / "memory.current").write_text(f"{4 * gib}\n")
            (slice_ / "memory.high").write_text("max\n")
            self.assertIsNone(headroom(), "max is unlimited")
            (slice_ / "memory.high").unlink()
            (slice_ / "memory.max").unlink()
            self.assertIsNone(headroom(), "no limit files")
            (proc / "self/cgroup").write_text("4:memory:/legacy\n")
            self.assertIsNone(headroom(), "cgroup v1")
            (proc / "self/cgroup").unlink()
            self.assertIsNone(headroom(), "no /proc/self/cgroup")

    def test_probe_never_waits_and_compile_preserves_every_argument(self):
        with (
            patch.object(gate, "real_lean", return_value=Path("/real/lean")),
            patch.object(gate, "wait_for_capacity") as wait,
            patch.object(gate.os, "execv", side_effect=SystemExit(23)) as execute,
        ):
            with self.assertRaises(SystemExit):
                gate.main(["--githash"])
            wait.assert_not_called()
            args = ["File With Spaces.lean", "--setup", "config.json", "-o", "out.olean", "--json"]
            with self.assertRaises(SystemExit):
                gate.main(args)
            wait.assert_called_once()
            execute.assert_called_with("/real/lean", ["/real/lean", *args])

    def test_serial_elaboration_workaround_only_changes_compiler_inputs_when_selected(self):
        with patch.dict(os.environ, TAUCETI_LEAN_SERIAL_ELAB="1"):
            self.assertEqual(
                gate.compiler_arguments(["Main.lean", "-o", "out.olean"]),
                ["-DElab.async=false", "Main.lean", "-o", "out.olean"],
            )
            for args in (["--version"], ["--server", "Main.lean"], ["-DElab.async=true", "Main.lean"]):
                self.assertEqual(gate.compiler_arguments(args), args)
        with patch.dict(os.environ, TAUCETI_LEAN_SERIAL_ELAB="0"):
            self.assertEqual(gate.compiler_arguments(["Main.lean"]), ["Main.lean"])

    def test_missing_telemetry_does_not_start_lean(self):
        with (
            patch.object(gate, "real_lean", return_value=Path("/real/lean")),
            patch.object(gate, "wait_for_capacity", side_effect=OSError("missing telemetry")),
            patch.object(gate.os, "execv") as execute,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(gate.main(["Main.lean"]), 2)
            execute.assert_not_called()

    def test_watchdog_install_keeps_original_unchanged_and_survives_cleared_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / "compiler"
            original.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\nexit 23\n')
            original.chmod(0o755)
            before = original.read_bytes()
            watchdog = root / "watchdog"
            (watchdog / "bin").mkdir(parents=True)
            binary = watchdog / "bin/lean-real"
            binary.symlink_to(original)
            gate.install_watchdog(binary)
            gate.install_watchdog(binary)
            self.assertEqual(original.read_bytes(), before)
            self.assertEqual(json.loads((watchdog / gate.MARKER).read_text())["lean"], str(original))
            for args, rc in [(["--print-prefix"], 0), (["--githash"], 23)]:
                result = subprocess.run(
                    [str(binary), *args], env={"PATH": os.environ["PATH"]}, text=True, capture_output=True
                )
                self.assertEqual(result.returncode, rc, result.stderr)
                self.assertEqual(result.stdout.strip(), str(watchdog) if rc == 0 else "--githash")
            # A later helper revision must not replace an already-installed helper
            # or save it over the actual compiler, regardless of header wording.
            previous = binary.read_text().replace('"""Wait for spare RAM/CPU', '"""Earlier helper')
            binary.write_text(previous)
            gate.install_watchdog(binary)
            self.assertEqual(binary.read_text(), previous)
            self.assertEqual(original.read_bytes(), before)

    def test_saved_wrapper_cycle_fails_before_replacing_the_compiler(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "bin").mkdir()
            binary = root / "bin/lean"
            original = root / "bin/lean-unthrottled"
            for path in (binary, original):
                path.write_bytes(SCRIPT.read_bytes())
            (root / gate.MARKER).write_text(json.dumps(dict(lean=str(original))))
            with self.assertRaisesRegex(ValueError, "cycle"):
                gate.unwrapped(binary)

    def test_overlay_keeps_libraries_and_compiler_on_the_wrapper(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            toolchain = root / "original"
            (toolchain / "bin").mkdir(parents=True)
            (toolchain / "lib").mkdir()
            lean = toolchain / "bin/lean"
            lean.write_text("real compiler")
            original_metadata = json.dumps(dict(lean=str(lean), installed=True))
            (toolchain / gate.MARKER).write_text(original_metadata)
            with patch.dict(os.environ, {"XDG_CACHE_HOME": str(root / "cache")}):
                result = gate.overlay(lean)
                self.assertEqual(gate.overlay(lean), result)
            self.assertEqual((result / "lib").resolve(), toolchain / "lib")
            self.assertEqual((toolchain / gate.MARKER).read_text(), original_metadata)
            self.assertEqual((result / "bin/lean").read_bytes(), SCRIPT.read_bytes())
            probe = subprocess.run(
                [str(result / "bin/lean"), "--print-prefix"],
                env={"PATH": os.environ["PATH"]},
                text=True,
                capture_output=True,
            )
            self.assertEqual(probe.returncode, 0, probe.stderr)
            self.assertEqual(probe.stdout.strip(), str(result))

    def test_without_elan_path_discovery_skips_a_materialized_wrapper_alias(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            alias = root / "alias"
            actual = root / "actual"
            alias.mkdir()
            actual.mkdir()
            (alias / "lean").write_bytes(SCRIPT.read_bytes())
            (alias / "lean").chmod(0o755)
            (actual / "lean").write_text("#!/bin/sh\nexit 0\n")
            (actual / "lean").chmod(0o755)
            with (
                patch.object(gate.shutil, "which", return_value=None),
                patch.object(gate.os, "get_exec_path", return_value=[str(alias), str(actual)]),
            ):
                self.assertEqual(gate.real_lean(), actual / "lean")

    def test_target_file_extracts_short_lean_path(self):
        self.assertEqual(
            gate._target_file(["-o", "out.olean", "/repo/TauCeti/Bernstein/Operator.lean", "--json"]),
            "Bernstein/Operator.lean",
        )
        self.assertEqual(gate._target_file(["Main.lean"]), "Main.lean")
        self.assertIsNone(gate._target_file(["--server"]))

    def test_short_wait_stays_silent_and_long_wait_logs_out_of_band_only(self):
        gib = 1024**3
        with tempfile.TemporaryDirectory() as directory:
            wait_log = Path(directory) / "waits.jsonl"
            # Short wait (< 15s grace): no out-of-band event, no stdout/stderr.
            with (
                patch.dict(os.environ, {gate.WAIT_LOG_VARIABLE: str(wait_log)}, clear=False),
                patch.object(gate, "cpu_usage", return_value=10),
                patch.object(gate, "memory", side_effect=[(28 * gib, 9 * gib), (28 * gib, 20 * gib)]),
                patch.object(gate, "memory_limit", return_value=60),
                patch.object(gate, "limit_headroom", return_value=None),
                patch.object(gate.time, "monotonic", side_effect=[100.0]),
                patch.object(gate.time, "sleep"),
                contextlib.redirect_stdout(io.StringIO()) as stdout,
                contextlib.redirect_stderr(io.StringIO()) as stderr,
            ):
                gate.wait_for_capacity(target="Bernstein/Operator.lean")
            self.assertFalse(wait_log.exists())
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(stderr.getvalue(), "")

            # Prolonged wait: emits once after >=15s grace, suppresses intermediate ticks,
            # repeats after >=60s, and emits resumed when capacity returns — all without touching stdout/stderr.
            with (
                patch.dict(os.environ, {gate.WAIT_LOG_VARIABLE: str(wait_log)}, clear=False),
                patch.object(gate, "cpu_usage", return_value=12.5),
                patch.object(
                    gate,
                    "memory",
                    side_effect=[
                        (28 * gib, 9 * gib),
                        (28 * gib, 9 * gib),
                        (28 * gib, 9 * gib),
                        (28 * gib, 9 * gib),
                        (28 * gib, 20 * gib),
                    ],
                ),
                patch.object(gate, "memory_limit", return_value=60),
                patch.object(gate, "limit_headroom", return_value=None),
                patch.object(gate.time, "monotonic", side_effect=[100.0, 116.0, 140.0, 180.0, 195.0]),
                patch.object(gate.time, "sleep"),
                contextlib.redirect_stdout(io.StringIO()) as stdout,
                contextlib.redirect_stderr(io.StringIO()) as stderr,
            ):
                gate.wait_for_capacity(target="Bernstein/Operator.lean")
            self.assertEqual(stdout.getvalue(), "")
            self.assertEqual(stderr.getvalue(), "")
            events = [json.loads(line) for line in wait_log.read_text().splitlines()]
            self.assertEqual([e["event"] for e in events], ["waiting", "waiting", "resumed"])
            self.assertEqual(events[0]["reason"], "ram")
            self.assertEqual(events[0]["target"], "Bernstein/Operator.lean")
            self.assertEqual(events[0]["waited_seconds"], 16.0)
            self.assertEqual(events[1]["waited_seconds"], 80.0)
            self.assertEqual(events[2]["waited_seconds"], 95.0)

    def test_unwritable_wait_log_never_fails_compilation(self):
        with (
            patch.dict(os.environ, {gate.WAIT_LOG_VARIABLE: "/nonexistent-dir/waits.jsonl"}, clear=False),
            patch.object(gate, "cpu_usage", return_value=10),
            patch.object(gate, "memory", side_effect=[(100, 10), (100, 10), (100, 90)]),
            patch.object(gate, "memory_limit", return_value=60),
            patch.object(gate, "limit_headroom", return_value=None),
            patch.object(gate.time, "monotonic", side_effect=[10.0, 30.0, 35.0]),
            patch.object(gate.time, "sleep"),
        ):
            gate.wait_for_capacity(target="Main.lean")


class LeanPressureMonitorTest(unittest.TestCase):
    def test_coalesces_parallel_waiters_rate_limits_and_announces_resume(self):
        from tauceti_worker.lean_pressure_monitor import LeanPressureMonitor

        gib = 1024**3
        now = [100.0]
        emitted: list[str] = []
        alive = {101, 102}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "waits.jsonl"
            path.write_text("")
            monitor = LeanPressureMonitor(
                path,
                owned=False,
                emit=emitted.append,
                report_interval=60.0,
                stale_after=150.0,
                pid_alive=lambda pid: pid in alive,
                clock=lambda: now[0],
            )
            with path.open("a", encoding="utf-8") as fh:
                for pid, target in ((101, "Bernstein/Operator.lean"), (102, "Choose/Unimodal.lean")):
                    fh.write(
                        json.dumps(
                            {
                                "event": "waiting",
                                "pid": pid,
                                "reason": "ram",
                                "mem_used": 64.3,
                                "mem_limit": 60,
                                "mem_available_bytes": int(9.4 * gib),
                                "mem_total_bytes": 28 * gib,
                                "headroom_bytes": None,
                                "target": target,
                            }
                        )
                        + "\n"
                    )
            monitor.poll_once()
            self.assertEqual(len(emitted), 1)
            self.assertIn("2 Lean compiler(s) waiting for RAM", emitted[0])
            self.assertIn("memory 64.3% / 60% used", emitted[0])
            self.assertIn("9.4 / 28.0 GiB available", emitted[0])
            self.assertIn("Bernstein/Operator.lean (+1 more)", emitted[0])

            # Polling again before report_interval emits nothing.
            now[0] = 130.0
            monitor.poll_once()
            self.assertEqual(len(emitted), 1)

            # After report_interval, repeats while still waiting; one PID died so count drops to 1.
            alive.discard(102)
            now[0] = 165.0
            monitor.poll_once()
            self.assertEqual(len(emitted), 2)
            self.assertIn("1 Lean compiler(s) waiting for RAM", emitted[1])

            # Remaining PID resumes -> single resume notice; subsequent polls stay quiet.
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"event": "resumed", "pid": 101}) + "\n")
            now[0] = 170.0
            monitor.poll_once()
            self.assertEqual(len(emitted), 3)
            self.assertEqual(emitted[2], "lean-pressure: capacity available; Lean compilation resumed")
            now[0] = 200.0
            monitor.poll_once()
            self.assertEqual(len(emitted), 3)

    def test_start_does_not_mutate_env_and_cleans_up_temp_file(self):
        from tauceti_worker.lean_pressure_monitor import WAIT_LOG_VARIABLE, LeanPressureMonitor

        original = {"PATH": "/usr/bin"}
        with patch("tauceti_worker.lean_pressure_monitor.sys.platform", "linux"):
            child_env, monitor = LeanPressureMonitor.start(original)
        self.assertNotIn(WAIT_LOG_VARIABLE, original)
        self.assertIsNotNone(monitor)
        assert monitor is not None
        self.assertEqual(child_env[WAIT_LOG_VARIABLE], str(monitor.path))
        self.assertTrue(monitor.path.exists())
        monitor.close()
        self.assertFalse(monitor.path.exists())

    def test_run_agent_proc_surfaces_out_of_band_wait_events_and_cleans_up(self):
        import sys

        from tauceti_worker import agents, lean_pressure_monitor

        if sys.platform != "linux":
            self.skipTest("Linux-only monitor")
        emitted: list[str] = []
        child_script = (
            "import json, os, time\n"
            "p = os.environ['TAUCETI_LEAN_PRESSURE_WAIT_LOG']\n"
            "with open(p, 'a') as f:\n"
            "    f.write(json.dumps({'event':'waiting','pid':os.getpid(),'reason':'ram',"
            "'mem_used':65.0,'mem_limit':60,'mem_available_bytes':9*1024**3,"
            "'mem_total_bytes':28*1024**3,'target':'Main.lean'}) + '\\n')\n"
            "time.sleep(0.15)\n"
            "with open(p, 'a') as f:\n"
            "    f.write(json.dumps({'event':'resumed','pid':os.getpid()}) + '\\n')\n"
            "time.sleep(0.15)\n"
        )
        orig_start = lean_pressure_monitor.LeanPressureMonitor.start
        created_paths: list[Path] = []

        def fast_start(env, **kwargs):
            child_env, mon = orig_start(env, emit=emitted.append, poll_interval=0.05)
            if mon is not None:
                created_paths.append(mon.path)
            return child_env, mon

        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(lean_pressure_monitor.LeanPressureMonitor, "start", side_effect=fast_start),
        ):
            rc = agents.run_agent_proc(
                [sys.executable, "-c", child_script],
                env=dict(os.environ),
                logdir=Path(td),
                label="agent-test",
                provider="deepseek",
            )
        self.assertEqual(rc, 0)
        self.assertEqual(len(created_paths), 1)
        self.assertFalse(created_paths[0].exists())
        self.assertTrue(any("1 Lean compiler(s) waiting for RAM" in m for m in emitted), emitted)
        self.assertTrue(any("Lean compilation resumed" in m for m in emitted), emitted)


if __name__ == "__main__":
    unittest.main()
