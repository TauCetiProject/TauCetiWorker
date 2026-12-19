"""Route familiar gh operations inside a selected Forgejo worker round."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from tauceti_tools.forge import ForgeError, Unsupported


def execute(args, source, *, cwd=None):
    env = dict(
        os.environ,
        TAUCETI_SOURCE_BINDING=json.dumps(source.identity.record()),
        TAUCETI_FORGEJO_TOKEN_FILE=str(source.token_file),
        TAUCETI_FORGEJO_ORIGIN=source.repository.forge.url,
    )
    # -P: the working directory may be an untrusted PR checkout, which must
    # never shadow this runtime's own modules on sys.path.
    return subprocess.run(
        [sys.executable, "-P", "-m", "tauceti_worker.source_cli", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )


def load_source():
    from tauceti_tools.ci_candidate import RepositoryIdentity
    from tauceti_tools.forge import Forgejo
    from tauceti_tools.git_credentials import read_private_token

    from .forgejo_worker import ForgejoWorkerSource

    identity = RepositoryIdentity.parse(json.loads(os.environ["TAUCETI_SOURCE_BINDING"]))
    if identity.repository.forge.url != os.environ["TAUCETI_FORGEJO_ORIGIN"]:
        raise ValueError("Forgejo credential origin differs from the selected source")
    path = Path(os.environ["TAUCETI_FORGEJO_TOKEN_FILE"])
    token = read_private_token(path)
    source = ForgejoWorkerSource(identity, Forgejo(identity.repository.forge, token=token), token_file=path)
    # Live on every call: it proves the token still reads this exact repository (native ID,
    # not archived), so a revoked token or a reused name fails before any read or write.
    source.validate_binding()
    expected = os.environ.get("TAUCETI_FORGEJO_USER_ID")
    if expected is not None and verified_actor(source) != expected:
        raise ValueError("Forgejo actor differs from the selected worker")
    return source


def verified_actor(source):
    """The credential's native actor ID, from the host-shared `GET /user` answer.

    Every agent `gh` call is a new process; ForgejoReadSource.authenticated_actor shares a
    successful answer per credential, and the live binding check in load_source still proves the
    token works on every call."""
    actor = source.authenticated_actor()
    return None if actor is None else str(actor.principal.native_id)


def checkout(args, source):
    parser = argparse.ArgumentParser(prog="gh pr checkout")
    parser.add_argument("number", type=int)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--branch", "-b")
    parser.add_argument("--repo", "-R")
    opts = parser.parse_args(args)
    if opts.repo and opts.repo not in (
        source.repo,
        source.repository.url,
        urlsplit(source.repository.forge.url).netloc + "/" + source.repo,
    ):
        raise ValueError("checkout repository differs from selected source")
    row = source.api.pull(source.repository, opts.number)
    head = row["head"]
    from tauceti_tools.forge import RepositoryRef

    repository = RepositoryRef(source.repository.forge, head["repo"]["full_name"])
    sha, remote_branch = head["sha"], head["ref"]

    # Round worktrees share one repository, so each worker names its own local branch.
    branch = opts.branch if opts.branch is not None else remote_branch
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("PR checkout requires an exact commit")
    for name in {remote_branch, branch}:
        subprocess.run(["git", "check-ref-format", "--branch", name], check=True, capture_output=True)
    subprocess.run(
        ["git", "fetch", "--no-tags", repository.clone_url, "refs/heads/" + remote_branch],
        check=True,
        capture_output=True,
        timeout=60,
    )
    fetched = subprocess.check_output(["git", "rev-parse", "FETCH_HEAD"], text=True).strip()
    if fetched != sha:
        raise ValueError("Forgejo PR head changed during checkout")
    command = ["git", "checkout", "-B", branch, sha]
    if opts.force:
        command.insert(2, "--force")
    subprocess.run(command, check=True, capture_output=True)
    # gh checkout normally establishes the PR branch's tracking destination.
    subprocess.run(["git", "config", "branch." + branch + ".remote", repository.clone_url], check=True)
    subprocess.run(["git", "config", "branch." + branch + ".merge", "refs/heads/" + remote_branch], check=True)
    return 0


# PR fields the issue index carries. Forgejo renders an issue row without the git work (head,
# base and diff stat) it does for each row of a pull listing.
INDEX_FIELDS = frozenset(
    {"number", "title", "body", "url", "state", "labels", "author", "createdAt", "updatedAt", "closedAt", "mergedAt"}
)


def list_command(command, source):
    """`gh pr list --json` without a native pull listing, when its fields allow.

    Agents list every open PR (often with `--limit 1000`) and the merged ones to avoid duplicate
    work, and each native pull listing costs Forgejo seconds of git work per page. Open PRs come
    from the host's shared survey inventory; other states, or fields it lacks, from the issue
    index, where "merged" includes PRs the queue landed. Filters, other fields and plain-text
    output go to Tools as before (None).
    """
    from tauceti_tools.forge import Incomplete
    from tauceti_tools.forge_read import project, pull_record

    from .github import BORS_MERGED_PREFIX

    options = command.options
    if command.args or "json" not in options or set(options) - {"json", "jq", "limit", "state", "repo"}:
        return None
    host_repo = urlsplit(source.repository.forge.url).netloc + "/" + source.repo
    # Only an explicitly selected source repository: without one, Tools picks the repository of
    # the working directory's checkout, which may be another.
    if (options.get("repo") or os.environ.get("GH_REPO")) not in (source.repo, source.repository.url, host_repo):
        return None
    fields, state, limit = options["json"].split(","), options.get("state", "open"), int(options.get("limit", "30"))
    inventory = set(source.inventory_fields) if state == "open" else set()
    # `url` follows from the number (as Tools derives it), so a current shared inventory answers it
    # beside fields only the inventory holds, as agents often ask, instead of a native listing of
    # its own. Such a request never refreshes the inventory: a bounded `--limit 30` would then page
    # every open PR. Fields the issue index answers keep that cheaper read.
    derived = (
        state == "open" and "url" in fields and set(fields) <= {*inventory, "url"} and not set(fields) <= INDEX_FIELDS
    )
    if state == "open" and set(fields) <= inventory or derived:
        from . import github_transport as transport
        from .source_survey import discovery_inventory

        source.shared_inventory = True
        # The inventory keeps PR-number order (a corrected row is reinserted by number), which is
        # gh's newest-first order: only imported PRs can be created out of number order, and the
        # native listing of every open PR showed none (21 Nov: no inversion among 1,272).
        fallback = {}
        try:
            with transport.read_context(cache_only=derived):
                rows = discovery_inventory(source, fallback=fallback)
        except transport.CacheOnlyMiss:
            return None  # Tools lists these fields natively, as before
        if rows is None:
            raise ForgeError("Forgejo open inventory unavailable")
        if "age" in fallback:
            # A last good listing may miss PRs opened since: an agent checking whether a target is
            # claimed must defer, not read it as current.
            print(
                f"gh: the Forgejo open-PR listing is unavailable (only a {int(fallback['age'])} s old copy); "
                "it may miss PRs opened since. Do not poll it: treat a target you were checking as possibly "
                "claimed and choose other work",
                file=sys.stderr,
            )
            raise ForgeError("Forgejo open inventory is a fallback copy")
        if "url" in fields:
            rows = [{**row, "url": source.repository.pull_url(row["number"])} for row in rows]
    elif state in ("open", "closed", "merged", "all") and set(fields) <= INDEX_FIELDS:
        from urllib.parse import urlencode

        rows, seen = [], set()
        query = urlencode({"type": "pulls", "state": "closed" if state == "merged" else state})
        for batch in source.api.pages(f"repos/{source.repo}/issues?{query}"):
            for issue in batch:
                pull = issue.get("pull_request") if isinstance(issue, dict) else None
                if not isinstance(pull, dict) or not isinstance(pull.get("merged"), bool):
                    raise Incomplete("issue index did not identify a PR")
                # The queue lands a PR by squashing it and closing it unmerged under the Bors
                # prefix (as ForgejoWorkerSource.merged_prs counts landings), so natively merged
                # PRs are rare here and "merged" means landed. Landed PRs are not "closed".
                landed = pull["merged"] or (
                    issue.get("state") == "closed" and str(issue.get("title") or "").startswith(BORS_MERGED_PREFIX)
                )
                if issue["number"] in seen or state in ("closed", "merged") and landed != (state == "merged"):
                    continue
                seen.add(issue["number"])
                merged_at = pull.get("merged_at") or (issue.get("closed_at") if landed else None)
                rows.append(pull_record({**issue, "merged": landed, "merged_at": merged_at}, source.repository, fields))
                if len(rows) == limit:
                    break
            if len(rows) == limit:
                break
    else:
        return None
    rendered = json.dumps([project(row, fields) for row in rows[:limit]], ensure_ascii=False) + "\n"
    if options.get("jq"):
        if options["jq"].startswith("-"):
            return None  # Tools explains this
        result = subprocess.run(["jq", "-r", options["jq"]], input=rendered, text=True, capture_output=True)
        sys.stdout.write(result.stdout)
        sys.stderr.write(result.stderr)
        return result.returncode
    sys.stdout.write(rendered)
    return 0


def api_command(command, source):
    """Only worker-specific thread reads and comment writes bypass shared routing."""
    options = command.options
    endpoint = command.args[0].lstrip("/")
    prefix = "repos/" + source.repo
    if endpoint != "user" and not (endpoint == prefix or endpoint.startswith(prefix + "/")):
        return None
    if options.get("hostname") and options["hostname"] != urlsplit(source.repository.forge.url).netloc:
        return None
    data = {}
    for flag in ("raw_field", "field"):
        for item in options.get(flag, []):
            key, separator, value = item.partition("=")
            if not separator:
                raise ValueError("API fields require key=value")
            if flag == "field" and value.startswith("@"):
                value = Path(value[1:]).read_text()
            data[key] = value
    if options.get("input"):
        with open(options["input"]) as stream:
            data.update(json.load(stream))
    method = options.get("method", "POST" if data else "GET").upper()
    path = endpoint.split("?", 1)[0]
    comments = re.fullmatch(re.escape(prefix) + r"/pulls/([1-9][0-9]*)/comments", path)
    reply = re.fullmatch(re.escape(prefix) + r"/pulls/([1-9][0-9]*)/comments/([1-9][0-9]*)/replies", path)
    if comments and method == "GET":
        value = source.review_comments(int(comments[1]))
        if value is None:
            raise ForgeError("Forgejo review comments unavailable")
    elif reply and method == "POST":
        from .source_publication import reply_to_finding

        value = reply_to_finding(source, int(reply[1]), int(reply[2]), data["body"])
    elif method == "GET":
        # Tools owns REST read projection, bounds and synthetic pagination. In
        # particular, native issue comments do not accept page/limit parameters.
        return None
    elif re.fullmatch(re.escape(prefix) + r"/issues(?:/[1-9][0-9]*/comments|/comments/[1-9][0-9]*)", path):
        if method not in ("POST", "PATCH", "DELETE"):
            raise Unsupported("unsupported comment operation")
        value = source.api.request(method, endpoint, data or None)
    else:
        return None
    rendered = json.dumps(value)
    if options.get("jq"):
        result = subprocess.run(["jq", "-r", options["jq"]], input=rendered, text=True, capture_output=True)
        if result.returncode:
            raise ValueError("jq filter failed")
        rendered = result.stdout.rstrip()
    if options.get("include"):
        print("HTTP/1.1 200 OK\n")
    if not options.get("silent"):
        print(rendered)
    return 0


# Agents read these on stderr. After an unavailable or ambiguous answer they used to loop on `gh`
# for half a session (ref-441), so each message is final and says what to do instead.
DO_NOT_RETRY = (
    "Forgejo did not answer. Do not retry this in a loop or sleep and poll: try it at most once more "
    "later in the round, and if Forgejo is still unavailable, finish without it and say so in your report."
)
UNCONFIRMED_WRITE = (
    "Forgejo did not confirm this write, so it may or may not have taken effect. Check once with a read "
    "before writing again; do not loop or poll."
)
CREATE_UNKNOWN = (
    "Do not run it again or poll for the PR. Finish the round and report the pushed branch and that its "
    "PR could not be confirmed: after the round the worker looks the branch's PR up itself."
)
# Seconds to wait before each lookup of the branch's PR after an unconfirmed create, and the time
# after which no further lookup starts. The first lookup that answers settles it.
SETTLE_WAITS = (5, 15)
SETTLE_BUDGET = 30
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,254}")


def _head(command, source):
    """The (owner, branch, base) of a `gh pr create` on this source, or None when it is not one.

    A head without an owner is a branch of the base repository, as Forgejo reads it."""
    options = command.options
    host_repo = urlsplit(source.repository.forge.url).netloc + "/" + source.repo
    selected = str(options.get("repo") or os.environ.get("GH_REPO") or "")
    # Only a PR on this source: the lookup reads this repository's PRs, not the one named.
    if selected.casefold() not in {name.casefold() for name in (source.repo, source.repository.url, host_repo)}:
        return None
    owner, separator, branch = str(options.get("head") or "").rpartition(":")
    if not separator:
        owner = source.repo.split("/", 1)[0]
    base = options.get("base")
    if not _NAME.fullmatch(owner) or not _NAME.fullmatch(branch) or base is not None and not _NAME.fullmatch(base):
        return None
    return owner, branch, base


def _lookup(source, head):
    """The open PR number from `head` to its base; 0 when Forgejo shows none, None when it cannot say."""
    owner, branch, base = head
    fields = ["number", "headRefName", "headRepositoryOwner", "baseRefName"]
    started = time.monotonic()
    for wait in SETTLE_WAITS:
        if time.monotonic() - started > SETTLE_BUDGET:
            break
        time.sleep(wait)
        try:
            rows = source._fields_reader(fields).pulls(source.repository, fields, state="open", head=branch)
        except (ForgeError, ValueError, OSError):
            continue
        matches = {
            row.get("number")
            for row in rows
            if row.get("headRefName") == branch
            and str((row.get("headRepositoryOwner") or {}).get("login", "")).casefold() == owner.casefold()
            and (base is None or row.get("baseRefName") == base)
        }
        if len(matches) == 1 and type(number := next(iter(matches))) is int and number > 0:
            return number
        return 0 if not matches else None
    return None


def create_command(command, args, source, environment):
    """`gh pr create` that settles an unconfirmed outcome itself, so the agent never has to.

    Forgejo can create a PR and lose its answer (AmbiguousWrite), and refuses a second open PR
    for the same head and base (409). Either way the branch's open PR to that base says what
    happened, and the answer printed is final: the PR's URL, "not created, run it once more", or
    "unknown, finish the round". This never repeats the create: a repeat goes through
    gh-safe-pr-create again, with its lease and marker checks."""
    from tauceti_tools.forge import AmbiguousWrite
    from tauceti_tools.forge_cli import run

    try:
        return run(args, environment=environment)
    except Unsupported:
        raise
    except ForgeError as error:
        failure = error
    ambiguous = isinstance(failure, AmbiguousWrite)
    head = _head(command, source) if ambiguous or failure.status == 409 else None
    if head is None:
        raise failure
    number = _lookup(source, head)
    name = f"{head[0]}:{head[1]}"
    if number:
        note = "Forgejo did not confirm this create, but" if ambiguous else "Forgejo refused this create because"
        print(f"gh: {note} PR #{number} from {name} is open. Do not create it again.", file=sys.stderr)
        print(source.repository.pull_url(number))
        return 0
    if not ambiguous:
        raise failure
    if number == 0:
        print(
            f"gh: Forgejo did not confirm this create, and it shows no open PR from {name}: the PR was not "
            "created. Run the same command once more; if that fails too, do not keep trying: finish the "
            "round and report the pushed branch and that its PR could not be opened.",
            file=sys.stderr,
        )
        return 1
    print(
        f"gh: Forgejo did not confirm this create and could not say whether a PR from {name} is open. "
        + CREATE_UNKNOWN,
        file=sys.stderr,
    )
    return 1


def explain(error):
    """The final stderr line for a failed source operation: never raw request context."""
    from tauceti_tools.forge import AmbiguousWrite

    status = getattr(error, "status", None)
    if isinstance(error, AmbiguousWrite):
        return f"gh: source operation unconfirmed (AmbiguousWrite). {UNCONFIRMED_WRITE}"
    if isinstance(error, ForgeError) and status == 404:
        return (
            "gh: not found on Forgejo (HTTP 404). Forgejo PR numbers are not GitHub's: a GitHub PR or issue "
            "number names nothing here, or another object. Retrying returns the same answer."
        )
    if isinstance(error, ForgeError) and status and 400 <= status < 500 and status != 429:
        return f"gh: Forgejo refused this request (HTTP {status}). Retrying returns the same answer."
    if isinstance(error, (ForgeError, OSError, subprocess.SubprocessError)):
        return f"gh: source operation unavailable ({type(error).__name__}). {DO_NOT_RETRY}"
    return f"gh: source operation unavailable ({type(error).__name__})"


def main(argv=None):
    from .round_phases import timed

    # The agent's `gh` against Forgejo and the worker's own source commands both come through here.
    with timed("forgejo"):
        return _main(argv)


def _main(argv=None):
    from tauceti_tools.forge_cli import run
    from tauceti_tools.forge_command import parse_command

    args = list(sys.argv[1:] if argv is None else argv)
    try:
        source = load_source()
        if args[:2] == ["pr", "checkout"]:
            return checkout(args[2:], source)
        command = parse_command(args)
        if command.key == ("pr", "list"):
            result = list_command(command, source)
            if result is not None:
                return result
        if command.group == "api":
            result = api_command(command, source)
            if result is not None:
                return result
        # Qualify content explicitly. Shared roadmap/tool and CI destinations keep
        # their independently configured GitHub identities.
        host_repo = urlsplit(source.repository.forge.url).netloc + "/" + source.repo
        for index, value in enumerate(args[:-1]):
            if value in ("--repo", "-R") and args[index + 1] == source.repo:
                args[index + 1] = host_repo
        if command.group == "api":
            endpoint = command.args[0].lstrip("/").split("?", 1)[0]
            prefix = "repos/" + source.repo
            if not command.options.get("hostname") and (endpoint == prefix or endpoint.startswith(prefix + "/")):
                args.extend(["--hostname", urlsplit(source.repository.forge.url).netloc])
        configuration = os.environ.get("TAUCETI_SOURCE_GH_CONF")
        if not configuration:
            raise ValueError("Forgejo gh routing configuration unavailable")
        environment = dict(os.environ, TAUCETI_CONF=configuration)
        if command.key == ("pr", "create"):
            return create_command(command, args, source, environment)
        return run(args, environment=environment)
    except Unsupported as error:
        # Adapter policy diagnostics are safe, local explanations (for example
        # unsupported fields), unlike raw transport/request failure context.
        print(f"gh: {error}", file=sys.stderr)
        return 1
    except (ForgeError, ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
        # Never print raw Git or HTTP diagnostics carrying request context.
        print(explain(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
