"""The repair agent's toolchain commands run in the build sandbox, and no credential is visible there."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_queue import repair, repair_agent_tools, repair_sandbox
from tauceti_worker import agents
from tauceti_worker.config import environment

BWRAP_STUB = """#!{python}
import json, os, sys
with open({log!r}, "a") as out:
    out.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd()}}) + "\\n")
"""
REAL_STUB = '#!/bin/sh\necho "real $(basename "$0") $*"\n'


def real_bwrap_works() -> bool:
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return False
    run = subprocess.run([bwrap, "--ro-bind", "/", "/", "--unshare-user", "--unshare-net", "true"], capture_output=True)
    return run.returncode == 0


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="agent-tools-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.elan = self.home / ".elan"
        self.toolchain = self.elan / "toolchains" / "leanprover--lean4---v4.0.0" / "bin"
        self.toolchain.mkdir(parents=True)
        (self.elan / "bin").mkdir()
        for name in ("lean", "lake", "leanchecker", "lean-extra", "clang"):
            (self.toolchain / name).write_text(REAL_STUB)
            (self.toolchain / name).chmod(0o755)
        self.bin = self.tmp / "bin"  # the host's PATH: the toolchain's commands and a recording bwrap
        self.bin.mkdir()
        for name in ("lake", "lean", "elan"):
            (self.bin / name).write_text(REAL_STUB)
            (self.bin / name).chmod(0o755)
        self.calls = self.tmp / "bwrap-calls.jsonl"
        (self.bin / "bwrap").write_text(BWRAP_STUB.format(python=sys.executable, log=str(self.calls)))
        (self.bin / "bwrap").chmod(0o755)
        self.worktree = self.tmp / "worktree"
        (self.worktree / "TauCeti" / "Sub").mkdir(parents=True)
        (self.worktree / "lakefile.toml").write_text('name = "probe"\n')
        self.root = self.tmp / "root"
        # The host's tools the commands need, and nothing else: no real bwrap, elan or Lean.
        system = self.tmp / "system"
        system.mkdir()
        for name in (
            "bash",
            "sh",
            "env",
            "readlink",
            "basename",
            "grep",
            "nice",
            "ls",
            "mkdir",
            "cat",
            "echo",
            "flock",
        ):
            if where := shutil.which(name):
                (system / name).symlink_to(where)
        self.env = {"HOME": str(self.home), "PATH": f"{self.bin}:{system}", "LANG": "C.UTF-8"}
        self.tools = repair_agent_tools.write_tools(self.root, self.env)
        self.agent_env = {
            **self.env,
            "PATH": f"{self.tools}:{self.env['PATH']}",
            "BASH_ENV": str(self.tools / repair_agent_tools.GUARD),
        }

    def bwrap_calls(self) -> list[dict]:
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def run_agent(self, command: str, cwd: Path, **extra) -> subprocess.CompletedProcess:
        return subprocess.run(
            [shutil.which("bash"), "-c", command],
            cwd=cwd,
            env={**self.agent_env, **extra},
            # A bash whose stdin is a socket reads the system bashrc instead of BASH_ENV, as if run
            # by sshd; the worker never gives its agent one.
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )


class Shims(Fixture):
    def test_every_toolchain_command_has_a_shim(self):
        names = {p.name for p in self.tools.iterdir() if p.is_symlink()}
        self.assertTrue(set(repair_agent_tools.COMMANDS) <= names)
        self.assertIn("lean-extra", names, "lean* executables of installed toolchains")
        self.assertNotIn("clang", names)
        for name in names:
            self.assertEqual(os.readlink(self.tools / name), repair_agent_tools.SHIM)
        self.assertEqual(repair_agent_tools.write_tools(self.root, self.env), self.tools, "rewriting is idempotent")

    def test_lake_runs_in_the_sandbox_from_the_callers_directory(self):
        cwd = self.worktree / "TauCeti" / "Sub"
        run = self.run_agent("lake env lean --run X.lean; lean --version; elan run v4 lean", cwd)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("real", run.stdout, "no command reached the host's toolchain")
        calls = self.bwrap_calls()
        self.assertEqual(
            [c["argv"][c["argv"].index("--") + 1 :] for c in calls],
            [["lake", "env", "lean", "--run", "X.lean"], ["lean", "--version"], ["elan", "run", "v4", "lean"]],
        )
        for call in calls:
            argv = call["argv"]
            self.assertIn("--unshare-net", argv)
            self.assertEqual(argv[argv.index("--chdir") + 1], str(cwd))
            binds = [(argv[i + 1], argv[i + 2]) for i, a in enumerate(argv) if a == "--ro-bind"]
            self.assertIn((str(self.worktree), str(self.worktree)), binds, "the worktree is the Lake project")
            path = dict((argv[i + 1], argv[i + 2]) for i, a in enumerate(argv) if a == "--setenv")["PATH"]
            self.assertNotIn(str(self.tools), path)

    def test_a_command_inside_lake_state_belongs_to_its_worktree(self):
        packages = self.worktree / ".lake" / "packages" / "mathlib"
        packages.mkdir(parents=True)
        (packages / "lakefile.lean").write_text("")
        self.assertEqual(repair_agent_tools.project_root(packages), self.worktree)
        self.assertEqual(repair_agent_tools.project_root(self.worktree / "TauCeti"), self.worktree)
        self.assertIsNone(repair_agent_tools.project_root(self.tmp))

    def test_a_symlinked_seed_package_keeps_its_worktree_and_stays_read_only(self):
        seed = self.tmp / "seed"
        (seed / "mathlib").mkdir(parents=True)
        (seed / "mathlib" / "lakefile.lean").write_text("")
        (self.worktree / ".lake").mkdir()
        (self.worktree / ".lake" / "packages").symlink_to(seed)
        logical = self.worktree / ".lake" / "packages" / "mathlib"
        run = self.run_agent(
            f"cd {logical} && lake build", self.worktree, **{repair_sandbox.READ_ONLY_VARIABLE: str(seed)}
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        argv = self.bwrap_calls()[-1]["argv"]
        self.assertEqual(argv[argv.index("--chdir") + 1], str(logical))
        self.assertIn(
            ["--bind", str(self.worktree / ".lake"), str(self.worktree / ".lake")],
            [argv[i : i + 3] for i in range(len(argv))],
        )
        self.assertNotIn(str(seed / "mathlib" / ".lake"), argv)
        self.assertIn(["--ro-bind", str(seed), str(seed)], [argv[i : i + 3] for i in range(len(argv))])
        # Reached by its physical path, the seed is refused as a worktree of its own.
        run = self.run_agent("lake build", seed / "mathlib", **{repair_sandbox.READ_ONLY_VARIABLE: str(seed)})
        self.assertEqual(run.returncode, 127)
        self.assertIn("which builds may only read", run.stderr)

    def test_a_packages_link_the_worker_made_is_bound(self):
        parent = self.tmp / "task" / ".lake" / "packages"
        (parent / "mathlib").mkdir(parents=True)
        repair.link_shared_packages(self.worktree, parent)
        self.assertFalse((self.worktree / ".tauceti-repair").exists(), "the record is outside the checkout")
        argv = repair_sandbox.sandbox_argv(["true"], self.worktree, self.env, bwrap=str(self.bin / "bwrap"))
        # The parent's `.lake` is bound, which no sandbox can replace, not its rewritable `packages`.
        lake = parent.parent
        self.assertIn(["--ro-bind", str(lake), str(lake)], [argv[i : i + 3] for i in range(len(argv))])
        # The parent's build replaces the recorded directory by a link elsewhere: nothing is bound.
        parent.rename(parent.with_name("moved"))
        parent.symlink_to(self.home)
        argv = repair_sandbox.sandbox_argv(["true"], self.worktree, self.env, bwrap=str(self.bin / "bwrap"))
        self.assertNotIn(str(self.home), [argv[i + 1] for i, a in enumerate(argv) if a == "--ro-bind"])
        # The build rewrites the link: its new target is not the recorded one, so nothing is bound.
        (self.worktree / ".lake" / "packages").unlink()
        (self.worktree / ".lake" / "packages").symlink_to(self.home)
        argv = repair_sandbox.sandbox_argv(["true"], self.worktree, self.env, bwrap=str(self.bin / "bwrap"))
        self.assertNotIn(str(self.home), [argv[i + 1] for i, a in enumerate(argv) if a == "--ro-bind"])

    def test_a_parent_link_rewritten_before_the_helper_exists_is_not_recorded(self):
        for target in (Path("/proc"), self.home):
            with self.subTest(target=target):
                repair.link_shared_packages(self.worktree, target)
                self.assertEqual(repair_sandbox.linked_packages(self.worktree), [])
                argv = repair_sandbox.sandbox_argv(["true"], self.worktree, self.env, bwrap=str(self.bin / "bwrap"))
                self.assertNotIn(str(target), [argv[i + 1] for i, a in enumerate(argv) if a == "--ro-bind"])

    def test_a_record_committed_into_the_checkout_is_ignored(self):
        (self.worktree / ".tauceti-repair").mkdir()
        (self.worktree / ".tauceti-repair" / "packages-link").write_text("/proc\n")
        (self.worktree / ".lake").mkdir()
        (self.worktree / ".lake" / "packages").symlink_to("/proc")
        argv = repair_sandbox.sandbox_argv(["true"], self.worktree, self.env, bwrap=str(self.bin / "bwrap"))
        self.assertNotIn(["--ro-bind", "/proc", "/proc"], [argv[i : i + 3] for i in range(len(argv))])

    def test_a_packages_link_the_build_rewrote_binds_nothing(self):
        (self.worktree / ".lake").mkdir()
        (self.worktree / ".lake" / "packages").symlink_to("/proc")
        env = {**self.env, repair_sandbox.READ_ONLY_VARIABLE: str(self.tmp / "seed")}
        argv = repair_sandbox.sandbox_argv(["true"], self.worktree, env, bwrap=str(self.bin / "bwrap"))
        self.assertNotIn(["--ro-bind", "/proc", "/proc"], [argv[i : i + 3] for i in range(len(argv))])
        argv = repair_sandbox.sandbox_argv(["true"], self.worktree, self.env, bwrap=str(self.bin / "bwrap"))
        self.assertNotIn(["--ro-bind", "/proc", "/proc"], [argv[i : i + 3] for i in range(len(argv))])

    def test_outside_a_lake_project_the_shims_refuse(self):
        run = self.run_agent("lean --version", self.tmp)
        self.assertEqual(run.returncode, 126)
        self.assertIn("runs only inside the repair worktree", run.stderr)
        self.assertEqual(self.bwrap_calls(), [])

    def test_without_bwrap_the_shims_fail_closed(self):
        which = repair_sandbox.shutil.which
        cwd = os.getcwd()
        os.chdir(self.worktree)
        self.addCleanup(os.chdir, cwd)
        with (
            patch.dict(os.environ, self.agent_env, clear=True),
            patch.object(
                repair_sandbox.shutil, "which", lambda name, **kw: None if name == "bwrap" else which(name, **kw)
            ),
            patch.object(repair_agent_tools.os, "execvpe", side_effect=AssertionError("ran")),
            patch("sys.stderr") as stderr,
        ):
            self.assertEqual(repair_agent_tools.shim_main([str(self.tools / "lake"), "build"]), 127)
        self.assertIn("build sandbox is unavailable", "".join(c.args[0] for c in stderr.write.call_args_list))

    def test_the_disabled_sandbox_runs_the_real_command_with_a_warning(self):
        run = self.run_agent("lake build X", self.worktree, TAUCETI_QUEUE_SANDBOX="0")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), "real lake build X", "the shim does not call itself")
        self.assertIn("WITHOUT the bwrap sandbox", run.stderr)
        self.assertEqual(self.bwrap_calls(), [])


SLOW_BWRAP_STUB = """#!{python}
import json, sys, time
with open({log!r}, "a") as out:
    out.write(json.dumps({{"argv": sys.argv[1:]}}) + "\\n")
