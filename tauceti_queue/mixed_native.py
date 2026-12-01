"""Native queue source reads for the live two-forge phase.

Review decisions follow the shared scoreboard policy, as on GitHub. Native
commit statuses never grant candidate CI authority. Existing review decisions
run before admission; trusted candidate CI remains mandatory before landing,
including per-member size/scope/dependency and full lint checks.
"""

from __future__ import annotations

import dataclasses

from tauceti_tools.forge import ForgeError, Incomplete

from .admission import AdmissionPolicy, policy
from .forgejo_source import ForgejoSourceAdapter, NativeAdmissionPolicy
from .mixed_identity import SourceNumber


class MixedNativePolicy(NativeAdmissionPolicy):
    # Whether an unlabelled head needs the queue's own green PR build (`forgejo_pr_build.py`) before
    # admission: the runtime setting `forgejo_admission_requires_build`, wired in by the controller.
    require_build = staticmethod(lambda: False)

    def evaluate(self, snapshot):
        # Admission here reserves a candidate for execution, never permission
        # to land. No native success status or build result is fabricated.
        result, authorization, evidence, comment, meta = super().evaluate(snapshot)
        preliminary = dataclasses.replace(
            snapshot, statuses={**snapshot.statuses, "build": "success", "scope": "success", "bump-guard": "success"}
        )
        static, _, _, _, _ = AdmissionPolicy.evaluate(self, preliminary)
        if result["review_safe"] and snapshot.pull.head_sha not in result.get("recovery_heads", ()):
            result["merge"] = static["merge"]
            result["reason"] = (
                "review and static policy ready; exact mixed candidate CI required"
                if static["merge"]
                else static["reason"]
            )
        from tauceti_tools.self_tested import requested

        build = snapshot.statuses.get("build", "")
        if (
            result.get("merge")
            and self.require_build()
            and build != "success"
            and not requested(list(snapshot.pull.labels))
        ):
            # Like GitHub admission, an unlabelled head waits for its PR build. The PR is evaluated
            # again when the build's result is posted (`forgejo_pr_build.perform`).
            result["merge"] = False
            result["reason"] = f"waiting for the Forgejo PR build (`build` {build or 'missing'})"
        evidence.update(
            source=self.publishers.source.record(),
            candidate_ci_required=True,
            observed_source_ci=build or "unknown",
        )
        return result, authorization, evidence, comment, meta


class MixedNativeSource(ForgejoSourceAdapter):
    def __init__(self, profile, config, clone, *, client=None, token=None, clock):
        from .mixed_profile import credential
        from .signers import forgejo_signers

        root = config.admission_lean_root
        client = client or profile.client()
        admission = MixedNativePolicy(
            profile.publishers(),
            rubrics=config.admission_rubrics.split(","),
            prefix=root.replace(".", "/") + "/",
            allow_files=policy.default_allow_files(root) + [s for s in config.admission_extra_files.split(",") if s],
            signers=forgejo_signers(config.forgejo_admission_signers, client, clock=clock),
        )
        super().__init__(
            profile.forgejo,
            client,
            clone,
            token=token or credential(profile.token_file),
            admission_policy=admission,
            clock=clock,
        )
        self.profile, self.mode = profile, config.forgejo_mode

    def _statuses(self, head, rows=None):
        """Only the queue's own `build`, posted by its publisher from its PR build of this head.

        Anyone with code write can post a status, contributor fleets included, so no other status
        is read. The `build` only gates admission of unlabelled heads (`MixedNativePolicy`); it never
        stands in for the exact candidate CI that landing requires."""
        if rows is None and not self.admission_policy.require_build():
            return {}  # nothing reads it: spare Forgejo the request
        rows = self.client.statuses(self.repository, head) if rows is None else rows
        newest = None
        for row in rows:
            if not isinstance(row, dict) or row.get("context") != "build" or type(row.get("id")) is not int:
                continue
            creator = row.get("creator")
            if not isinstance(creator, dict) or creator.get("id") != self.profile.publisher:
                continue
            if newest is None or row["id"] > newest["id"]:
                newest = row
        state = "" if newest is None else (newest.get("status") or newest.get("state") or "")
        return {"build": state} if state in {"pending", "success", "failure", "error"} else {}

    def list_open_pull_requests(self, repo, **options):
        return super().list_open_pull_requests(repo, admission=True)

    def _publisher(self):
        if self.mode != "admit":
            raise PermissionError("Forgejo observation cannot publish")
        actor = self.client.current_user()
        if type(actor.get("id")) is not int or actor["id"] != self.profile.publisher:
            raise Incomplete("native queue publisher identity changed")

    def post_comment(self, *args, **kwargs):
        self._publisher()
        return super().post_comment(*args, **kwargs)

    def set_labels(self, *args, **kwargs):
        self._publisher()
        return super().set_labels(*args, **kwargs)

    def ensure_label(self, *args, **kwargs):
        self._publisher()
        return super().ensure_label(*args, **kwargs)

    def close_pr(self, *args, **kwargs):
        self._publisher()
        return super().close_pr(*args, **kwargs)

    def post_source_status(self, repo, sha, *, context, state, description, target_url):
        """Post a commit status on `sha` as the queue's publisher: the Forgejo PR build's `build`
        (`forgejo_pr_build.py`). Workers and admission count a `build` only from this account."""
        self._publisher()
        self._bound(repo)
        self._sha(sha)
        if context != "build" or state not in {"pending", "success", "failure", "error"}:
            raise ValueError("only a build status with a Forgejo state is posted")
        if target_url and not target_url.startswith("https://github.com/"):
            raise ValueError("a build status links only to its GitHub run")
        body = {"context": context, "state": state, "description": description[:140], "target_url": target_url}
        try:
            return self.client.request("POST", f"repos/{self.repository.name}/statuses/{sha}", body)
        except ForgeError as error:
            if error.status != 404 or self._has_commit(sha):
                raise
        from .forgejo_pr_build import HeadNotInRepository

        raise HeadNotInRepository(f"{sha[:12]} is not in {self.repository.name}")

    def _has_commit(self, sha):
        """Whether the repository itself holds `sha`. A fork PR's head reaches the base repository
        only through the PR's `refs/pull/N/head`, which Forgejo writes after each push and can leave
        on an old commit (TauCeti decision 245); Forgejo refuses a status on a commit it lacks."""
        try:
            self.client.request(
                "GET", f"repos/{self.repository.name}/git/commits/{sha}?stat=false&verification=false&files=false"
            )
        except ForgeError as error:
            if error.status == 404:
                return False
            raise
        return True

    def update_refs(self, *args, **kwargs):
        self._publisher()
        return super().update_refs(*args, **kwargs)

    def fast_forward(self, *args, **kwargs):
        raise PermissionError("native main uses its separately configured writer")

    def number(self, number):
        return SourceNumber(int(number), self.repository_identity)
