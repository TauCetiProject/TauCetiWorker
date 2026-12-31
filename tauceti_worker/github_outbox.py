"""Durable GitHub publication intents, replayed only when rejection or reconciliation permits it.

Opaque commands with partial effects are retained for inspection, never blindly repeated.
Private bodies/files live here, separately from the allow-listed accounting ledger.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

from . import github_transport as tr
from .github_forks import ForkUnknown, discover

# Agents read this on stderr. It must not suggest that the publication happened, or an agent may
# take a step that depends on it, such as closing a PR whose explanation comment was never posted.
NOT_POSTED = (
    "TauCeti: this publication is NOT confirmed as posted to GitHub. It is retained for "
    "retry/reconciliation, which may never post it. Do not repeat it, and do not act as if it were visible "
    "(for example, do not close a PR whose explanation it carries). No paid work needs to be repeated."
)


def directory(env=None):
    env = os.environ if env is None else env
    return (
        tr.root() / "outbox" / (tr.quota_scope(tr.scope(env)) or "unselected") / env.get("TAUCETI_WORKER_ID", "unknown")
    )


def _flag(args, *flags):
    for i, arg in enumerate(args):
        if arg in flags and i + 1 < len(args):
            return args[i + 1]
        for flag in flags:
            if arg.startswith(flag + "="):
                return arg[len(flag) + 1 :]
    return None


def local_operation(args):
    """Commands that write local files (a checkout, a clone, a download) but publish nothing to GitHub."""
    return tuple(args[:2]) in tr.LOCAL_READS


def label_edit(args):
    """A `gh pr|issue edit` that only adds or removes labels.

    Label edits are idempotent, so they are never retained: a denied or lost one simply fails
    to the caller, who may repeat it. A retained intent would block later rounds on the PR."""
    if args[:2] not in (["pr", "edit"], ["issue", "edit"]) or len(args) < 3:
        return False
    labels, rest = False, iter(args[3:])
    for arg in rest:
        if arg in ("--add-label", "--remove-label"):
            labels = True
            next(rest, None)
        elif arg.startswith(("--add-label=", "--remove-label=")):
            labels = True
        elif arg in ("--repo", "-R"):
            next(rest, None)
        elif not arg.startswith("--repo="):
            return False
    return labels


def semantic_key(payload):
    args = list(payload["argv"])
    for index in payload.get("assets", {}):
        i = int(index)
        prefix = args[i].split("=@", 1)[0] + "=@" if "=@" in args[i] else ""
        args[i] = prefix + "<retained-asset:" + index + ">"
    repository = _flag(args, "--repo", "-R")
    upstream = fork_upstream(args)
    if upstream:
        # R0 changes argv but not the remote operation. A corrected command
        # must find the retained legacy intent before it can send anything.
        repository = upstream.lower()
        args = ["repo", "fork", repository, "--clone=false"]
    if not repository:
        repository, _ = target(payload)
    cwd = "repository:" + repository if repository else payload.get("cwd")
    key = {"argv": args, "cwd": cwd, "assets": payload.get("assets", {}), "input": payload.get("input")}
    return hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()


def intent_paths(env=None, *, suffix="json"):
    env = os.environ if env is None else env
    legacy = tr.root() / "outbox" / (tr.scope(env) or "unselected") / env.get("TAUCETI_WORKER_ID", "unknown")
    return set(directory(env).glob(f"*.{suffix}")) | set(legacy.glob(f"*.{suffix}"))


def fork_upstream(args):
    """Recognize only the noninteractive personal-fork operation we can reconcile."""
    if args[:2] != ["repo", "fork"] or len(args) < 3:
        return None
    if any(a not in ("--clone=false", "--remote=false") for a in args[3:]):
        return None
    upstream = args[2].removeprefix("https://github.com/").removesuffix(".git").rstrip("/")
    return upstream if re.fullmatch(r"[\w.-]+/[\w.-]+", upstream) else None


def fork_read(upstream, env):
    def fetch():
        from .config import GitHubUnavailable

        def read(args):
            with tr.read_context(fresh=True, direct=True):
                result = tr.execute(["gh", *args], env={**env, "TAUCETI_OUTBOX_REPLAY": "1"})
            if result.returncode:
                raise ForkUnknown("fork discovery read failed")
            return result.stdout

        try:
            return {**discover(read, upstream), "observed_at": time.time()}
        except (ForkUnknown, OSError, subprocess.SubprocessError, GitHubUnavailable):
            return None

    return tr.shared_read(["publication-fork-v2", upstream.lower()], fetch, ttl=60, identity=tr.scope(env))


def comment_patch(value):
    args = value.get("argv", [])
    endpoint = tr.api_endpoint(args) or ""
    if _flag(args, "-X", "--method") != "PATCH" or not re.fullmatch(
        r"/?repos/[^/]+/[^/]+/(?:issues|pulls)/comments/\d+", endpoint
    ):
        return None
    return endpoint.lower()


def supersede_comment_patches(payload, env):
    endpoint = comment_patch(payload)
    if not endpoint:
        return
    bases = {directory(env).parent, tr.root() / "outbox" / (tr.scope(env) or "unselected")}
    for base in bases:
        for path in base.glob("*/*.json"):
            # Recovery holds an intent lock while sending it. An unrelated PR
            # must not wait for that request (or its publication backoff).
            try:
                old = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if comment_patch(old) != endpoint:
                continue
            with tr.locked(path.with_suffix(".lock")):
                try:
                    old = json.loads(path.read_text())
                except (OSError, ValueError):
                    continue
                if comment_patch(old) == endpoint and old.get("status") in ("prepared", "rejected"):
                    # A newer body supersedes an unsent/rejected edit. Forget it;
                    # replaying it later would overwrite the new scoreboard/finding.
                    path.unlink(missing_ok=True)


def prepare(argv, env, cwd=None, input=None):
    if (
        env.get("TAUCETI_GITHUB_EPHEMERAL") == "1"
        or env.get("TAUCETI_OUTBOX_REPLAY") == "1"
        or tr.proxy_readonly(argv[1:])
        or local_operation(argv[1:])
        or label_edit(argv[1:])
    ):
        return None
    args = list(argv[1:])
    assets = {}
    asset_fields = {}
    # Snapshot transient body/input files before the paid round cleans its working directory.
    for i, arg in enumerate(args[:-1]):
        if arg in ("--body-file", "--input") or (arg == "-F" and args[:2] in (["pr", "create"], ["pr", "edit"])):
            source = Path(args[i + 1])
            if not source.is_absolute():
                source = Path(cwd or os.getcwd()) / source
            if source.is_file():
                assets[str(i + 1)] = source.read_text()
        if arg in ("-F", "--field") and "=@" in args[i + 1]:
            field, source_name = args[i + 1].split("=@", 1)
            source = Path(source_name)
            if not source.is_absolute():
                source = Path(cwd or os.getcwd()) / source
            if source.is_file():
                assets[str(i + 1)] = source.read_text()
                asset_fields[str(i + 1)] = field + "=@"
    for i, arg in enumerate(args):
        # The one-word form of a description edit's file, retained with its flag.
        if arg.startswith("--body-file=") and args[:2] == ["pr", "edit"]:
            source = Path(arg.split("=", 1)[1])
            if not source.is_absolute():
                source = Path(cwd or os.getcwd()) / source
            if source.is_file():
                assets[str(i)] = source.read_text()
                asset_fields[str(i)] = "--body-file="
    context = {}
    context["repository"] = _flag(args, "--repo", "-R")
    context["pr"] = env.get("TAUCETI_GITHUB_PR") or None
    if round_id := env.get("TAUCETI_ACTIVITY_ROUND_ID"):
        context["activity"] = {
            "round_id": round_id,
            "worker": env.get("TAUCETI_WORKER_ID", "default"),
            "machine_id": env.get("TAUCETI_FLEET_MACHINE_ID"),
        }
    if args[:2] == ["pr", "close"]:
        context["expected_head"] = env.get("TAUCETI_PUSH_EXPECT")
        context["actor"] = env.get("TAUCETI_GITHUB_ACCOUNT") or actor(env)
    upstream = fork_upstream(args)
    if upstream:
        evidence = fork_read(upstream, env)
        if evidence is None or (
            env.get("TAUCETI_GITHUB_ACCOUNT") and evidence["actor"] != env["TAUCETI_GITHUB_ACCOUNT"].lower()
        ):
            from .config import GitHubUnavailable

            raise GitHubUnavailable("Cannot verify fork publication identity", retry_at=time.time() + 60)
        context.update(
            operation="fork", actor=evidence["actor"], upstream=upstream, upstream_id=evidence["upstream_id"]
        )
    input_file = _flag(args, "--input")
    payload_input = (
        input
        if input_file == "-"
        else next((assets[str(i)] for i, arg in enumerate(args) if arg == input_file and str(i) in assets), None)
    )
    try:
        fields = json.loads(payload_input) if payload_input else {}
    except (ValueError, TypeError):
        fields = {}
    if isinstance(fields, dict):
        context.update({k: fields[k] for k in ("body", "title") if isinstance(fields.get(k), str)})
    body = _flag(args, "--body", "-b")
    for i, arg in enumerate(args):
        if arg.startswith("body="):
            body = assets.get(str(i), arg[5:])
    body_file = _flag(args, "--body-file", "-F") if args[:1] == ["pr"] else None
    if body_file:
        named = (body_file, "--body-file=" + body_file)
        body = next((assets[str(i)] for i, arg in enumerate(args) if arg in named and str(i) in assets), body)
        if body_file == "-":
            body = input
    if body == "@-":
        body = input
    if isinstance(body, str):
        context["body"] = body
    if args[:2] == ["pr", "create"]:
        context["repository"] = _flag(args, "--repo", "-R")
        context["head"] = _flag(args, "--head", "-H")
        if owner := env.get("TAUCETI_CLAIM_OWNER"):
            # The round's own lease (overlap-fix), released when the round ends: see drain().
            context["claim_owner"] = owner
        if not context["head"]:
            git_dir = Path(cwd or os.getcwd()) / ".git"
            try:
                if git_dir.is_file():
                    git_dir = (git_dir.parent / git_dir.read_text().strip().removeprefix("gitdir: ")).resolve()
                head = git_dir.joinpath("HEAD").read_text().strip()
                branch = head.removeprefix("ref: refs/heads/") if head.startswith("ref: refs/heads/") else ""
            except OSError:
                branch = ""
            owner = env.get("TAUCETI_GITHUB_ACCOUNT")
            if branch and branch != "HEAD" and owner:
                context["head"] = owner + ":" + branch
                args += ["--head", context["head"]]
    payload = {
        "version": 1,
        "argv": args,
        "cwd": str(Path(cwd or os.getcwd()).resolve()),
        "assets": assets,
        "asset_fields": asset_fields,
        "input": input,
        "context": context,
    }
    # Only edits to the same comment compete. No network request is made here.
    endpoint = comment_patch(payload)
    guard = (
        tr.locked(directory(env).parent / "patches" / (hashlib.sha256(endpoint.encode()).hexdigest() + ".lock"))
        if endpoint
        else contextlib.nullcontext()
    )
    with guard:
        key = semantic_key(payload)
        for previous_path in intent_paths(env):
            try:
                if semantic_key(json.loads(previous_path.read_text())) == key:
                    return previous_path
            except (OSError, ValueError, KeyError, TypeError):
                continue
        supersede_comment_patches(payload, env)
        path = directory(env) / (key + ".json")
        with tr.locked(path.with_suffix(".lock")):
            if path.exists():
                previous = json.loads(path.read_text())
                if previous.get("status") not in ("complete",):
                    return path
            tr.atomic(path, {**payload, "created": time.time(), "status": "prepared"})
        return path


def may_send(path, env=None, since=None):
    """Whether this command may send its intent now.

    `since` is when the command began. An intent written before then was retained from an earlier
    attempt of the same command, and a retained description is checked against the live one before
    it is sent again, as `drain` checks it.
    """
    with tr.locked(path.with_suffix(".lock")):
        try:
            value = json.loads(path.read_text())
        except FileNotFoundError:
            return False  # A newer comment body superseded this unsent edit.
        if value.get("status") not in ("prepared", "rejected"):
            return False
        retained = env is not None and since is not None and value.get("created", since) < since
        if not retained or not description_target(value):
            return True
        applied = reconcile(value, env)
        if applied == "superseded":
            from .config import GitHubUnavailable

            archive(path, value, "A later edit replaced the PR description; this one was not sent again")
            raise GitHubUnavailable(
                "A later edit replaced the PR description, so this older text was not sent",
                retry_at=time.time() + 1,
            )
        if applied is None:
            value["retry_at"] = time.time() + 60  # unreadable: nothing is sent over a text not seen
            tr.atomic(path, value)
            return False
        return True


def retry_at(path):
    with tr.locked(path.with_suffix(".lock")):
        try:
            return max(time.time() + 1, json.loads(path.read_text()).get("retry_at") or time.time() + 60)
        except FileNotFoundError:
            return time.time() + 1


def sending(path):
    with tr.locked(path.with_suffix(".lock")):
        try:
            value = json.loads(path.read_text())
        except FileNotFoundError:
            from .config import GitHubUnavailable

            raise GitHubUnavailable(
                "Publication superseded by a newer comment body; selecting other work", retry_at=time.time() + 1
            ) from None
        if value.get("status") not in ("prepared", "rejected"):
            from .config import GitHubUnavailable

            raise GitHubUnavailable(
                "GitHub publication already pending; retaining its result for reconciliation",
                retry_at=value.get("retry_at") or time.time() + 60,
            )
        tr.atomic(path, {**value, "status": "sending", "updated": time.time()})


def target(value):
    args = value["argv"]
    context = value.get("context", {})
    repository = context.get("repository") or _flag(args, "--repo", "-R")
    number = context.get("pr")
    for arg in args:
        match = re.search(r"(?:^/?repos/|https://github.com/)([^/]+/[^/]+)/(?:issues|pulls?)/(\d+)", arg)
        if match:
            return match[1], int(match[2])
    if args[:1] == ["pr"] and len(args) > 2 and args[2].isdigit():
        number = args[2]
    return (repository, int(number)) if repository and str(number).isdigit() else (None, None)


def pending_for(repo, number, env=None, *, conservative=False):
    for path in intent_paths(env):
        try:
            value = json.loads(path.read_text())
            destination = target(value)
            if destination == (repo, number):
                return True
            if conservative and destination == (None, None):
                context = value.get("context", {})
                # Branch-relative/opaque writes can belong to this checkout even
                # when their repository cannot be resolved. Preserve them.
                if str(context.get("pr")) == str(number):
                    return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            if conservative:
                return True
    return False


def finish(path, result, records=None, *, before_request=False):
    if path is None:
        return
    with tr.locked(path.with_suffix(".lock")):
        value = json.loads(path.read_text())
        _finish_locked(path, value, result, records, before_request=before_request)


def _finish_locked(path, value, result, records=None, *, before_request=False):
    """Classify an initial attempt or replay while its intent lock is held."""
    if result.returncode == 0 and value["argv"][:2] == ["repo", "fork"]:
        value.update(status="ambiguous", updated=time.time(), retry_at=time.time() + 60)
        tr.atomic(path, value)
        return
    if result.returncode == 0:
        path.unlink(missing_ok=True)
        _report_mutation(value, result)
        return
    records = records or []
    body = response_body(result.stdout or "")
    text = (result.stderr or "") + body
    quota = any(r.get("remaining") == 0 or r.get("status") == 429 for r in records) or any(
        s in text.lower() for s in ("rate limit", "retry-after", "quota", "creation cap")
    )
    # GraphQL permission/validation failures use HTTP 200. Treat a wholly
    # rejected mutation as terminal; do not park the worker as if its
    # acknowledgement were lost. Partial data remains ambiguous.
    try:
        payload = json.loads(body or "{}")
    except ValueError:
        payload = {}
    errors = payload.get("errors", []) if isinstance(payload, dict) else []
    data = payload.get("data") if isinstance(payload, dict) else None
    rejected_logically = bool(errors) and (
        data is None or isinstance(data, dict) and all(v is None for v in data.values())
    )
    terminal_types = {"FORBIDDEN", "UNAUTHORIZED", "INSUFFICIENT_SCOPES", "NOT_FOUND", "GRAPHQL_VALIDATION_FAILED"}
    terminal = rejected_logically and all(
        isinstance(e, dict) and (e.get("type") or e.get("extensions", {}).get("code")) in terminal_types for e in errors
    )
    if terminal and not quota:
        result.github_permanent_failure = True
        archive(
            path,
            value,
            "GraphQL rejected the mutation",
            error_types=[e.get("type") or e.get("extensions", {}).get("code") for e in errors],
        )
        return
    writes = [
        r for r in records if r.get("method") not in ("GET", "HEAD", "OPTIONS") and r.get("graphql_operation") != "read"
    ]
    rejected_records = writes or records
    auth_rejected = bool(rejected_records) and all(r.get("status") == 401 for r in rejected_records)
    if (
        rejected_records
        # 408 is GitHub timing out the request, which a retry may get past.
        and all(400 <= r.get("status", 0) < 500 and r.get("status") != 408 for r in rejected_records)
        and not quota
        and not auth_rejected
    ):
        result.github_permanent_failure = True
        archive(
            path,
            value,
            "GitHub rejected the publication",
            http_statuses=[r["status"] for r in records],
            **rejection(payload),
        )
        return
    logical_quota_rejection = rejected_logically and all(
        isinstance(e, dict) and (e.get("type") or e.get("extensions", {}).get("code")) in ("RATE_LIMIT", "RATE_LIMITED")
        for e in errors
    )
    definitive = (
        before_request
        or auth_rejected
        or logical_quota_rejection
        or getattr(result, "github_content_throttle", False)
        and getattr(result, "github_retry_safe", False)
        or (writes and all(r.get("status") in (403, 429) for r in writes))
    )
    if definitive and value["argv"][:2] == ["repo", "fork"] and value.get("fork_retries", 0):
        value["fork_retries"] -= 1  # Rejection before effects does not spend the ambiguous replay.
    value["status"] = "rejected" if definitive else "ambiguous"
    if auth_rejected:
        value["retry_at"] = time.time() + 300
    value["updated"] = time.time()
    tr.atomic(path, value)
    tr.event({"kind": "publication_deferred", "status": value["status"], "intent": path.stem})
    result.github_deferred = True
    result.stderr = (result.stderr or "") + "\n" + NOT_POSTED + "\n"


def response_body(stdout):
    """The response body, without the headers `gh api --include` prints before it.

    Every GitHub response lists Retry-After in Access-Control-Expose-Headers, so scanning the
    headers for rate-limit words takes any rejection sent with --include for a quota wait.
    """
    body = stdout
    while body.startswith("HTTP/"):  # an interim response (100 Continue) prints its own block
        blocks = re.split(r"\r?\n\r?\n", body, maxsplit=1)
        body = blocks[1] if len(blocks) == 2 else ""
    return body


def rejection(payload):
    """GitHub's stated reason for a rejected REST write, kept with the archived intent."""
    if not isinstance(payload, dict) or not isinstance(payload.get("message"), str):
        return {}
    details = [
        {k: str(e[k])[:300] for k in ("resource", "field", "code", "message") if e.get(k) is not None}
        for e in payload.get("errors") or []
        if isinstance(e, dict)
    ][:5]
    return {"github_message": payload["message"][:300], **({"github_errors": details} if details else {})}


