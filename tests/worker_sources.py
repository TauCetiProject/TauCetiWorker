#!/usr/bin/env python3
"""Cross-forge routing, independent outages, identities and budgets."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tauceti_tools.ci_candidate import RepositoryIdentity
from tauceti_tools.forge import GITHUB, Forge, ForgeError, RepositoryRef

from tauceti_worker.config import Config, Die
from tauceti_worker.multi_source import collect, deduplicate
from tauceti_worker.review_state import Meta
from tauceti_worker.source_cli import api_command, checkout
from tauceti_worker.source_execution import still_actionable
from tauceti_worker.source_identity import SourceActor
from tauceti_worker.source_survey import worker_survey
from tauceti_worker.survey import Candidate, Counters, PRInfo, Survey
from tauceti_worker.worker_sources import configure, source_config


class Sources(unittest.TestCase):
    def test_native_cli_token_loading_does_not_require_host_root_uid_mapping(self):
        from tauceti_queue.control_policy_file import ControlPolicyError
        from tauceti_worker.source_cli import load_source
        from tauceti_worker.worker_sources import native_source

        credential = self.root / "worker-token"
        credential.write_text("private-test-token\n")
        credential.chmod(0o600)
        environment = dict(
            TAUCETI_SOURCE_BINDING=json.dumps(self.identity.record()),
            TAUCETI_FORGEJO_ORIGIN=self.repo.forge.url,
            TAUCETI_FORGEJO_REPO=self.repo.name,
            TAUCETI_FORGEJO_REPOSITORY_ID=str(self.identity.native_id),
            TAUCETI_FORGEJO_TOKEN_FILE=str(credential),
            TAUCETI_FORGEJO_USER_ID="3",
            TAUCETI_GITHUB_SHARED_DIR=str(self.root / "shared"),
        )
        with (
            patch.dict(os.environ, environment),
            patch("tauceti_queue.control_policy_file._directory", side_effect=ControlPolicyError("unmapped root UID")),
            patch("tauceti_worker.forgejo_worker.ForgejoWorkerSource", return_value=self.source),
            patch("tauceti_tools.forge.Forgejo") as client,
        ):
            self.assertIs(native_source(self.cfg), self.source)
            self.assertIs(self.source.shared_inventory, True)
            client.reset_mock()
            self.assertIs(load_source(), self.source)
            client.assert_called_once_with(self.repo.forge, token="private-test-token")
            self.source.validate_binding.assert_called_once()
            credential.chmod(0o644)
            with self.assertRaises(ValueError):
                load_source()
            credential.chmod(0o600)
            link = self.root / "symlink-token"
            link.symlink_to(credential)
            os.environ["TAUCETI_FORGEJO_TOKEN_FILE"] = str(link)
            with self.assertRaises(OSError):
                load_source()

    def forgejo_source(self, token, user=None):
        """A real Forgejo worker source over a fake API, as each agent `gh` process builds one."""
        from tauceti_worker.forgejo_worker import ForgejoWorkerSource

        api = Mock(forge=self.repo.forge, _token=token, max_bytes=1024 * 1024, max_pages=100)
        api.request.side_effect = lambda method, path: user if path == "user" else {}
        api.repository.return_value = {
            "id": 7,
            "full_name": self.repo.name,
            "archived": False,
            "permissions": {"push": True},
        }
        return ForgejoWorkerSource(self.identity, api, token_file=self.root / "worker-token"), api

    @staticmethod
    def actor_reads(*apis):
        return sum(1 for api in apis for call in api.request.call_args_list if call.args == ("GET", "user"))

    def shared_state(self):
        return patch.dict(
            os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.root / "shared"), TAUCETI_GITHUB_CACHE_BYPASS="0"
        )

    def test_cli_actor_is_shared_on_the_host_but_the_binding_is_always_live(self):
        from tauceti_worker.source_cli import verified_actor

        user = {"id": 3, "login": "worker"}
        with self.shared_state():
            first, first_api = self.forgejo_source("token-a", user)
            second, second_api = self.forgejo_source("token-a", user)
            self.assertEqual(verified_actor(first), "3")
            self.assertEqual(verified_actor(second), "3")
            self.assertEqual(self.actor_reads(first_api, second_api), 1, "a second agent call reuses the answer")
            other, other_api = self.forgejo_source("token-b", {"id": 4, "login": "other"})
            self.assertEqual(verified_actor(other), "4", "another credential never gets this one's actor")
            self.assertEqual(self.actor_reads(other_api), 1, "another credential reads for itself")
            failing, failing_api = self.forgejo_source("token-c")
            failing_api.request.side_effect = ForgeError("unauthorized", status=401)
            self.assertIsNone(verified_actor(failing))
            self.assertIsNone(verified_actor(failing))
            self.assertEqual(failing_api.request.call_count, 2, "a failed read is never shared, nor retried")
            failing_api.request.side_effect = lambda method, path: {"id": 5, "login": "rotated"}
            self.assertEqual(verified_actor(failing), "5", "the credential reads once it works again")

    def test_every_actor_caller_shares_one_answer_per_credential(self):
        from tauceti_worker import github_transport

        user = {"id": 3, "login": "worker"}
        with self.shared_state():
            source, api = self.forgejo_source("token-a", user)
            for _ in range(3):
                self.assertEqual(source.authenticated_actor(), self.actor)
            self.assertEqual(self.actor_reads(api), 1)
            self.assertEqual(source.authenticated_actor(live=True), self.actor)
            self.assertEqual(self.actor_reads(api), 2, "a live read bypasses the shared answer")

            # A malformed shared entry never decides; the caller reads live and does not store it.
            path = github_transport._shared_path(["forgejo_actor", self.repo.forge.key], source.cache_namespace)
            self.assertFalse(path.exists(), "the entry is keyed by the credential hash, not the repository")
            path = github_transport._shared_path(["forgejo_actor", self.repo.forge.key], source._credential)
            self.assertTrue(path.exists())
            self.assertNotIn("token-a", path.read_text() + str(path))
            stored = json.loads(path.read_text())
            for value in ({"id": "3", "login": "worker"}, {"id": 0, "login": "worker"}, ["3"]):
                with self.subTest(value=value):
                    path.write_text(json.dumps({**stored, "value": value}))
                    before = self.actor_reads(api)
                    self.assertEqual(source.authenticated_actor(), self.actor)
                    self.assertEqual(self.actor_reads(api), before + 1)

            # A stored entry that is malformed is repaired once under the lock, then shared.
            path.write_text(json.dumps({**stored, "value": {"id": "3"}}))
            before = self.actor_reads(api)
            self.assertEqual(source.authenticated_actor(), self.actor)
            self.assertEqual(source.authenticated_actor(), self.actor)
            self.assertEqual(self.actor_reads(api), before + 1, "the repaired entry is shared")

            # A token that changes while the request is in flight never publishes its answer
            # under the original credential's key.
            fresh, fresh_api = self.forgejo_source("token-e")

            def swapped(method, path):
                fresh_api._token = "token-b"
                return {"id": 4, "login": "other"}

            fresh_api.request.side_effect = swapped
            self.assertIsNone(fresh.authenticated_actor())
            later, later_api = self.forgejo_source("token-e", {"id": 5, "login": "owner"})
            self.assertEqual(later.authenticated_actor().principal.native_id, "5")
            self.assertEqual(self.actor_reads(later_api), 1, "nothing was stored for token-e")

            # A token swapped under a constructed source never answers with the old identity.
            api._token = "token-b"
            self.assertIsNone(source.authenticated_actor())
            self.assertEqual(source.last_failure.kind, "SourceBindingChanged")

            # An answer that is not a native actor is never shared.
            bad, bad_api = self.forgejo_source("token-d", {"id": "3", "login": "worker"})
            self.assertIsNone(bad.authenticated_actor())
            self.assertIsNone(bad.authenticated_actor())
            self.assertEqual(self.actor_reads(bad_api), 2)

    def test_cli_load_checks_the_binding_live_even_with_the_actor_cached(self):
        from tauceti_worker.source_cli import load_source

        credential = self.root / "worker-token"
        credential.write_text("private-test-token\n")
        credential.chmod(0o600)
        apis = []

        def client(forge, token):
            source, api = self.forgejo_source(token, {"id": 3, "login": "worker"})
            apis.append(api)
            return api

        environment = dict(
            TAUCETI_SOURCE_BINDING=json.dumps(self.identity.record()),
            TAUCETI_FORGEJO_ORIGIN=self.repo.forge.url,
            TAUCETI_FORGEJO_TOKEN_FILE=str(credential),
            TAUCETI_FORGEJO_USER_ID="3",
            TAUCETI_GITHUB_SHARED_DIR=str(self.root / "shared"),
            TAUCETI_GITHUB_CACHE_BYPASS="0",
            GH_TOKEN="unrelated-github-token",
        )
        with patch.dict(os.environ, environment), patch("tauceti_tools.forge.Forgejo", side_effect=client):
            load_source()
            load_source()
            self.assertEqual(sum(api.repository.call_count for api in apis), 2, "the binding is checked every call")
            self.assertEqual(self.actor_reads(*apis), 1, "the actor is shared")
            original = client

            def revoked(forge, token):
                api = original(forge, token)
                api.repository.side_effect = ForgeError("401", status=401)
                return api

            with patch("tauceti_tools.forge.Forgejo", side_effect=revoked), self.assertRaises(ForgeError):
                load_source()
            os.environ["TAUCETI_FORGEJO_USER_ID"] = "4"
            with self.assertRaises(ValueError):
                load_source()

    def test_native_branch_leases_use_the_shared_lease_repository(self):
        from tauceti_tools import claims

        from tauceti_worker.source_claims import lease

        self.addCleanup(claims._lease_repository_ids.clear)
        claims._lease_repository_ids.clear()
        self.source.api.repository.side_effect = lambda ref: {"id": 11, "full_name": ref.name}
        with patch("tauceti_tools.claims.ForgejoGitClaim") as claim, patch.dict(os.environ):
            os.environ.pop("TAUCETI_FORGEJO_CLAIM_REPO", None)
            lease(self.source, self.cfg, "branch/5")
            self.assertEqual(claim.call_args.args[0], self.identity, "other content repositories lease in themselves")
            tauceti = RepositoryIdentity(RepositoryRef(self.repo.forge, "TauCetiProject/TauCeti"), 1)
            self.source.identity = tauceti
            lease(self.source, self.cfg, "branch/5")
        shared = RepositoryIdentity(RepositoryRef(self.repo.forge, "TauCetiProject/tauceti-claims"), 11)
        self.assertEqual(claim.call_args.args[0], shared, "as the review engine's leases")
        self.assertEqual(claim.call_args.kwargs["source"], tauceti, "the key stays qualified by the PR's repository")
        self.assertNotIn("legacy", claim.call_args.kwargs, "no lease is read in TauCeti")
        self.assertEqual(claim.call_args.kwargs["cache_base"], self.cfg.state / "claims")
        claims._lease_repository_ids.clear()
        self.source.api.repository.side_effect = OSError("unreachable")
        unavailable = lease(self.source, self.cfg, "branch/5")
        self.assertEqual(unavailable.acquire(), 2, "an unreachable lease repository is an unavailable lease")
        self.assertIn("lease repository unavailable", unavailable.last_error)

    def test_native_author_claim_uses_shared_github_namespace_resolution(self):
        from tauceti_worker.source_claims import main

        with (
            patch.object(sys, "argv", ["claim-source", "acquire", "author/Algebra/test"]),
            patch.dict(os.environ, {"TAUCETI_WORKER_ID": "native-worker"}),
            patch("tauceti_worker.worker_sources.shared_github_environment", return_value=contextlib.nullcontext()),
            patch("tauceti_worker.github.claims_repo", return_value="team/shared-claims"),
            patch("tauceti_tools.claims.GitClaim") as claim,
        ):
            claim.return_value.command.return_value = 0
            self.assertEqual(main(), 0)
            self.assertEqual(claim.call_args.args[:3], ("team/shared-claims", "author/Algebra/test", "native-worker"))

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.repo = RepositoryRef(Forge("forgejo", "https://git.example.org"), "one/project")
        self.identity = RepositoryIdentity(self.repo, 7)
        self.actor = SourceActor.from_native(self.repo.forge, {"id": 3, "login": "worker"})
        self.source = Mock(
            repository=self.repo, identity=self.identity, repo=self.repo.name, review_repository=self.repo.key
        )
        self.source.authenticated_actor.return_value = self.actor
        self.source.binding_current.return_value = True
        self.source.fresh_claim_age.return_value = None
        self.cfg = Config(
            "worker",
            self.root,
            self.root,
            self.root / "state",
            self.root / "checkout",
            self.root / "store",
            self.root / "scoreboard",
            self.root / "logs",
            self.root / "quota",
        )

    def checkout_fixture(self):
        def git(*args, cwd):
            return subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
                cwd=cwd,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

        remote = self.root / "remote"
        remote.mkdir()
        git("init", "-q", "-b", "main", cwd=remote)
        git("commit", "-q", "--allow-empty", "-m", "base", cwd=remote)
        git("checkout", "-q", "-b", "patch-1", cwd=remote)
        git("commit", "-q", "--allow-empty", "-m", "proposal", cwd=remote)
        sha = git("rev-parse", "HEAD", cwd=remote)
        local = self.root / "local"
        git("clone", "-q", str(remote), str(local), cwd=self.root)
        self.source.api.pull.return_value = {
            "head": {"sha": sha, "ref": "patch-1", "repo": {"full_name": "one/project"}}
        }
        return remote, local, sha, git

    def test_pr_checkout_accepts_the_worker_branch_that_round_worktrees_pass(self):
        from tauceti_worker.round_worktrees import local_branch

        remote, local, sha, git = self.checkout_fixture()
        branch = local_branch(self.cfg, 9)
        cwd = os.getcwd()
        os.chdir(local)
        self.addCleanup(os.chdir, cwd)
        with patch("tauceti_tools.forge.RepositoryRef", return_value=Mock(clone_url=str(remote))):
            # The same argument shape as the fix/rebase checkout in work_units.
            self.assertEqual(checkout(["9", "--force", "--branch", branch], self.source), 0)
        self.assertEqual(git("rev-parse", "--abbrev-ref", "HEAD", cwd=local), branch)
        self.assertEqual(git("rev-parse", "HEAD", cwd=local), sha)
        self.assertEqual(git("config", f"branch.{branch}.merge", cwd=local), "refs/heads/patch-1")
        self.assertEqual(git("config", f"branch.{branch}.remote", cwd=local), str(remote))
        # Without --branch the local branch keeps the PR's own name, as gh does.
        with patch("tauceti_tools.forge.RepositoryRef", return_value=Mock(clone_url=str(remote))):
            self.assertEqual(checkout(["9", "--force"], self.source), 0)
        self.assertEqual(git("rev-parse", "--abbrev-ref", "HEAD", cwd=local), "patch-1")

    def row(self, number=1, *, author=3, login="worker", head="a" * 40):
        return {
            "number": number,
            "title": "Proposal",
            "body": "",
            "headRefOid": head,
            "headRefName": "proposal",
            "headRepository": {"nameWithOwner": self.repo.name, "name": "project"},
            "headRepositoryOwner": {"login": "one"},
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "author": {"id": self.repo.forge.key + "/users/" + str(author), "login": login},
            "labels": [],
            "updatedAt": "2026-11-11T00:00:00Z",
        }

    def native_survey(self, rows, *, blocking=False, metadata=None, numbers=(), stages=("review", "fix", "rebase")):
        self.source.open_prs.return_value = rows
        rs = Mock()
        if metadata is None and blocking:
            metadata = Meta({"head_sha": "a" * 40, "states": {"style": "blocking_request"}}, "fresh")
        rs.gh_meta.return_value = metadata or Meta({}, "missing")
        rs.newest_contest_reply.return_value = None
        rs.ledger_clean_head.return_value = ""
        rs.ledger_blocking.return_value = blocking
        cfg = source_config(self.cfg, self.source)
        return worker_survey(
            cfg,
            self.source,
            rs,
            Counters(cfg),
            roadmap="any",
            skip=[],
            deep=True,
            stages=list(stages),
            numbers=numbers,
            count_all_roadmaps=True,
        )

    def test_only_a_forgejo_only_worker_is_offered_audits_by_its_forgejo_survey(self):
        audits = {"TAUCETI_AUDITS": "1", "TAUCETI_AUDITS_PER_DAY": "5"}
        with patch.dict(os.environ, {**audits, "TAUCETI_WORKER_FORGES": "forgejo"}):
            offered = self.native_survey([self.row()], stages=("review", "audit"))
            self.assertEqual([(c.pr, c.reason) for c in offered.audit.actionable], [(0, "section audit (5 a day)")])
            self.assertFalse(self.native_survey([self.row()]).audit.actionable)
        with patch.dict(os.environ, {**audits, "TAUCETI_WORKER_FORGES": "both"}):
            self.assertFalse(self.native_survey([self.row()], stages=("review", "audit")).audit.actionable)
        with patch.dict(os.environ, {"TAUCETI_AUDITS": "0", "TAUCETI_WORKER_FORGES": "forgejo"}):
            paused = self.native_survey([self.row()], stages=("audit",))
            self.assertIn("audit rounds are off", paused.audit.suppressed[0].reason)

    def test_shared_inventory_surveys_preserve_explicit_targets_and_binding_checks(self):
        self.source.shared_inventory = True
        self.source.cache_namespace = "d" * 64
        self.source.inventory_fields = tuple(self.row())
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.root / "shared-discovery")):
            first = self.native_survey([self.row()])
            cached = self.native_survey([self.row(2)])
            self.assertEqual([p.number for p in first.open_prs], [1])
            self.assertEqual([p.number for p in cached.open_prs], [1])
            self.assertEqual(self.source.open_prs.call_count, 1)
            explicit = self.native_survey([self.row(2)], numbers=(2,))
            self.assertEqual([p.number for p in explicit.open_prs], [2])
            self.assertEqual(self.source.open_prs.call_count, 2)
            self.source.binding_current.return_value = False
            rejected = self.native_survey([self.row(2)])
            self.assertTrue(rejected.github_failed)
            self.assertEqual(rejected.dependency_wait["operation"], "binding")

    def test_bound_round_gh_runs_this_runtimes_shim_in_the_round_checkout(self):
        from tauceti_worker import github, worker_sources

        checkout = self.root / "checkout"
        # A PR checkout is untrusted: it must not shadow the runtime's own modules.
        (checkout / "tauceti_worker").mkdir(parents=True)
        (checkout / "tauceti_worker" / "__init__.py").write_text("raise SystemExit('shadowed')\n")
        self.source.token_file = self.root / "token"
        self.source.identity = self.identity
        marker = worker_sources._selected.set(self.source)
        self.addCleanup(worker_sources._selected.reset, marker)
        with (
            patch.dict(os.environ, {"PATH": str(self.root / "no-gh-here")}),
            patch("tauceti_worker.source_cli.subprocess.run") as run,
        ):
            github.gh_run(["gh", "pr", "checkout", "9", "--force"], cwd=checkout)
        argv, kwargs = run.call_args.args[0], run.call_args.kwargs
        self.assertEqual(argv[0], sys.executable)
        self.assertEqual(argv[1:4], ["-P", "-m", "tauceti_worker.source_cli"])
        self.assertEqual(argv[4:], ["pr", "checkout", "9", "--force"])
        self.assertEqual(kwargs["cwd"], checkout)
        probe = subprocess.run(
            [sys.executable, "-P", "-c", "import tauceti_worker; print(tauceti_worker.__file__)"],
            cwd=checkout,
            capture_output=True,
            text=True,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertNotIn(str(checkout), probe.stdout)

    def test_default_sources_and_new_pr_destination(self):
        with patch.dict(os.environ, {}, clear=True):
            configure(SimpleNamespace())
            self.assertEqual(os.environ["TAUCETI_WORKER_FORGES"], "github")
            self.assertEqual(os.environ["TAUCETI_NEW_PR_FORGE"], "github")

    def test_api_reads_use_the_shared_contract_instead_of_raw_native_pagination(self):
        from tauceti_tools.forge_command import parse_command

        for endpoint in [
            "user",
            "repos/one/project",
            "repos/one/project/pulls/1",
            "repos/one/project/issues/1/comments",
        ]:
            with self.subTest(endpoint=endpoint):
                args = ["api", endpoint]
                if endpoint.endswith("/comments"):
                    args.append("--paginate")
                self.assertIsNone(api_command(parse_command(args), self.source))
        self.source.api.request.assert_not_called()
        self.source.api.collection.assert_not_called()

    def test_worker_inline_thread_read_keeps_normalized_parent_links(self):
        from tauceti_tools.forge_command import parse_command

        self.source.review_comments.return_value = [{"id": 9, "in_reply_to_id": 8}]
        with patch("sys.stdout"):
            self.assertEqual(
                api_command(parse_command(["api", "repos/one/project/pulls/1/comments", "--paginate"]), self.source), 0
            )
        self.source.review_comments.assert_called_once_with(1)
        self.source.api.collection.assert_not_called()

    def run_cli(self, args):
        from tauceti_worker.source_cli import main

        with (
            patch("tauceti_worker.source_cli.load_source", return_value=self.source),
            patch.dict(os.environ, TAUCETI_SOURCE_GH_CONF="/fixture/project.toml"),
            patch("tauceti_tools.forge_cli.run", return_value=0) as run,
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            self.assertEqual(main(args), 0)
        return output.getvalue(), run

    def test_agent_open_listing_is_the_shared_survey_inventory(self):
        self.source.shared_inventory = False
        self.source.cache_namespace = "e" * 64
        self.source.inventory_fields = tuple(self.row())
        self.source.open_prs.return_value = [self.row(3), self.row(2)]
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.root / "shared")):
            listing = ["pr", "list", "--repo", "one/project", "--limit", "1000", "--json", "number,title"]
            output, run = self.run_cli(listing)
            self.assertEqual(json.loads(output), [dict(number=3, title="Proposal"), dict(number=2, title="Proposal")])
            with patch.dict(os.environ, GH_REPO="git.example.org/one/project"):
                output, _ = self.run_cli(["pr", "list", "-L", "1", "--json", "number", "--jq", ".[].number"])
            self.assertEqual(output, "3\n")
        run.assert_not_called()
        self.assertEqual(self.source.open_prs.call_count, 1, "agents share the host's listing")

    def test_agent_open_listing_with_urls_is_the_shared_survey_inventory(self):
        self.source.shared_inventory = False
        self.source.cache_namespace = "e" * 64
        self.source.inventory_fields = tuple(self.row())
        self.source.open_prs.return_value = [self.row(3), self.row(2)]
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.root / "shared")):
            # The shape agents ask for most often after the plain one: `url` is not a listed field,
            # and without it these went to a native listing of their own, uncached, with diff stats.
            listing = ["pr", "list", "-R", "one/project", "--limit", "30", "--json", "number,headRefName,url"]
            output, run = self.run_cli(listing)
            self.assertEqual(output, "")
            run.assert_called_once()
            self.source.open_prs.assert_not_called()  # a bounded request never refreshes the inventory
            self.run_cli(["pr", "list", "-R", "one/project", "--json", "number"])  # a survey or agent lists
            self.assertEqual(self.source.open_prs.call_count, 1)
            output, run = self.run_cli(listing)
        self.assertEqual(
            json.loads(output),
            [dict(number=n, headRefName="proposal", url=self.repo.pull_url(n)) for n in (3, 2)],
        )
        run.assert_not_called()
        self.assertEqual(self.source.open_prs.call_count, 1, "agents share the host's listing")
        # Fields the issue index holds keep that cheaper read, url or not.
        self.source.api.pages.return_value = iter([[dict(number=5, title="T", pull_request=dict(merged=False))]])
        output, _ = self.run_cli(["pr", "list", "-R", "one/project", "--json", "url", "-L", "1"])
        self.assertEqual(json.loads(output), [dict(url=self.repo.pull_url(5))])
        self.source.api.pages.assert_called_once()
        self.assertEqual(self.source.open_prs.call_count, 1)

    def test_agent_open_listing_refuses_a_fallback_copy(self):
        import time

        from tauceti_worker.source_cli import main
        from tauceti_worker.source_survey import DISCOVERY_TTL

        self.source.shared_inventory = False
        self.source.cache_namespace = "e" * 64
        self.source.inventory_fields = tuple(self.row())
        self.source.open_prs.return_value = []
        listing = ["pr", "list", "--repo", "one/project", "--json", "number"]
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.root / "shared")):
            self.assertEqual(json.loads(self.run_cli(listing)[0]), [])
            self.source.open_prs.return_value = None  # the listing expires and its refresh fails
            with (
                patch("tauceti_worker.github_transport.time.time", return_value=time.time() + DISCOVERY_TTL + 1),
                patch("tauceti_worker.source_cli.load_source", return_value=self.source),
                patch.dict(os.environ, TAUCETI_SOURCE_GH_CONF="/fixture/project.toml"),
                patch("tauceti_tools.forge_cli.run", return_value=0) as run,
                patch("sys.stdout", new_callable=io.StringIO) as output,
                patch("sys.stderr", new_callable=io.StringIO) as errors,
            ):
                # A stale `[]` would read as "no PR claims this target": the agent must defer instead.
                self.assertEqual(main(listing), 1)
        run.assert_not_called()
        self.assertEqual(output.getvalue(), "")
        self.assertIn("old copy", errors.getvalue())
        self.assertEqual(self.source.open_prs.call_count, 2)

    def test_agent_closed_listings_read_the_issue_index_without_pull_rendering(self):
        def issue(number, merged):
            return dict(
                number=number,
                title=f"PR {number}",
                body="",
                state="closed",
                user=dict(id=3, login="worker"),
                labels=[],
                created_at="2026-11-01T00:00:00Z",
                updated_at="2026-11-02T00:00:00Z",
                closed_at="2026-11-02T00:00:00Z",
                pull_request=dict(merged=merged, merged_at="2026-11-02T00:00:00Z" if merged else None),
            )

        self.source.api.pages.return_value = iter(
            [[issue(5, True), issue(4, False)], [issue(4, False), issue(3, True)]]
        )
        output, run = self.run_cli(
            ["pr", "list", "-R", "one/project", "--state", "merged", "--limit", "5000", "--json", "number,state,url"]
        )
        self.assertEqual(
            json.loads(output),
            [dict(number=n, state="MERGED", url=self.repo.pull_url(n)) for n in (5, 3)],
        )
        self.assertEqual(self.source.api.pages.call_args.args, ("repos/one/project/issues?type=pulls&state=closed",))
        landed = issue(6, False) | dict(title="[Merged by Bors] - feat: landed")
        self.source.api.pages.return_value = iter([[landed, issue(5, True), issue(4, False), issue(3, True)]])
        output, _ = self.run_cli(
            ["pr", "list", "-R", "one/project", "--state", "merged", "--limit", "2", "--json", "number,mergedAt"]
        )
        self.assertEqual(
            json.loads(output),
            [dict(number=6, mergedAt="2026-11-02T00:00:00Z"), dict(number=5, mergedAt="2026-11-02T00:00:00Z")],
            "a PR the queue landed counts as merged",
        )
        self.source.api.pages.return_value = iter([[landed, issue(5, True), issue(4, False), issue(3, True)]])
        output, _ = self.run_cli(["pr", "list", "-R", "one/project", "--state", "closed", "--json", "number,state"])
        self.assertEqual(json.loads(output), [dict(number=4, state="CLOSED")], "landed PRs are not closed")
        self.source.api.pulls.assert_not_called()
        run.assert_not_called()

    def test_agent_listings_the_inventory_and_index_cannot_answer_go_to_tools(self):
        self.source.inventory_fields = ("number",)
        for args in (
            ["pr", "list", "-R", "one/project"],
            ["pr", "list", "-R", "one/project", "--json", "number,headRefOid", "--state", "merged"],
            ["pr", "list", "-R", "one/project", "--json", "number", "--author", "worker"],
            ["pr", "list", "--json", "number", "--repo", "other/project"],
            ["pr", "list", "--json", "number"],  # the checkout's repository, which Tools resolves
        ):
            with self.subTest(args=args):
                _, run = self.run_cli(args)
                run.assert_called_once()
        self.source.api.pages.assert_not_called()
        self.source.open_prs.assert_not_called()

    def test_cli_qualifies_exact_native_repository_endpoints(self):
        from tauceti_worker.source_cli import main

        for endpoint in ["repos/one/project", "repos/one/project?unused=value", "repos/one/project/issues/1/comments"]:
            with (
                self.subTest(endpoint=endpoint),
                patch("tauceti_worker.source_cli.load_source", return_value=self.source),
                patch.dict(os.environ, TAUCETI_SOURCE_GH_CONF="/fixture/project.toml"),
                patch("tauceti_tools.forge_cli.run", return_value=0) as run,
            ):
                self.assertEqual(main(["api", endpoint]), 0)
                self.assertEqual(run.call_args.args[0][-2:], ["--hostname", "git.example.org"])
        self.source.api.request.assert_not_called()

    def test_cli_uses_shared_synthetic_comment_pages_once_each(self):
        from tauceti_worker.source_cli import main

        configuration = self.root / "native.toml"
        configuration.write_text("""schema_version=2
