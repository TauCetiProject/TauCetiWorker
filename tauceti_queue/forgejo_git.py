"""Ordinary Forgejo Git transport for the source side of the queue.

The clone is a trusted controller object store, never a candidate checkout. API
identity checks detect changed repository bindings; repository rename/deletion is
an operator operation and must not overlap publication. Promotion uses Git's
explicit expected-old lease after local ancestry validation. This component does
not decide review authority or CI success.
"""

from __future__ import annotations

import base64
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from tauceti_tools.ci_candidate import RepositoryIdentity
from tauceti_tools.forge import AmbiguousWrite, ForgeError, Incomplete, RepositoryRef

from .ci_requests import FrozenRequest
from .ports import FastForwardResult
from .task_identity import native_retained_ref

SHA = re.compile(r"[0-9a-f]{40}")
# Refs per retention push. Forgejo runs its hooks for each new ref inside the request, at about
# 2 to 4 s per ref when slow, so one push of a 100-member candidate's refs outlived the front
# proxy (HTTP 504) and was never applied. Each group is atomic; a retry pushes only what is absent.
# Candidates frozen since decision 391 retain only two refs (candidate and member manifest); the
# groups still serve requests frozen with one ref per member and the queue's other retained refs.
RETAIN_PUSH_REFS = 10
# Candidate retention (`retain_candidate`) pushes past a group whose outcome is unknown. The front proxy
# cuts a request at 60 s, and on 10 Dec 2026 (Forgejo load about 34 on 8 cores) a ten-ref push took 18 to
# over 60 s; the cut pushes were applied anyway. Stopping at the first cut pushed one or two groups per
# dispatch attempt, so a 76-ref candidate took five failed dispatches and 51 minutes. Stopping after two
# consecutive cuts still left 40 to 50 PR candidates (5 or 6 groups) needing three dispatch tries and 16 to 25
# minutes on 15 Dec 2026, because two cuts in a row are the normal case while the proxy cuts most
# pushes. So no count of unknown outcomes stops the continuation: it stops at a definitive refusal, a
# connection that never opened, or once `RETAIN_CONTINUE_SECONDS` have passed since the first failure, which bounds a try against a Forgejo
# that is truly down whatever the number of groups (a push cut at 60 s fits ten groups in the budget);
# the dispatch retry pushes whatever is still absent.
RETAIN_CONTINUE_SECONDS = 600
# Candidate retention reads the complete target set up to this many times after the pushes, within the
# same budget. The ref listing took 25 to over 60 s that day; one cut listing must not discard a
# retention whose pushes all succeeded.
RETAIN_OBSERVATIONS = 2
# The kind of failure behind a push whose outcome is unknown, read from Git's stderr. Only these
# fixed labels reach the journal, never Git's own text, which can quote the repository URL.
PUSH_CAUSES = (
    (re.compile(rb"HTTP (\d{3})"), None),
    (re.compile(rb"The requested URL returned error: (\d{3})"), None),
    (re.compile(rb"Authentication failed", re.I), "HTTP 401"),
    (re.compile(rb"timed? ?out", re.I), "timeout"),
    (re.compile(rb"early EOF|unexpected disconnect|the remote end hung up", re.I), "disconnect"),
    (re.compile(rb"Could not resolve host|Connection refused|Failed to connect", re.I), "connect failed"),
)
HTTP_REFUSALS = frozenset({"HTTP 401", "HTTP 403"})


def push_cause(result):
    """A short fixed label for why a push did not report acceptance: "HTTP 504", "timeout",
    "disconnect", "connect failed", or "git exit N"."""
    stderr = result.stderr or b""
    for pattern, label in PUSH_CAUSES:
        if match := pattern.search(stderr):
            return label or "HTTP " + match.group(1).decode("ascii")
    return f"git exit {result.returncode}"