def archive(path, value, reason, **evidence):
    """Preserve failed intent evidence privately without blocking unrelated paid work."""
    value = {**value, "status": "permanent_failure", "updated": time.time(), "reason": reason, **evidence}
    tr.atomic(path.with_suffix(".failed"), value)
    path.unlink(missing_ok=True)
    tr.event({"kind": "publication_failed", "intent": path.stem, "reason": reason})


def resolution(args):
    if args[:2] != ["api", "graphql"]:
        return None
    query = next((a[6:] for a in args if a.startswith("query=")), "")
    # Match only the reviewed single-operation protocol, not arbitrary
    # mutations with additional effects or another requested state.
    canonical = "mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{isResolved}}}"
    if re.sub(r"\s+", "", query) != canonical:
        return None
    return next((a[3:] for a in args if a.startswith("id=")), None)


def actor(env):
    if env.get("TAUCETI_GITHUB_ACCOUNT"):
        return env["TAUCETI_GITHUB_ACCOUNT"].lower()

    def fetch():
        result = tr.execute(
            ["gh", "api", "graphql", "-f", "query=query{viewer{login}}"], env={**env, "TAUCETI_OUTBOX_REPLAY": "1"}
        )
        if result.returncode:
            return None
        try:
            login = json.loads(result.stdout)["data"]["viewer"]["login"]
            return login.lower() if isinstance(login, str) and login else None
        except (ValueError, KeyError, TypeError):
            return None

    return tr.shared_read(["publication-actor"], fetch, ttl=3600, identity=tr.scope(env), immutable=True)