[forges.native]
kind="forgejo"
url="https://git.example.org"
[repositories]
content={forge="native", name="one/project"}
roadmap="one/roadmap"
ci="one/project"
""")
        api = Mock(forge=self.repo.forge, max_bytes=1024 * 1024, max_pages=10)
        api.comments.return_value = [
            dict(
                id=i,
                body="comment",
                created_at="now",
                updated_at="now",
                user=None,
                html_url=self.repo.pull_url(1) + f"#issuecomment-{i}",
            )
            for i in range(1, 36)
        ]
        with (
            patch("tauceti_worker.source_cli.load_source", return_value=self.source),
            patch.dict(os.environ, {"TAUCETI_SOURCE_GH_CONF": str(configuration)}, clear=True),
            patch("tauceti_tools.forge_cli.Forgejo", return_value=api),
            patch("sys.stdout", new_callable=io.StringIO) as output,
        ):
            self.assertEqual(main(["api", "repos/one/project/issues/1/comments", "--paginate", "--slurp"]), 0)
        pages = json.loads(output.getvalue())
        self.assertEqual([len(page) for page in pages], [30, 5])
        self.assertEqual([row["id"] for page in pages for row in page], list(range(1, 36)))
        api.comments.assert_called_once_with(self.repo, 1)
        api.collection.assert_not_called()

    def test_cli_explains_unsupported_operations_without_leaking_transport_errors(self):
        from tauceti_tools.forge import ForgeError, Unsupported

        from tauceti_worker.source_cli import DO_NOT_RETRY, main

        for error, expected in [
            (Unsupported("unsupported JSON fields: commits"), "unsupported JSON fields: commits"),
            (ForgeError("secret transport context"), "source operation unavailable (ForgeError). " + DO_NOT_RETRY),
            (ForgeError("secret", status=502), "source operation unavailable (ForgeError). " + DO_NOT_RETRY),
            (
                ForgeError("secret", status=403),
                "Forgejo refused this request (HTTP 403). Retrying returns the same answer.",
            ),
            (ValueError("secret local context"), "source operation unavailable (ValueError)"),
        ]:
            with (
                self.subTest(error=type(error).__name__, status=getattr(error, "status", None)),
                patch("tauceti_worker.source_cli.load_source", side_effect=error),
                patch("sys.stderr", new_callable=io.StringIO) as output,
            ):
                self.assertEqual(main(["api", "user"]), 1)
                self.assertEqual(output.getvalue(), "gh: " + expected + "\n")
                self.assertNotIn("secret", output.getvalue())

    def test_cli_says_a_missing_object_is_not_an_outage(self):
        from tauceti_worker.source_cli import main

        with (
            patch("tauceti_worker.source_cli.load_source", return_value=self.source),
            patch.dict(os.environ, TAUCETI_SOURCE_GH_CONF="/fixture/project.toml"),
            patch("tauceti_tools.forge_cli.run", side_effect=ForgeError("secret", status=404)),
            patch("sys.stderr", new_callable=io.StringIO) as output,
        ):
            self.assertEqual(main(["pr", "view", "61212", "--repo", "one/project", "--json", "title"]), 1)
        self.assertIn("not found on Forgejo (HTTP 404)", output.getvalue())
        self.assertNotIn("unavailable", output.getvalue())

    def create_cli(self, outcomes, lookups, head="worker:roadmap/x-1", repo="one/project"):
        """Run `gh pr create` whose Tools creates raise or return `outcomes` in turn, and whose
        open-PR lookups return the rows (or raise the errors) in `lookups` in turn."""
        from tauceti_worker.source_cli import main

        reader = Mock()
        reader.pulls.side_effect = lookups
        self.source._fields_reader.return_value = reader
        args = ["pr", "create", "--repo", repo, "--base", "main", "--head", head, "--title", "t", "--body", "b"]
        with (
            patch("tauceti_worker.source_cli.load_source", return_value=self.source),
            patch.dict(os.environ, TAUCETI_SOURCE_GH_CONF="/fixture/project.toml"),
            patch("tauceti_tools.forge_cli.run", side_effect=outcomes) as run,
            patch("tauceti_worker.source_cli.time.sleep") as sleep,
            patch("sys.stdout", new_callable=io.StringIO) as output,
            patch("sys.stderr", new_callable=io.StringIO) as errors,
        ):
            status = main(args)
        return status, output.getvalue(), errors.getvalue(), run, sleep, reader

    @staticmethod
    def open_pr(number, owner="worker", branch="roadmap/x-1", base="main"):
        return dict(number=number, headRefName=branch, headRepositoryOwner=dict(login=owner), baseRefName=base)

    def test_ambiguous_create_reports_the_pr_it_made(self):
        from tauceti_tools.forge import AmbiguousWrite

        lookups = [ForgeError("down"), [self.open_pr(41, base="release"), self.open_pr(42)]]
        status, output, errors, run, sleep, reader = self.create_cli([AmbiguousWrite("lost")], lookups)
        self.assertEqual((status, output), (0, self.repo.pull_url(42) + "\n"))
        self.assertIn("did not confirm this create, but PR #42 from worker:roadmap/x-1 is open.", errors)
        run.assert_called_once()
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 15])
        self.assertEqual(reader.pulls.call_args.kwargs, dict(state="open", head="roadmap/x-1"))

    def test_ambiguous_create_that_made_nothing_is_run_once_more_by_the_agent(self):
        from tauceti_tools.forge import AmbiguousWrite

        lookups = [[self.open_pr(7, owner="peer")]]
        status, output, errors, run, _, _ = self.create_cli([AmbiguousWrite("lost")], lookups)
        self.assertEqual((status, output, run.call_count), (1, "", 1), "the wrapper never repeats a create")
        self.assertIn("the PR was not created. Run the same command once more; if that fails too", errors)

    def test_create_whose_outcome_stays_unknown_is_final(self):
        from tauceti_tools.forge import AmbiguousWrite

        for lookups in ([ForgeError("down")] * 2, [[self.open_pr(1), self.open_pr(2)]]):
            with self.subTest(lookups=lookups):
                status, output, errors, run, _, _ = self.create_cli([AmbiguousWrite("lost")], lookups)
                self.assertEqual((status, output), (1, ""))
                run.assert_called_once()
                self.assertIn("could not say whether a PR from worker:roadmap/x-1 is open.", errors)
                self.assertIn("Do not run it again or poll for the PR.", errors)
                self.assertNotIn("lost", errors)

    def test_refused_create_reports_an_open_pr_or_the_refusal(self):
        status, output, errors, _, sleep, _ = self.create_cli([ForgeError("dup", status=409)], [[self.open_pr(17)]])
        self.assertEqual((status, output), (0, self.repo.pull_url(17) + "\n"))
        self.assertIn("refused this create because PR #17 from worker:roadmap/x-1 is open.", errors)

        status, output, errors, _, _, reader = self.create_cli([ForgeError("bad", status=422)], [])
        self.assertEqual((status, output), (1, ""))
        reader.pulls.assert_not_called()
        self.assertIn("Forgejo refused this request (HTTP 422). Retrying returns the same answer.", errors)

    def test_create_on_another_repository_is_not_settled_here(self):
        from tauceti_tools.forge import AmbiguousWrite

        status, _, errors, _, _, reader = self.create_cli([AmbiguousWrite("lost")], [], repo="one/tools")
        self.assertEqual(status, 1)
        reader.pulls.assert_not_called()
        self.assertIn("source operation unconfirmed (AmbiguousWrite). Forgejo did not confirm this write", errors)

    def test_create_head_without_owner_is_a_branch_of_the_base_repository(self):
        from tauceti_tools.forge import AmbiguousWrite

        lookups = [[self.open_pr(5, owner="one")]]
        status, *_ = self.create_cli(
            [AmbiguousWrite("lost")], lookups, head="roadmap/x-1", repo="GIT.example.org/One/Project"
        )
        self.assertEqual(status, 0)

    def test_explicit_numeric_target_preserves_github_default(self):
        with patch.dict(os.environ, {}, clear=True):
            configure(SimpleNamespace(pr=["12"]))
            self.assertEqual(os.environ["TAUCETI_WORKER_FORGES"], "github")
            with self.assertRaises(Die):
                configure(SimpleNamespace(pr=["12"], forgejo=True))

    def test_native_destination_is_independent(self):
        with patch.dict(os.environ, {}, clear=True):
            configure(SimpleNamespace(forgejo=True, new_pr_forge="forgejo"))
            self.assertEqual(os.environ["TAUCETI_WORKER_FORGES"], "both")
            self.assertEqual(os.environ["TAUCETI_NEW_PR_FORGE"], "forgejo")

    def test_native_budgets_preserve_github_files_and_separate_server_ids(self):
        self.cfg.state.mkdir()
        (self.cfg.state / "fix-1-aaaaaaaaaaaa").write_text("2")
        cfg = source_config(self.cfg, self.source)
        self.assertEqual(Counters(cfg).read("fix-1-aaaaaaaaaaaa"), 0)
        Counters(cfg).write("fix-1-aaaaaaaaaaaa", 1)
        self.assertEqual(Counters(self.cfg).read("fix-1-aaaaaaaaaaaa"), 2)
        other = Mock(repository=self.repo, identity=RepositoryIdentity(self.repo, 8))
        self.assertNotEqual(source_config(self.cfg, other).state, cfg.state)

    def test_native_review_selection_keeps_qualified_identity_and_unknown_ci(self):
        result = self.native_survey([self.row()])
        self.assertIsNone(result.dependency_wait)
        self.assertEqual(len(result.reviewable.actionable), 1)
        candidate = result.reviewable.actionable[0]
        self.assertEqual(candidate.source_repository, self.repo)
        self.assertEqual(candidate.source_repository_id, 7)
        self.assertFalse(result.open_prs[0].build_success)

    def test_same_login_does_not_authorize_repair_for_another_native_actor(self):
        result = self.native_survey([self.row(1), self.row(2, author=4)], blocking=True)
        self.assertEqual([candidate.pr for candidate in result.needs_fix.actionable], [1])

    def test_adopted_native_author_is_repaired_without_counting_as_authored(self):
        fork = {**self.row(3, author=4), "headRepository": {"nameWithOwner": "kim/project", "name": "project"}}
        with patch.dict(os.environ, {"TAUCETI_FORGEJO_ADOPTED_AUTHOR_IDS": "4"}):
            result = self.native_survey([self.row(1), self.row(2, author=4), fork], blocking=True)
        self.assertEqual([candidate.pr for candidate in result.needs_fix.actionable], [1, 2])
        self.assertEqual([p.number for p in result._mine_open_prs], [1])

    def test_adopted_native_author_authorizes_only_same_repository_repairs(self):
        w = self.native_worker()
        w.gh.authenticated_actor = Mock(return_value=self.actor)
        w.gh.validate_binding = Mock()
        candidate = Candidate(1, "a" * 40, source_repository=self.repo, source_repository_id=7)
        same = {"user": {"id": 4}, "head": {"repo": {"id": 7}}}
        fork = {"user": {"id": 4}, "head": {"repo": {"id": 8}}}
        with patch.dict(os.environ, {"TAUCETI_FORGEJO_ADOPTED_AUTHOR_IDS": "4"}):
            w.gh.live_pull = Mock(return_value=same)
            self.assertTrue(w.gh.authorize_candidate(candidate, require_writer=True))
            w.gh.live_pull = Mock(return_value=fork)
            self.assertFalse(w.gh.authorize_candidate(candidate, require_writer=True))
        w.gh.live_pull = Mock(return_value=same)
        self.assertFalse(w.gh.authorize_candidate(candidate, require_writer=True))

    def test_native_recovery_requests_bind_trusted_queue_authors_to_one_head(self):
        w = self.native_worker()
        head, other = "a" * 40, "b" * 40

        def request(author, for_head, prefix="Merge-queue recovery for head `"):
            return {
                "user": {"id": author},
                "body": f"{prefix}{for_head[:7]}`: conflicts.\n\n<!--tauceti-rebase:v1 {for_head}-->",
            }

        w.gh.issue_comments = Mock(
            return_value=[request(9, head), request(5, other), request(5, head, prefix="Quoted ")]
        )
        self.assertFalse(w.gh.rebase_requested(1, head), "no trusted authors configured")
        with patch.dict(os.environ, {"TAUCETI_FORGEJO_RECOVERY_AUTHOR_IDS": "5"}):
            self.assertFalse(w.gh.rebase_requested(1, head), "untrusted author, another head, or no prefix")
            self.assertTrue(w.gh.rebase_requested(1, other))
            self.assertIn("conflicts", w.gh.rebase_request_body(1, other))
            self.assertFalse(w.gh.rebase_requested(1, "not-a-sha"))
        with patch.dict(os.environ, {"TAUCETI_FORGEJO_RECOVERY_AUTHOR_IDS": "9"}):
            self.assertTrue(w.gh.rebase_requested(1, head))
            # Too long for a prompt: the text is left out, the request stays one (the conflict round
            # of work_units._do_fixlike keeps its scope on this answer).
            long = request(9, head)
            long["body"] += "\n" + "x" * 32768
            w.gh.issue_comments = Mock(return_value=[long])
            self.assertTrue(w.gh.rebase_requested(1, head))
            self.assertEqual(w.gh.rebase_request_body(1, head), "")

    def test_unavailable_history_never_becomes_unreviewed_work(self):
        result = self.native_survey([self.row()], metadata=Meta({}, "fetch_failed"))
        self.assertFalse(result.reviewable.actionable)
        self.assertEqual(result.discovery_gap_prs, [1])

    def test_unavailable_native_inventory_stays_a_failure(self):
        result = self.native_survey(None)
        self.assertTrue(result.github_failed)
        self.assertFalse(result.reviewable.actionable)

    def test_fresh_dispatch_rejects_a_candidate_from_the_other_source(self):
        candidate = Candidate(
            1, "a" * 40, source_repository=RepositoryRef(GITHUB, self.repo.name), source_repository_id=7
        )
        self.assertFalse(still_actionable("review", SimpleNamespace(gh=self.source), None, candidate))
        self.source.live_pull.assert_not_called()

    def native_worker(self):
        from tauceti_worker.forgejo_worker import ForgejoWorkerSource

        api = Mock(forge=self.repo.forge, _token="token")
        source = ForgejoWorkerSource(self.identity, api, token_file=self.root / "token")
        return SimpleNamespace(gh=source, cfg=self.cfg, counters=Mock(), rs=Mock())

    def test_native_prompt_rewrites_only_complete_content_repository_references(self):
        from tauceti_worker.agents import TAUCETI, fill_prompt

        template = self.root / "prompt.txt"
        canonical = "https://github.com/" + TAUCETI
        shared = [TAUCETI + suffix for suffix in ("Roadmap", "Data", "Review", "-claims", ".archive", ".git-other")]
        lines = [
            canonical,
            canonical + "/pull/7",
            canonical + ".git",
            "--repo " + TAUCETI,
            canonical + ".",
            canonical + ",",
            "--repo " + TAUCETI + ")",
        ]
        for name in shared:
            lines.extend(["https://github.com/" + name, "--repo " + name])
        template.write_text("\n".join(lines) + "\n__CLAIMED__")
        untrusted = canonical + " --repo " + TAUCETI
        with patch("tauceti_worker.worker_sources.current", return_value=self.source):
            rendered = fill_prompt(template, CLAIMED=untrusted).splitlines()
        native = self.repo.forge.url.removeprefix("https://") + "/" + self.repo.name
        self.assertEqual(
            rendered[:7],
            [
                self.repo.url,
                self.repo.url + "/pull/7",
                self.repo.url + ".git",
                "--repo " + native,
                self.repo.url + ".",
                self.repo.url + ",",
                "--repo " + native + ")",
            ],
        )
        self.assertEqual(rendered[7:-1], lines[7:])
        self.assertEqual(rendered[-1], untrusted)

    def test_git_mergeability_is_only_requested_for_owned_unpaused_prs(self):
        source = self.native_worker().gh
        source.authenticated_actor = Mock(return_value=self.actor)
        source.binding_current = Mock(return_value=True)
        source.pr_progress_state = Mock(return_value=None)
        rows = [self.row(number=n, author=4 if n == 2 else 3) for n in range(1, 5)]
        for row in rows:
            row["mergeable"] = "UNKNOWN"
        rows[2]["labels"] = [{"name": "hold"}]
        rows[3]["isDraft"] = True
        source.open_prs = Mock(return_value=rows)
        cfg = source_config(self.cfg, source)
        with patch.object(type(source), "resolve_mergeability", return_value="CONFLICTING") as proof:
            worker_survey(
                cfg,
                source,
                Mock(),
                Counters(cfg),
                roadmap="any",
                skip=[],
                deep=True,
                stages=["rebase"],
                numbers=(),
                count_all_roadmaps=True,
            )
        proof.assert_called_once_with(source, cfg.state, 1, "a" * 40, shared=True)

    def test_authoring_has_no_pull_request_for_the_native_source_to_authorize(self):
        worker = self.native_worker()
        self.assertTrue(still_actionable("roadmap", worker, None, Candidate(0, "", "Algebra")))
        self.assertFalse(still_actionable("review", worker, None, Candidate(1, "a" * 40)))

    def test_dispatch_authors_on_the_native_source(self):
        from tauceti_worker import work_units
        from tauceti_worker.config import NoProgress

        worker = self.native_worker()
        worker.gh.pr_list = Mock(return_value=[])
        options = work_units.RoundOpts(
            only=["roadmap"], agent="claude", work_model="claude", sandbox_host=True, dry_run=False
        )
        with (
            patch.dict(os.environ),
            patch.object(work_units.shutil, "which", return_value="/usr/bin/claude"),
            patch.object(work_units, "_check_stage_read_quota"),
            patch.object(work_units, "do_roadmap", return_value=0) as author,
            patch("tauceti_worker.activity.select"),
            # The stubbed round opens no pull request, so the progress guard ends it afterwards.
            self.assertRaisesRegex(NoProgress, "nothing landed"),
        ):
            work_units.dispatch("roadmap", worker, Survey("worker"), Candidate(0, "", "Algebra"), options)
        author.assert_called_once()

    def test_native_authoring_after_a_declined_github_review_pushes_to_the_native_fork(self):
        from tauceti_worker import github, work_units
        from tauceti_worker.config import NoProgress
        from tauceti_worker.multi_source import run_round

        for cached in (github.ensure_fork, github._resolve_claims_repo):
            cached.cache_clear()
            self.addCleanup(cached.cache_clear)
        reviewing = SimpleNamespace(
            cfg=self.cfg,
            gh=Mock(repo=github.TAUCETI, worker_capable=False),
            rs=Mock(),
            counters=Mock(read=Mock(return_value=0)),
        )
        review_work = Survey("worker")
        review_work.reviewable.actionable.append(Candidate(1, "a" * 40))
        self.source.token_file = self.root / "token"
        # Renamed since the shared actor answer: commits carry the login of the live profile.
        self.source.api.request.return_value = {"id": 3, "login": "renamed-worker", "email": "worker@example.org"}
        self.source.writable_repository.return_value = RepositoryRef(self.repo.forge, "native-user/TauCeti")
        self.source.pr_list.return_value = []
        authoring = SimpleNamespace(cfg=self.cfg, gh=self.source, rs=Mock(), counters=Mock(read=Mock(return_value=0)))
        observations = [("github", reviewing, review_work), ("forgejo", authoring, Survey("worker"))]
        options = work_units.RoundOpts(
            only=["review", "roadmap"], agent="claude", work_model="claude", sandbox_host=True, dry_run=False
        )
        launches = []

        def launch(checkout, prompt, *args, **kwargs):
            launches.append((dict(os.environ), prompt))
            return 0

        with (
            patch.dict(os.environ, {"TAUCETI_NEW_PR_FORGE": "forgejo"}),
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch.object(github, "shared_claims_granted", return_value=False),
            patch.object(github, "_resolve_fork", return_value="github-user/TauCeti"),
            patch.object(github, "can_push", return_value=True),
            patch.object(work_units, "_claim_held_elsewhere", return_value=True),
            patch.object(work_units, "mirror_creds"),
            patch("tauceti_worker.review_diagnostics.refund_stale_head_errors"),
            patch("tauceti_worker.activity.select"),
            patch.object(work_units.shutil, "which", return_value="/usr/bin/claude"),
            patch.object(work_units, "_check_stage_read_quota"),
            patch.object(work_units, "avoid_list", return_value="none"),
            patch.object(work_units, "fetch_ref", return_value=True),
            patch.object(work_units, "stage_rubrics", return_value=None),
            patch.object(work_units, "prepare_checkout", return_value=True),
            patch.object(work_units, "run_agent_host", side_effect=launch),
            # The agent opens no pull request, so the progress guard ends the round afterwards.
            self.assertRaisesRegex(NoProgress, "nothing landed"),
        ):
            os.environ.pop("CLAIM_REPO", None)
            os.environ.pop("TAUCETI_FORK", None)
            run_round(None, options)
        [(environment, prompt)] = launches
        self.assertEqual(environment["GIT_AUTHOR_NAME"], "renamed-worker")
        self.assertEqual(environment["TAUCETI_PUSH_REMOTE"], "https://git.example.org/native-user/TauCeti")
        self.assertIn("--head native-user:roadmap/", prompt)
        self.source.writable_repository.assert_called_once_with()

    def test_github_identity_outage_does_not_hide_native_inventory(self):
        worker = SimpleNamespace(cfg=self.cfg, gh=Mock(repo="one/project"), rs=Mock(), counters=Mock(), rc=None)
        native = Survey(worker_id="worker")
        opts = SimpleNamespace(only=["review"], prs=())
        with (
            patch.dict(os.environ, {"TAUCETI_WORKER_FORGES": "both"}),
            patch("tauceti_worker.multi_source.native_source", return_value=self.source),
            patch("tauceti_worker.multi_source.survey", side_effect=[Die("offline"), native]),
            patch("tauceti_worker.multi_source.ReviewState"),
        ):
            result = collect(worker, opts)
        self.assertTrue(result[0][2].github_failed)
        self.assertIs(result[1][2], native)

    def observations(self, github, native):
        first, second = Survey(worker_id="test"), Survey(worker_id="test")
        first.open_prs, second.open_prs = github, native
        first.reviewable.actionable = [Candidate(pr.number, pr.head_oid) for pr in github]
        second.reviewable.actionable = [Candidate(pr.number, pr.head_oid) for pr in native]
        return [
            ("github", SimpleNamespace(gh=SimpleNamespace(repo="one/project")), first),
            ("forgejo", SimpleNamespace(gh=self.source), second),
        ]

    def test_equal_numbers_on_different_sources_are_independent(self):
        observations = self.observations(
            [PRInfo.from_json({"number": 1, "headRefOid": "a" * 40})],
            [PRInfo.from_json({"number": 1, "headRefOid": "b" * 40})],
        )
        deduplicate(observations)
        self.assertEqual([len(row[2].reviewable.actionable) for row in observations], [1, 1])

    def test_identical_heads_and_target_markers_are_not_paid_twice(self):
        for same_head in (True, False):
            body = '<!--tauceti-target:v1 {"focus":"Algebra","id":"one-target"}-->'
            observations = self.observations(
                [PRInfo.from_json({"number": 1, "headRefOid": "a" * 40, "body": body})],
                [PRInfo.from_json({"number": 2, "headRefOid": ("a" if same_head else "b") * 40, "body": body})],
            )
            deduplicate(observations)
            self.assertEqual([len(row[2].reviewable.actionable) for row in observations], [1, 0])

    def test_explicit_copy_keeps_work_on_its_original_forge(self):
        observations = self.observations(
            [
                PRInfo.from_json(
                    {
                        "number": 1,
                        "headRefOid": "a" * 40,
                        "body": "Origin-PR: https://git.example.org/one/project/pulls/2",
                    }
                )
            ],
            [PRInfo.from_json({"number": 2, "headRefOid": "a" * 40})],
        )
        deduplicate(observations)
        self.assertEqual([len(row[2].reviewable.actionable) for row in observations], [0, 1])

    def test_a_fallback_forgejo_listing_never_suppresses_a_github_copy(self):
        copy = PRInfo.from_json(
            {"number": 1, "headRefOid": "a" * 40, "body": "Origin-PR: https://git.example.org/one/project/pulls/2"}
        )
        original = PRInfo.from_json({"number": 2, "headRefOid": "b" * 40})
        observations = self.observations([copy], [original])
        deduplicate(observations)
        self.assertEqual([len(row[2].reviewable.actionable) for row in observations], [0, 1])
        # The original may have closed since a fallback listing: the GitHub copy stays scheduled.
        observations = self.observations([copy], [original])
        observations[1][2].inventory_fallback = True
        deduplicate(observations)
        self.assertEqual([len(row[2].reviewable.actionable) for row in observations], [1, 1])

    def test_native_review_entrypoint_delegates_to_the_common_runtime(self):
        from tauceti_worker.review_runtime import ReviewRuntime
        from tauceti_worker.source_review import main

        runtime = ReviewRuntime(self.root / "engine", "a" * 40)
        argv = [
            "review",
            "--pr",
            "1",
            "--head",
            "a" * 40,
            "--work",
            str(self.root / "work"),
            "--store",
            str(self.root / "store"),
            "--reviewer",
            "codex",
        ]
        with (
            patch.object(sys, "argv", argv),
            patch("tauceti_worker.source_review.load_source", return_value=self.source),
            patch("tauceti_worker.source_review.resolve", return_value=runtime),
            patch("tauceti_worker.source_review.subprocess.run", return_value=SimpleNamespace(returncode=83)) as run,
        ):
            self.assertEqual(main(), 83)
        command = run.call_args.args[0]
        self.assertEqual(command[1], str(runtime.directory / "runner/cli.py"))
        self.assertEqual(command[command.index("--repo") + 1], self.repo.key)
        self.assertEqual(command[command.index("--expect-head") + 1], "a" * 40)
        self.assertIn("--post", command)
        self.assertIn("--no-sync", command)

    def test_contest_claims_on_forgejo(self):
        from tauceti_worker.forgejo_worker import ForgejoWorkerSource

        source = ForgejoWorkerSource(
            self.identity, Mock(forge=self.repo.forge, _token="t"), token_file=self.root / "token"
        )
        # Leases coordinate contests here: no reaction and no local claim with either setting.
        for value in ("1", "0"):
            with (
                tempfile.TemporaryDirectory() as shared,
                patch.dict(os.environ, {"TAUCETI_REACTIONS": value, "TAUCETI_GITHUB_SHARED_DIR": shared}),
            ):
                self.assertIs(source.add_reaction(5), False)
                self.assertIsNone(source.fresh_claim_age(5))
                self.assertEqual(list(Path(shared).rglob("*")), [])
        source.api.request.assert_not_called()

    def test_numeric_target_with_inherited_both_still_defaults_to_github(self):
        with patch.dict(os.environ, {"TAUCETI_WORKER_FORGES": "both"}, clear=True):
            configure(SimpleNamespace(pr=["1"]))
            self.assertEqual(os.environ["TAUCETI_WORKER_FORGES"], "github")

    def test_other_origins_do_not_inherit_the_canonical_private_token(self):
        with patch.dict(os.environ, {"TAUCETI_FORGEJO_ORIGIN": "https://other.example.org"}, clear=True):
            configure(SimpleNamespace())
            self.assertNotIn("TAUCETI_FORGEJO_TOKEN_FILE", os.environ)

    def test_source_claim_failure_before_inference_does_not_consume_review_budget(self):
        from tauceti_worker.source_execution import review

        worker = SimpleNamespace(cfg=self.cfg, gh=self.source, counters=Mock(), rs=Mock())
        worker.rs.review_rounds.return_value = 0
        with (
            patch("tauceti_worker.review_runtime.resolve", return_value=SimpleNamespace(command=lambda: ["engine"])),
            patch("tauceti_worker.work_units.run_to_logfile", return_value=81),
        ):
            self.assertIsNone(review(worker, None, Candidate(1, "a" * 40), SimpleNamespace(work_model="codex"), False))
        worker.counters.incr.assert_not_called()
        worker.counters.write.assert_not_called()

    def test_contest_reactions_follow_the_source_capability_without_false_warnings(self):
        from tauceti_worker.source_execution import review

        worker = SimpleNamespace(cfg=self.cfg, gh=self.source, counters=Mock(), rs=Mock())
        candidate = Candidate(1, "a" * 40, contest="correctness", contest_reply_id=7)
        for supported in (False, True):
            self.source.reset_mock()
            self.source.supports_contest_reactions = supported
            self.source.add_reaction.return_value = False
            self.source.remove_reaction.return_value = False
            with (
                self.subTest(supported=supported),
                patch(
                    "tauceti_worker.review_runtime.resolve", return_value=SimpleNamespace(command=lambda: ["engine"])
                ),
                patch("tauceti_worker.work_units.run_to_logfile", return_value=81),
                patch("tauceti_worker.work_units.log") as log,
            ):
                self.assertIsNone(review(worker, None, candidate, SimpleNamespace(work_model="codex"), False))
                warnings = [str(call) for call in log.call_args_list if "contest claim" in str(call)]
            self.assertEqual(self.source.add_reaction.call_count, int(supported))
            self.assertEqual(self.source.remove_reaction.call_count, int(supported))
            self.assertEqual(len(warnings), 2 if supported else 0)

    def test_source_failure_at_dispatch_still_allows_the_other_source(self):
        import contextlib

        from tauceti_worker.config import GitHubUnavailable
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import RoundOpts

        observations = self.observations([], [])
        observations[0][2].rebaseable.actionable.append(Candidate(1, "a" * 40))
        observations[1][2].reviewable.actionable.append(Candidate(2, "b" * 40))
        for _, worker, _ in observations:
            worker.cfg = self.cfg
        options = RoundOpts(only=["rebase", "review"], agent="auto", work_model="auto", sandbox_host=True, dry_run=True)
        with (
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.multi_source.activate", return_value=contextlib.nullcontext()),
            patch("tauceti_worker.work_units.run_round", side_effect=[GitHubUnavailable("offline"), 0]) as execute,
        ):
            self.assertEqual(run_round(None, options), 0)
        self.assertEqual(execute.call_count, 2)
        self.assertEqual(execute.call_args.args[1].only, ["review"])

    def outage_round(self, *, github=None, forgejo=None, new_pr_forge="github"):
        """Run one multi-source round over fake observations; return the executed (source, stage)."""
        import contextlib

        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import RoundOpts

        observations = []
        if github is not None:
            observations.append(
                ("github", SimpleNamespace(cfg=self.cfg, gh=SimpleNamespace(repo="one/project")), github)
            )
        if forgejo is not None:
            observations.append(("forgejo", SimpleNamespace(cfg=self.cfg, gh=self.source), forgejo))
        executed = []

        def execute(worker, opts, prepared_survey):
            executed.append((next(name for name, w, _ in observations if w is worker), opts.only))
            return 0

        options = RoundOpts(
            only=["fix", "review", "roadmap"], agent="auto", work_model="auto", sandbox_host=True, dry_run=True
        )
        with (
            patch.dict(os.environ, {"TAUCETI_NEW_PR_FORGE": new_pr_forge}),
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.multi_source.activate", return_value=contextlib.nullcontext()),
            patch("tauceti_worker.work_units.run_round", side_effect=execute),
        ):
            return run_round(None, options, use_fleet_focus=False), executed

    def forgejo_without_refs(self):
        # The observed outage: the native inventory lists PRs whose head SHA is empty.
        return self.native_survey([self.row(head="")])

    def github_with_fix(self):
        survey = Survey(worker_id="test")
        survey.kind("fix").actionable.append(Candidate(1, "a" * 40))
        return survey

    def test_mixed_worker_continues_github_work_through_a_forgejo_outage(self):
        down = self.forgejo_without_refs()
        self.assertTrue(down.github_failed)
        self.assertEqual(down.dependency_wait["dependency"], "source-forge")
        self.assertEqual(self.outage_round(github=self.github_with_fix(), forgejo=down), (0, [("github", ["fix"])]))

    def test_mixed_worker_continues_forgejo_work_through_a_github_outage(self):
        down = Survey(worker_id="test", github_failed=True)
        down.errors.append("GitHub discovery unavailable (Die)")
        native = Survey(worker_id="test")
        native.reviewable.actionable.append(Candidate(2, "b" * 40))
        result = self.outage_round(github=down, forgejo=native, new_pr_forge="forgejo")
        self.assertEqual(result, (0, [("forgejo", ["review"])]))

    def test_native_round_activates_its_source_only_on_demand_and_for_the_whole_round(self):
        import contextlib

        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import RoundOpts, _activate_source, _native_forge

        native = Survey(worker_id="test")
        native.kind("fix").actionable.append(Candidate(2, "b" * 40))
        worker = SimpleNamespace(cfg=self.cfg, gh=self.source)
        events = []

        @contextlib.contextmanager
        def activate(source, cfg):
            events.append("enter")
            yield
            events.append("exit")

        def execute(w, opts, prepared_survey):
            events.append(_native_forge(w))
            if not prepared_survey.kind("fix").actionable[0].pr % 2:
                _activate_source(w)
                _activate_source(w)
            events.append("work")
            return 0

        options = RoundOpts(only=["fix"], agent="auto", work_model="auto", sandbox_host=True, dry_run=False)
        with (
            patch(
                "tauceti_worker.multi_source.collect",
                return_value=[
                    ("github", SimpleNamespace(cfg=self.cfg, gh=SimpleNamespace(repo="one/project")), Survey("test")),
                    ("forgejo", worker, native),
                ],
            ),
            patch("tauceti_worker.multi_source.activate", side_effect=activate),
            patch("tauceti_worker.work_units.run_round", side_effect=execute),
        ):
            self.assertEqual(run_round(None, options, use_fleet_focus=False), 0)
            self.assertEqual(events, ["git.example.org", "enter", "work", "exit"])
            self.assertIsNone(worker.source_activation, "the deferral ends with the round")
            events.clear()
            native.kind("fix").actionable[0] = Candidate(3, "c" * 40)
            self.assertEqual(run_round(None, options, use_fleet_focus=False), 0)
        self.assertEqual(events, ["git.example.org", "work"], "a round that needs no source never activates it")

    def test_a_deferred_native_round_asks_about_review_on_its_own_forge(self):
        from tauceti_worker import github
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import RoundOpts, want

        self.source.direct_source = True
        native = Survey(worker_id="test")
        native.reviewable.actionable.append(Candidate(2, "b" * 40))
        worker = SimpleNamespace(cfg=self.cfg, gh=self.source)
        asked = []

        def execute(w, opts, prepared_survey):
            asked.append(want(opts.only, "review"))
            return 0

        options = RoundOpts(only=["review"], agent="auto", work_model="auto", sandbox_host=True, dry_run=False)
        with (
            patch(
                "tauceti_worker.multi_source.collect",
                return_value=[
                    ("github", SimpleNamespace(cfg=self.cfg, gh=SimpleNamespace(repo="one/project")), Survey("test")),
                    ("forgejo", worker, native),
                ],
            ),
            patch.object(github, "scoreboard_membership", lambda source=None: github._native(source) is self.source),
            patch("tauceti_worker.multi_source.activate", side_effect=AssertionError("activated")),
            patch("tauceti_worker.work_units.run_round", side_effect=execute),
        ):
            self.assertEqual(run_round(None, options, use_fleet_focus=False), 0)
        self.assertEqual(asked, [True], "the not yet activated Forgejo round asks about its own forge, not GitHub")

    def test_native_authoring_activation_outage_falls_back_like_a_failed_tier(self):
        # The native PR tiers may all be declined on host records without activating the source,
        # so authoring's activation can be the first to find the source down.
        from tauceti_worker.config import ClaimCollision, SourceUnavailable
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import NoEligibleWork, RoundOpts

        worker = SimpleNamespace(cfg=self.cfg, gh=self.source)
        github = SimpleNamespace(cfg=self.cfg, gh=SimpleNamespace(repo="one/project"))
        observations = [("github", github, Survey("test")), ("forgejo", worker, Survey("test"))]
        options = RoundOpts(only=["roadmap"], agent="auto", work_model="auto", sandbox_host=True, dry_run=False)
        with (
            patch.dict(os.environ, {"TAUCETI_NEW_PR_FORGE": "forgejo"}),
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.account_pressure.count_account", return_value={"github": 0, "forgejo": 0}),
            patch("tauceti_worker.multi_source.activate", side_effect=SourceUnavailable("down")) as activate,
            patch("tauceti_worker.work_units.run_round", return_value=0) as execute,
        ):
            with self.assertRaises((ClaimCollision, NoEligibleWork)):
                run_round(None, options, use_fleet_focus=False)
        activate.assert_called_once()
        execute.assert_not_called()

    def test_partial_inventory_waits_instead_of_authoring(self):
        # Open Forgejo PRs' targets are unknown, so new GitHub authoring could duplicate them.
        from tauceti_worker.config import SharedStateUnavailable

        with self.assertRaises(SharedStateUnavailable) as raised:
            self.outage_round(github=Survey(worker_id="test"), forgejo=self.forgejo_without_refs())
        self.assertEqual(raised.exception.dependency, "source-forge")

    def test_single_source_outage_still_waits(self):
        from tauceti_worker.config import NoProgress, SharedStateUnavailable

        with self.assertRaises(SharedStateUnavailable) as raised:
            self.outage_round(forgejo=self.forgejo_without_refs(), new_pr_forge="forgejo")
        self.assertEqual(raised.exception.dependency, "source-forge")
        self.assertIn("inventory_projection", str(raised.exception))
        down = Survey(worker_id="test", github_failed=True)
        with self.assertRaisesRegex(NoProgress, "all selected source surveys are unavailable"):
            self.outage_round(github=down)

    def test_rereviews_on_either_source_come_before_any_fix(self):
        import contextlib

        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import RoundOpts

        observations = self.observations([], [])
        observations[0][2].needs_fix.actionable.append(Candidate(1, "a" * 40))
        observations[1][2].reviewable.actionable.append(Candidate(2, "b" * 40))
        observations[1][2].reviewable.actionable.append(Candidate(3, "c" * 40, rereview=True))
        for _, worker, _ in observations:
            worker.cfg = self.cfg
        options = RoundOpts(only=["fix", "review"], agent="auto", work_model="auto", sandbox_host=True, dry_run=True)
        from tauceti_worker.config import ClaimCollision

        with (
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.multi_source.activate", return_value=contextlib.nullcontext()),
            patch(
                "tauceti_worker.work_units.run_round", side_effect=[ClaimCollision("x"), ClaimCollision("x"), 0]
            ) as execute,
        ):
            self.assertEqual(run_round(None, options), 0)
        tiers = [(call.args[1].only, call.args[1].landing_tier) for call in execute.call_args_list]
        self.assertEqual(tiers, [(["review"], 1), (["fix"], 2), (["review"], 3)])

    def test_a_contributors_forgejo_first_review_comes_before_forgejo_fixes(self):
        # Regression: a Forgejo first review of another author's PR was offered only after every
        # Forgejo fix. The fleet always has a fix left, so contributors' PRs were never reviewed.
        import contextlib

        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import RoundOpts

        observations = self.observations([], [])
        forgejo = observations[1][2]
        forgejo.needs_fix.actionable.append(Candidate(1, "a" * 40))
        forgejo.reviewable.actionable.append(Candidate(2, "b" * 40, native_review=True))
        for _, worker, _ in observations:
            worker.cfg = self.cfg
        options = RoundOpts(only=["fix", "review"], agent="auto", work_model="auto", sandbox_host=True, dry_run=True)
        with (
            patch.dict(os.environ, {"TAUCETI_PREFER_FORGE": "forgejo"}),
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.multi_source.activate", return_value=contextlib.nullcontext()),
            patch("tauceti_worker.work_units.run_round", return_value=0) as execute,
        ):
            self.assertEqual(run_round(None, options), 0)
        selected = execute.call_args.args[1]
        self.assertIs(execute.call_args.args[0], observations[1][1])
        self.assertEqual((selected.only, selected.landing_tier), (["review"], 1))

    def test_review_is_offered_only_on_a_forge_where_this_workers_account_signs(self):
        import contextlib

        from tauceti_worker import github
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import RoundOpts

        observations = self.observations([], [])
        github_worker, native_worker = observations[0][1], observations[1][1]
        for _, worker, survey in observations:
            worker.cfg = self.cfg
            survey.reviewable.actionable.append(Candidate(2, "b" * 40))
        options = RoundOpts(only=["review"], agent="auto", work_model="auto", sandbox_host=True, dry_run=True)
        for signing, expected in ((native_worker, native_worker), (github_worker, github_worker)):
            with (
                self.subTest(signs=expected is native_worker and "forgejo" or "github"),
                patch.object(github, "signs_scoreboards", lambda source=None, signing=signing: source is signing.gh),
                patch("tauceti_worker.multi_source.collect", return_value=observations),
                patch("tauceti_worker.multi_source.activate", return_value=contextlib.nullcontext()),
                patch("tauceti_worker.work_units.run_round", return_value=0) as execute,
            ):
                self.assertEqual(run_round(None, options), 0)
            self.assertEqual([call.args[0] for call in execute.call_args_list], [expected])

    def test_a_forge_preference_walks_that_forges_landing_tiers_first(self):
        import contextlib

        from tauceti_worker.config import ClaimCollision
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import RoundOpts

        def walk(preference):
            observations = self.observations([], [])
            github, forgejo = observations[0][2], observations[1][2]
            github.needs_fix.actionable.append(Candidate(1, "a" * 40))
            github.overlap_scan.actionable.append(Candidate(2, "b" * 40))
            forgejo.reviewable.actionable.append(Candidate(3, "c" * 40, rereview=True))
            forgejo.reviewable.actionable.append(Candidate(4, "d" * 40))
            forgejo.rebaseable.actionable.append(Candidate(5, "e" * 40))
            for _, worker, _ in observations:
                worker.cfg = self.cfg
            options = RoundOpts(
                only=["rebase", "fix", "review", "overlap-scan"],
                agent="auto",
                work_model="auto",
                sandbox_host=True,
                dry_run=True,
            )
            environment = {"TAUCETI_PREFER_FORGE": preference} if preference else {}
            with (
                patch.dict(os.environ, environment),
                patch("tauceti_worker.multi_source.collect", return_value=observations),
                patch("tauceti_worker.multi_source.random.shuffle"),
                patch("tauceti_worker.survey.bump_prs", side_effect=lambda sv: {5} if sv is forgejo else set()),
                patch("tauceti_worker.multi_source.activate", return_value=contextlib.nullcontext()),
                patch("tauceti_worker.work_units.run_round", side_effect=ClaimCollision("x")) as execute,
            ):
                if not preference:
                    os.environ.pop("TAUCETI_PREFER_FORGE", None)
                with self.assertRaises(ClaimCollision):
                    run_round(None, options)
            return [(call.args[0] is observations[0][1], call.args[1].landing_tier) for call in execute.call_args_list]

        # Without a preference the Forgejo re-review outranks the GitHub fix.
        self.assertEqual(walk(None), [(False, 0), (False, 1), (True, 2), (False, 3), (True, 6)])
        # GitHub-first: the bump still leads and overlap still trails, but GitHub's fix comes before
        # any Forgejo re-review, and Forgejo work remains the fallback.
        self.assertEqual(walk("github"), [(False, 0), (True, 2), (False, 1), (False, 3), (True, 6)])

    def test_review_first_offers_reviews_on_either_forge_before_other_work(self):
        import contextlib

        from tauceti_worker.config import ClaimCollision
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import RoundOpts

        def walk(environment):
            observations = self.observations([], [])
            github, forgejo = observations[0][2], observations[1][2]
            github.rebaseable.actionable.append(Candidate(1, "a" * 40))
            github.needs_fix.actionable.append(Candidate(2, "b" * 40))
            github.reviewable.actionable.append(Candidate(6, "f" * 40))
            github.overlap_scan.actionable.append(Candidate(7, "1" * 40))
            forgejo.reviewable.actionable.append(Candidate(3, "c" * 40, rereview=True))
            forgejo.reviewable.actionable.append(Candidate(4, "d" * 40))
            forgejo.rebaseable.actionable.append(Candidate(5, "e" * 40))
            for _, worker, _ in observations:
                worker.cfg = self.cfg
            options = RoundOpts(
                only=["rebase", "fix", "review", "overlap-scan"],
                agent="auto",
                work_model="auto",
                sandbox_host=True,
                dry_run=True,
            )
            with (
                patch.dict(os.environ, environment),
                patch("tauceti_worker.multi_source.collect", return_value=observations),
                patch("tauceti_worker.multi_source.random.shuffle"),
                patch("tauceti_worker.survey.bump_prs", side_effect=lambda sv: {5} if sv is forgejo else set()),
                patch("tauceti_worker.multi_source.activate", return_value=contextlib.nullcontext()),
                patch("tauceti_worker.work_units.run_round", side_effect=ClaimCollision("x")) as execute,
            ):
                for name in ("TAUCETI_PREFER_FORGE", "TAUCETI_REVIEW_FIRST"):
                    if name not in environment:
                        os.environ.pop(name, None)
                with self.assertRaises(ClaimCollision):
                    run_round(None, options)
            return [
                (
                    "github" if call.args[0] is observations[0][1] else "forgejo",
                    call.args[1].only,
                    call.args[1].landing_tier,
                )
                for call in execute.call_args_list
            ]

        # The landing order: bump, rebases with re-reviews, fixes, first reviews, overlap.
        self.assertEqual(
            walk({}),
            [
                ("forgejo", ["rebase"], 0),
                ("github", ["rebase"], 1),
                ("forgejo", ["review"], 1),
                ("github", ["fix"], 2),
                ("github", ["review"], 3),
                ("forgejo", ["review"], 3),
                ("github", ["overlap-scan"], 6),
            ],
        )
        # Review-first: the bump still leads, then the re-review and first reviews on either forge,
        # then the rest of the landing order without the reviews already offered.
        reviewing = [
            ("forgejo", ["rebase"], 0),
            ("forgejo", ["review"], 1),
            ("github", ["review"], 3),
            ("forgejo", ["review"], 3),
            ("github", ["rebase"], 1),
            ("github", ["fix"], 2),
            ("github", ["overlap-scan"], 6),
        ]
        self.assertEqual(walk({"TAUCETI_REVIEW_FIRST": "1"}), reviewing)
        # With a forge preference too, the preferred forge leads inside each step.
        self.assertEqual(
            walk({"TAUCETI_REVIEW_FIRST": "1", "TAUCETI_PREFER_FORGE": "forgejo"}),
            [*reviewing[:2], reviewing[3], reviewing[2], *reviewing[4:]],
        )
        # A preference never puts a first review ahead of the other forge's re-review.
        self.assertEqual(
            walk({"TAUCETI_REVIEW_FIRST": "1", "TAUCETI_PREFER_FORGE": "github"}),
            reviewing,
        )

    def test_github_reviews_trail_other_work_during_publication_backoff(self):
        import contextlib

        from tauceti_worker.config import ClaimCollision
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import RoundOpts

        def walk(backoff, environment=None, app_backoff=0.0, routed=()):
            throttled = []
            observations = self.observations([], [])
            github, forgejo = observations[0][2], observations[1][2]
            github.rebaseable.actionable.append(Candidate(1, "a" * 40))
            github.reviewable.actionable.append(Candidate(2, "b" * 40, rereview=True))
            github.needs_fix.actionable.append(Candidate(3, "c" * 40))
            github.reviewable.actionable.append(Candidate(4, "d" * 40))
            github.reviewable.actionable.append(Candidate(5, "e" * 40))
            github.overlap_scan.actionable.append(Candidate(6, "f" * 40))
            forgejo.reviewable.actionable.append(Candidate(7, "1" * 40))
            for _, worker, _ in observations:
                worker.cfg = self.cfg
            options = RoundOpts(
                only=["rebase", "fix", "review", "overlap-scan"],
                agent="auto",
                work_model="auto",
                sandbox_host=True,
                dry_run=True,
            )
            with (
                patch.dict(os.environ, environment or {}),
                patch("tauceti_worker.multi_source.collect", return_value=observations),
                patch("tauceti_worker.multi_source.random.shuffle"),
                patch("tauceti_worker.survey.bump_prs", side_effect=lambda sv: {5} if sv is github else set()),
                patch("tauceti_worker.github_transport.publication_backoff", return_value=backoff),
                patch("tauceti_worker.review_app.publication_backoff", return_value=app_backoff),
                patch("tauceti_worker.review_app.app_login", return_value="poster[bot]"),
                patch("tauceti_worker.review_app.routes", side_effect=lambda repo, pr: pr in routed),
                patch(
                    "tauceti_worker.work_units.throttle_review",
                    side_effect=lambda sv, opts: throttled.append(len(sv.reviewable.actionable)),
                ),
                patch("tauceti_worker.multi_source.activate", return_value=contextlib.nullcontext()),
                patch("tauceti_worker.work_units.run_round", side_effect=ClaimCollision("x")) as execute,
            ):
                for name in ("TAUCETI_PREFER_FORGE", "TAUCETI_REVIEW_FIRST"):
                    if name not in (environment or {}):
                        os.environ.pop(name, None)
                with self.assertRaises(ClaimCollision):
                    run_round(None, options)
            throttled_once.clear()
            throttled_once.extend(throttled)
            offered.clear()
            offered.extend(
                sorted(c.pr for c in call.kwargs["prepared_survey"].reviewable.actionable)
                for call in execute.call_args_list
            )
            return [
                (
                    "github" if call.args[0] is observations[0][1] else "forgejo",
                    call.args[1].only,
                    call.args[1].landing_tier,
                )
                for call in execute.call_args_list
            ]

        offered, throttled_once = [], []

        normal = [
            ("github", ["review"], 0),
            ("github", ["rebase", "review"], 1),
            ("github", ["fix"], 2),
            ("github", ["review"], 3),
            ("forgejo", ["review"], 3),
            ("github", ["overlap-scan"], 6),
        ]
        self.assertEqual(walk(0.0), normal)
        # The bump's review keeps its lead; every other GitHub review waits behind all other work,
        # including Forgejo's first review and overlap, and is still offered last.
        backing_off = [
            ("github", ["review"], 0),
            ("github", ["rebase"], 1),
            ("github", ["fix"], 2),
            ("forgejo", ["review"], 3),
            ("github", ["overlap-scan"], 6),
            ("github", ["review"], 1),
            ("github", ["review"], 3),
        ]
        self.assertEqual(walk(600.0), backing_off)
        # Only the backed-off identity's reviews wait. With the account backed off, PR 4 (the App's)
        # keeps its place among the first reviews, while the account's re-review of PR 2 waits.
        mixed = [
            ("github", ["review"], 0),
            ("github", ["rebase"], 1),
            ("github", ["fix"], 2),
            ("github", ["review"], 3),
            ("forgejo", ["review"], 3),
            ("github", ["overlap-scan"], 6),
            ("github", ["review"], 1),
        ]
        self.assertEqual(walk(600.0, routed={4}), mixed)
        self.assertEqual(offered[3], [4, 5])  # The App's first review and the bump.
        self.assertEqual(offered[-1], [2])  # Only the account's review waits.
        # The review throttles judged the whole GitHub queue once, before it was split.
        self.assertEqual(throttled_once, [3])
        # With the App backed off instead, only its review waits.
        self.assertEqual(
            walk(0.0, app_backoff=600.0, routed={4}), [*normal[:3], *normal[4:], ("github", ["review"], 3)]
        )
        self.assertEqual(offered[-1], [4])
        self.assertNotIn(4, offered[3])
        # Neither backed off: the ordinary order, whatever the routing.
        self.assertEqual(walk(0.0, routed={2, 4}), normal)
        # Review-first workers also take Forgejo's review before an unpublishable GitHub one.
        self.assertEqual(
            walk(600.0, {"TAUCETI_REVIEW_FIRST": "1"}),
            [
                ("github", ["review"], 0),
                ("forgejo", ["review"], 3),
                ("github", ["rebase"], 1),
                ("github", ["fix"], 2),
                ("github", ["overlap-scan"], 6),
                ("github", ["review"], 1),
                ("github", ["review"], 3),
            ],
        )

    def test_priority_reviews_lead_on_either_forge_and_wait_out_a_publication_backoff(self):
        import contextlib

        from tauceti_worker.config import ClaimCollision
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import RoundOpts

        def walk(backoff):
            observations = self.observations([], [])
            github, forgejo = observations[0][2], observations[1][2]
            github.rebaseable.actionable.append(Candidate(1, "a" * 40))
            github.reviewable.actionable.append(Candidate(2, "b" * 40, priority=True))
            github.reviewable.actionable.append(Candidate(3, "c" * 40, rereview=True))
            github.needs_fix.actionable.append(Candidate(2, "b" * 40))
            forgejo.reviewable.actionable.append(Candidate(4, "d" * 40, rereview=True))
            forgejo.reviewable.actionable.append(Candidate(5, "e" * 40, priority=True))
            for _, worker, _ in observations:
                worker.cfg = self.cfg
            options = RoundOpts(
                only=["rebase", "fix", "review"], agent="auto", work_model="auto", sandbox_host=True, dry_run=True
            )
            with (
                patch("tauceti_worker.multi_source.collect", return_value=observations),
                patch("tauceti_worker.multi_source.random.shuffle"),
                patch("tauceti_worker.github_transport.publication_backoff", return_value=backoff),
                patch("tauceti_worker.review_app.publication_backoff", return_value=0.0),
                patch("tauceti_worker.review_app.routes", return_value=False),
                patch("tauceti_worker.multi_source.activate", return_value=contextlib.nullcontext()),
                patch("tauceti_worker.work_units.run_round", side_effect=ClaimCollision("x")) as execute,
            ):
                for name in ("TAUCETI_PREFER_FORGE", "TAUCETI_REVIEW_FIRST"):
                    os.environ.pop(name, None)
                with self.assertRaises(ClaimCollision):
                    run_round(None, options)
            return [
                (
                    "github" if call.args[0] is observations[0][1] else "forgejo",
                    call.args[1].only,
                    call.args[1].landing_tier,
                    sorted(c.pr for c in call.kwargs["prepared_survey"].reviewable.actionable),
                )
                for call in execute.call_args_list
            ]

        # Priority reviews on both forges come first; the priority PR's fix keeps its tier.
        self.assertEqual(
            [step[:3] for step in walk(0.0)],
            [
                ("github", ["review"], 0),
                ("forgejo", ["review"], 0),
                ("github", ["rebase", "review"], 1),
                ("forgejo", ["review"], 1),
                ("github", ["fix"], 2),
            ],
        )
        # While the account's publication backs off, GitHub's priority review waits like any other
        # GitHub review, Forgejo's keeps its lead, and the waiting priority review is offered first.
        backing_off = walk(600.0)
        self.assertEqual(
            [step[:3] for step in backing_off],
            [
                ("forgejo", ["review"], 0),
                ("github", ["rebase"], 1),
                ("forgejo", ["review"], 1),
                ("github", ["fix"], 2),
                ("github", ["review"], 0),
                ("github", ["review"], 1),
            ],
        )
        self.assertEqual(backing_off[-2][3], [2, 3])  # the waiting reviews; tier 0 selects #2

    def test_a_bump_repair_on_either_forge_precedes_every_priority_review(self):
        import contextlib

        from tauceti_worker.config import ClaimCollision
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import RoundOpts

        observations = self.observations([], [])
        github, forgejo = observations[0][2], observations[1][2]
        github.rebaseable.actionable.append(Candidate(1, "a" * 40))  # an automatic bump's rebase
        github.reviewable.actionable.append(Candidate(1, "a" * 40))  # and its review
        forgejo.reviewable.actionable.append(Candidate(2, "b" * 40, priority=True))
        for _, worker, _ in observations:
            worker.cfg = self.cfg
        options = RoundOpts(only=["rebase", "review"], agent="auto", work_model="auto", sandbox_host=True, dry_run=True)
        for order in (observations, observations[::-1]):  # whichever source the shuffle puts first
            with (
                patch("tauceti_worker.multi_source.collect", return_value=list(order)),
                patch("tauceti_worker.multi_source.random.shuffle"),
                patch("tauceti_worker.survey.bump_prs", side_effect=lambda sv: {1} if sv is github else set()),
                patch("tauceti_worker.github_transport.publication_backoff", return_value=0.0),
                patch("tauceti_worker.review_app.publication_backoff", return_value=0.0),
                patch("tauceti_worker.multi_source.activate", return_value=contextlib.nullcontext()),
                patch("tauceti_worker.work_units.run_round", side_effect=ClaimCollision("x")) as execute,
            ):
                with self.assertRaises(ClaimCollision):
                    run_round(None, options)
            steps = [
                ("github" if call.args[0] is observations[0][1] else "forgejo", call.args[1].only)
                for call in execute.call_args_list
            ]
            self.assertEqual(steps[0], ("github", ["rebase"]))
            self.assertEqual(sorted(steps[1:]), [("forgejo", ["review"]), ("github", ["review"])])

    def test_a_focus_slot_takes_priority_reviews_outside_its_area_first(self):
        import contextlib

        from tauceti_worker.config import ClaimCollision
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import RoundOpts

        def walk(claimable):
            focused, everywhere = self.observations([], []), self.observations([], [])
            focused[0][2].needs_fix.actionable.append(Candidate(1, "a" * 40))
            everywhere[0][2].needs_fix.actionable.append(Candidate(3, "c" * 40))
            everywhere[1][2].reviewable.actionable.append(Candidate(2, "b" * 40, priority=True))
            for _, worker, _ in focused + everywhere:
                worker.cfg = self.cfg
            options = RoundOpts(
                only=["fix", "review"], agent="auto", work_model="auto", sandbox_host=True, dry_run=True
            )
            surveys = []

            def collect(w, opts, *, use_fleet_focus=True, display=False):
                surveys.append(use_fleet_focus)
                return everywhere if not use_fleet_focus else focused

            def execute(worker, selected, prepared_survey):
                if prepared_survey.reviewable.actionable and not claimable:
                    raise ClaimCollision("x")
                return 0

            with (
                patch.dict(os.environ, {"TAUCETI_PRIORITY_LABELS": "grh"}),
                patch("tauceti_worker.multi_source._focus_slot", return_value=True),
                patch("tauceti_worker.multi_source.collect", side_effect=collect),
                patch("tauceti_worker.multi_source.random.shuffle"),
                patch("tauceti_worker.github_transport.publication_backoff", return_value=0.0),
                patch("tauceti_worker.review_app.publication_backoff", return_value=0.0),
                patch("tauceti_worker.account_pressure.count_account", return_value={"github": 0, "forgejo": 0}),
                patch("tauceti_worker.account_pressure.report"),
                patch("tauceti_worker.multi_source.activate", return_value=contextlib.nullcontext()),
                patch("tauceti_worker.work_units.run_round", side_effect=execute) as ran,
            ):
                self.assertEqual(run_round(None, options), 0)
            return (
                surveys,
                [
                    (call.args[1].only, call.args[1].landing_tier, call.kwargs["prepared_survey"])
                    for call in ran.call_args_list
                ],
                focused,
                everywhere,
            )

        surveys, calls, focused, everywhere = walk(True)
        # The unfocused pass offers only the leading tier: the priority review, not the global fix.
        self.assertEqual(surveys, [False])
        self.assertEqual([(only, tier) for only, tier, _ in calls], [(["review"], 0)])
        self.assertIs(calls[0][2], everywhere[1][2])
        # Nothing claimable there: the round goes on to the focus area's own work.
        surveys, calls, focused, everywhere = walk(False)
        self.assertEqual(surveys, [False, True])
        self.assertEqual([(only, tier) for only, tier, _ in calls], [(["review"], 0), (["fix"], 2)])
        self.assertIs(calls[1][2], focused[0][2])

    def test_the_fractional_focus_slot_counts_as_focused_without_its_draw(self):
        import time

        from tauceti_worker.fleet_capacity import roadmap_focus

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        policy = Path(directory.name) / "admission.json"
        policy.write_text(
            json.dumps(
                {
                    "version": 1,
                    "expires_at": time.time() + 20,
                    "workers": [],
                    "roadmap_focus": {
                        "areas": ["PDE"],
                        "workers": [],
                        "fractional_worker": "w7",
                        "fractional_percent": 1,
                    },
                }
            )
        )
        env = {"TAUCETI_FLEET_ADMISSION_FILE": str(policy)}
        with patch("tauceti_worker.fleet_capacity.random.randrange", return_value=99):
            self.assertEqual(roadmap_focus("w7", env=env), [])
            self.assertEqual(roadmap_focus("w7", env=env, draw=False), ["PDE"])
        self.assertEqual(roadmap_focus("w8", env=env, draw=False), [])

    def test_priority_labels_are_comma_separated_and_case_insensitive(self):
        from tauceti_worker.survey import has_priority_label, priority_labels

        pr = PRInfo.from_json({"number": 1, "headRefOid": "a" * 40, "labels": [{"name": "High Priority"}]})
        for value, expected in (
            ("high priority, grh", True),
            ("GRH,,high", False),
            ("", False),
            (" , ", False),
        ):
            with patch.dict(os.environ, {"TAUCETI_PRIORITY_LABELS": value}):
                self.assertEqual(has_priority_label(pr), expected, value)
        with patch.dict(os.environ, {"TAUCETI_PRIORITY_LABELS": " GRH , high priority "}):
            self.assertEqual(priority_labels(), frozenset({"grh", "high priority"}))

    def test_publication_backoff_reads_the_accounts_rejection_window(self):
        import json
        import tempfile
        import time

        from tauceti_worker import github_transport as transport

        with tempfile.TemporaryDirectory() as directory:
            env = {"GH_TOKEN": "token-for-test", "GH_HOST": "github.com"}
            with patch.dict(os.environ, {"TAUCETI_GITHUB_SHARED_DIR": directory}):
                self.assertEqual(transport.publication_backoff(env), 0.0)
                path = Path(directory) / "quota" / transport.scope(env) / "secondary.json"
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps({"next_send": time.time() + 50, "probe_until": time.time() + 30}))
                self.assertEqual(transport.publication_backoff(env), 0.0)
                path.write_text(json.dumps({"mutation_until": time.time() + 300, "until": time.time() - 5}))
                self.assertGreater(transport.publication_backoff(env), 290)
                path.write_text("[]")
                self.assertEqual(transport.publication_backoff(env), 0.0)
                self.assertEqual(transport.publication_backoff({}), 0.0)

    def test_review_first_survives_the_loop_handoff(self):
        from tauceti_worker.cli import build_parser
        from tauceti_worker.worker_sources import selection_arguments

        with patch.dict(os.environ, {"TAUCETI_REVIEW_FIRST": "1"}, clear=True):
            configure(build_parser().parse_args(["work", "--forgejo", "--review-first"]))
            self.assertEqual(os.environ["TAUCETI_REVIEW_FIRST"], "1")
            configure(build_parser().parse_args(["_round", *selection_arguments()]))
            self.assertEqual(os.environ["TAUCETI_REVIEW_FIRST"], "1")
            configure(build_parser().parse_args(["work", "--forgejo"]))
            self.assertNotIn("TAUCETI_REVIEW_FIRST", os.environ)
            self.assertNotIn("--review-first", selection_arguments())

    def test_a_forge_preference_survives_the_loop_handoff_and_must_be_selected(self):
        from tauceti_worker.cli import build_parser
        from tauceti_worker.worker_sources import selection_arguments

        with patch.dict(os.environ, {"TAUCETI_PREFER_FORGE": "forgejo"}, clear=True):
            configure(build_parser().parse_args(["work", "--forgejo", "--prefer-forge", "github"]))
            self.assertEqual(os.environ["TAUCETI_PREFER_FORGE"], "github")
            configure(build_parser().parse_args(["_round", *selection_arguments()]))
            self.assertEqual(os.environ["TAUCETI_PREFER_FORGE"], "github")
            configure(build_parser().parse_args(["work", "--forgejo"]))
            self.assertNotIn("TAUCETI_PREFER_FORGE", os.environ)
            self.assertNotIn("--prefer-forge", selection_arguments())
            with self.assertRaises(Die):
                configure(build_parser().parse_args(["work", "--prefer-forge", "forgejo"]))

    def test_shared_github_intentions_use_the_github_identity(self):
        from tauceti_worker.intentions import own_identities

        self.source.shared_github_login.return_value = "github-worker"
        with (
            patch("tauceti_worker.worker_sources.current", return_value=self.source),
            patch.dict(os.environ, {"TAUCETI_ROADMAP_EXTRA_IDENTITIES": ""}),
        ):
            self.assertEqual(own_identities(), {"github-worker"})

    def test_multi_source_collection_preserves_fleet_focus(self):
        worker = SimpleNamespace(cfg=self.cfg, gh=Mock(repo="one/project"), rs=Mock(), counters=Mock(), rc=None)
        opts = SimpleNamespace(only=["review"], prs=())
        with (
            patch.dict(os.environ, {"TAUCETI_WORKER_FORGES": "both"}),
            patch("tauceti_worker.multi_source.native_source", return_value=self.source),
            patch(
                "tauceti_worker.multi_source.survey", side_effect=[Survey(worker_id="test"), Survey(worker_id="test")]
            ) as discover,
            patch("tauceti_worker.multi_source.ReviewState"),
            patch("tauceti_worker.work_units.round_scope", return_value=("Algebra", False, True)),
        ):
            result = collect(worker, opts)
        self.assertTrue(all(call.kwargs["selected_roadmap"] == "Algebra" for call in discover.call_args_list))
        self.assertTrue(all(call.kwargs["count_all_roadmaps"] for call in discover.call_args_list))
        self.assertTrue(all(sv._round_scope == (False, True) for _, _, sv in result))

    def test_unchanged_native_review_does_not_charge_error_allowance(self):
        from tauceti_worker.source_execution import review

        counters = Counters(self.cfg)
        worker = SimpleNamespace(cfg=self.cfg, gh=self.source, counters=counters, rs=Mock())
        worker.rs.review_rounds.return_value = 0

        def engine(command, log, *args):
            result = log.parent / "review-results" / (log.stem + ".json")
            result.write_text(json.dumps(dict(head_sha="a" * 40, changed=False)))
            return 0

        with (
            patch("tauceti_worker.review_runtime.resolve", return_value=SimpleNamespace(command=lambda: ["engine"])),
            patch("tauceti_worker.work_units.run_to_logfile", side_effect=engine),
        ):
            self.assertIsNone(review(worker, None, Candidate(1, "a" * 40), SimpleNamespace(work_model="codex"), False))
        self.assertEqual(counters.read("review-err-1"), 0)
        self.assertTrue(counters.unchanged_review_recent(1, "a" * 40))

    def test_native_review_publication_runs_without_provider_admission(self):
        import contextlib

        from tauceti_worker.multi_source import publish_native_reviews

        (source_config(self.cfg, self.source).state / "review-work/1").mkdir(parents=True)
        with (
            patch("tauceti_worker.multi_source.native_source", return_value=self.source),
            patch("tauceti_worker.multi_source.activate", return_value=contextlib.nullcontext()),
            patch("tauceti_worker.multi_source.ReviewState"),
            patch("tauceti_worker.source_publication.pending", return_value=True) as pending,
            patch("tauceti_worker.cli.resolve_work_model", side_effect=AssertionError("provider admission")),
        ):
            self.source.anonymous_discovery = False
            self.assertTrue(publish_native_reviews(self.cfg))
            pending.assert_called_once()

    def test_native_review_publication_skips_activation_without_review_output(self):
        from tauceti_worker.multi_source import publish_native_reviews

        self.source.anonymous_discovery = False
        root = source_config(self.cfg, self.source).state / "review-work"
        with (
            patch("tauceti_worker.multi_source.native_source", return_value=self.source),
            patch("tauceti_worker.multi_source.activate", side_effect=AssertionError("activated")),
            patch("tauceti_worker.source_publication.pending", side_effect=AssertionError("recovered")),
        ):
            self.assertFalse(publish_native_reviews(self.cfg))  # no review-work directory
            root.mkdir(parents=True)
            (root / "stray").write_text("")
            (root / "link").symlink_to(self.cfg.state)
            self.assertFalse(publish_native_reviews(self.cfg))  # nothing recover() would visit

    def test_a_round_publishes_the_authoring_backpressure_it_enforces(self):
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import NoEligibleWork, RoundOpts

        observations = self.observations([], [])
        observations[0][2]._automatic_open_count, observations[1][2]._automatic_open_count = 3, 4
        for _, _, result in observations:
            result.max_open_prs = 7
            result.roadmap_skip = ["B", "A", ""]
        options = RoundOpts(only=["review"], agent="auto", work_model="codex", sandbox_host=True, dry_run=True)
        with (
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.runtime_status.report_runtime") as report,
            patch("tauceti_worker.work_units.run_round", return_value=0),
            self.assertRaises(NoEligibleWork),  # nothing actionable: reported all the same
        ):
            run_round(None, options)
        authoring = report.call_args.kwargs["authoring"]
        names = [name for name, _, _ in observations]
        self.assertEqual(authoring["sources"], {names[0]: 3, names[1]: 4})
        self.assertEqual(
            {k: authoring[k] for k in ("count", "limit", "blocked", "scope", "skip")},
            dict(count=7, limit=7, blocked=True, scope="any", skip="A,B"),
        )
        self.assertEqual(authoring["forges"], ["forgejo", "github"])
        self.assertIs(authoring["complete"], True)
        for _, _, result in observations:  # a Fleet-focused round counts every roadmap
            result.roadmap_only = "Algebra"
        with (
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.runtime_status.report_runtime") as report,
            patch("tauceti_worker.work_units.run_round", return_value=0),
            self.assertRaises(NoEligibleWork),
        ):
            run_round(None, options)
        self.assertEqual(report.call_args.kwargs["authoring"]["scope"], "any")
        for _, _, result in observations:  # an explicit area counts only that area
            del result._automatic_open_count
        with (
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.runtime_status.report_runtime") as report,
            patch("tauceti_worker.work_units.run_round", return_value=0),
            self.assertRaises(NoEligibleWork),
        ):
            run_round(None, options)
        self.assertEqual(report.call_args.kwargs["authoring"]["scope"], "Algebra")

    def forgejo_only(self, count, limit=1024):
        native = Survey(worker_id="test")
        native._automatic_open_count, native.max_open_prs = count, limit
        native.rescope_roadmap()
        worker = SimpleNamespace(cfg=self.cfg, gh=SimpleNamespace(repo="one/project"))
        return worker, [("forgejo", SimpleNamespace(gh=self.source, cfg=self.cfg), native)]

    def test_a_forgejo_only_worker_counts_the_accounts_github_prs(self):
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import NoEligibleWork, RoundOpts

        worker, observations = self.forgejo_only(916)
        options = RoundOpts(only=["roadmap"], agent="auto", work_model="codex", sandbox_host=True, dry_run=True)
        with (
            patch.dict(os.environ, {"TAUCETI_NEW_PR_FORGE": "forgejo"}),
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.account_pressure.github_open", return_value=589) as github,
            patch("tauceti_worker.runtime_status.report_runtime") as report,
            patch("tauceti_worker.work_units.run_round", side_effect=AssertionError("authored")) as ordinary,
            self.assertRaisesRegex(NoEligibleWork, r"^roadmap: 1505 open PRs in selected scope \(>= 1024\)"),
        ):
            run_round(worker, options)
        ordinary.assert_not_called()
        github.assert_called_once()
        authoring = report.call_args.kwargs["authoring"]
        self.assertEqual(authoring["sources"], {"forgejo": 916, "github": 589})
        self.assertEqual((authoring["count"], authoring["blocked"], authoring["complete"]), (1505, True, True))
        native = observations[0][2]
        self.assertEqual((native.own_open, native.n_mine_open, native.roadmap_backpressure), (916, 1505, True))

        worker, observations = self.forgejo_only(10)  # far below the limit, but GitHub is unknown
        with (
            patch.dict(os.environ, {"TAUCETI_NEW_PR_FORGE": "forgejo"}),
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.account_pressure.github_open", return_value=None),
            patch("tauceti_worker.runtime_status.report_runtime") as report,
            patch("tauceti_worker.work_units.run_round", side_effect=AssertionError("authored")) as ordinary,
            patch("tauceti_worker.multi_source.log") as logged,
            self.assertRaisesRegex(NoEligibleWork, r"open PR count incomplete .*\(10 known, limit 1024\)"),
        ):
            run_round(worker, options)
        ordinary.assert_not_called()
        self.assertIn("github open-PR count unavailable", " ".join(str(c.args) for c in logged.call_args_list))
        authoring = report.call_args.kwargs["authoring"]
        self.assertEqual((authoring["count"], authoring["blocked"], authoring["complete"]), (10, True, False))
        self.assertTrue(observations[0][2].roadmap_backpressure)

        worker, observations = self.forgejo_only(2000)  # GitHub is unknown, but the limit is reached
        with (
            patch.dict(os.environ, {"TAUCETI_NEW_PR_FORGE": "forgejo"}),
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.account_pressure.github_open", return_value=None),
            patch("tauceti_worker.runtime_status.report_runtime"),
            patch("tauceti_worker.work_units.run_round", side_effect=AssertionError("authored")) as ordinary,
            self.assertRaisesRegex(NoEligibleWork, r"at least 2000 open PRs in selected scope \(>= 1024\)"),
        ):
            run_round(worker, options)
        ordinary.assert_not_called()

    def test_a_fallback_forgejo_listing_never_admits_authoring(self):
        import time

        from tauceti_worker.account_pressure import forgejo_open
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.source_survey import DISCOVERY_TTL
        from tauceti_worker.work_units import NoEligibleWork, RoundOpts

        self.source.shared_inventory = True
        self.source.cache_namespace = "e" * 64
        self.source.inventory_fields = tuple(self.row())
        now, clock = time.time(), "tauceti_worker.github_transport.time.time"
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.root / "shared-discovery")):
            with patch(clock, return_value=now):
                listed = self.native_survey([])  # the account had no open Forgejo PRs then
            self.assertEqual(listed.own_open, 0)
            with patch(clock, return_value=now + DISCOVERY_TTL + 1):
                native = self.native_survey(None)  # the listing has expired and its refresh fails
                with (
                    patch("tauceti_worker.worker_sources.native_source", return_value=self.source),
                    patch("tauceti_worker.worker_sources.source_config", return_value=self.cfg),
                ):
                    # A GitHub-only worker reading the account's Forgejo count gets unknown, not zero.
                    self.assertIsNone(forgejo_open(self.cfg, []))
        self.assertEqual(self.source.open_prs.call_count, 2)
        # The last good listing still serves discovery, but its count is unknown.
        self.assertFalse(native.github_failed)
        self.assertEqual(native.open_prs, [])
        self.assertTrue(native.inventory_fallback)
        self.assertIsNone(native.own_open)
        self.assertTrue(native.roadmap_backpressure)

        native.max_open_prs = 10
        worker = SimpleNamespace(cfg=self.cfg, gh=SimpleNamespace(repo="one/project"))
        observations = [("forgejo", SimpleNamespace(gh=self.source, cfg=self.cfg), native)]
        options = RoundOpts(only=["roadmap"], agent="auto", work_model="codex", sandbox_host=True, dry_run=True)
        with (
            patch.dict(os.environ, {"TAUCETI_NEW_PR_FORGE": "forgejo"}),
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.account_pressure.github_open", return_value=9),
            patch("tauceti_worker.runtime_status.report_runtime") as report,
            patch("tauceti_worker.work_units.run_round", side_effect=AssertionError("authored")) as ordinary,
            patch("tauceti_worker.multi_source.log") as logged,
            self.assertRaises(NoEligibleWork),
        ):
            run_round(worker, options)  # 9 of 10 on GitHub; a stale zero on Forgejo must not admit one more
        ordinary.assert_not_called()
        self.assertIn("forgejo open-PR count unavailable", " ".join(str(c.args) for c in logged.call_args_list))
        authoring = report.call_args.kwargs["authoring"]
        self.assertEqual(authoring["sources"], {"github": 9})
        self.assertEqual((authoring["blocked"], authoring["complete"]), (True, False))
        self.assertTrue(native.roadmap_backpressure)

    def test_fallback_rows_serve_discovery_but_never_the_current_totals(self):
        import time

        from rich.console import Console

        from tauceti_worker.cli import survey_json
        from tauceti_worker.multi_source import display_survey
        from tauceti_worker.source_survey import DISCOVERY_TTL
        from tauceti_worker.tui import render_survey

        self.source.shared_inventory = True
        self.source.cache_namespace = "f" * 64
        self.source.inventory_fields = tuple(self.row())
        now, clock = time.time(), "tauceti_worker.github_transport.time.time"
        with patch.dict(os.environ, TAUCETI_GITHUB_SHARED_DIR=str(self.root / "shared-discovery")):
            with patch(clock, return_value=now):
                self.native_survey([self.row(1), self.row(2), self.row(3)])
            with patch(clock, return_value=now + DISCOVERY_TTL + 1):
                native = self.native_survey(None)
        self.assertEqual([pr.number for pr in native.open_prs], [1, 2, 3], "discovery keeps the rows")
        self.assertEqual((native.n_open_nondraft, native.open_totals_complete), (0, False))
        self.assertEqual(sum(total for _, total, _ in native.status_labels), 0)

        github = Survey(worker_id="test")
        github.open_prs = [PRInfo.from_json({"number": n, "headRefOid": "a" * 40}) for n in (7, 8)]
        github.n_open_nondraft = 2
        observations = [
            ("github", SimpleNamespace(gh=SimpleNamespace(repo="one/project")), github),
            ("forgejo", SimpleNamespace(gh=self.source), native),
        ]
        with (
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.multi_source.ReviewState"),
        ):
            shown = display_survey(self.cfg, SimpleNamespace(repo="one/project"))
        self.assertEqual((shown.n_open_nondraft, shown.open_totals_complete), (2, False))
        console = Console(record=True, width=400)
        render_survey(shown, console)
        self.assertIn("incomplete: forgejo listing stale", console.export_text())
        self.assertFalse(survey_json(shown)["open_totals_complete"])
        self.assertFalse(survey_json(native)["open_totals_complete"])
        self.assertTrue(survey_json(github)["open_totals_complete"])

    def test_status_json_completeness_covers_every_selected_forge(self):
        from tauceti_worker.cli import survey_json
        from tauceti_worker.source_survey import SourceSurvey

        github = Survey(worker_id="test")
        native = SourceSurvey(worker_id="test", source_repository=self.repo)
        native._inventory_fallback_age = 30.0
        native.rescope_roadmap()
        sources = [("github", None, github), ("forgejo", None, native)]
        top = survey_json(github, sources)
        self.assertEqual((top["open_count_complete"], top["open_totals_complete"]), (False, False))
        # Each source entry stays its own forge's.
        self.assertEqual(survey_json(github)["open_count_complete"], True)
        self.assertEqual(survey_json(native)["open_count_complete"], False)
        del native._inventory_fallback_age
        self.assertTrue(survey_json(github, sources)["open_count_complete"])
        native.github_failed = True  # a failed survey's count is unknown
        self.assertFalse(survey_json(native)["open_count_complete"])
        top = survey_json(github, sources)
        self.assertEqual((top["open_count_complete"], top["open_totals_complete"]), (False, False))

    def test_a_github_only_survey_counts_the_accounts_forgejo_prs(self):
        from tauceti_worker.account_pressure import count_account

        for forgejo, total, blocked in ((916, 1506, True), (None, 590, True), (100, 690, False)):
            github = Survey(worker_id="test")
            github._automatic_open_count, github.max_open_prs = 590, 1024
            github.rescope_roadmap()
            with patch("tauceti_worker.account_pressure.forgejo_open", return_value=forgejo):
                counts = count_account(SimpleNamespace(cfg=self.cfg, gh=None), {"github": github})
                self.assertEqual(counts, {"github": 590})  # no Forgejo credential: no Forgejo account
                token = self.root / ".config/tauceti-forgejo/worker-token"
                token.parent.mkdir(parents=True, exist_ok=True)
                token.touch()
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("TAUCETI_FORGEJO_TOKEN_FILE", None)
                    counts = count_account(SimpleNamespace(cfg=self.cfg, gh=None), {"github": github})
                token.unlink()
            self.assertEqual(counts, {"github": 590, "forgejo": forgejo})
            self.assertEqual((github.n_mine_open, github.roadmap_backpressure), (total, blocked))
            github.rescope_roadmap()  # a dashboard dial keeps the other forge's count
            self.assertEqual((github.n_mine_open, github.roadmap_backpressure), (total, blocked))

    def test_the_dashboard_shows_the_account_total_of_a_focused_round(self):
        from tauceti_worker.multi_source import display_survey

        github, native = Survey(worker_id="test"), Survey(worker_id="test")
        for result, count in ((github, 589), (native, 916)):
            result._automatic_open_count, result.max_open_prs = count, 1024
            result.rescope_roadmap()
        observations = [
            ("github", SimpleNamespace(gh=SimpleNamespace(repo="one/project")), github),
            ("forgejo", SimpleNamespace(gh=self.source), native),
        ]
        with (
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.multi_source.ReviewState"),
        ):
            shown = display_survey(self.cfg, SimpleNamespace(repo="one/project"))
        self.assertEqual((shown.n_mine_open, shown.roadmap_backpressure), (1505, True))
        shown.roadmap_skip = ["Algebra"]
        shown.rescope_roadmap()  # a dashboard dial
        self.assertEqual((shown.n_mine_open, shown.roadmap_backpressure), (1505, True))
        native.github_failed = True
        with (
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.multi_source.ReviewState"),
        ):
            shown = display_survey(self.cfg, SimpleNamespace(repo="one/project"))
        self.assertEqual((shown.n_mine_open, shown.roadmap_backpressure), (589, True))  # Forgejo unknown
        shown.rescope_roadmap()
        self.assertTrue(shown.roadmap_backpressure)

    def test_status_never_tallies_a_fallback_listing(self):
        from tauceti_worker.cli import survey_json
        from tauceti_worker.multi_source import display_survey
        from tauceti_worker.source_survey import SourceSurvey
        from tauceti_worker.tui import _roadmap_note

        def roadmap(*numbers):
            return [
                PRInfo.from_json({"number": n, "headRefOid": "a" * 40, "headRefName": "roadmap/Algebra/x"})
                for n in numbers
            ]

        # Neither counts every roadmap, so the pinned view tallies their rows.
        github = Survey(worker_id="test", roadmap_only="any")
        github._mine_open_prs, github.max_open_prs = roadmap(11, 12, 13, 14, 15), 10
        github.rescope_roadmap()
        native = SourceSurvey(worker_id="test", roadmap_only="any", source_repository=self.repo)
        native._inventory_fallback_age = 200.0
        native._mine_open_prs = roadmap(1, 2, 3)
        native.max_open_prs = 10
        native.rescope_roadmap()
        self.assertEqual((native.n_mine_open, native.open_count_complete), (0, False))
        self.assertIn("count unknown", _roadmap_note(native)[1])
        observations = [
            ("github", SimpleNamespace(gh=SimpleNamespace(repo="one/project")), github),
            ("forgejo", SimpleNamespace(gh=self.source), native),
        ]
        with (
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.multi_source.ReviewState"),
        ):
            shown = display_survey(self.cfg, SimpleNamespace(repo="one/project"))
        self.assertEqual(shown.source_states["forgejo"], "stale (open-PR count unknown)")
        self.assertEqual((shown.n_mine_open, shown.roadmap_backpressure), (5, True))
        self.assertFalse(shown.open_count_complete)
        shown.rescope_roadmap()  # the roadmap view's dials recount: the stale rows stay out
        self.assertEqual((shown.n_mine_open, shown.open_count_complete), (5, False))
        self.assertIn("5+? (count unknown)", _roadmap_note(shown)[1])
        for value, complete, age in (
            (native, False, 200.0),
            (github, False, None),
            (Survey(worker_id="t"), True, None),
        ):
            out = survey_json(value)
            self.assertEqual((out["open_count_complete"], out["inventory_fallback_age"]), (complete, age))

    def test_a_github_only_dashboard_shows_the_account_total(self):
        from tauceti_worker.tui import dashboard_survey

        github = Survey(worker_id="test")
        github._automatic_open_count, github.max_open_prs = 589, 1024
        github.rescope_roadmap()
        with (
            patch.dict(os.environ, {"TAUCETI_WORKER_FORGES": "github"}),
            patch("tauceti_worker.tui.survey", return_value=github),
            patch("tauceti_worker.tui.ReviewState"),
            patch("tauceti_worker.umbrellas.display_umbrella", return_value=None),
            patch("tauceti_worker.account_pressure.project_forges", return_value=("github", "forgejo")),
            patch("tauceti_worker.account_pressure.forgejo_open", return_value=916),
        ):
            shown = dashboard_survey(self.cfg, SimpleNamespace(repo="one/project"))
        self.assertEqual((shown.n_mine_open, shown.roadmap_backpressure), (1505, True))

    def test_the_selected_area_is_counted_on_the_other_forge_despite_a_skip(self):
        from tauceti_worker.account_pressure import count_account

        native = Survey(worker_id="test", roadmap_only="Algebra", roadmap_skip=["Algebra", "PDE"])
        native.rescope_roadmap()
        with patch("tauceti_worker.account_pressure.github_open", return_value=1) as github:
            count_account(SimpleNamespace(cfg=None, gh=None), {"forgejo": native})
        self.assertEqual(github.call_args.args[1], ["PDE"])

    def test_an_anonymous_forgejo_listing_is_not_an_account_count(self):
        from tauceti_worker.account_pressure import forgejo_open

        listing = Survey(worker_id="test")
        listing.source_actor = None
        with (
            patch("tauceti_worker.worker_sources.native_source", return_value=self.source),
            patch("tauceti_worker.worker_sources.source_config", return_value=self.cfg),
            patch("tauceti_worker.source_survey.inventory_survey", return_value=listing),
        ):
            self.assertIsNone(forgejo_open(self.cfg, []))
            listing.source_actor, listing._automatic_open_count = self.actor, 12
            listing.rescope_roadmap()
            self.assertEqual(forgejo_open(self.cfg, []), 12)

    def test_the_github_count_reads_the_shared_author_counts_alone(self):
        from tauceti_worker.account_pressure import github_open
        from tauceti_worker.github_state import SurveyRows

        gh = SimpleNamespace(repo="one/project", open_prs=Mock(side_effect=AssertionError("full listing")))
        with (
            patch("tauceti_worker.github.me", return_value="science"),
            patch("tauceti_worker.github_state.enabled", return_value=True),
            patch(
                "tauceti_worker.github_state.read_survey", return_value=(True, SurveyRows([], {"science": 589}))
            ) as read,
        ):
            self.assertEqual(github_open(gh, ["B"]), 589)
        self.assertEqual(read.call_args.kwargs["numbers"], (2**31 - 1,))  # positive: the service accepts it
        with (
            patch("tauceti_worker.github.me", return_value="science"),
            patch("tauceti_worker.github_state.enabled", return_value=True),
            patch("tauceti_worker.github_state.read_survey", return_value=(False, None)),
        ):
            gh.open_prs = Mock(side_effect=OSError("down"))
            self.assertIsNone(github_open(gh, []))  # unknown, never zero

    def test_native_execution_failure_does_not_invalidate_github_authoring_inventory(self):
        import contextlib

        from tauceti_worker.config import SourceUnavailable
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import RoundOpts

        observations = self.observations([], [])
        observations[1][2].reviewable.actionable = [Candidate(2, "b" * 40)]
        for _, worker, _ in observations:
            worker.cfg = self.cfg
        options = RoundOpts(
            only=["review", "roadmap"], agent="auto", work_model="codex", sandbox_host=True, dry_run=True
        )
        with (
            patch.dict(os.environ, {"TAUCETI_NEW_PR_FORGE": "github"}),
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.multi_source.activate", return_value=contextlib.nullcontext()),
            patch(
                "tauceti_worker.work_units.run_round", side_effect=[SourceUnavailable("claim unavailable"), 0]
            ) as execute,
        ):
            self.assertEqual(run_round(None, options), 0)
        self.assertEqual(execute.call_args.args[1].only, ["roadmap"])
        self.assertIsNone(observations[1][2].dependency_wait)

    def test_multi_source_fleet_backpressure_falls_back_to_global_maintenance(self):
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import RoundOpts

        scoped, global_work = self.observations([], []), self.observations([], [])
        for _, _, result in scoped:
            result._round_scope = (False, True)
            result._automatic_open_count = result.max_open_prs
        global_work[0][2].reviewable.actionable = [Candidate(1, "a" * 40)]
        options = RoundOpts(
            only=["review", "roadmap"], agent="auto", work_model="codex", sandbox_host=True, dry_run=True
        )
        with (
            patch("tauceti_worker.multi_source.collect", side_effect=[scoped, global_work]) as collect,
            patch("tauceti_worker.work_units.run_round", return_value=0),
        ):
            self.assertEqual(run_round(None, options), 0)
        self.assertFalse(collect.call_args.kwargs["use_fleet_focus"])

    def test_native_branch_claim_outage_refunds_unlaunched_repair(self):
        from tauceti_worker.config import SourceUnavailable
        from tauceti_worker.work_units import _do_fixlike

        pr = PRInfo.from_json(
            {
                "number": 1,
                "headRefOid": "a" * 40,
                "headRefName": "proposal",
                "headRepositoryOwner": {"login": "worker"},
                "headRepository": {"name": "project"},
            }
        )
        counters = Counters(self.cfg)
        counters.write("fix-1", 1)
        worker = SimpleNamespace(claims=Mock(), counters=counters)
        worker.claims.begin_branch_work.side_effect = SourceUnavailable("claim unavailable")
        with self.assertRaises(SourceUnavailable):
            _do_fixlike(
                worker,
                SimpleNamespace(open_prs=[pr]),
                Candidate(1, "a" * 40),
                None,
                False,
                prompt_file="fix.md",
                label="fix",
                charged=("fix-1",),
            )
        self.assertEqual(counters.read("fix-1"), 0)

    def test_source_switch_combinations_and_loop_child_handoff(self):
        from tauceti_worker.cli import build_parser
        from tauceti_worker.worker_sources import selection_arguments

        for flags, expected in (
            ([], "github"),
            (["--github"], "github"),
            (["--forgejo"], "both"),
            (["--github", "--forgejo"], "both"),
            (["--no-github", "--forgejo"], "forgejo"),
            (["--forgejo", "--no-forgejo"], "github"),
        ):
            with (
                self.subTest(flags=flags),
                patch.dict(
                    os.environ, {"TAUCETI_WORKER_FORGES": "both", "TAUCETI_NEW_PR_FORGE": "forgejo"}, clear=True
                ),
            ):
                configure(build_parser().parse_args(["work", *flags]))
                self.assertEqual(os.environ["TAUCETI_WORKER_FORGES"], expected)
                self.assertEqual(os.environ["TAUCETI_NEW_PR_FORGE"], "github")
                child = build_parser().parse_args(["_round", *selection_arguments()])
                configure(child)
                self.assertEqual(os.environ["TAUCETI_WORKER_FORGES"], expected)

    def test_source_switches_work_before_or_after_subcommand(self):
        from tauceti_worker.cli import build_parser

        for argv in (["--forgejo", "work"], ["work", "--forgejo"], ["--forgejo", "status"], ["--forgejo"]):
            with self.subTest(argv=argv), patch.dict(os.environ, {}, clear=True):
                configure(build_parser().parse_args(argv))
                self.assertEqual(os.environ["TAUCETI_WORKER_FORGES"], "both")

    def test_empty_source_selection_and_ambiguous_target_are_explicit_errors(self):
        from tauceti_worker.cli import build_parser

        for argv in (["--no-github"], ["--no-github", "--no-forgejo"], ["--forgejo", "--pr", "2"]):
            with self.subTest(argv=argv), patch.dict(os.environ, {}, clear=True), self.assertRaises(Die):
                configure(build_parser().parse_args(["work", *argv]))

    def test_explicit_native_destination_survives_loop_handoff(self):
        from tauceti_worker.cli import build_parser
        from tauceti_worker.worker_sources import selection_arguments

        with patch.dict(os.environ, {}, clear=True):
            configure(build_parser().parse_args(["work", "--forgejo", "--new-pr-forge", "forgejo"]))
            child = build_parser().parse_args(["_round", *selection_arguments()])
            configure(child)
            self.assertEqual(os.environ["TAUCETI_WORKER_FORGES"], "both")
            self.assertEqual(os.environ["TAUCETI_NEW_PR_FORGE"], "forgejo")

    def test_driver_forwards_source_flags_into_the_actual_round_command(self):
        from tauceti_worker.cli import build_parser
        from tauceti_worker.loop import cmd_loop

        for flags, expected in (([], "github"), (["--forgejo"], "both"), (["--no-github", "--forgejo"], "forgejo")):
            with self.subTest(flags=flags), patch.dict(os.environ, {}, clear=True):
                args = build_parser().parse_args(["work", "--loop", *flags])
                configure(args)
                with (
                    patch("tauceti_worker.loop.run_round_subprocess", side_effect=KeyboardInterrupt) as launch,
                    patch("tauceti_worker.loop.github_budget", return_value={}),
                    patch("tauceti_worker.loop.fleet_admission_reason", return_value=None),
                ):
                    cmd_loop(args, self.cfg, only=["review"], agent="deepseek")
                child = build_parser().parse_args(["_round", *launch.call_args.args[0]])
                configure(child)
                self.assertEqual(os.environ["TAUCETI_WORKER_FORGES"], expected)

    def test_dual_source_idle_preserves_actionable_github_discovery_error(self):
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import RoundOpts

        observations = self.observations([], [])
        observations[0][2].dependency_wait = {"dependency": "github-state", "reason": "auth", "actionable": True}
        observations[0][2].errors = ["shared state credential rejected"]
        options = RoundOpts(only=["review"], agent="auto", work_model="codex", sandbox_host=True, dry_run=True)
        with (
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            self.assertRaisesRegex(Die, "operator action"),
        ):
            run_round(None, options)

    def test_dual_source_idle_preserves_github_wait_deadline(self):
        from tauceti_worker.config import GitHubUnavailable, SharedStateUnavailable
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import RoundOpts

        observations = self.observations([], [])
        options = RoundOpts(only=["review"], agent="auto", work_model="codex", sandbox_host=True, dry_run=True)
        observations[0][2].dependency_wait = {"dependency": "github-state", "reason": "transport", "retry_at": 1234}
        with (
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            self.assertRaises(SharedStateUnavailable) as caught,
        ):
            run_round(None, options)
        self.assertEqual(caught.exception.retry_at, 1234)
        observations[0][2].dependency_wait = None
        observations[0][2].reviewable.actionable = [Candidate(1, "a" * 40)]
        wait = GitHubUnavailable("rate limited", retry_at=2345)
        with (
            patch("tauceti_worker.multi_source.collect", return_value=observations),
            patch("tauceti_worker.work_units.run_round", side_effect=wait),
            self.assertRaises(GitHubUnavailable) as caught,
        ):
            run_round(None, options)
        self.assertIs(caught.exception, wait)

    def test_contest_limit_is_not_reported_as_a_review_error(self):
        from tauceti_worker.constants import MAX_REVIEW_CONTESTS

        cfg = source_config(self.cfg, self.source)
        Counters(cfg).write("review-contest-1", MAX_REVIEW_CONTESTS)
        self.source.open_prs.return_value = [self.row()]
        rs = Mock()
        rs.gh_meta.return_value = Meta({"head_sha": "a" * 40, "states": {"style": "blocking_request"}}, "fresh")
        rs.ledger_blocking.return_value = True
        rs.ledger_clean_head.return_value = "a" * 40
        rs.newest_contest_reply.return_value = {"id": 5, "rubric": "style"}
        result = worker_survey(
            cfg,
            self.source,
            rs,
            Counters(cfg),
            roadmap="any",
            skip=[],
            deep=True,
            stages=["review"],
            numbers=(),
            count_all_roadmaps=True,
        )
        self.assertEqual([candidate.pr for candidate in result.reviewable.suppressed], [1])
        self.assertEqual(result.review_capped, [])

    def test_shared_preparation_failure_does_not_consume_inference_error_allowance(self):
        from tauceti_worker.config import NoProgress
        from tauceti_worker.source_execution import review

        counters = Counters(self.cfg)
        worker = SimpleNamespace(cfg=self.cfg, gh=self.source, counters=counters, rs=Mock())
        worker.rs.review_rounds.return_value = 0
        with (
            patch("tauceti_worker.review_runtime.resolve", return_value=SimpleNamespace(command=lambda: ["engine"])),
            patch("tauceti_worker.work_units.run_to_logfile", return_value=83),
        ):
            with self.assertRaises(NoProgress):
                review(worker, None, Candidate(1, "a" * 40), SimpleNamespace(work_model="codex"), False)
        self.assertEqual(counters.read("review-err-1"), 0)

    def test_shared_workspace_retains_paid_publication_after_interruption(self):
        from tauceti_worker.retention import collect_review_scratch, fresh_report, review_workspace

        with review_workspace(self.cfg) as work:
            receipt = work / "publication.json"
            receipt.write_text(json.dumps(dict(state="prepared", threads=[dict(body="paid finding")])))
        collect_review_scratch(self.cfg, fresh_report())
        self.assertTrue(work.is_dir())
        self.assertEqual(json.loads(receipt.read_text())["threads"][0]["body"], "paid finding")
        receipt.write_text(json.dumps(dict(state="published")))
        with patch("tauceti_worker.live_use.process_references", return_value=[]):
            collect_review_scratch(self.cfg, fresh_report())
        self.assertFalse(work.exists())

    def test_orphan_cleanup_requires_stopped_owner_and_no_live_users(self):
        from tauceti_worker.source_publication import pending

        work = self.cfg.state / "review-work/orphan"
        work.mkdir(parents=True)
        (work / "code").mkdir()
        (work / "review-context.json").write_text(
            json.dumps({"source": self.identity.record(), "store": str(self.cfg.store), "pr": 1, "process": {"pid": 7}})
        )
        with patch("tauceti_worker.live_use.owner_stopped", return_value=False):
            self.assertFalse(pending(self.source, self.cfg))
            self.assertTrue(work.exists())
        with (
            patch("tauceti_worker.live_use.owner_stopped", return_value=True),
            patch("tauceti_worker.live_use.live_users", return_value=["active reviewer"]),
        ):
            self.assertFalse(pending(self.source, self.cfg))
            self.assertTrue(work.exists())
        with (
            patch("tauceti_worker.live_use.owner_stopped", return_value=True),
            patch("tauceti_worker.live_use.live_users", return_value=[]),
        ):
            self.assertFalse(pending(self.source, self.cfg))
            self.assertFalse(work.exists())

    def test_native_review_uses_common_coordinator(self):
        from tauceti_worker.source_execution import review

        worker = SimpleNamespace(cfg=self.cfg, gh=self.source, counters=Mock(), rs=Mock())
        worker.rs.review_rounds.return_value = 0
        with patch("tauceti_worker.work_units.do_review", return_value=0) as common:
            self.assertEqual(
                review(worker, None, Candidate(1, "a" * 40), SimpleNamespace(work_model="codex"), False), 0
            )
        self.assertIs(common.call_args.args[0], worker)

    def test_compact_github_survey_recovers_exact_head_target_markers_from_cached_inventory(self):
        from tauceti_worker.multi_source import enrich_targets

        github = PRInfo.from_json({"number": 1, "headRefOid": "a" * 40})
        body = '<!--tauceti-target:v1 {"focus":"Algebra","id":"one-target"}-->\nOrigin-PR: https://git.example.org/one/project/pulls/2'
        observations = self.observations(
            [github], [PRInfo.from_json({"number": 2, "headRefOid": "b" * 40, "body": body})]
        )
        with patch(
            "tauceti_worker.github_state.read",
            return_value=(True, [{"number": 1, "headRefOid": "a" * 40, "body": body}]),
        ) as read:
            enrich_targets(observations[0][1], observations[0][2])
        self.assertTrue(observations[0][2].target_inventory_available)
        self.assertEqual(observations[0][2].open_prs[0].origin_pr, "https://git.example.org/one/project/pulls/2")
        deduplicate(observations)
        self.assertEqual([len(item[2].reviewable.actionable) for item in observations], [0, 1])
        read.assert_called_once_with("one/project", "open_prs", _optional=True)

    def test_marker_inventory_cannot_apply_a_body_from_another_head(self):
        from tauceti_worker.multi_source import enrich_targets

        observations = self.observations([PRInfo.from_json({"number": 1, "headRefOid": "a" * 40})], [])
        with patch(
            "tauceti_worker.github_state.read",
            return_value=(
                True,
                [
                    {
                        "number": 1,
                        "headRefOid": "b" * 40,
                        "body": "Origin-PR: https://git.example.org/one/project/pulls/2",
                    }
                ],
            ),
        ):
            enrich_targets(observations[0][1], observations[0][2])
        self.assertFalse(observations[0][2].target_inventory_available)
        self.assertFalse(observations[0][2].open_prs[0].origin_pr)

    def test_a_body_listed_at_another_head_holds_its_targets_for_authoring(self):
        # The survey and the cached inventory are two snapshots; a push between them must not stop
        # every round's authoring, but the lagging PR's listed targets stay held.
        from tauceti_worker.multi_source import enrich_targets

        body = '<!--tauceti-target:v1 {"focus":"Algebra","id":"one-target"}-->\nOrigin-PR: https://git.example.org/one/project/pulls/2'
        observations = self.observations(
            [
                PRInfo.from_json({"number": 1, "headRefOid": "a" * 40}),
                PRInfo.from_json({"number": 3, "headRefOid": "c" * 40}),
            ],
            [],
        )
        with patch(
            "tauceti_worker.github_state.read",
            return_value=(
                True,
                [
                    {"number": 1, "headRefOid": "b" * 40, "body": body},
                    {"number": 3, "headRefOid": "c" * 40, "body": ""},
                    {"number": 5, "headRefOid": "e" * 40, "body": body.replace("one-target", "opened-since")},
                ],
            ),
        ):
            enrich_targets(observations[0][1], observations[0][2])
        github = observations[0][2]
        self.assertFalse(github.target_inventory_available, "exact-head coverage is still incomplete")
        self.assertTrue(github.target_authoring_available)
        # A PR opened after the survey's snapshot holds its targets too.
        self.assertEqual(
            github.lagging_targets,
            [(1, "b" * 40, ('["Algebra","one-target"]',)), (5, "e" * 40, ('["Algebra","opened-since"]',))],
        )
        self.assertEqual(github.errors, [])
        self.assertIn("#1 at another head", github.target_inventory_note)
        # Dedup still needs the exact head: the other head's body names neither targets nor origin.
        self.assertEqual(github.open_prs[0].work_targets, ())
        self.assertFalse(github.open_prs[0].origin_pr)

    def test_a_pr_missing_from_the_marker_inventory_still_stops_authoring(self):
        from tauceti_worker.multi_source import enrich_targets

        observations = self.observations(
            [
                PRInfo.from_json({"number": 1, "headRefOid": "a" * 40}),
                PRInfo.from_json({"number": 4, "headRefOid": "d" * 40}),
            ],
            [],
        )
        with patch(
            "tauceti_worker.github_state.read",
            return_value=(True, [{"number": 1, "headRefOid": "b" * 40, "body": ""}]),
        ):
            enrich_targets(observations[0][1], observations[0][2])
        github = observations[0][2]
        self.assertFalse(github.target_authoring_available)
        self.assertEqual(github.lagging_targets, [])
        self.assertEqual(
            github.errors,
            [
                "GitHub target-marker inventory lacks the current markers of #4; new authoring waits for complete target coverage"
            ],
        )
        # A listed body whose markers name fewer areas than the survey saw at the current head, or a
        # row without a head, is no account of the PR's targets.
        moved = '<!--tauceti-target:v1 {"focus":"Algebra","id":"one-target"}-->'
        for row in (
            {"number": 1, "headRefOid": "b" * 40, "body": moved},
            {"number": 1, "body": moved},
        ):
            observations = self.observations(
                [PRInfo.from_json({"number": 1, "headRefOid": "a" * 40, "target_focuses": ["Algebra", "Geometry"]})],
                [],
            )
            if "headRefOid" not in row:
                observations[0][2].open_prs[0] = PRInfo.from_json({"number": 1, "headRefOid": "a" * 40})
            with patch("tauceti_worker.github_state.read", return_value=(True, [row])):
                enrich_targets(observations[0][1], observations[0][2])
            self.assertFalse(observations[0][2].target_authoring_available, row)
        observations = self.observations(
            [PRInfo.from_json({"number": 1, "headRefOid": "a" * 40, "target_focuses": ["Algebra"]})], []
        )
        with patch(
            "tauceti_worker.github_state.read",
            return_value=(True, [{"number": 1, "headRefOid": "b" * 40, "body": moved}]),
        ):
            enrich_targets(observations[0][1], observations[0][2])
        self.assertTrue(observations[0][2].target_authoring_available)
        observations = self.observations([PRInfo.from_json({"number": 1, "headRefOid": "a" * 40})], [])
        with patch("tauceti_worker.github_state.read", return_value=(False, None)):
            enrich_targets(observations[0][1], observations[0][2])
        self.assertFalse(observations[0][2].target_authoring_available)
        self.assertIn("inventory unavailable", observations[0][2].errors[0])

    def test_authoring_proceeds_past_a_lagging_head_and_avoids_its_targets(self):
        from tauceti_worker.config import ClaimCollision
        from tauceti_worker.multi_source import run_round
        from tauceti_worker.work_units import NoEligibleWork, RoundOpts

        target = '["Algebra","one-target"]'
        worker = SimpleNamespace(cfg=self.cfg, gh=self.source)
        options = RoundOpts(only=["roadmap"], agent="auto", work_model="auto", sandbox_host=True, dry_run=False)
        for authoring in (True, False):
            github = Survey("test")
            github.open_prs = [PRInfo.from_json({"number": 1, "headRefOid": "a" * 40})]
            github.target_inventory_available = False
            github.target_authoring_available = authoring
            github.lagging_targets = [(1, "a" * 40, (target,))] if authoring else []
            observations = [
                ("github", SimpleNamespace(cfg=self.cfg, gh=SimpleNamespace(repo="one/project")), github),
                ("forgejo", worker, Survey("test")),
            ]
            with (
                patch.dict(os.environ, {"TAUCETI_NEW_PR_FORGE": "forgejo"}),
                patch("tauceti_worker.multi_source.collect", return_value=observations),
                patch("tauceti_worker.account_pressure.count_account", return_value={"github": 0, "forgejo": 0}),
                patch("tauceti_worker.multi_source.activate", return_value=contextlib.nullcontext()),
                patch("tauceti_worker.work_units.run_round", return_value=0) as execute,
            ):
                if authoring:
                    self.assertEqual(run_round(None, options, use_fleet_focus=False), 0)
                    self.assertEqual(execute.call_args.args[1].only, ["roadmap"])
                    self.assertEqual(
                        worker.cross_source_targets,
                        [{"source": "github", "pr": 1, "head": "a" * 40, "targets": (target,)}],
                    )
                else:
                    with self.assertRaises((ClaimCollision, NoEligibleWork)):
                        run_round(None, options, use_fleet_focus=False)
                    execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