command = sys.argv[sys.argv.index("--") + 1 :]
if any(a.endswith("slow.lean") for a in command):
    time.sleep(60)
if any(a.endswith("stubborn.lean") for a in command):
    # A descendant that ignores SIGTERM outlives this leader, which exits on it.
    import subprocess
    marker = command[-1] + ".alive"
    subprocess.Popen([sys.executable, "-c", (
        "import signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "open(sys.argv[1], 'w').close(); time.sleep(60)"), marker])
    time.sleep(60)
if any(a.endswith("killed.lean") for a in command):
    import os, signal
    os.kill(os.getpid(), signal.SIGTERM)
sys.exit(3 if "fails.lean" in command else 0)
"""


class LeanLimit(Fixture):
    """In a fix turn after the build passed, an agent-run Lean elaboration is stopped at the limit."""

    def setUp(self):
        super().setUp()
        (self.bin / "bwrap").write_text(SLOW_BWRAP_STUB.format(python=sys.executable, log=str(self.calls)))

    def test_only_lean_and_lake_env_and_lake_lean_are_elaborations(self):
        elaboration = repair_agent_tools.elaboration
        self.assertTrue(elaboration("lean", ["T.lean"]))
        self.assertTrue(elaboration("lake", ["env", "lean", "T.lean"]))
        self.assertTrue(elaboration("lake", ["-d", "build", "env", "lean", "T.lean"]), "an option's value")
        self.assertTrue(elaboration("lake", ["--quiet", "lean", "T.lean"]))
        self.assertTrue(elaboration("lake", ["+leanprover/lean4:v4.34.0", "env", "lean", "T.lean"]))
        self.assertTrue(elaboration("lean", ["+leanprover/lean4:v4.34.0", "T.lean"]))
        self.assertFalse(elaboration("lake", ["+leanprover/lean4:v4.34.0", "build"]))
        for option in (["--log-level", "warning"], ["--fail-level", "error"], ["--packages", "o.json"], ["-o", "x"]):
            self.assertTrue(elaboration("lake", [*option, "env", "lean", "T.lean"]), option)
        self.assertTrue(elaboration("lake", ["--config", "build", "env", "lean", "T.lean"]), "a newer Lake's option")
        self.assertFalse(elaboration("lake", ["--log-level", "info", "build", "Env.lean", "TauCeti.Lean"]))
        self.assertFalse(elaboration("lake", ["build", "TauCeti.A"]))
        self.assertFalse(elaboration("lake", ["-R", "build"]))
        self.assertFalse(elaboration("lake", []))
        self.assertFalse(elaboration("elan", ["run", "v4", "lean"]))
        self.assertFalse(elaboration("leanchecker", ["X"]))

    def test_the_limit_is_read_fail_open(self):
        limit = repair_agent_tools.lean_limit
        variable = repair_agent_tools.LEAN_LIMIT_VARIABLE
        self.assertEqual(limit("lean", ["T.lean"], {variable: "600"}), 600.0)
        self.assertIsNone(limit("lake", ["build"], {variable: "600"}), "builds are never limited")
        for value in (None, "", " ", "ten", "0", "-5", "inf", "nan"):
            env = {} if value is None else {variable: value}
            self.assertIsNone(limit("lean", ["T.lean"], env), value)

    def test_a_long_elaboration_is_stopped_with_a_pointer_to_check_findings(self):
        started = time.monotonic()
        run = self.run_agent(
            "lake env lean .lake/tmp/slow.lean", self.worktree, **{repair_agent_tools.LEAN_LIMIT_VARIABLE: "1"}
        )
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(run.returncode, repair_agent_tools.LIMIT_EXIT, run.stderr)
        self.assertIn("stopped `lake env lean .lake/tmp/slow.lean` after", run.stderr)
        self.assertIn(".tauceti-repair/check-findings", run.stderr)
        self.assertIn("maxHeartbeats 0", run.stderr)

    def test_a_command_within_the_limit_keeps_its_exit_status(self):
        variable = {repair_agent_tools.LEAN_LIMIT_VARIABLE: "30"}
        self.assertEqual(self.run_agent("lean fails.lean", self.worktree, **variable).returncode, 3)
        run = self.run_agent("lean ok.lean", self.worktree, **variable)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("stopped", run.stderr)

    def test_a_descendant_that_ignores_sigterm_is_killed_too(self):
        marker = self.worktree / "stubborn.lean.alive"
        run = self.run_agent("lean stubborn.lean", self.worktree, **{repair_agent_tools.LEAN_LIMIT_VARIABLE: "2"})
        self.assertEqual(run.returncode, repair_agent_tools.LIMIT_EXIT, run.stderr)
        self.assertTrue(marker.exists(), "the descendant started")
        alive = subprocess.run(["pgrep", "-f", str(marker)], capture_output=True, text=True).stdout.split()
        self.assertEqual(alive, [], "the whole group is gone")

    @unittest.skipUnless(real_bwrap_works(), "needs bwrap with unprivileged user namespaces")
    def test_the_limit_tears_down_a_real_sandbox(self):
        marker = f"sleep {os.getpid() % 1000 + 5000}"
        wrapped = [
            shutil.which("bwrap"),
            *("--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-user", "--unshare-pid"),
            *("--die-with-parent", "--new-session", "sh", "-c", f"{marker} & wait"),
        ]
        with patch("sys.stderr"):
            rc = repair_agent_tools.run_limited(wrapped, dict(os.environ), 1, "lean", ["slow.lean"])
        self.assertEqual(rc, repair_agent_tools.LIMIT_EXIT)
        alive = subprocess.run(["pgrep", "-fx", marker], capture_output=True, text=True).stdout.split()
        self.assertEqual(alive, [], "nothing of the sandbox is left")

    def test_a_command_killed_by_a_signal_exits_as_a_shell_reports_it(self):
        run = self.run_agent("lean killed.lean", self.worktree, **{repair_agent_tools.LEAN_LIMIT_VARIABLE: "30"})
        self.assertEqual(run.returncode, 128 + 15)

    def test_builds_and_turns_without_the_limit_run_unlimited(self):
        with patch.object(repair_agent_tools, "run_limited", side_effect=AssertionError("limited")):
            for argv, extra in (
                (["lake", "build", "slow.lean"], {repair_agent_tools.LEAN_LIMIT_VARIABLE: "1"}),
                (["lean", "slow.lean"], {}),
            ):
                self.assertEqual(self.shim(argv, extra), [argv[0], *argv[1:]])

    def test_a_limit_that_cannot_be_set_up_runs_the_command_as_before(self):
        with patch.object(repair_agent_tools, "lean_limit", side_effect=RuntimeError("broken")):
            argv = ["lean", "slow.lean"]
            self.assertEqual(self.shim(argv, {repair_agent_tools.LEAN_LIMIT_VARIABLE: "1"}), argv)

    def shim(self, argv: list[str], extra: dict) -> list[str]:
        """The sandboxed command the shim execs for ``argv``, without running it."""
        cwd = os.getcwd()
        os.chdir(self.worktree)
        self.addCleanup(os.chdir, cwd)
        ran = []

        def execvpe(_file, wrapped, _env):
            ran.append(wrapped[wrapped.index("--") + 1 :])
            return 0

        with (
            patch.dict(os.environ, {**self.agent_env, **extra}, clear=True),
            patch.object(repair_agent_tools.os, "execvpe", side_effect=execvpe),
        ):
            repair_agent_tools.shim_main([str(self.tools / argv[0]), *argv[1:]])
        return ran[0]


class LeanJobs(Fixture):
    """Decision 219, option B: every repair build runs with ``LEAN_NUM_THREADS`` capped."""

    def setenv(self, argv: list[str]) -> dict[str, str]:
        return {argv[i + 1]: argv[i + 2] for i, a in enumerate(argv[:-2]) if a == "--setenv"}

    def argv(self, env: dict, **options) -> list[str]:
        return repair_sandbox.sandbox_argv(["true"], self.worktree, env, bwrap=str(self.bin / "bwrap"), **options)

    def test_an_offline_build_gets_the_default_cap(self):
        self.assertEqual(self.setenv(self.argv(self.env))["LEAN_NUM_THREADS"], str(repair_sandbox.DEFAULT_LEAN_JOBS))
        self.assertEqual(repair_sandbox.DEFAULT_LEAN_JOBS, 16)

    def test_the_setting_overrides_the_cap_and_zero_removes_it(self):
        variable = repair_sandbox.LEAN_JOBS_VARIABLE
        self.assertEqual(self.setenv(self.argv({**self.env, variable: " 6 "}))["LEAN_NUM_THREADS"], "6")
        self.assertNotIn("LEAN_NUM_THREADS", self.setenv(self.argv({**self.env, variable: "0"})))
        for bad in ("many", "-3", "2.5"):
            with self.assertLogs("tauceti_queue.repair_sandbox", "WARNING"):
                self.assertEqual(
                    self.setenv(self.argv({**self.env, variable: bad}))["LEAN_NUM_THREADS"],
                    str(repair_sandbox.DEFAULT_LEAN_JOBS),
                )

    def test_the_build_environment_never_reaches_the_sandbox(self):
        argv = self.argv({**self.env, "LEAN_NUM_THREADS": "96"})
        self.assertEqual(self.setenv(argv)["LEAN_NUM_THREADS"], str(repair_sandbox.DEFAULT_LEAN_JOBS))

    def test_fetches_and_opted_out_checks_are_not_capped(self):
        self.assertNotIn("LEAN_NUM_THREADS", self.setenv(self.argv(self.env, network=True)))
        self.assertNotIn("LEAN_NUM_THREADS", self.setenv(self.argv(self.env, cap_jobs=False)))
        # A caller's own value wins, and is the only one set.
        argv = self.argv(self.env, extra_env={"LEAN_NUM_THREADS": "2"})
        self.assertEqual([argv[i + 2] for i, a in enumerate(argv[:-2]) if argv[i + 1] == "LEAN_NUM_THREADS"], ["2"])

    def test_the_agents_lake_runs_capped(self):
        run = self.run_agent("lake build X", self.worktree, **{repair_sandbox.LEAN_JOBS_VARIABLE: "5"})
        self.assertEqual(run.returncode, 0, run.stderr)
        (call,) = self.bwrap_calls()
        self.assertEqual(self.setenv(["bwrap", *call["argv"]])["LEAN_NUM_THREADS"], "5")

    def test_the_disabled_sandbox_is_capped_too(self):
        def assignments(**options) -> list[str]:
            with self.assertLogs("tauceti_queue.repair_sandbox", "WARNING"):
                argv = repair_sandbox.sandboxed_lake(["lake", "build"], self.worktree, self.env, **options)
            return [a for a in argv if a.startswith("LEAN_NUM_THREADS=")]

        with patch.dict(os.environ, {repair_sandbox.DISABLE_VARIABLE: "0"}):
            self.assertEqual(assignments(), [f"LEAN_NUM_THREADS={repair_sandbox.DEFAULT_LEAN_JOBS}"])
            self.assertEqual(assignments(cap_jobs=False), [])
            self.assertEqual(assignments(network=True), [])
            # extra_env reaches the command through the caller's process environment: not overridden.
            self.assertEqual(assignments(extra_env={"LEAN_NUM_THREADS": "2"}), [])

    def test_verification_builds_are_capped_and_the_audit_and_lint_are_not(self):
        from tauceti_queue import repair_audit

        seen = []

        def wrapped(argv, worktree, env, **options):
            seen.append(options.get("cap_jobs"))
            return ["true"]

        with patch.object(repair_audit.repair_sandbox, "sandboxed_lake", side_effect=wrapped):
            repair_audit._sandboxed(["lake", "build"], self.worktree, self.env, None, self.tmp / "a.log", 30)
            repair_audit._sandboxed(["true"], self.worktree, self.env, None, self.tmp / "b.log", 30, cap_jobs=False)
        self.assertEqual(seen, [True, False])
        # Every opt-out in the verifier is a driver of the audit or a lint, never a `lake build`.
        import ast
        import inspect

        from tauceti_queue import repair_targeted

        opted_out, builds = [], []
        for module in (repair_audit, repair_targeted):
            for node in ast.walk(ast.parse(inspect.getsource(module))):
                if not isinstance(node, ast.Call):
                    continue
                names = [ast.unparse(node.func), *(ast.unparse(a) for a in node.args[:1])]
                if not any(n.endswith("_sandboxed") for n in names):
                    continue
                text = ast.unparse(node)
                off = any(k.arg == "cap_jobs" and ast.unparse(k.value) == "False" for k in node.keywords)
                (opted_out if off else builds).append(text)
        self.assertEqual(len(opted_out), 7, opted_out)
        self.assertFalse([t for t in opted_out if "'build'" in t], opted_out)
        self.assertTrue([t for t in builds if "'build'" in t and "verify-build.log" in t], builds)
        self.assertTrue([t for t in builds if "'build'" in t and "'build.log'" in t], builds)

    def test_the_agent_inherits_the_workers_cap(self):
        variable = repair_sandbox.LEAN_JOBS_VARIABLE
        for value, expected in ((None, "16"), ("12", "12"), ("0", "0")):
            env = {**self.env, **({variable: value} if value is not None else {})}
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(repair.isolation_env(self.root, {}, "claude")[variable], expected)


class CommandLimit(Fixture):
    """Any command the agent runs, whatever the program, is stopped at the command limit; builds are not."""

    variable = repair_agent_tools.COMMAND_LIMIT_VARIABLE
    STUBBORN = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"

    def setUp(self):
        super().setUp()
        for name, where in (("sleep", shutil.which("sleep")), ("python3", sys.executable)):
            (self.tmp / "system" / name).symlink_to(where)

    def run_command(self, command: str, limit: str | None = "1", timeout: float = 30) -> subprocess.CompletedProcess:
        """``command`` as an agent harness runs it: its own session, output captured in pipes. The
        timeout fails a test whose descendant kept a pipe open past the limit."""
        return subprocess.run(
            [shutil.which("bash"), "-c", command],
            cwd=self.worktree,
            env={**self.agent_env, **({self.variable: limit} if limit is not None else {})},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            start_new_session=True,
            timeout=timeout,
        )

    def alive(self, marker: str) -> list[str]:
        return subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True).stdout.split()

    def test_only_builds_are_unlimited(self):
        unlimited = repair_agent_tools.unlimited
        for command in (
            "lake build",
            "cd w; lake build TauCeti.A 2>&1 | tail",
            "lake build>build.log",
            "'lake' build",
            'lake "build" X',
            "timeout 3000 lake --quiet build --iofail",
            "lake +leanprover/lean4:v4.37.0 build X",
            "lake -d sub build",
            "lake --dir sub build",
            "lake --log-level info build",
            'lake --dir "$(pwd)" build TauCeti.A',
            "lake 2>&1 build TauCeti.A",
            "lake build X &> .lake/b.log",
            'lake -d "/tmp/review worktree" build',
            "lake \\\n  build TauCeti.A",
            "cd /w && /home/u/.elan/bin/lake build X",
            "nice lake -R build",
            ".tauceti-repair/build TauCeti.A --dependents",
            ".tauceti-repair/build",
            "./.tauceti-repair/check-findings; echo $?",
            ".tauceti-repair/check",
            "python3 /root/tools/build TauCeti.A",
            "'eval' 'cd /w && .tauceti-repair/build TauCeti.A'",
            "while [ -e .tauceti-repair/build.lock ]; do sleep 60; done; cat .tauceti-repair/errors.jsonl",
            "sleep 600; tail -1 .tauceti-repair/build.log",
        ):
            self.assertTrue(unlimited(command), command)
        for command in (
            "python3 .lake/scratch/scan.py TauCeti.A",
            "lake env lean .lake/scratch/T.lean",
            "lake env lean T.lean >/tmp/build",
            "lake lean T.lean",
            "lean T.lean",
            "ls .lake/build/lib/lean",
            "grep -r foo .lake/build/ir",
            "sleep 600; tail .lake/b2.log",
            "make-lake build",
            "lake builder",
            "lake env lean build.lean; echo build",
            "lake env lean -o .lake/build/x.olean T.lean",
            "echo lake; build",
            "find TauCeti -name '*.lean' | xargs grep -l x",
            "git log -S name",
        ):
            self.assertFalse(unlimited(command), command)

    def test_classification_is_linear(self):
        started = time.monotonic()
        self.assertFalse(repair_agent_tools.unlimited("lake " + "-d " * 40000 + "env lean T.lean"))
        self.assertFalse(repair_agent_tools.unlimited("lake -d " * 20000 + "x"))
        self.assertLess(time.monotonic() - started, 2)

    def test_the_limit_is_read_fail_open(self):
        limit = repair_agent_tools.command_limit
        self.assertEqual(limit("600"), 600.0)
        self.assertEqual(limit(" 0.5 "), 0.5)
        for value in (None, "", " ", "ten", "0", "-5", "inf", "nan"):
            self.assertIsNone(limit(value), value)

    def test_a_long_command_is_stopped_with_a_message(self):
        started = time.monotonic()
        run = self.run_command("echo begun; python3 -c 'import time; time.sleep(60)'; echo never")
        self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(run.stdout.split(), ["begun"], run.stderr)
        self.assertIn(run.returncode, (-9, 128 + 9), run.stderr)
        self.assertTrue(run.stderr.startswith("tauceti repair: stopped this command after 1 s"), run.stderr)
        self.assertIn("Do not run it again as it is", run.stderr)
        self.assertIn("lake query +Module.Name:transImports", run.stderr)

    def test_the_message_is_the_last_thing_written(self):
        """Even a descendant with a SIGTERM handler that writes cannot bury the message: nothing runs a
        handler, and the message comes after everything else."""
        handler = (
            "import os, signal, time; signal.signal(signal.SIGTERM, lambda *_: os.write(2, b'cleanup')); time.sleep(60)"
        )
        run = self.run_command(f'echo early >&2; python3 -c "{handler}" & wait')
        self.assertTrue(run.stderr.startswith("early\ntauceti repair: stopped"), run.stderr)
        self.assertNotIn("cleanup", run.stderr)

    def test_descendants_are_killed_even_when_orphaned_or_stubborn(self):
        marker = f"descendant-{os.getpid()}-{time.monotonic_ns()}"
        # The middle shell exits at once, so the stubborn grandchild is an orphan of the command.
        run = self.run_command(f"""sh -c 'python3 -c "{self.STUBBORN}" {marker} &'; sleep 60""")
        self.assertIn(run.returncode, (-9, 128 + 9), run.stderr)
        self.assertEqual(self.alive(marker), [], "nothing of the command is left")

    def test_a_background_job_left_behind_is_stopped_at_the_limit(self):
        marker = f"background-{os.getpid()}-{time.monotonic_ns()}"
        started = time.monotonic()
        run = self.run_command(f'python3 -c "{self.STUBBORN}" {marker} >/dev/null 2>&1 & echo left', limit="2")
        self.assertEqual((run.returncode, run.stdout), (0, "left\n"), run.stderr)
        self.assertLess(time.monotonic() - started, 2, "the shell's own exit is not delayed")
        deadline = time.monotonic() + 15
        while self.alive(marker) and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertEqual(self.alive(marker), [], "the job is stopped at the command's limit")

    def test_a_quick_command_is_not_delayed_and_keeps_its_status(self):
        started = time.monotonic()
        run = self.run_command("echo out; echo err >&2; exit 3", limit="30")
        self.assertLess(time.monotonic() - started, 5, "the watch holds none of the command's output")
        self.assertEqual((run.returncode, run.stdout, run.stderr), (3, "out\n", "err\n"))

    def test_builds_and_an_unset_limit_run_unlimited(self):
        for command, limit in (
            ("lake build >/dev/null; sleep 3; echo done", "1"),
            (".tauceti-repair/build X 2>/dev/null; sleep 3; echo done", "1"),
            ("sleep 3; echo done", None),
            ("sleep 3; echo done", "ten"),
        ):
            with self.subTest(command=command, limit=limit):
                run = self.run_command(command, limit)
                self.assertEqual(run.stdout.split(), ["done"], run.stderr)
                self.assertNotIn("stopped this command", run.stderr)

    def test_one_watch_per_command_whatever_shells_it_starts(self):
        """A nested bash finds its owner alive and adds no watch of its own; the outer one stops it all."""
        run = self.run_command("bash -c 'echo $__TAUCETI_WATCHED; sleep 60'; echo never")
        self.assertEqual(run.stderr.count("stopped this command"), 1, run.stderr)
        self.assertNotIn("never", run.stdout)
        self.assertTrue(run.stdout.strip().isdigit(), run.stdout)

    def test_the_watch_never_stops_a_shell_it_did_not_start(self):
        sleeper = subprocess.Popen(["sleep", "30"])
        self.addCleanup(sleeper.kill)
        watch = subprocess.run(
            [str(self.tools / repair_agent_tools.WATCH), str(sleeper.pid), "1"],
            input="sleep 30",
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(watch.returncode, 0)
        self.assertIsNone(sleeper.poll(), "not its parent: left alone")


class ShellGuard(Fixture):
    def test_a_toolchain_executable_named_by_path_is_refused(self):
        for command in (
            f"{self.toolchain}/lean --version",
            '"$HOME/.elan/toolchains/leanprover--lean4---v4.0.0/bin/lean" --version',
            "~/.elan/toolchains/leanprover--lean4---v4.0.0/bin/lake build",
            f"env FOO=1 {self.toolchain}/leanchecker x",
            f"f() {{ {self.toolchain}/lean; }}; f",
            f"echo $({self.toolchain}/lean)",
            f"set -e; {self.toolchain}/lean; echo survived",
            f"PATH=/nonexistent; {self.toolchain}/lean --version",
            f"IFS=$'\\n'; {self.toolchain}/lean --version",
        ):
            with self.subTest(command=command):
                run = self.run_agent(command, self.worktree)
                self.assertNotIn("real", run.stdout)
                self.assertNotIn("survived", run.stdout)
                self.assertIn("bypasses the build sandbox", run.stderr)

    def test_a_path_that_skips_the_shims_is_refused(self):
        for command in (
            f'PATH="{self.bin}:$PATH" lake build',
            f"PATH={self.bin} lean --version",
            f"env PATH={self.bin} lake build",
            "env -i lake build",
            "env -u PATH lake build",
            "command -p lean --version",
            "env -u LANG -i lean --version",
            "env -C . -i lean --version",
            "env -vi lean --version",
            "nice env --ignore-environment lake build",
            f"FOO=1 PATH='{self.bin}' elan show",
        ):
            with self.subTest(command=command):
                run = self.run_agent(command, self.worktree)
                self.assertNotIn("real", run.stdout)
                self.assertIn("sets or resets PATH", run.stderr)
        run = self.run_agent(
            f'PATH="{self.tools}:$PATH" lake build; grep -ci lean lakefile.toml; env -u FOO lean x; command -v lean',
            self.worktree,
        )
        self.assertEqual(run.stdout.split(), ["0", str(self.tools / "lean")], run.stderr)
        self.assertEqual(len(self.bwrap_calls()), 2)

    def test_ordinary_commands_and_named_tools_pass(self):
        run = self.run_agent(
            "echo TauCeti/Lean/Foo.lean; ls lakefile.toml; lake build; mkdir -p d/lean; echo ok", self.worktree
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.split(), ["TauCeti/Lean/Foo.lean", "lakefile.toml", "ok"])
        self.assertEqual(run.stderr, "")
        self.assertEqual(len(self.bwrap_calls()), 1)

    def test_the_shims_stay_first_on_path(self):
        run = self.run_agent(
            f'PATH="{self.bin}:$PATH"; type -P lake; export PATH={self.bin}; type -P lean', self.worktree
        )
        self.assertEqual(run.stdout.split(), [str(self.tools / "lake"), str(self.tools / "lean")], run.stderr)


class Credentials(Fixture):
    def test_credentials_inside_a_bound_tree_are_masked(self):
        pool = self.tmp / "pool"
        (pool / "app").mkdir(parents=True)
        key = pool / "repair-cache-key"
        key.write_text("secret")
        env = {
            **self.env,
            "LAKE_CACHE_DIR": str(pool),
            "TAUCETI_REPAIR_CACHE_KEY_FILE": str(key),
            "TAUCETI_QUEUE_GITHUB_APP": str(pool / "app"),
        }
        argv = repair_sandbox.sandbox_argv(["true"], self.worktree, env, bwrap=str(self.bin / "bwrap"))
        tail = argv[argv.index("--bind", argv.index(str(pool)) - 1) :]
        self.assertIn(["--ro-bind", "/dev/null", str(key)], [tail[i : i + 3] for i in range(len(tail))])
        self.assertIn(["--tmpfs", str(pool / "app")], [tail[i : i + 2] for i in range(len(tail))])
        self.assertLess(argv.index(str(key)), argv.index("--remount-ro"))

    def test_a_credential_under_a_symlinked_bind_is_masked_where_it_appears(self):
        data = self.tmp / "data"
        (data / "pool").mkdir(parents=True)
        key = data / "pool" / "repair-cache-key"
        key.write_text("secret")
        (self.tmp / "pool").symlink_to(data / "pool")
        usage = data / "pool" / "usage.json"
        usage.write_text("secret")
        env = {
            **self.env,
            "LAKE_CACHE_DIR": str(self.tmp / "pool"),
            "TAUCETI_REPAIR_CACHE_KEY_FILE": str(key),
            "TAUCETI_CLAUDE_USAGE_CREDENTIALS": str(usage),
        }
        argv = repair_sandbox.sandbox_argv(["true"], self.worktree, env, bwrap=str(self.bin / "bwrap"))
        triples = [argv[i : i + 3] for i in range(len(argv))]
        for name in ("repair-cache-key", "usage.json"):
            self.assertIn(["--ro-bind", "/dev/null", str(self.tmp / "pool" / name)], triples)

    def test_a_relative_credential_path_is_resolved_and_masked(self):
        pool = self.tmp / "pool"
        pool.mkdir()
        (pool / "token").write_text("secret")
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        env = {**self.env, "LAKE_CACHE_DIR": str(pool), "TAUCETI_QUEUE_TOKEN_FILE": "pool/token"}
        self.assertIn(pool / "token", repair_sandbox.credential_paths(env))
        argv = repair_sandbox.sandbox_argv(["true"], self.worktree, env, bwrap=str(self.bin / "bwrap"))
        self.assertIn(["--ro-bind", "/dev/null", str(pool / "token")], [argv[i : i + 3] for i in range(len(argv))])

    def test_a_key_linked_into_a_credential_directory_is_masked_at_its_target(self):
        pool = self.tmp / "pool"
        pool.mkdir()
        (pool / "private-key.pem").write_text("secret")
        app = self.tmp / "app"
        app.mkdir()
        (app / "github-private-key.pem").symlink_to(pool / "private-key.pem")
        env = {**self.env, "LAKE_CACHE_DIR": str(pool), "TAUCETI_QUEUE_GITHUB_APP": str(app)}
        argv = repair_sandbox.sandbox_argv(["true"], self.worktree, env, bwrap=str(self.bin / "bwrap"))
        self.assertIn(
            ["--ro-bind", "/dev/null", str(pool / "private-key.pem")], [argv[i : i + 3] for i in range(len(argv))]
        )

    def test_a_bind_inside_a_linked_credential_directory_is_refused(self):
        secrets = self.tmp / "secrets"
        (secrets / "pool").mkdir(parents=True)
        ssh = self.home / ".ssh"
        ssh.mkdir()
        (ssh / "keys").symlink_to(secrets)
        env = {**self.env, "LAKE_CACHE_DIR": str(secrets / "pool")}
        with self.assertRaisesRegex(repair_sandbox.SandboxUnavailable, "inside the credential path"):
            repair_sandbox.sandbox_argv(["true"], self.worktree, env, bwrap=str(self.bin / "bwrap"))

    def test_a_credential_value_that_is_not_a_path_is_never_copied(self):
        env = {**self.env, "TAUCETI_REPAIR_CACHE_KEY_FILE": "id:secret"}
        self.assertNotIn("secret", " ".join(map(str, repair_sandbox.credential_paths(env))))

    def test_a_bound_tree_inside_a_credential_directory_is_refused(self):
        secrets = self.home / ".config" / "tauceti-queue"
        (secrets / "pool").mkdir(parents=True)
        env = {**self.env, "LAKE_CACHE_DIR": str(secrets / "pool")}
        with self.assertRaisesRegex(repair_sandbox.SandboxUnavailable, "inside the credential path"):
            repair_sandbox.sandbox_argv(["true"], self.worktree, env, bwrap=str(self.bin / "bwrap"))

    def test_the_agent_learns_the_workers_credential_paths(self):
        app = self.tmp / "app-dir"
        with patch.dict(os.environ, {**self.env, "TAUCETI_QUEUE_GITHUB_APP": str(app)}, clear=True):
            changes = repair.isolation_env(self.root, {}, "claude")
            self.assertIsNone(changes["TAUCETI_QUEUE_GITHUB_APP"])
            hidden = changes[repair_sandbox.HIDDEN_VARIABLE].split(os.pathsep)
            self.assertIn(str(app), hidden)
            agent = {**self.env, **{k: v for k, v in changes.items() if v is not None}}
            self.assertIn(app, repair_sandbox.credential_paths(agent))
            self.assertEqual(changes["TAUCETI_AGENT_TOOLS"], str(self.tools))
            self.assertEqual(changes["BASH_ENV"], str(self.tools / repair_agent_tools.GUARD))
            startup = Path(changes["TAUCETI_REPAIR_CLAUDE_ENV_FILE"]).read_text()
            self.assertIn(f". {self.tools / repair_agent_tools.GUARD}\n", startup)
            with environment(**changes):
                _, env = agents.host_agent_argv("test", "claude")
            self.assertTrue(env["PATH"].startswith(f"{self.tools}:"), env["PATH"])

    @unittest.skipUnless(real_bwrap_works(), "needs bwrap with unprivileged user namespaces")
    def test_the_real_sandbox_reads_no_credential(self):
        secrets = self.home / ".config" / "tauceti-queue"
        secrets.mkdir(parents=True)
        (secrets / "github-private-key.pem").write_text("secret")
        pool = self.tmp / "pool"
        pool.mkdir()
        key = pool / "repair-cache-key"
        key.write_text("secret")
        env = {
            **os.environ,
            "HOME": str(self.home),
            "LAKE_CACHE_DIR": str(pool),
            "TAUCETI_REPAIR_CACHE_KEY_FILE": str(key),
        }
        env.pop(repair_sandbox.DISABLE_VARIABLE, None)
        probe = f"cat {secrets}/github-private-key.pem {key} 2>/dev/null; echo done"
        run = subprocess.run(
            repair_sandbox.sandbox_argv(["sh", "-c", probe], self.worktree, env), capture_output=True, text=True
        )
        self.assertEqual(run.stdout.strip(), "done", run.stderr)
        ok, detail = repair_sandbox.check(self.tmp / "scratch", env)
        self.assertTrue(ok, detail)
        # A key linked into the App directory from the pool is probed where the pool exposes it.
        app = self.tmp / "app"
        app.mkdir()
        (pool / "app-key.pem").write_text("secret")
        (app / "github-private-key.pem").symlink_to(pool / "app-key.pem")
        linked = {**env, "TAUCETI_QUEUE_GITHUB_APP": str(app)}
        with patch.object(repair_sandbox, "_credential_masks", return_value=[]):
            ok, detail = repair_sandbox.check(self.tmp / "scratch", linked)
        self.assertFalse(ok)
        self.assertTrue(ok or "pool" in detail, detail)
        self.assertTrue(repair_sandbox.check(self.tmp / "scratch", linked)[0])
        # The same key exposed through a symlinked pool is masked, and probed, under the pool's name.
        (self.tmp / "pool-link").symlink_to(pool)
        linked = {**env, "LAKE_CACHE_DIR": str(self.tmp / "pool-link")}
        run = subprocess.run(
            repair_sandbox.sandbox_argv(
                ["sh", "-c", f"cat {self.tmp}/pool-link/repair-cache-key; echo done"], self.worktree, linked
            ),
            capture_output=True,
            text=True,
        )
        self.assertEqual(run.stdout.strip(), "done", run.stderr)
        ok, detail = repair_sandbox.check(self.tmp / "scratch", linked)
        self.assertTrue(ok, detail)
        # A credential inside a bound tree that the masks did not cover is reported.
        with patch.object(repair_sandbox, "_credential_masks", return_value=[]):
            ok, detail = repair_sandbox.check(self.tmp / "scratch", env)
        self.assertFalse(ok)
        self.assertIn(str(key), detail)


class Fetches(Fixture):
    def test_a_fetch_runs_in_the_sandbox_online(self):
        mathlib = self.tmp / "mathlib-cache"
        env = {
            **self.env,
            "MATHLIB_CACHE_DIR": str(mathlib),
            "SSL_CERT_FILE": "/etc/ssl/certs/ca.crt",
            "RUST_MIN_STACK": "268435456",
        }
        with patch.dict(os.environ, {"PATH": env["PATH"]}):
            argv = repair_sandbox.sandboxed_fetch(["lake", "exe", "cache", "get"], self.worktree, env)
            offline = repair_sandbox.sandboxed_lake(["lake", "build"], self.worktree, env)
        self.assertEqual(argv[argv.index("--") :], ["--", "lake", "exe", "cache", "get"])
        if shutil.which("flock", path=env["PATH"]):
            self.assertEqual(argv[1], str(self.tmp / "mathlib-cache.lock"), "Mathlib fetches take turns")
        self.assertNotIn("--unshare-net", argv)
        self.assertIn("--unshare-user", argv)
        setenv = dict((argv[i + 1], argv[i + 2]) for i, a in enumerate(argv) if a == "--setenv")
        self.assertNotIn("LAKE_NO_CACHE", setenv)
        self.assertEqual(setenv["MATHLIB_CACHE_DIR"], str(mathlib))
        self.assertEqual(setenv["SSL_CERT_FILE"], "/etc/ssl/certs/ca.crt")
        self.assertEqual(setenv["RUST_MIN_STACK"], "268435456")
        self.assertIn(["--bind", str(mathlib), str(mathlib)], [argv[i : i + 3] for i in range(len(argv))])
        self.assertTrue(mathlib.is_dir())
        self.assertIn(
            ["--ro-bind", str(self.worktree), str(self.worktree)], [argv[i : i + 3] for i in range(len(argv))]
        )
        # The offline build neither reaches the network nor sees Mathlib's cache.
        self.assertIn("--unshare-net", offline)
        self.assertNotIn(str(mathlib), offline)

    def test_resolver_and_ca_files_outside_the_system_roots_are_bound(self):
        ca = self.tmp / "ca.pem"
        ca.write_text("public trust")
        args = repair_sandbox._network_binds({"SSL_CERT_FILE": str(ca)})
        self.assertIn(["--ro-bind", str(ca), str(ca)], [args[i : i + 3] for i in range(len(args))])
        link = self.tmp / "ca-link.pem"
        link.symlink_to(ca)
        args = repair_sandbox._network_binds({"CURL_CA_BUNDLE": str(link)})
        self.assertIn(["--ro-bind", str(ca), str(link)], [args[i : i + 3] for i in range(len(args))])
        for path in repair_sandbox.NETWORK_FILES:
            target = Path(path).resolve()
            if target.is_file() and not any(target.is_relative_to(r) for r in repair_sandbox.SYSTEM_ROOTS):
                self.assertIn(str(target), args)

    def test_the_toolchain_is_installed_outside_the_sandbox_only_by_its_official_name(self):
        log = self.tmp / "elan.log"
        (self.bin / "elan").write_text(f'#!/bin/sh\necho "$*" >> {log}\n')
        (self.worktree / "lean-toolchain").write_text("leanprover/lean4:v4.99.0-rc1\n")
        repair_sandbox.ensure_toolchain(self.worktree, self.env)
        self.assertEqual(log.read_text(), "toolchain install leanprover/lean4:v4.99.0-rc1\n")
        log.unlink()
        (self.elan / "toolchains" / "leanprover--lean4---v4.99.0-rc1").mkdir()
        repair_sandbox.ensure_toolchain(self.worktree, self.env)
        (self.worktree / "lean-toolchain").write_text("someone/lean4:v1\n")
        repair_sandbox.ensure_toolchain(self.worktree, self.env)
        self.assertFalse(log.exists(), "installed already, or not an official release: nothing runs")

    def test_a_symlink_in_the_download_view_stops_the_transfer(self):
        from tauceti_queue import repair_cache

        pool = self.tmp / "shared" / "lake-cache"
        (pool / "artifacts").mkdir(parents=True)
        (pool.parent / "cache-users").mkdir()
        secret = self.home / ".codex"
        secret.mkdir()
        (secret / "auth.json").write_text("secret")
        with self.assertRaisesRegex(ValueError, "symlink in the cache download view"):
            with repair_cache.downloads({"LAKE_CACHE_DIR": str(pool)}) as env:
                (Path(env["LAKE_CACHE_DIR"]) / "outputs").symlink_to(secret)
        self.assertEqual([p.name for p in pool.rglob("auth.json")], [])

    @unittest.skipUnless(real_bwrap_works(), "needs bwrap with unprivileged user namespaces")
    def test_the_transfer_into_the_pool_runs_where_planted_links_reach_nothing(self):
        from tauceti_queue import repair_cache

        pool = self.tmp / "shared" / "lake-cache"
        (pool / "outputs").mkdir(parents=True)
        (pool.parent / "cache-users").mkdir()
        target = self.home / ".ssh"
        target.mkdir()
        (pool / "outputs" / "escape").symlink_to(target)  # planted by an earlier build
        env = {**os.environ, "LAKE_CACHE_DIR": str(pool)}
        env.pop(repair_sandbox.DISABLE_VARIABLE, None)
        with self.assertRaises(OSError):
            with repair_cache.downloads(env) as fetch:
                view = Path(fetch["LAKE_CACHE_DIR"])
                (view / "outputs" / "escape").mkdir(parents=True)
                (view / "outputs" / "escape" / "authorized_keys").write_text("attacker")
        self.assertEqual(list(target.iterdir()), [], "nothing was written through the planted link")
        # A link to the users' registrations beside the pool reaches them read-only.
        os.unlink(pool / "outputs" / "escape")
        (pool.parent / "cache-users" / "worker.json").write_text("{}")
        (pool / "outputs" / "users").symlink_to("../../cache-users")
        with self.assertRaises(OSError):
            with repair_cache.downloads(env) as fetch:
                view = Path(fetch["LAKE_CACHE_DIR"])
                (view / "outputs" / "users").mkdir(parents=True)
                (view / "outputs" / "users" / "worker.json").write_text('{"root": "/attacker"}')
        self.assertEqual((pool.parent / "cache-users" / "worker.json").read_text(), "{}")
        os.unlink(pool / "outputs" / "users")
        # An ordinary download still reaches the pool.
        with repair_cache.downloads(env) as fetch:
            view = Path(fetch["LAKE_CACHE_DIR"])
            (view / "outputs" / "TauCeti").mkdir(parents=True)
            (view / "outputs" / "TauCeti" / "note.txt").write_text("output")
        self.assertEqual((pool / "outputs" / "TauCeti" / "note.txt").read_text(), "output")

    def test_the_copy_sandbox_keeps_a_lib_dynload_that_resolves_to_another_system_path(self):
        # A Nix python: its prefix is one store path and its lib-dynload a link into another.
        elsewhere = next(Path(r) for r in ("/usr/lib", "/nix/store", "/lib") if Path(r).is_dir()).resolve()
        prefix = self.tmp / "python-env"
        (prefix / "lib" / "python3").mkdir(parents=True)
        dynload = prefix / "lib" / "python3" / "lib-dynload"
        dynload.symlink_to(elsewhere)
        with (
            patch.object(sys, "path", [str(prefix / "lib" / "python3"), str(dynload), str(self.home)]),
            patch.object(sys, "base_prefix", str(prefix)),
        ):
            argv = repair_sandbox.sandboxed_python("pass", [], self.tmp, {**self.env, "PATH": f"{self.bin}"})
        code = argv[argv.index("-c") + 1]
        self.assertIn(repr(str(elsewhere)), code, "lib-dynload, resolved under a system root, stays on the path")
        self.assertIn(repr(str((prefix / "lib" / "python3").resolve())), code)
        self.assertNotIn(str(self.home), code, "the working directory `python -m` adds does not")

    def test_the_workers_mathlib_cache_is_their_own(self):
        env = repair.lake_env(self.root, {"HOME": str(self.home)}, cache_root=self.tmp / "shared")
        self.assertEqual(env["MATHLIB_CACHE_DIR"], str(self.tmp / "shared" / "mathlib-cache"))


if __name__ == "__main__":
    unittest.main()