def same_body(left, right):
    return (
        isinstance(left, str)
        and isinstance(right, str)
        and left.replace("\r\n", "\n").strip() == right.replace("\r\n", "\n").strip()
    )


def description_edit(args):
    """A `gh pr edit` that replaces the PR description and changes nothing else."""
    if args[:2] != ["pr", "edit"]:
        return False
    replaces, rest = False, iter(args[2:])
    for arg in rest:
        if arg in ("--body", "-b", "--body-file", "-F"):
            replaces = True
            next(rest, None)
        elif arg.startswith(("--body=", "--body-file=")):
            replaces = True
        elif arg in ("--repo", "-R"):
            next(rest, None)
        elif arg.startswith("-") and not arg.startswith("--repo="):
            return False  # labels, title and the rest are separate writes
    return replaces


def description_target(value):
    """The PR and the text of an edit of its description alone, or None for any other intent."""
    repo, number = target(value)
    body = value.get("context", {}).get("body")
    if not repo or not number or not isinstance(body, str) or not description_edit(value["argv"]):
        return None
    return repo, number, body


def _report_mutation(value, result):
    try:
        from .fleet_events import mutation

        mutation(value, result)
    except Exception:
        pass  # Reporting must not change a successful GitHub mutation.


def reconcile(value, env):
    args = value["argv"]
    replay = {**env, "TAUCETI_OUTBOX_REPLAY": "1"}
    repo, number = target(value)
    if args[:2] == ["repo", "fork"]:
        upstream = fork_upstream(args)
        if not upstream:
            return None
        evidence = fork_read(upstream, env)
        context = value.setdefault("context", {})
        # Legacy entries live in this credential/account's outbox. Require a
        # pinned matching account to migrate them; never infer another author.
        who = context.get("actor") or env.get("TAUCETI_GITHUB_ACCOUNT")
        if not evidence or not who or evidence["actor"] != who.lower():
            return None
        if context.get("upstream_id") not in (None, evidence["upstream_id"]):
            return None
        if context.get("upstream", upstream).lower() != upstream.lower():
            return None
        context.update(
            operation="fork", actor=evidence["actor"], upstream=upstream, upstream_id=evidence["upstream_id"]
        )
        if evidence["fork"]:
            context["fork"] = evidence["fork"]
            return True
        if not evidence["absent"]:
            return None
        # Two complete public-visibility observations, separated by a grace
        # period, authorize at most one replay. Persist the bound across crashes.
        now = time.time()
        observed = evidence["observed_at"]
        first = value.setdefault("fork_absent_since", observed)
        if observed - first < 300 or now - value.get("updated", value.get("created", now)) < 300:
            return None
        return False if value.get("fork_retries", 0) < 1 else None
    if args[:2] == ["pr", "close"]:
        context = value.get("context", {})
        expected, who = context.get("expected_head"), context.get("actor")
        if not repo or not number:
            return None
        with tr.read_context(fresh=True, direct=True):
            result = tr.execute(["gh", "api", f"repos/{repo}/pulls/{number}"], env=replay)
        if result.returncode:
            return None
        try:
            live = json.loads(result.stdout)
            if live.get("state") == "closed":
                return True
            if not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{40}", expected) or not who:
                return None  # A compound close/comment may have applied only its comment.
            holds = {str(label.get("name", "")).lower() for label in live.get("labels", [])}
            if (
                live.get("head", {}).get("sha") != expected
                or live.get("user", {}).get("login", "").lower() != who.lower()
                or holds & {"keep", "hold", "wip", "human", "on-hold", "do-not-close"}
            ):
                return "obsolete"
            return False if live.get("state") == "open" else None
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
    if args[:2] == ["pr", "edit"]:
        # Only an edit of the description alone. A compound edit writes its labels and other
        # fields separately, so it may have applied in part and stays for inspection.
        edit = description_target(value)
        if not edit:
            return None
        body = edit[2]
        owner, _, name = repo.partition("/")
        query = (
            "query($owner:String!,$name:String!,$pr:Int!){repository(owner:$owner,name:$name)"
            "{pullRequest(number:$pr){body lastEditedAt}}}"
        )
        fields = ["-F", "owner=" + owner, "-F", "name=" + name, "-F", f"pr={number}"]
        with tr.read_context(fresh=True, direct=True):
            result = tr.execute(["gh", "api", "graphql", "-f", "query=" + query, *fields], env=replay)
        if result.returncode:
            return None
        try:
            live = json.loads(result.stdout)["data"]["repository"]["pullRequest"]
            if same_body(live["body"] or "", body):
                return True
            edited = live["lastEditedAt"]
            if edited is None:
                return False  # never edited, so not by this intent either
            # The description is not this intent's. If it was edited after the intent was written,
            # a later description stands and a replay would put an old one back over it. This
            # clock and GitHub's cannot order two edits a few minutes apart, so an edit in that
            # allowance counts as later whoever made it: workers share their operator's account.
            when = datetime.datetime.fromisoformat(edited.replace("Z", "+00:00")).timestamp()
            return "superseded" if when >= int(value.get("created", 0)) - 300 else False
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
    endpoint = None
    if repo and number and args[:2] in (["pr", "comment"], ["pr", "review"]):
        endpoint = f"repos/{repo}/" + (
            f"pulls/{number}/reviews" if args[1] == "review" else f"issues/{number}/comments"
        )
    thread_id = resolution(args)
    if thread_id:
        query = "query($id:ID!){node(id:$id){... on PullRequestReviewThread{isResolved viewerCanResolve}}}"
        result = tr.execute(["gh", "api", "graphql", "-f", "query=" + query, "-F", "id=" + thread_id], env=replay)
        if result.returncode:
            return None
        try:
            node = json.loads(result.stdout)["data"]["node"]
            if node is None:
                return "permanent_failure"  # deleted target
            if node.get("isResolved") is True:
                return True
            if node.get("viewerCanResolve") is False:
                return "permanent_failure"
            if node.get("isResolved") is False and node.get("viewerCanResolve") is True:
                return False
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
        return None
    if args[:2] == ["pr", "create"]:
        context = value.get("context", {})
        repository_target = context.get("repository")
        head = context.get("head")
        if not repository_target or not head:
            return None
        owner, name = repository_target.split("/", 1)
        who, branch = head.split(":", 1) if ":" in head else (owner, head)
        q = "query($owner:String!,$name:String!,$head:String!){repository(owner:$owner,name:$name){pullRequests(headRefName:$head,first:100,states:[OPEN,CLOSED,MERGED]){nodes{url createdAt headRepositoryOwner{login}} pageInfo{hasNextPage}}}}"
        result = tr.execute(
            [
                "gh",
                "api",
                "graphql",
                "-f",
                "query=" + q,
                "-F",
                "owner=" + owner,
                "-F",
                "name=" + name,
                "-F",
                "head=" + branch,
            ],
            env=replay,
        )
        if result.returncode:
            return None
        try:
            connection = json.loads(result.stdout)["data"]["repository"]["pullRequests"]
            matches = [
                n
                for n in connection["nodes"]
                if (n.get("headRepositoryOwner") or {}).get("login", "").lower() == who.lower()
                and (
                    not value.get("created")
                    or datetime.datetime.fromisoformat(n["createdAt"].replace("Z", "+00:00")).timestamp()
                    >= int(value["created"]) - 300
                )
            ]
            if matches:
                _report_mutation(value, subprocess.CompletedProcess(args, 0, matches[0]["url"], ""))
                return True
            if connection["pageInfo"]["hasNextPage"]:
                return None
            return False
        except (ValueError, KeyError, TypeError):
            return None
    if args[:1] == ["api"]:
        endpoint = next((a for a in args[1:] if re.match(r"^/?repos/[^/]+/[^/]+/", a)), None)
        method = (
            _flag(args, "-X", "--method") or ("POST" if any(a in ("-f", "-F", "--input") for a in args) else "GET")
        ).upper()
        if method in ("PATCH", "PUT", "DELETE"):
            return False  # HTTP-idempotent updates, no duplicate creation
        if endpoint and endpoint.endswith("/reactions"):
            return False  # GitHub uniqueness is (actor, content)
    issue_creation = endpoint and re.fullmatch(r"/?repos/[^/]+/[^/]+/issues", endpoint)
    if issue_creation:
        body = value.get("context", {}).get("body")
        if body is None:
            # Older receipts retained input files without extracting their JSON fields.
            contents = value.get("input") or next(iter(value.get("assets", {}).values()), "{}")
            try:
                body = json.loads(contents).get("body")
            except (ValueError, TypeError, AttributeError):
                pass
        body = body or next((a[5:] for a in args if a.startswith("body=")), None)
        who = actor(env)
        if not isinstance(body, str) or not who:
            return None
        from urllib.parse import urlencode

        since = datetime.datetime.fromtimestamp(value.get("created", 0) - 300, datetime.UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        listing = endpoint + "?" + urlencode({"state": "all", "creator": who, "since": since, "per_page": 100})
        result = tr.execute(["gh", "api", listing, "--paginate", "--slurp"], env=replay)
        if result.returncode:
            return None
        try:
            pages = json.loads(result.stdout)
            return any(
                not c.get("pull_request")
                and same_body(c.get("body"), body)
                and (c.get("user") or {}).get("login", "").lower() == who
                and datetime.datetime.fromisoformat(c["created_at"].replace("Z", "+00:00")).timestamp()
                >= value.get("created", 0) - 300
                for page in pages
                for c in page
            )
        except (ValueError, TypeError, AttributeError, KeyError):
            return None
    if endpoint and re.fullmatch(
        r"/?repos/[^/]+/[^/]+/(?:issues|pulls)/\d+/(?:comments(?:/\d+/replies)?|reviews)", endpoint
    ):
        body = value.get("context", {}).get("body", next((a[5:] for a in args if a.startswith("body=")), None))
        if body is None and value.get("input"):
            try:
                body = json.loads(value["input"]).get("body")
            except (ValueError, TypeError):
                pass
        if not isinstance(body, str):
            return None
        reply = re.search(r"/comments/(\d+)/replies$", endpoint)
        listing = re.sub(r"/comments/\d+/replies$", "/comments", endpoint)
        who = actor(env)
        if not who:
            return None
        r = tr.execute(["gh", "api", listing + "?per_page=100", "--paginate", "--slurp"], env=replay)
        if r.returncode:
            return None
        try:
            pages = json.loads(r.stdout)

            def recent(c):
                stamp = c.get("created_at") or c.get("submitted_at")
                if not stamp:
                    return not value.get("created")  # legacy receipts cannot assert timing
                when = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
                # GitHub timestamps have second precision and the local clock
                # can be ahead. Allow a small skew when acknowledging a body.
                return when >= int(value.get("created", 0)) - 300

            return any(
                same_body(c.get("body"), body)
                and (c.get("user") or {}).get("login", "").lower() == who
                and (not reply or str(c.get("in_reply_to_id")) == reply[1])
                and recent(c)
                for page in pages
                for c in page
            )
        except (ValueError, TypeError, AttributeError, KeyError):
            return None
    return None


def suppressed(value, env):
    """The switch that turns off this retained worker-owned publication, or None if it may go out."""
    from .config import reactions_enabled
    from .constants import CONTEST_CLAIM_EMOJI

    args = value["argv"]
    if (
        not reactions_enabled(env)
        and args[:3] == ["api", "-X", "POST"]
        and len(args) > 3
        and re.fullmatch(r"/?repos/[^/]+/[^/]+/pulls/comments/\d+/reactions", args[3])
        and "content=" + CONTEST_CLAIM_EMOJI in args
    ):
        return "TAUCETI_REACTIONS"
    return None


def drain(env=None):
    env = dict(os.environ if env is None else env)
    remaining = []
    paths = intent_paths(env)

    def creation_order(path):
        try:
            created = json.loads(path.read_text()).get("created", 0)
            return created if isinstance(created, (int, float)) else 0, str(path)
        except (OSError, ValueError, AttributeError):
            return 0, str(path)

    blocked_targets = set()
    for path in sorted(paths, key=creation_order):
        with tr.locked(path.with_suffix(".lock")):
            try:
                value = json.loads(path.read_text())
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                remaining.append(path.stem)
                continue
            if (
                not isinstance(value, dict)
                or not isinstance(value.get("argv"), list)
                or not value["argv"]
                or not all(isinstance(a, str) for a in value["argv"])
                or not isinstance(value.get("context", {}), dict)
                or not isinstance(value.get("retry_at", 0), (int, float))
            ):
                remaining.append(path.stem)
                continue  # Preserve malformed legacy evidence without blocking other repairs.
            if label_edit(value["argv"]):
                # Older proxies retained label edits, which nothing can reconcile.
                archive(path, value, "Label edits are not retained publications")
                continue
            switch = suppressed(value, env)
            if switch:
                # Dropped, not held: a later round re-posts the claim if wanted.
                path.unlink()
                tr.event({"kind": "publication_suppressed", "intent": path.stem, "switch": switch})
                continue
            destination = target(value)
            if value.get("retry_at", 0) > time.time():
                remaining.append(path.stem)
                blocked_targets.add(destination)
                continue
            if destination != (None, None) and destination in blocked_targets:
                remaining.append(path.stem)
                continue
            if local_operation(value["argv"]) or tr.proxy_readonly(value["argv"]):
                # Recover entries created by older proxies. Read-only queries, workflow
                # watches and local writes cannot have an ambiguous publication.
                archive(path, value, "Read-only or local operation is not a GitHub publication")
                continue
            allowed = value.get("status") in ("rejected", "prepared")
            optional_resolution = bool(resolution(value["argv"]))
            fork_operation = value["argv"][:2] == ["repo", "fork"]
            # A retained description is the whole text as it stood when written. Whatever became
            # of its last attempt, it is checked against the live one before it is sent again.
            description = bool(description_target(value))
            # A PR creation made under a per-round lease (TAUCETI_CLAIM_OWNER, overlap-fix) is only
            # reconciled, never sent again: the lease ended with its round, so another worker may
            # already have taken the target and opened its own repair.
            leased = value["argv"][:2] == ["pr", "create"] and bool(value.get("context", {}).get("claim_owner"))
            if not allowed or optional_resolution or fork_operation or description or leased:
                applied = reconcile(value, env)
                if applied is True:
                    if fork_operation:
                        tr.atomic(path.with_suffix(".complete"), {**value, "status": "complete"})
                    path.unlink()
                    continue
                if applied == "obsolete":
                    archive(path, value, "Recorded PR head, ownership or pause changed; closure not replayed")
                    continue
                if applied == "superseded":
                    archive(path, value, "A later edit replaced the PR description; this one was not replayed")
                    continue
                if applied == "permanent_failure":
                    archive(path, value, "Review-thread resolution unavailable for this account or target")
                    continue
                if leased and applied is False:
                    archive(path, value, "Its round's claim lease has ended; PR creation not replayed")
                    continue
                allowed = applied is False
            if not allowed:
                # Thread resolution is a best-effort follow-up after the paid
                # review was posted. Preserve it for later reconciliation,
                # while allowing this worker to select unrelated useful work.
                if not optional_resolution:
                    value["retry_at"] = time.time() + (3600 if fork_operation and value.get("fork_retries", 0) else 60)
                    tr.atomic(path, value)
                    remaining.append(path.stem)
                    blocked_targets.add(destination)
                else:
                    tr.event({"kind": "publication_optional_pending", "intent": path.stem})
                continue
            args = list(value["argv"])
            if fork_operation:
                # R0's valid CLI form. Preserve original argv in the intent.
                args = ["repo", "fork", fork_upstream(args), "--clone=false"]
                value["fork_retries"] = value.get("fork_retries", 0) + 1
            if not isinstance(value.get("cwd"), str):
                remaining.append(path.stem)
                continue
            if not Path(value["cwd"]).is_dir():
                archive(path, value, "Publication checkout no longer exists; retained for manual recovery")
                continue
            assets = []
            for index, body in value.get("assets", {}).items():
                asset = path.with_name(path.stem + "-" + index + ".body")
                fd = os.open(asset, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(body)
                args[int(index)] = value.get("asset_fields", {}).get(index, "") + str(asset)
                assets.append(asset)
            try:
                value["status"] = "sending"
                tr.atomic(path, value)
                r = tr.execute(
                    ["gh", *args], env={**env, "TAUCETI_OUTBOX_REPLAY": "1"}, cwd=value["cwd"], input=value.get("input")
                )
            except (OSError, subprocess.SubprocessError):
                value["status"] = "ambiguous"
                tr.atomic(path, value)
                remaining.append(path.stem)
                continue
            finally:
                for asset in assets:
                    asset.unlink(missing_ok=True)
            # A retry can itself be denied or lose its acknowledgement. Use
            # the same classification as the original attempt, so an uncertain
            # creation is reconciled before another retry and permanent denials
            # release the worker instead of becoming an endless retry loop.
            _finish_locked(
                path,
                value,
                r,
                getattr(r, "github_records", []),
                before_request=getattr(r, "github_before_request", False),
            )
            if path.exists() and not optional_resolution:
                remaining.append(path.stem)
                blocked_targets.add(destination)
    return remaining


def main():
    """Local recovery controls; never publish merely because an operator lists intents."""
    import argparse

    parser = argparse.ArgumentParser(description="Inspect or release retained GitHub publications")
    parser.add_argument("action", choices=("list", "abandon", "retry"))
    parser.add_argument("--intent", type=Path)
    parser.add_argument("--note")
    parser.add_argument("--acknowledge-duplicate-risk", action="store_true")
    args = parser.parse_args()
    base = (tr.root() / "outbox").resolve()
    if args.action == "list":
        entries = []
        for path in base.glob("*/*/*.json"):
            try:
                value = json.loads(path.read_text())
                repo, number = target(value)
                entries.append(
                    {
                        "path": str(path),
                        "status": value.get("status"),
                        "created": value.get("created"),
                        "repository": repo,
                        "pr": number,
                    }
                )
            except (OSError, ValueError, KeyError, TypeError):
                entries.append({"path": str(path), "status": "unreadable"})
        print(json.dumps(entries, indent=2))
        return
    if not args.intent or not args.intent.resolve().is_relative_to(base) or not args.note:
        parser.error("--intent must name a retained file beneath the local outbox, and --note is required")
    if args.action == "retry" and not args.acknowledge_duplicate_risk:
        parser.error("retry requires --acknowledge-duplicate-risk; an earlier ambiguous write may already have landed")
    with tr.locked(args.intent.with_suffix(".lock")):
        value = json.loads(args.intent.read_text())
        if args.action == "abandon":
            archive(args.intent, value, "Operator abandoned publication", note=args.note)
        else:
            tr.atomic(args.intent, {**value, "status": "rejected", "retry_at": 0, "operator_note": args.note})
            tr.event({"kind": "publication_manual_retry", "intent": args.intent.stem})


if __name__ == "__main__":
    main()
