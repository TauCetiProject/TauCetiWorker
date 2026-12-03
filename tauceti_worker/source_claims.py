"""Use the existing qualified Forgejo Git lease for native branch work."""

from __future__ import annotations

import os
import time

from tauceti_tools.claims import ForgejoGitClaim, forgejo_lease_repository

from . import forge_lease_backoff, peer_claims
from .config import SourceUnavailable, log
from .constants import CLAIM_TTL_S
from .round import Claims


def _forge_host(source) -> str | None:
    """The host name of the source's forge, the key of its host-wide lease record."""
    from urllib.parse import urlsplit

    try:
        return urlsplit(source.repository.forge.url).hostname or None
    except (AttributeError, TypeError, ValueError):
        return None


def lease(source, cfg, resource, *, ttl=CLAIM_TTL_S):
    """The native lease on `resource`, held in TAUCETI_FORGEJO_CLAIM_REPO when that names a lease
    repository (as the review engine's leases are), otherwise in the PR's own repository."""
    from tauceti_tools.forge import ForgeError, Incomplete

    try:
        repository = forgejo_lease_repository(source.identity, source.api)
    except (ForgeError, Incomplete, ValueError):
        raise SourceUnavailable("Forgejo lease repository unavailable") from None
    return ForgejoGitClaim(
        repository,
        resource,
        cfg.wid + "-" + os.environ.get("TAUCETI_SOURCE_CLAIM_NONCE", str(os.getpid())),
        ttl,
        source=source.identity,
        client=source.api,
        token=source.api._token,
        credential_origin=source.repository.forge,
        cache_base=cfg.state / "claims",
    )


class SourceClaims(Claims):
    def __init__(self, cfg, ctx, source):
        super().__init__(cfg, ctx)
        self.source = source
        self.lease = None
        # Branch lease attempts refused by the host's lease slots or pause (forge_lease_backoff);
        # the round counts them as collisions, so it naps briefly rather than backing off.
        self.lease_deferrals = 0

    def begin_branch_work(self, pr, head, refname, owner, repo):
        from tauceti_tools.forge import RepositoryRef

        current = self.source.live_pull(pr)
        actor = self.source.authenticated_actor()
        if current is None or actor is None or current["head"]["sha"] != head:
            return False
        from .source_identity import maintains_author

        if current["user"]["id"] != int(actor.principal.native_id) and not (
            (current["head"].get("repo") or {}).get("id") == self.source.identity.native_id
            and maintains_author(actor, self.source.repository.forge, current["user"]["id"])
        ):
            return False
        repository = RepositoryRef(self.source.repository.forge, owner + "/" + repo)
        if current["head"]["repo"]["full_name"].casefold() != repository.name.casefold():
            return False
        forge = _forge_host(self.source)
        ticket, why = forge_lease_backoff.admit(forge) if forge else (None, "")
        if why:
            # The host's lease slots on this forge are busy, a peer is probing it, or its pause began
            # since selection: no lease attempt now, and the round selects other work.
            log(f"branch #{pr}: {why}; selecting other work")
            self.lease_deferrals += 1
            return False
        if ticket and ticket.probe:
            log(f"branch #{pr}: probing {forge} leases after a host-wide pause")
        result = None
        try:
            self.lease = lease(self.source, self.cfg, f"branch/{pr}")
            self.lease_started = time.time()
            result = self.lease.acquire()
        finally:
            if ticket:
                # An exception (a lease that could not even be built or run) says nothing about the
                # forge: it frees the slot and hands any probe on without pausing.
                outcome = "leased" if result == 0 else "none" if result in (1, None) else "failed"
                # A settlement whose write failed keeps the slot until HOLD_S or process exit, and
                # this process goes on to run the agent: retry now, and again when the round ends.
                ticket.settle(outcome)
                if not ticket.settled:
                    ticket.settle(outcome)
                if not ticket.settled:
                    self.ctx.add_cleanup(lambda: ticket.settle(outcome))
        if result == 1:
            self.collisions += 1
            return False
        if result != 0:
            # The lease timed out or the forge refused it. Peers on this host skip the PR for the
            # collision hint's lifetime instead of each paying the same slow lease attempt; the
            # lease may even have been pushed before the timeout, so the PR may well be held.
            peer_claims.note(peer_claims.scope_of(self.source), "branch", pr, head)
            raise SourceUnavailable("Forgejo branch claim unavailable before starting repair")
        self.held = (f"branch/{pr}", self.source.repository.key)
        self.start_heartbeat(f"branch/{pr}", self.source.repo)
        self.ctx.add_cleanup(self.release)
        os.environ.update(
            TAUCETI_PUSH_REF=refname,
            TAUCETI_PUSH_EXPECT=head,
            TAUCETI_PUSH_REMOTE=repository.clone_url,
            TAUCETI_CLAIM_SH=str(self.cfg.state / "bin/claim-source"),
            TAUCETI_CLAIM_KEY=f"branch/{pr}",
            TAUCETI_CLAIM_REPO=self.source.repository.key,
        )
        return True

    def begin_target_work(self, area, slug):
        # Author leases stay in the shared GitHub claim namespace on every source.
        from .worker_sources import shared_github_environment

        if self.held:
            self.release()  # outside the shared environment, which restores the claim variables on exit
        self.lease = None  # one left by a branch collision was never acquired
        with shared_github_environment():
            return super().begin_target_work(area, slug)

    def release(self):
        self.stop_heartbeat()
        lease, self.lease = self.lease, None
        if self.held and self.held[0].startswith("author/"):
            from .config import log
            from .worker_sources import shared_github_environment

            try:
                with shared_github_environment():
                    super().release()
            except SourceUnavailable:
                log(f"claim {self.held[0]}: not released (shared GitHub credentials unavailable); it expires")
        elif lease is not None:
            lease.release()
        self.held = None
        for key in ("TAUCETI_CLAIM_KEY", "TAUCETI_CLAIM_REPO"):
            os.environ.pop(key, None)


def main():
    """claim-source: 0 held/renewed, 1 held elsewhere or lost, 2 unavailable (including setup)."""
    from tauceti_tools.forge import ForgeError

    try:
        return _main()
    except (ForgeError, SourceUnavailable, OSError, KeyError, ValueError):
        # A failed source binding or credential read says nothing about who holds the lease; an
        # uncaught exception would exit 1, which reads as the lease being lost.
        return 2


def _main():
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    from .source_cli import load_source

    if len(sys.argv) < 3 or sys.argv[1] not in {"acquire", "renew", "holds", "release"}:
        return 2
    if sys.argv[2].startswith("author/"):
        from tauceti_tools.claims import GitClaim, script_path

        from .github import claims_repo
        from .worker_sources import shared_github_environment

        with shared_github_environment():
            ttl = int(sys.argv[3]) if len(sys.argv) > 3 else CLAIM_TTL_S
            claim = GitClaim(claims_repo(), sys.argv[2], os.environ["TAUCETI_WORKER_ID"], ttl)
            claim.script = str(script_path())
            return claim.command(sys.argv[1])
    source = load_source()
    cfg = SimpleNamespace(state=Path(os.environ["TAUCETI_SOURCE_STATE"]), wid=os.environ["TAUCETI_WORKER_ID"])
    ttl = int(sys.argv[3]) if len(sys.argv) > 3 else CLAIM_TTL_S
    claim = lease(source, cfg, sys.argv[2], ttl=ttl)
    return claim.command(sys.argv[1])


if __name__ == "__main__":
    raise SystemExit(main())