class ForgejoGitSource:
    """Git operations composed into the native source adapter, without CI credentials."""

    def __init__(self, identity, client, clone, *, token, timeout=120):
        if not isinstance(identity, RepositoryIdentity) or identity.repository.forge.kind != "forgejo":
            raise ValueError("Forgejo Git requires a qualified native repository")
        if client.forge != identity.repository.forge:
            raise ValueError("Git/API credential origins differ")
        if not isinstance(token, str) or not 0 < len(token) <= 4096 or not all(33 <= ord(c) <= 126 for c in token):
            raise ValueError("an explicit source Git bearer is required")
        if type(timeout) not in (int, float) or not 0 < timeout <= 600:
            raise ValueError("Git timeout must be bounded")
        self.repository_identity, self.client = identity, client
        self.repository = identity.repository
        self.clone = str(Path(clone).resolve(strict=True))
        self.timeout, self._token = timeout, token
        self._lock = threading.RLock()
        executable = shutil.which("git")
        if not executable:
            raise OSError("Git is unavailable")
        self.command = [
            executable,
            "--no-replace-objects",
            "-C",
            self.clone,
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "credential.helper=",
            "-c",
            "http.followRedirects=false",
            "-c",
            "http.sslVerify=true",
            "-c",
            "fetch.fsckObjects=true",
            "-c",
            "protocol.allow=never",
            "-c",
            f"protocol.{self.repository.forge.url.split(':', 1)[0]}.allow=always",
        ]

    def _environment(self, urls=()):
        env = {
            key: value
            for key, value in os.environ.items()
            if key in {"PATH", "HOME", "SSL_CERT_FILE", "GIT_SSL_CAINFO"}
        }
        auth = base64.b64encode(f"x-access-token:{self._token}".encode("ascii")).decode("ascii")
        env.update(
            LC_ALL="C",
            GIT_TERMINAL_PROMPT="0",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL="/dev/null",
            GIT_NO_LAZY_FETCH="1",
            GIT_CONFIG_KEY_0="http.extraHeader",
            GIT_CONFIG_VALUE_0="",
        )
        # The bearer is sent only to these repository URLs on its own forge, once per URL: Git sends
        # every matching extraHeader, and a duplicate Authorization header can be refused.
        urls = tuple(dict.fromkeys((self.repository.clone_url, *urls)))
        for index, url in enumerate(urls, 1):
            env[f"GIT_CONFIG_KEY_{index}"] = f"http.{url}.extraHeader"
            env[f"GIT_CONFIG_VALUE_{index}"] = f"Authorization: Basic {auth}"
        env["GIT_CONFIG_COUNT"] = str(len(urls) + 1)
        return env

    def _git(self, *args, write=False, check=True, urls=(), timeout=None):
        effective_timeout = self.timeout if timeout is None else min(self.timeout, timeout)
        if effective_timeout <= 0:
            error = AmbiguousWrite if write else ForgeError
            raise error(
                "source Git transport failed; reconcile before retrying publication"
                if write
                else "source Git operation failed"
            )
        process = None

        def stop():
            if process is not None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.communicate()

        try:
            process = subprocess.Popen(
                [*self.command, *args],
                env=self._environment(urls),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            stdout, stderr = process.communicate(timeout=effective_timeout)
            result = subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
        except (OSError, subprocess.TimeoutExpired):
            stop()
            error = AmbiguousWrite if write else ForgeError
            raise error(
                "source Git transport failed; reconcile before retrying publication"
                if write
                else "source Git operation failed"
            ) from None
        except BaseException:
            stop()
            raise
        if check and result.returncode:
            error = AmbiguousWrite if write else ForgeError
            raise error(
                "source Git publication was refused or its outcome is uncertain"
                if write
                else "source Git operation failed"
            )
        return result

    def _bound(self, repo):
        if repo not in (self.repository.name, self.repository.key):
            raise ValueError("source Git repository differs from its trusted binding")
        row = self.client.repository(self.repository)
        if (
            not isinstance(row, dict)
            or type(row.get("id")) is not int
            or row["id"] != self.repository_identity.native_id
            or not isinstance(row.get("full_name"), str)
            or row["full_name"].casefold() != self.repository.name.casefold()
        ):
            raise Incomplete("native Git repository identity changed")

    @staticmethod
    def _sha(value):
        if not isinstance(value, str) or SHA.fullmatch(value) is None or value == "0" * 40:
            raise ValueError("source Git requires a nonzero immutable commit")
        return value

    def _ref(self, value):
        if (
            not isinstance(value, str)
            or not value.startswith("refs/")
            or self._git("check-ref-format", value, check=False).returncode
        ):
            raise ValueError("source Git requires a complete ref name")
        return value

    def _commit(self, value):
        self._sha(value)
        if self._git("cat-file", "-t", value).stdout != b"commit\n":
            raise ValueError("source Git object is not a commit")

    @staticmethod
    def _remote_ref(ref):
        # The queue keeps its existing local refs. On Forgejo, expose retention
        # as ordinary protected branches; custom refs have no protection rules.
        if ref.startswith("refs/tauceti-queue/"):
            return native_retained_ref(ref)
        return ref

    def ref_sha(self, repo, ref):
        ref = self._ref(ref if ref.startswith("refs/") else "refs/" + ref)
        return self._remote_refs(repo, [ref])[ref]

    def _remote_refs(self, repo, refs, *, timeout=None):
        """Observe the remote tips of exact refs with one `git ls-remote`, `None` for an absent ref.

        On 11 Dec 2026 the Forgejo refs API took 22 to 59 s (typically about 35 s) to list
        TauCeti's refs, and `git ls-remote` 15 to 31 s whatever the number of refs (40.7k refs, about
        13,200 of them `tauceti-ci/` branches). Both scale with the repository, not the request, so
        one read serves every ref. `--heads` asks the server for `refs/heads/` only when every
        target is a branch (CI and retained refs always are); the patterns are matched by Git on the
        client against the tail of each name, so only exact names are kept. The read runs with the
        Git transport timeout and the source bearer, and outside the source lock: it touches only
        the remote, and a fetch made under the controller lock must not wait behind it."""
        refs = tuple(self._ref(ref if ref.startswith("refs/") else "refs/" + ref) for ref in refs)
        remote = {self._remote_ref(ref): ref for ref in refs}
        if not refs or len(refs) > 4096 or len(remote) != len(refs):
            raise ValueError("source ref lookup needs bounded distinct refs")
        heads = ["--heads"] if all(ref.startswith("refs/heads/") for ref in remote) else []
        self._bound(repo)
        listing = self._git("ls-remote", *heads, self.repository.clone_url, *remote, timeout=timeout).stdout
        found = dict.fromkeys(refs)
        for line in listing.splitlines():
            try:
                sha, ref = line.decode("utf-8").split("\t")
            except (UnicodeError, ValueError):
                raise Incomplete("source ref listing is malformed") from None
            if ref not in remote:
                continue
            logical = remote[ref]
            if found[logical] is not None:
                raise Incomplete("source ref listing is ambiguous")
            found[logical] = self._sha(sha)
        self._bound(repo)
        return found

    def fetch_refs(self, repo, refspecs):
        refspecs = tuple(refspecs)
        if not refspecs or len(refspecs) > 4096:
            raise ValueError("source fetch needs bounded explicit refspecs")
        for spec in refspecs:
            if not isinstance(spec, str):
                raise ValueError("invalid source refspec")
            if SHA.fullmatch(spec):
                self._sha(spec)
            else:
                parts = spec.removeprefix("+").split(":")
                if len(parts) != 2:
                    raise ValueError("source fetch requires explicit refs or commit IDs")
                for ref in parts:
                    self._ref(ref)
        remote_specs = []
        for spec in refspecs:
            if SHA.fullmatch(spec):
                remote_specs.append(spec)
            else:
                source, destination = spec.removeprefix("+").split(":")
                remote_specs.append(
                    ("+" if spec.startswith("+") else "") + self._remote_ref(source) + ":" + destination
                )
        with self._lock:
            self._bound(repo)
            self._git("fetch", "--no-tags", "--no-recurse-submodules", self.repository.clone_url, *remote_specs)
            self._bound(repo)

    def fetch_branch(self, repo, head_repository, branch, destination):
        """Fetch one branch of another repository on this forge (a fork PR's head repository)."""
        if not isinstance(head_repository, RepositoryRef) or head_repository.forge != self.repository.forge:
            raise ValueError("a head repository must belong to the source forge")
        if not isinstance(branch, str) or not branch or branch.startswith("-"):
            raise ValueError("invalid head branch")
        source, destination = self._ref("refs/heads/" + branch), self._ref(destination)
        if not destination.startswith(("refs/tauceti-queue/", "refs/mergeability/")):
            raise ValueError("a head branch is fetched only into the queue's or mergeability probe's own refs")
        url = head_repository.clone_url
        with self._lock:
            self._bound(repo)
            self._git("fetch", "--no-tags", "--no-recurse-submodules", url, f"+{source}:{destination}", urls=(url,))
            self._bound(repo)

    def update_ref(self, repo, ref, sha):
        self.update_refs(repo, [(ref, sha)])

    def mergeability(self, repo, head, base):
        """Prove textual mergeability of two exact commits, without updating refs."""
        head, base = self._sha(head), self._sha(base)
        with self._lock:
            self._bound(repo)
            result = self._git("merge-tree", "--write-tree", head, base, check=False)
            if result.returncode not in (0, 1):
                raise Incomplete("source mergeability could not be established")
            # A conflict produces a tree too. An exit code without the expected
            # merge-tree result is not evidence of a content conflict.
            try:
                self._sha(result.stdout.splitlines()[0].decode("ascii"))
            except (UnicodeError, IndexError, ValueError):
                raise Incomplete("source mergeability result is malformed") from None
            self._bound(repo)
            return "MERGEABLE" if result.returncode == 0 else "CONFLICTING"

    def local_ref_sha(self, ref):
        """Read a fetched commit ref in this private store, without a network read."""
        ref = self._ref(ref)
        return self._sha(self._git("rev-parse", "--verify", ref + "^{commit}").stdout.decode("ascii").strip())

    def _push_group(self, group, *, deadline=None):
        """Push one atomic group of absent-leased refs. Returns the outcome, "accepted", "rejected"
        when the porcelain output or HTTP 401/403 diagnostics report a definitive refusal of the group,
        or "unknown" (a transport error, an HTTP 5xx such as the proxy's 504, a timeout or an early
        disconnect), and a short fixed label for a failure's cause (`push_cause`), None on acceptance."""
        timeout = None
        if deadline is not None:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                return "unknown", "timeout"
            if not self._lock.acquire(timeout=timeout):
                return "unknown", "timeout"
        else:
            self._lock.acquire()
        try:
            if deadline is not None:
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    return "unknown", "timeout"
            result = self._git(
                "push",
                "--atomic",
                "--porcelain",
                *(f"--force-with-lease={ref}:" for ref, _ in group),
                self.repository.clone_url,
                *(f"{sha}:{ref}" for ref, sha in group),
                write=True,
                check=False,
                timeout=timeout,
            )
        except AmbiguousWrite:
            return "unknown", "transport failure or timeout"
        finally:
            self._lock.release()
        if result.returncode == 0:
            return "accepted", None
        refs = {ref.encode("utf-8") for ref, _ in group}
        for line in result.stdout.splitlines():
            fields = line.split(b"\t")
            if (
                len(fields) == 3
                and fields[0] == b"!"
                and fields[1].split(b":", 1)[-1] in refs
                and fields[2].startswith((b"[rejected]", b"[remote rejected]"))
            ):
                return "rejected", "rejected"
        cause = push_cause(result)
        if cause in HTTP_REFUSALS:
            return "rejected", cause
        return "unknown", cause

    def update_refs(self, repo, updates, *, continue_past_unknown=False):
        """Create immutable retained refs in atomic groups of `RETAIN_PUSH_REFS`; an existing
        different tip is refused. A failed group leaves earlier groups in place, and a retry
        pushes only the refs still absent. A definitive refusal or a failed connection always
        stops the pushes; with `continue_past_unknown` (candidate retention) a group whose outcome
        is unknown does not, within `RETAIN_CONTINUE_SECONDS` of the first failure. Success always
        requires the complete expected ref-to-commit map."""
        updates = tuple(updates)
        if not updates or len(updates) > 4096:
            raise ValueError("source retention needs bounded updates")
        normalized = []
        for ref, sha in updates:
            ref = self._ref(ref if ref.startswith("refs/") else "refs/" + ref)
            if not ref.startswith(("refs/tauceti-queue/", "refs/heads/tauceti-ci/")):
                raise ValueError("source retention cannot update ordinary branches")
            self._commit(sha)
            normalized.append((self._remote_ref(ref), sha))
        if len({ref for ref, _ in normalized}) != len(normalized):
            raise ValueError("duplicate retained ref")
        # Observed outside the source lock (see `_remote_refs`); each push below takes it, and the
        # absent-ref leases refuse a ref created between this read and its push.
        pending = []
        observed = self._remote_refs(repo, [ref for ref, _ in normalized])
        for ref, sha in normalized:
            current = observed[ref]
            if current not in (None, sha):
                raise ForgeError("retained source ref already names another commit")
            if current is None:
                pending.append((ref, sha))
        if not pending:
            return  # every ref already names its expected commit; nothing to push or re-read
        failed, deadline = False, None
        causes = []

        def remaining():
            return None if deadline is None else deadline - time.monotonic()

        for start in range(0, len(pending), RETAIN_PUSH_REFS):
            # The source lock is held per push, not across the groups, so admission fetches and
            # other source reads are not held up for the whole retention. The refs are unique to
            # their request and leased as absent, so pushing past a group whose outcome is unknown
            # is what a retry would do; the final observation settles the full set either way.
            if deadline is not None:
                if not continue_past_unknown:
                    break
                rem = remaining()
                if rem <= 0:
                    break
            outcome, cause = self._push_group(
                pending[start : start + RETAIN_PUSH_REFS],
                deadline=deadline if continue_past_unknown else None,
            )
            if cause:
                causes.append(cause)
            if outcome == "accepted":
                continue
            failed = True
            if deadline is None:
                deadline = time.monotonic() + RETAIN_CONTINUE_SECONDS
            # A refusal is definitive, and a connection that never opened sent nothing, so later
            # groups would meet the same unreachable server.
            if outcome == "rejected" or cause == "connect failed":
                break
        # A lost acknowledgement or another controller creating identical refs is settled
        # only by observing the exact complete target set.
        for _read in range(RETAIN_OBSERVATIONS if continue_past_unknown else 1):
            read_timeout = None
            if continue_past_unknown and deadline is not None:
                read_timeout = remaining()
                if read_timeout <= 0:
                    break
            try:
                kwargs = {"timeout": read_timeout} if read_timeout is not None else {}
                if self._remote_refs(repo, [ref for ref, _ in normalized], **kwargs) == dict(normalized):
                    return
                break  # a complete listing that differs is an answer, not a failed read
            except (ForgeError, ValueError):
                if deadline is None:
                    deadline = time.monotonic() + RETAIN_CONTINUE_SECONDS
        if failed:
            causes = ", ".join(dict.fromkeys(causes))
            raise AmbiguousWrite(
                "source Git publication was refused or its outcome is uncertain" + (f" ({causes})" if causes else "")
            )
        raise AmbiguousWrite("retained source refs could not be reconciled to their expected commits")

    def retain_candidate(self, frozen):
        if (
            not isinstance(frozen, FrozenRequest)
            or frozen.policy.source != self.repository_identity
            or frozen.request.source != self.repository_identity
        ):
            raise ValueError("retained candidate belongs to another source")
        request = frozen.request
        with self._lock:
            for sha in (request.head, request.base, *request.accepted_heads):
                self._commit(sha)
            tree = self._git("rev-parse", request.head + "^{tree}").stdout.decode("ascii").strip()
            if (
                tree != request.tree
                or self._git("merge-base", "--is-ancestor", request.base, request.head, check=False).returncode
            ):
                raise ValueError("candidate tree or base differs from frozen request")
        self.update_refs(self.repository.name, frozen.retained_refs(), continue_past_unknown=True)

    def fast_forward(self, repo, branch, expected_parent, tip):
        """Publish one descendant using an explicit lease, preserving server protection hooks."""
        ref = self._ref("refs/heads/" + branch)
        if branch.startswith("tauceti-ci/"):
            raise ValueError("candidate refs are not promotion branches")
        with self._lock:
            self._commit(expected_parent)
            self._commit(tip)
            ancestry = self._git("merge-base", "--is-ancestor", expected_parent, tip, check=False)
            if ancestry.returncode == 1:
                return FastForwardResult(False, None, "candidate is not a descendant of the expected parent")
            if ancestry.returncode:
                raise ForgeError("source ancestry could not be verified")
            current = self.ref_sha(repo, ref)
            if current == tip:
                return FastForwardResult(True, expected_parent)
            if current != expected_parent:
                return FastForwardResult(False, current, "parent changed before the push")
            result = self._git(
                "push",
                "--porcelain",
                f"--force-with-lease={ref}:{expected_parent}",
                self.repository.clone_url,
                f"{tip}:{ref}",
                write=True,
                check=False,
            )
            explicit_refusal = False
            for line in result.stdout.splitlines():
                fields = line.split(b"\t")
                if len(fields) != 3 or fields[1].split(b":", 1)[-1] != ref.encode("utf-8"):
                    continue
                if fields[0] in (b"*", b" ", b"=") and result.returncode == 0:
                    # The server acknowledged the exact leased update. Another
                    # writer may advance the branch before a later observation.
                    return FastForwardResult(True, expected_parent)
                explicit_refusal |= fields[0] == b"!" and fields[2].startswith((b"[rejected]", b"[remote rejected]"))
            try:
                actual = self.ref_sha(repo, ref)
            except (ForgeError, ValueError):
                raise AmbiguousWrite("source promotion outcome could not be observed") from None
            if actual == tip:
                return FastForwardResult(True, expected_parent)
            if explicit_refusal:
                return FastForwardResult(False, actual, "source lease or branch protection refused publication")
            raise AmbiguousWrite("source promotion has no definitive acknowledgement; reconcile before retry")
