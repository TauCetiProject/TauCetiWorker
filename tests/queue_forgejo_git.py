#!/usr/bin/env python3
"""Native source Git refuses cross-binding, unsafe refs and unconfirmed publication."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import base64
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tauceti_tools.ci_candidate import RepositoryIdentity
from tauceti_tools.forge import AmbiguousWrite, Forge, ForgeError, Forgejo, Incomplete, RepositoryRef

from tauceti_queue.forgejo_git import ForgejoGitSource, push_cause


class SourceGit(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.clone = Path(self.directory.name)
        subprocess.run(["git", "init", "-q", str(self.clone)], check=True, capture_output=True)
        self.repository = RepositoryRef(Forge("forgejo", "https://source.example"), "team/Math")
        self.identity = RepositoryIdentity(self.repository, 41)
        self.api = SimpleNamespace(
            forge=self.repository.forge,
            repository=Mock(return_value={"id": 41, "full_name": "team/Math"}),
            request=Mock(return_value=[]),
        )
        self.source = ForgejoGitSource(self.identity, self.api, self.clone, token="fixture-source-token")

    def test_mergeability_distinguishes_a_proved_conflict_from_tool_failure(self):
        for status, output, expected in (
            (0, b"c" * 40 + b"\n", "MERGEABLE"),
            (1, b"c" * 40 + "\nconflict: é\n".encode(), "CONFLICTING"),
        ):
            with patch.object(self.source, "_git", return_value=subprocess.CompletedProcess([], status, output, b"")):
                self.assertEqual(self.source.mergeability("team/Math", "a" * 40, "b" * 40), expected)
        for status, output in ((1, b"failed\n"), (128, b""), (0, b"")):
            with (
                patch.object(self.source, "_git", return_value=subprocess.CompletedProcess([], status, output, b"")),
                self.assertRaises(Incomplete),
            ):
                self.source.mergeability("team/Math", "a" * 40, "b" * 40)

    def test_credentials_are_scoped_and_do_not_inherit_execution_or_trace_environment(self):
        with patch.dict(
            os.environ, GH_TOKEN="ci-only-token", GIT_TRACE="1", GIT_CONFIG_COUNT="99", GIT_SSL_NO_VERIFY="1"
        ):
            env = self.source._environment()
        self.assertFalse({"GH_TOKEN", "GIT_TRACE", "GIT_SSL_NO_VERIFY"} & env.keys())
        self.assertEqual(env["GIT_CONFIG_COUNT"], "2")
        self.assertEqual(env["GIT_CONFIG_KEY_1"], "http.https://source.example/team/Math.git.extraHeader")
        self.assertIn(base64.b64encode(b"x-access-token:fixture-source-token").decode(), env["GIT_CONFIG_VALUE_1"])
        self.assertNotIn("fixture-source-token", " ".join(self.source.command))
        self.assertIn("http.followRedirects=false", self.source.command)
        self.assertIn("http.sslVerify=true", self.source.command)

    def test_a_head_branch_is_fetched_from_its_own_repository_on_the_same_forge(self):
        fork = RepositoryRef(self.repository.forge, "writer/Math")
        destination = "refs/tauceti-queue/pulls/7"
        real = self.source._git
        fetches = []

        def git(*args, **kwargs):
            if args[0] == "check-ref-format":
                return real(*args, **kwargs)
            fetches.append((args, kwargs))
            return subprocess.CompletedProcess([], 0, b"", b"")

        # The queue's staging refs, and the worker mergeability probe's private ones.
        for target in (destination, "refs/mergeability/head"):
            fetches.clear()
            with patch.object(self.source, "_git", side_effect=git):
                self.source.fetch_branch("team/Math", fork, "feature/x", target)
            self.assertEqual(
                fetches,
                [
                    (
                        (
                            "fetch",
                            "--no-tags",
                            "--no-recurse-submodules",
                            "https://source.example/writer/Math.git",
                            "+refs/heads/feature/x:" + target,
                        ),
                        {"urls": ("https://source.example/writer/Math.git",)},
                    )
                ],
            )
        env = self.source._environment(("https://source.example/writer/Math.git",))
        self.assertEqual(env["GIT_CONFIG_COUNT"], "3")
        self.assertEqual(env["GIT_CONFIG_KEY_2"], "http.https://source.example/writer/Math.git.extraHeader")
        self.assertEqual(env["GIT_CONFIG_VALUE_2"], env["GIT_CONFIG_VALUE_1"])
        # A same-repository PR's head branch is in the base repository: one header, not two.
        env = self.source._environment((self.repository.clone_url,))
        self.assertEqual(env["GIT_CONFIG_COUNT"], "2")
        self.assertNotIn("GIT_CONFIG_KEY_2", env)
        for head_repository, branch, target in (
            (RepositoryRef(Forge("forgejo", "https://other.example"), "writer/Math"), "feature", destination),
            ("writer/Math", "feature", destination),
            (fork, "", destination),
            (fork, "--upload-pack=evil", destination),
            (fork, "a..b", destination),
            (fork, "feature", "refs/heads/main"),
            (fork, "feature", "refs/pull/7/head"),
        ):
            with (
                self.subTest(head_repository=head_repository, branch=branch, target=target),
                patch.object(self.source, "_bound") as bound,
                self.assertRaises(ValueError),
            ):
                self.source.fetch_branch("team/Math", head_repository, branch, target)
            bound.assert_not_called()

    def test_cross_origin_client_or_unqualified_source_is_refused(self):
        for identity, api in (
            (self.repository, self.api),
            (self.identity, SimpleNamespace(forge=Forge("forgejo", "https://other.example"))),
        ):
            with self.assertRaises(ValueError):
                ForgejoGitSource(identity, api, self.clone, token="token")

    def test_bad_tokens_and_timeouts_are_refused(self):
        for token in ("", None, "bad\nheader", "a" * 4097):
            with self.assertRaises(ValueError):
                ForgejoGitSource(self.identity, self.api, self.clone, token=token)
        for timeout in (0, -1, 601, float("nan"), float("inf"), True):
            with self.assertRaises(ValueError):
                ForgejoGitSource(self.identity, self.api, self.clone, token="token", timeout=timeout)

    def test_refspec_injection_is_refused_before_api_or_network(self):
        for refs in (
            [],
            ["--upload-pack=evil"],
            ["refs/heads/main"],
            ["+refs/heads/*:refs/remotes/*"],
            ["+refs/heads/main:../../escape"],
            ["0" * 40],
            ["+refs/heads/main:refs/a\nrefs/b"],
        ):
            with self.subTest(refs=refs), self.assertRaises(ValueError):
                self.source.fetch_refs("team/Math", refs)
        self.api.repository.assert_not_called()

    def test_wrong_binding_and_changed_native_id_are_not_empty_successes(self):
        with self.assertRaises(ValueError):
            self.source.fetch_refs("other/Math", ["a" * 40])
        self.api.repository.return_value = {"id": 42, "full_name": "team/Math"}
        with patch.object(self.source, "_git") as git:
            with self.assertRaises(Incomplete):
                self.source.fetch_refs("team/Math", ["a" * 40])
            git.assert_not_called()

    def test_timeouts_preserve_write_uncertainty_without_leaking_exception_data(self):
        with patch("tauceti_queue.forgejo_git.subprocess.Popen", side_effect=OSError("SECRET")) as run:
            with self.assertRaises(AmbiguousWrite) as error:
                self.source._git("push", write=True)
            self.assertNotIn("SECRET", str(error.exception))
            self.assertNotIn("fixture-source-token", str(run.call_args.args))
            with self.assertRaises(ForgeError) as error:
                self.source._git("fetch")
            self.assertNotIsInstance(error.exception, AmbiguousWrite)
            self.assertEqual(run.call_count, 2)

    def test_interrupted_caller_terminates_and_reaps_the_git_group(self):
        process = Mock(args=[], pid=12345)
        process.communicate.side_effect = [KeyboardInterrupt(), (b"", b"")]
        with (
            patch("tauceti_queue.forgejo_git.subprocess.Popen", return_value=process),
            patch("tauceti_queue.forgejo_git.os.killpg") as kill,
        ):
            with self.assertRaises(KeyboardInterrupt):
                self.source._git("push", write=True)
            kill.assert_called_once()
            self.assertEqual(kill.call_args.args[0], 12345)
            self.assertEqual(process.communicate.call_count, 2)

    def test_failed_publication_does_not_surface_server_supplied_secrets(self):
        process = Mock(args=[], returncode=1)
        process.communicate.return_value = (b"", b"SECRET fixture-source-token")
        with patch("tauceti_queue.forgejo_git.subprocess.Popen", return_value=process):
            with self.assertRaises(AmbiguousWrite) as error:
                self.source._git("push", write=True)
            self.assertNotIn("SECRET", str(error.exception))
            self.assertNotIn("fixture-source-token", str(error.exception))

    def listing(self, *lines):
        """Patch `_git` so `ls-remote` answers `lines`; record its arguments in `self.listings`."""
        real, self.listings = self.source._git, []

        def git(*args, **kwargs):
            if args[0] != "ls-remote":
                return real(*args, **kwargs)
            self.listings.append(args[1:])
            return subprocess.CompletedProcess([], 0, b"".join(line + b"\n" for line in lines), b"")

        return patch.object(self.source, "_git", side_effect=git)

    def test_targeted_ref_lookup_ignores_extra_tail_matches_and_rejects_duplicates(self):
        exact = b"a" * 40 + b"\trefs/heads/main"
        with self.listing(b"b" * 40 + b"\trefs/heads/x/refs/heads/main", exact):
            self.assertEqual(self.source.ref_sha("team/Math", "heads/main"), "a" * 40)
        self.assertEqual(self.listings, [("--heads", self.repository.clone_url, "refs/heads/main")])
        self.api.request.assert_not_called()
        for lines in ((exact, exact), (b"a" * 40 + b" refs/heads/main",), (b"\xff\trefs/heads/main",)):
            with self.subTest(lines=lines), self.listing(*lines), self.assertRaises(Incomplete):
                self.source.ref_sha("team/Math", "heads/main")
        for sha in (b"0" * 40, b"A" * 40, b"a" * 39):
            with self.subTest(sha=sha), self.listing(sha + b"\trefs/heads/main"), self.assertRaises(ValueError):
                self.source.ref_sha("team/Math", "heads/main")

    def listing_process(self, returncode, stdout, stderr=b""):
        """Patch `Popen` so only `git ls-remote` gets a fake process; return the patch and the process."""
        real, process = subprocess.Popen, Mock(args=[], returncode=returncode, pid=12345)
        process.communicate.return_value = (stdout, stderr)

        def popen(args, **kwargs):
            return process if "ls-remote" in args else real(args, **kwargs)

        return patch("tauceti_queue.forgejo_git.subprocess.Popen", side_effect=popen), process

    def test_absent_refs_are_none_and_a_failed_listing_is_not_an_empty_success(self):
        with self.listing():
            self.assertEqual(self.source._remote_refs("team/Math", ["refs/heads/main"]), {"refs/heads/main": None})
        popen, _ = self.listing_process(128, b"", b"fatal: SECRET fixture-source-token")
        with popen:
            with self.assertRaises(ForgeError) as error:
                self.source.ref_sha("team/Math", "heads/main")
        self.assertNotIsInstance(error.exception, AmbiguousWrite)
        self.assertNotIn("fixture-source-token", str(error.exception))

    def test_non_branch_refs_are_listed_without_the_branch_prefix(self):
        with self.listing(b"a" * 40 + b"\trefs/pull/1/head", b"b" * 40 + b"\trefs/pull/1/head^{}"):
            refs = self.source._remote_refs("team/Math", ["refs/pull/1/head", "refs/heads/main"])
        self.assertEqual(refs, {"refs/pull/1/head": "a" * 40, "refs/heads/main": None})
        self.assertEqual(self.listings, [(self.repository.clone_url, "refs/pull/1/head", "refs/heads/main")])

    def test_custom_local_queue_refs_resolve_to_protected_remote_branches(self):
        with self.listing(b"a" * 40 + b"\trefs/heads/tauceti-ci/queue/input/1"):
            self.assertEqual(self.source.ref_sha("team/Math", "refs/tauceti-queue/input/1"), "a" * 40)
        self.assertEqual(self.listings, [("--heads", self.repository.clone_url, "refs/heads/tauceti-ci/queue/input/1")])
        self.api.repository.return_value = {"id": 41, "full_name": "TEAM/math"}
        self.source._bound("team/Math")

    def promotion(self, current, output, code, *, initial="a" * 40):
        self.source._commit = Mock()
        self.source.ref_sha = Mock(side_effect=[initial, current])

        def git(*args, **kwargs):
            return subprocess.CompletedProcess(
                [], code if args[0] == "push" else 0, output if args[0] == "push" else b"", b""
            )

        self.source._git = Mock(side_effect=git)
        return self.source.fast_forward("team/Math", "main", "a" * 40, "b" * 40)

    def test_lost_acknowledgement_reconciles_an_exact_landed_tip(self):
        self.assertTrue(self.promotion("b" * 40, b"", 1).ok)

    def test_successful_server_ack_does_not_depend_on_a_later_tip_read(self):
        self.assertTrue(self.promotion("c" * 40, b" \t" + b"b" * 40 + b":refs/heads/main\told..new\n", 0).ok)
        self.source.ref_sha.assert_called_once()

    def test_unacknowledged_unknown_publication_stays_uncertain(self):
        with self.assertRaises(AmbiguousWrite):
            self.promotion("c" * 40, b"", 1)
        self.assertFalse(
            self.promotion("c" * 40, b"!\t" + b"b" * 40 + b":refs/heads/main\t[rejected] (stale info)\n", 1).ok
        )

    def test_remote_failure_porcelain_is_uncertain_when_the_branch_advanced(self):
        with self.assertRaises(AmbiguousWrite):
            self.promotion(
                "c" * 40,
                b"!\t" + b"b" * 40 + b":refs/heads/main\t[remote failure] (remote failed to report status)\n",
                1,
            )

    def test_one_listing_reads_every_ref_by_its_exact_name(self):
        prefix = "refs/heads/tauceti-ci/" + "a" * 32 + "/" + "b" * 32
        with self.listing(
            b"c" * 40 + b"\trefs/heads/tauceti-ci/queue/input/2", f"{'d' * 40}\t{prefix}/candidate".encode()
        ):
            refs = self.source._remote_refs(
                "team/Math", ["refs/tauceti-queue/input/1", "refs/tauceti-queue/input/2", prefix + "/candidate"]
            )
        self.assertEqual(
            refs,
            {
                "refs/tauceti-queue/input/1": None,
                "refs/tauceti-queue/input/2": "c" * 40,
                prefix + "/candidate": "d" * 40,
            },
        )
        self.assertEqual(
            self.listings,
            [
                (
                    "--heads",
                    self.repository.clone_url,
                    "refs/heads/tauceti-ci/queue/input/1",
                    "refs/heads/tauceti-ci/queue/input/2",
                    prefix + "/candidate",
                )
            ],
        )
        self.assertEqual(self.api.repository.call_count, 2, "identity checks bracket the listing")

    def test_the_listing_uses_the_git_transport_timeout_and_scoped_source_credentials(self):
        api = Forgejo(self.repository.forge, token="fixture-api-token")
        source = ForgejoGitSource(self.identity, api, self.clone, token="fixture-source-token")
        popen, process = self.listing_process(0, b"a" * 40 + b"\trefs/heads/main\n")
        with patch.object(source, "_bound"), patch.object(api, "request") as request, popen as run:
            self.assertEqual(source.ref_sha("team/Math", "heads/main"), "a" * 40)
        request.assert_not_called()
        self.assertEqual(api.timeout, 30)
        process.communicate.assert_called_once_with(timeout=120)
        args, env = run.call_args.args[0], run.call_args.kwargs["env"]  # the last process is the listing
        self.assertEqual(args[-4:], ["ls-remote", "--heads", self.repository.clone_url, "refs/heads/main"])
        self.assertNotIn("fixture-source-token", " ".join(args))
        self.assertEqual(env["GIT_CONFIG_KEY_1"], "http.https://source.example/team/Math.git.extraHeader")
        self.assertIn(base64.b64encode(b"x-access-token:fixture-source-token").decode(), env["GIT_CONFIG_VALUE_1"])

    def test_a_slow_listing_does_not_hold_up_a_concurrent_fetch(self):
        prefix = "refs/heads/tauceti-ci/" + "a" * 32 + "/" + "b" * 32
        listing, release, fetched = threading.Event(), threading.Event(), threading.Event()
        real, pushed = self.source._git, []

        def git(*args, **kwargs):
            if args[0] == "ls-remote":
                listing.set()
                release.wait(10)
                return subprocess.CompletedProcess([], 0, b"".join(pushed), b"")
            if args[0] == "fetch":
                fetched.set()
                return subprocess.CompletedProcess([], 0, b"", b"")
            if args[0] == "cat-file":
                return subprocess.CompletedProcess([], 0, b"commit\n", b"")
            if args[0] == "push":
                specs = [a.split(":", 1) for a in args if ":refs/" in a and not a.startswith("--")]
                pushed.extend(f"{sha}\t{ref}\n".encode() for sha, ref in specs)
                return subprocess.CompletedProcess([], 0, b"", b"")
            return real(*args, **kwargs)

        updates = [(prefix + "/candidate", "c" * 40)]
        for name, observe in (
            ("ref_sha", lambda: self.source.ref_sha("team/Math", "heads/main")),
            ("update_refs", lambda: self.source.update_refs("team/Math", updates)),
        ):
            for event in (listing, release, fetched):
                event.clear()
            with self.subTest(observation=name), patch.object(self.source, "_git", side_effect=git):
                errors = []

                def run(errors=errors, observe=observe):
                    try:
                        observe()
                    except BaseException as error:
                        errors.append(error)

                observer = threading.Thread(target=run)
                observer.start()
                try:
                    self.assertTrue(listing.wait(10), "the listing started")
                    fetcher = threading.Thread(target=lambda: self.source.fetch_refs("team/Math", ["a" * 40]))
                    fetcher.start()
                    self.assertTrue(fetched.wait(10), "the fetch reached its transport while the listing was blocked")
                    fetcher.join(10)
                finally:
                    release.set()
                    observer.join(10)
                self.assertFalse(observer.is_alive())
                self.assertEqual(errors, [])

    def test_retention_of_refs_already_at_their_commits_reads_them_once(self):
        prefix = "refs/heads/tauceti-ci/" + "a" * 32 + "/" + "b" * 32
        updates = [(prefix + "/candidate", "c" * 40), (prefix + "/member-1", "d" * 40)]
        commit = subprocess.CompletedProcess([], 0, b"commit\n", b"")
        with (
            patch.object(self.source, "_git", return_value=commit) as git,
            patch.object(self.source, "_remote_refs", return_value=dict(updates)) as refs,
        ):
            self.source.update_refs("team/Math", updates)
        refs.assert_called_once()
        self.assertFalse(any(call.args[0] == "push" for call in git.call_args_list))

    def test_an_already_visible_tip_is_reconciled_without_another_push(self):
        self.assertTrue(self.promotion(None, b"", 1, initial="b" * 40).ok)
        self.assertFalse(any(call.args[0] == "push" for call in self.source._git.call_args_list))

    def test_timeout_allows_real_git_to_clean_a_prepared_ref_transaction(self):
        tree = (
            subprocess.run(["git", "-C", str(self.clone), "mktree"], input=b"", check=True, capture_output=True)
            .stdout.decode()
            .strip()
        )
        commit = (
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(self.clone),
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@example.invalid",
                    "commit-tree",
                    tree,
                    "-m",
                    "prepared",
                ],
                check=True,
                capture_output=True,
            )
            .stdout.decode()
            .strip()
        )
        ready = self.clone / "prepared"
        transaction = f"start\nupdate refs/heads/held {commit}\nprepare\n".encode()
        lock = self.clone / ".git/refs/heads/held.lock"
        program = (
            "import subprocess,time,pathlib; "
            f"p=subprocess.Popen(['git','-C',{str(self.clone)!r},'update-ref','--stdin'],stdin=subprocess.PIPE,stdout=subprocess.PIPE); "
            f"p.stdin.write({transaction!r}); p.stdin.flush(); "
            "assert p.stdout.readline()==b'start: ok\\n';assert p.stdout.readline()==b'prepare: ok\\n'; "
            f"assert pathlib.Path({str(lock)!r}).exists(); "
            f"pathlib.Path({str(ready)!r}).touch();time.sleep(60)"
        )
        self.source.command = [sys.executable, "-c", program]
        self.source.timeout = 2
        with self.assertRaises(AmbiguousWrite):
            self.source._git("push", write=True)
        self.assertTrue(ready.exists(), "real Git prepared the ref transaction before timeout")
        self.assertFalse((self.clone / ".git/refs/heads/held.lock").exists())
        subprocess.run(
            ["git", "-C", str(self.clone), "update-ref", "refs/heads/held", commit], check=True, capture_output=True
        )

    @unittest.skipUnless(Path("/proc").exists(), "Linux process-group observation")
    def test_real_timeout_terminates_git_helpers_in_the_same_process_group(self):
        import signal

        pidfile = self.clone / "child.pid"
        program = (
            "import subprocess,sys,time,pathlib; "
            "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); "
            f"pathlib.Path({str(pidfile)!r}).write_text(str(p.pid)); time.sleep(60)"
        )
        self.source.command = [sys.executable, "-c", program]
        self.source.timeout = 2.0
        with self.assertRaises(AmbiguousWrite):
            self.source._git("push", write=True)
        pid = int(pidfile.read_text())
        deadline = time.monotonic() + 1
        while True:
            try:
                state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
            except (FileNotFoundError, ProcessLookupError):
                state = "gone"
            # Waiting for the transport leader does not reap its grandchildren.
            # Allow signal delivery to finish on a loaded CI runner, while still
            # failing if a helper survives the process-group termination.
            if state in {"gone", "Z"} or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        if state not in {"gone", "Z"}:
            os.kill(pid, signal.SIGKILL)
        self.assertIn(state, {"gone", "Z"})

    def test_retention_pushes_bounded_atomic_groups_of_only_the_absent_refs(self):
        prefix = "refs/heads/tauceti-ci/" + "a" * 32 + "/" + "b" * 32
        updates = [(prefix + "/candidate", "c" * 40)] + [(f"{prefix}/member-{i}", f"{i:040x}") for i in range(1, 24)]
        present = {prefix + "/member-3": "3".zfill(40)}
        pushes = []
        real = self.source._git

        def git(*args, **kwargs):
            if args[0] == "check-ref-format":
                return real(*args, **kwargs)
            if args[0] == "push":
                pushes.append([a for a in args if a.startswith("--force-with-lease=")])
                for spec in args:
                    if ":refs/" in spec and not spec.startswith("--"):
                        sha, ref = spec.split(":", 1)
                        present[ref] = sha
            return subprocess.CompletedProcess([], 0, b"commit\n" if args[0] == "cat-file" else b"", b"")

        def refs(repo, wanted, **_kw):
            return {ref: present.get(ref) for ref in wanted}

        with (
            patch.object(self.source, "_git", side_effect=git),
            patch.object(self.source, "_remote_refs", side_effect=refs),
        ):
            self.source.update_refs("team/Math", updates)
        self.assertEqual([len(p) for p in pushes], [10, 10, 3])
        self.assertNotIn(f"--force-with-lease={prefix}/member-3:", [a for p in pushes for a in p])
        self.assertEqual(present, dict(updates))

    def test_a_failed_retention_group_keeps_earlier_groups_and_stays_uncertain(self):
        prefix = "refs/heads/tauceti-ci/" + "a" * 32 + "/" + "b" * 32
        updates = [(f"{prefix}/member-{i}", f"{i:040x}") for i in range(1, 16)]
        present = {}
        real = self.source._git

        def git(*args, **kwargs):
            if args[0] == "check-ref-format":
                return real(*args, **kwargs)
            if args[0] == "push":
                if present:
                    raise AmbiguousWrite("source Git publication was refused or its outcome is uncertain")
                for spec in args:
                    if ":refs/" in spec and not spec.startswith("--"):
                        sha, ref = spec.split(":", 1)
                        present[ref] = sha
            return subprocess.CompletedProcess([], 0, b"commit\n" if args[0] == "cat-file" else b"", b"")

        with (
            patch.object(self.source, "_git", side_effect=git),
            patch.object(
                self.source, "_remote_refs", side_effect=lambda repo, wanted, **_kw: {r: present.get(r) for r in wanted}
            ),
            self.assertRaises(AmbiguousWrite),
        ):
            self.source.update_refs("team/Math", updates)
        self.assertEqual(present, dict(updates[:10]))

    PREFIX = "refs/heads/tauceti-ci/" + "a" * 32 + "/" + "b" * 32

    def _updates(self, count):
        return [(f"{self.PREFIX}/member-{i}", f"{i:040x}") for i in range(1, count + 1)]

    def _retention(self, updates, outcomes, listings=(), *, continue_past_unknown=True, present=None):
        """Run `update_refs` with push `outcomes` in order: "ok" (applied, acknowledged), "cut"
        (applied, then the proxy's 504), "lost" (not applied, no status), "timeout" (the Git
        transport timeout), "unreachable" (no connection) or "reject" (a hook's definitive refusal). `listings` answer the remote
        reads in order: `None` reads the real state, "fail" raises a 504, a dict overrides refs.
        Records the push group sizes and the number of reads in `self.pushes` and `self.reads`."""
        present = {} if present is None else present
        self.pushes, self.reads = [], 0
        real = self.source._git

        def git(*args, **kwargs):
            if args[0] == "check-ref-format":
                return real(*args, **kwargs)
            if args[0] != "push":
                return subprocess.CompletedProcess([], 0, b"commit\n" if args[0] == "cat-file" else b"", b"")
            specs = [spec.split(":", 1) for spec in args if ":refs/" in spec and not spec.startswith("--")]
            outcome = outcomes[len(self.pushes)]
            self.pushes.append(len(specs))
            if outcome == "timeout":
                raise AmbiguousWrite("source Git transport failed; reconcile before retrying publication")
            if outcome in ("ok", "cut"):
                present.update({ref: sha for sha, ref in specs})
            if outcome == "ok":
                lines = [f"*\t{sha}:{ref}\t[new branch]" for sha, ref in specs]
                return subprocess.CompletedProcess([], 0, "\n".join(lines).encode(), b"")
            if outcome == "unreachable":
                return subprocess.CompletedProcess([], 128, b"", b"fatal: unable to access: Failed to connect")
            if outcome == "reject":
                lines = [f"!\t{sha}:{ref}\t[remote rejected] (pre-receive hook declined)" for sha, ref in specs]
                return subprocess.CompletedProcess([], 1, "\n".join(lines).encode(), b"")
            return subprocess.CompletedProcess([], 128, b"", b"error: RPC failed; HTTP 504")

        def refs(repo, wanted, **_kw):
            answer = listings[self.reads] if self.reads < len(listings) else None
            self.reads += 1
            if answer == "fail":
                raise ForgeError("Forgejo request failed: HTTP 504", status=504)
            return {ref: (answer or {}).get(ref, present.get(ref)) for ref in wanted}

        with (
            patch.object(self.source, "_git", side_effect=git),
            patch.object(self.source, "_remote_refs", side_effect=refs),
        ):
            self.source.update_refs("team/Math", updates, continue_past_unknown=continue_past_unknown)
        return present

    def test_a_proxy_cut_retention_push_does_not_stop_the_later_groups(self):
        updates = self._updates(24)
        self.assertEqual(self._retention(updates, ["cut", "ok", "ok"]), dict(updates))
        self.assertEqual((self.pushes, self.reads), ([10, 10, 4], 2))

    def test_unknown_outcomes_that_are_not_consecutive_do_not_stop_the_pushes(self):
        updates = self._updates(35)
        self.assertEqual(self._retention(updates, ["cut", "ok", "cut", "ok"]), dict(updates))
        self.assertEqual((self.pushes, self.reads), ([10, 10, 10, 5], 2))

    def test_consecutive_proxy_cuts_do_not_stop_the_pushes(self):
        # A 50-member candidate's 51 refs, every group cut by the proxy and applied anyway: one try
        # pushes all six groups and the observation confirms the complete set.
        updates = self._updates(51)
        self.assertEqual(self._retention(updates, ["cut"] * 6), dict(updates))
        self.assertEqual((self.pushes, self.reads), ([10, 10, 10, 10, 10, 1], 2))

    def test_unapplied_unknown_retention_pushes_are_left_for_a_retry(self):
        # Every group is pushed; the observation finds the lost groups absent and the try fails.
        updates = self._updates(35)
        with self.assertRaisesRegex(
            AmbiguousWrite, r"refused or its outcome is uncertain \(HTTP 504, transport failure or timeout\)$"
        ):
            self._retention(updates, ["lost", "timeout", "ok", "ok"])
        self.assertEqual((self.pushes, self.reads), ([10, 10, 10, 5], 2))
        # The retry pushes only the two lost groups.
        present = {ref: sha for ref, sha in updates[20:]}
        self.assertEqual(self._retention(updates, ["ok", "ok"], present=present), dict(updates))
        self.assertEqual((self.pushes, self.reads), ([10, 10], 2))

    def test_a_failed_connection_stops_the_later_pushes(self):
        updates = self._updates(35)
        with self.assertRaisesRegex(AmbiguousWrite, r"outcome is uncertain \(HTTP 504, connect failed\)$"):
            self._retention(updates, ["cut", "unreachable", "ok", "ok"])
        self.assertEqual((self.pushes, self.reads), ([10, 10], 2))

    def test_a_definitive_refusal_stops_the_later_pushes_and_is_reconciled(self):
        updates = self._updates(23)
        with self.assertRaisesRegex(AmbiguousWrite, r"refused or its outcome is uncertain \(rejected\)$"):
            self._retention(updates, ["reject", "ok", "ok"])
        self.assertEqual((self.pushes, self.reads), ([10], 2))
        # Refused because another controller already created the identical refs: reconciled.
        self._retention(updates, ["reject"], [None, dict(updates)])
        self.assertEqual((self.pushes, self.reads), ([10], 2))

    def test_push_causes_are_fixed_labels_never_gits_text(self):
        def result(code, stderr):
            return subprocess.CompletedProcess([], code, b"", stderr)

        url = b"https://git.example.org/team/Math.git"
        self.assertEqual(push_cause(result(128, b"error: RPC failed; HTTP 502 curl 22 " + url)), "HTTP 502")
        self.assertEqual(
            push_cause(result(128, b"fatal: unable to access '" + url + b"': Operation timed out")), "timeout"
        )
        self.assertEqual(push_cause(result(128, b"fatal: the remote end hung up unexpectedly")), "disconnect")
        self.assertEqual(push_cause(result(128, b"fatal: unable to access: Could not resolve host")), "connect failed")
        self.assertEqual(push_cause(result(1, b"fatal: " + url + b" said something new")), "git exit 1")

    def test_shared_outbox_retention_stops_at_the_first_unknown_outcome(self):
        with self.assertRaisesRegex(AmbiguousWrite, "refused or its outcome is uncertain"):
            self._retention(self._updates(24), ["cut", "ok", "ok"], continue_past_unknown=False)
        self.assertEqual((self.pushes, self.reads), ([10], 2))
        with self.assertRaisesRegex(AmbiguousWrite, "could not be reconciled"):
            self._retention(self._updates(2), ["ok"], [None, "fail"], continue_past_unknown=False)
        self.assertEqual((self.pushes, self.reads), ([2], 2))

    def test_the_continuation_stops_when_its_time_budget_is_spent(self):
        now = [0.0]
        seen_push_timeouts = []
        seen_read_timeouts = []
        updates = self._updates(75)
        real = self.source._git

        def git(*args, **kwargs):
            if args[0] == "check-ref-format":
                return real(*args, **kwargs)
            if args[0] != "push":
                return subprocess.CompletedProcess([], 0, b"commit\n" if args[0] == "cat-file" else b"", b"")
            seen_push_timeouts.append(kwargs.get("timeout"))
            if len(seen_push_timeouts) > 1:
                now[0] += 120.0
            return subprocess.CompletedProcess([], 128, b"", b"error: RPC failed; HTTP 504")

        def refs(repo, wanted, *, timeout=None):
            seen_read_timeouts.append(timeout)
            if len(seen_read_timeouts) == 1:
                return dict.fromkeys(wanted)
            now[0] += 50.0
            raise ForgeError("Forgejo request failed: HTTP 504", status=504)

        with (
            patch("tauceti_queue.forgejo_git.time.monotonic", side_effect=lambda: now[0]),
            patch.object(self.source, "_git", side_effect=git),
            patch.object(self.source, "_remote_refs", side_effect=refs),
            self.assertRaisesRegex(AmbiguousWrite, "refused or its outcome is uncertain"),
        ):
            self.source.update_refs("team/Math", updates, continue_past_unknown=True)
        # First cut sets deadline=600; 5 more pushes charge 120s each -> now=600; no 7th push or late read starts.
        self.assertEqual(len(seen_push_timeouts), 6)
        self.assertEqual(seen_push_timeouts[1:], [600.0, 480.0, 360.0, 240.0, 120.0])
        self.assertEqual(seen_read_timeouts, [None])

    def test_http_auth_refusals_stop_later_pushes_as_rejected(self):
        url = b"https://git.example.org/team/Math.git"
        cases = [
            (b"fatal: Authentication failed for '" + url + b"'", "HTTP 401"),
            (b"error: RPC failed; HTTP 403 curl 22 The requested URL returned error: 403", "HTTP 403"),
            (b"fatal: unable to access '" + url + b"': The requested URL returned error: 403", "HTTP 403"),
            (b"fatal: unable to access '" + url + b"': The requested URL returned error: 401", "HTTP 401"),
        ]
        for stderr, expected_label in cases:
            updates = self._updates(25)
            pushes = []
            real = self.source._git

            def git(*args, _stderr=stderr, _pushes=pushes, _real=real, **kwargs):
                if args[0] == "check-ref-format":
                    return _real(*args, **kwargs)
                if args[0] != "push":
                    return subprocess.CompletedProcess([], 0, b"commit\n" if args[0] == "cat-file" else b"", b"")
                _pushes.append(args)
                return subprocess.CompletedProcess([], 128, b"", _stderr)

            with (
                patch.object(self.source, "_git", side_effect=git),
                patch.object(
                    self.source, "_remote_refs", side_effect=lambda repo, wanted, **_kw: dict.fromkeys(wanted)
                ),
                self.assertRaisesRegex(AmbiguousWrite, rf"\({expected_label}\)$"),
            ):
                self.source.update_refs("team/Math", updates, continue_past_unknown=True)
            self.assertEqual(len(pushes), 1, f"expected refusal {expected_label} to stop after 1 group")

    def test_continuation_deadline_bounds_lock_push_and_reconciliation(self):
        now = [0.0]
        read_timeouts = []
        push_timeouts = []
        updates = self._updates(25)
        real = self.source._git

        def git(*args, **kwargs):
            if args[0] == "check-ref-format":
                return real(*args, **kwargs)
            if args[0] != "push":
                return subprocess.CompletedProcess([], 0, b"commit\n" if args[0] == "cat-file" else b"", b"")
            push_timeouts.append(kwargs.get("timeout"))
            if len(push_timeouts) == 1:
                return subprocess.CompletedProcess([], 128, b"", b"error: RPC failed; HTTP 504")
            now[0] += 550.0
            return subprocess.CompletedProcess([], 128, b"", b"error: RPC failed; HTTP 504")

        def refs(repo, wanted, *, timeout=None):
            read_timeouts.append(timeout)
            if len(read_timeouts) == 1:
                return dict.fromkeys(wanted)
            now[0] += 60.0
            raise ForgeError("Forgejo request failed: HTTP 504", status=504)

        with (
            patch("tauceti_queue.forgejo_git.time.monotonic", side_effect=lambda: now[0]),
            patch.object(self.source, "_git", side_effect=git),
            patch.object(self.source, "_remote_refs", side_effect=refs),
            self.assertRaises(AmbiguousWrite),
        ):
            self.source.update_refs("team/Math", updates, continue_past_unknown=True)
        # Group 2 had 600s left, took 550s -> Group 3 gets bounded to 50s (and takes 550s -> now=1100 > 600).
        # Reconciliation read does not start after the deadline.
        self.assertEqual(push_timeouts, [None, 600.0, 50.0])
        self.assertEqual(read_timeouts, [None])

    def test_a_failed_read_after_complete_retention_pushes_is_read_again(self):
        updates = self._updates(2)
        self.assertEqual(self._retention(updates, ["ok"], [None, "fail"]), dict(updates))
        self.assertEqual((self.pushes, self.reads), ([2], 3))
        with self.assertRaisesRegex(AmbiguousWrite, "could not be reconciled"):
            self._retention(updates, ["ok"], [None, "fail", "fail"])
        self.assertEqual((self.pushes, self.reads), ([2], 3))

    def test_a_complete_read_with_a_wrong_commit_is_not_read_again(self):
        updates = self._updates(2)
        with self.assertRaisesRegex(AmbiguousWrite, "could not be reconciled"):
            self._retention(updates, ["ok"], [None, {updates[1][0]: "f" * 40}])
        self.assertEqual((self.pushes, self.reads), ([2], 2))

    def test_retention_cannot_modify_canonical_or_arbitrary_refs(self):
        for ref in ("heads/main", "refs/heads/main", "refs/tags/release", "refs/tauceti-queue/../escape"):
            with self.assertRaises(ValueError):
                self.source.update_ref("team/Math", ref, "a" * 40)
        self.api.repository.assert_not_called()


if __name__ == "__main__":
    unittest.main()
