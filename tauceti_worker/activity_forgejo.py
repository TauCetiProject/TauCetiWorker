"""This host's fleet-authored Forgejo PRs, observed from the Forgejo API for the activity report.

The Forgejo `gh` wrapper publishes no creation receipt, so the collector reads the
repository's PRs instead. A PR belongs to this host when its branch ends in one of
this host's worker IDs (`roadmap/<slug>-fleet-<machine8>-<n>`). Rows are keyed by the
forge-qualified repository key, which never collides with GitHub's owner/name keys,
so GitHub numbers and Forgejo numbers count separately.

The first pass lists every PR (the backfill); later passes list only PRs updated since
the previous complete pass. Each pass reads the issue listing (state, merge and close
times) and fetches a PR once, when it is first seen, for its branch. A pass that runs out
of time resumes where it stopped, and a PR that cannot be read waits in a retry queue
(`forgejo_retries`) without holding up the others. Once a PR lands,
`measure` records its Lean LOC and review passes, which the GitHub state service
supplies for GitHub PRs.
"""

import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime

from tauceti_tools.forge import Forge, RepositoryRef
from tauceti_tools.survey_facts import SPEC

from . import net_connect

BORS_MERGED_PREFIX = "[Merged by Bors] - "
INTERVAL = 300
SLACK = 600
DEADLINE = 30
MAX_PAGES = 10_000  # far above the real listing: a listing that never ends must not be read forever
# Measurements of landed PRs: a per-pass time budget and batch, and the retry delay.
MEASURE_SECONDS = 10
MEASURE_LIMIT = 200
RETRY = 3600
# PRs whose details could not be read: a per-pass time budget and the longest delay between attempts.
RETRY_SECONDS = 10
RETRY_MAX = 86400
OUTAGE = 3  # consecutive failed PR reads that end a pass
UNREADABLE = (OSError, ValueError, KeyError, TypeError, AttributeError)
WORKER = re.compile(r"-(fleet-[0-9a-f]{8}-[0-9]+)$")


def repository(env):
    """The Forgejo repository a worker with this environment selects (the canonical one by default)."""
    origin = env.get("TAUCETI_FORGEJO_ORIGIN", "https://git.taucetiproject.org")
    return RepositoryRef(Forge("forgejo", origin), env.get("TAUCETI_FORGEJO_REPO", "TauCetiProject/TauCeti"))


def is_forgejo(repo):
    return repo.startswith("forgejo:")


def _get(repo, path, timeout=10):
    request = urllib.request.Request(
        repo.forge.api_url + "/repos/" + repo.name + path,
        headers={"Accept": "application/json", "User-Agent": "TauCetiWorker/1.0 (activity)"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except http.client.HTTPException as error:  # e.g. IncompleteRead: the response was cut short
        raise OSError(f"Forgejo response unreadable: {type(error).__name__}") from error


def _epoch(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() if value else None


class _Deadline(Exception):
    pass


def _read(repo, path, stop):
    left = stop - time.monotonic()
    if left <= 0:
        raise _Deadline
    try:
        # A socket timeout alone bounds only an idle read, not DNS or a trickling response.
        with net_connect.deadline(left):
            result = _get(repo, path, timeout=min(10, left))
    except OSError as error:
        if time.monotonic() >= stop:
            # Only a read given the full socket timeout can indicate an outage.
            raise _Deadline from (error if left >= 10 else None)
        raise
    if time.monotonic() >= stop:
        raise _Deadline
    return result


def _checkpoint(db, key):
    """The repository's listing checkpoint: `through`, `attempted` and the unfinished `pass`, if any.

    Checkpoints used to share one row. It moves to the repository it names or, if it names none, to
    the only repository whose PRs are recorded; otherwise nothing says whose it was, and it is dropped.
    """
    row = db.execute("SELECT value FROM meta WHERE key='forgejo_prs'").fetchone()
    if row:
        old = json.loads(row[0])
        seen = [r[0] for r in db.execute("SELECT DISTINCT repo FROM forgejo_prs LIMIT 2")]
        owner = old.pop("repo", None) or (seen[0] if len(seen) == 1 else None)
        if "backfill" in old:
            old["pass"] = dict(old.pop("backfill"), since=None)
        if owner:
            db.execute("INSERT OR IGNORE INTO meta VALUES (?,?)", ("forgejo_prs:" + owner, json.dumps(old)))
        db.execute("DELETE FROM meta WHERE key='forgejo_prs'")
    row = db.execute("SELECT value FROM meta WHERE key=?", ("forgejo_prs:" + key,)).fetchone()
    return json.loads(row[0]) if row else {}


def _save(db, key, state):
    """Commit the checkpoint together with the PR rows it covers, so neither survives without the other."""
    db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("forgejo_prs:" + key, json.dumps(state)))
    db.commit()


def _observation(item):
    """(state, landed) of a PR, from its issue-listing row or its own `/pulls/N` object."""
    pull = item.get("pull_request") or item
    merged = pull.get("merged") is True
    # The queue lands a PR by squash and closes it, unmerged, under the Bors title prefix.
    landed = (
        pull.get("merged_at")
        if merged
        else item["closed_at"]
        if item["state"] == "closed" and (item.get("title") or "").startswith(BORS_MERGED_PREFIX)
        else None
    )
    return "OPEN" if item["state"] == "open" else "MERGED" if merged else "CLOSED", _epoch(landed)


def _observe(db, key, number, observation, now):
    db.execute(
        "UPDATE prs SET state=?,landed=?,observed=?,checked=?,source='forgejo' WHERE repo=? AND number=?",
        (*observation, now, now, key, number),
    )


def _record(db, repo, machine, number, now, stop, issue=None):
    """Read a PR once for its owner and record it. Every field is parsed before the first write.

    Its state comes from its listing row `issue` or, on a retry, from the PR itself.
    """
    pull = _read(repo, f"/pulls/{number}", stop)
    # A landed PR's deleted branch survives only in the head label.
    match = WORKER.search(pull["head"].get("label") or pull["head"]["ref"])
    worker = match[1] if match and match[1].startswith("fleet-" + machine[:8] + "-") else None
    if worker:
        created, head = _epoch(pull["created_at"]), pull["head"]["sha"] or None
        observation = _observation(issue or pull)
        db.execute(
            "INSERT OR IGNORE INTO prs(repo,number,worker,scope,created,head) VALUES (?,?,?,?,?,?)",
            (repo.key, number, worker, machine, created, head),
        )
        _observe(db, repo.key, number, observation, now)
    db.execute("INSERT OR REPLACE INTO forgejo_prs VALUES (?,?,?)", (repo.key, number, worker))
    db.execute("DELETE FROM forgejo_retries WHERE repo=? AND number=?", (repo.key, number))


def _defer(db, key, number, now):
    """Queue a PR whose details could not be read, doubling its delay after each failure."""
    db.execute(
        """INSERT INTO forgejo_retries VALUES (?,?,1,?) ON CONFLICT(repo,number)
           DO UPDATE SET attempts=attempts+1,due=?+MIN(?,?*(1<<MIN(attempts,20)))""",
        (key, number, now + INTERVAL, now, RETRY_MAX, INTERVAL),
    )


def _list(db, repo, machine, now, state):
    """Advance the listing pass by up to DEADLINE seconds, committing each page with its checkpoint."""
    key = repo.key
    # A pass resumes one page before the page where the previous call stopped (a failed or slow page, or
    # the deadline), so a host that cannot finish in one call makes progress instead of rereading the
    # listing. The listing is newest-created first and `since` is fixed for the whole pass: a new or
    # newly updated PR only pushes rows to later pages (reread, not skipped), and the page of overlap
    # covers rows pulled earlier by up to a page of deleted PRs. A PR that changes during the pass is
    # read again by the next one, which starts from when this one began.
    current = state["pass"]
    query = {"type": "pulls", "state": "all", "limit": 50}
    if current["since"] is not None:
        query["since"] = datetime.fromtimestamp(current["since"], UTC).isoformat()
    stop = time.monotonic() + DEADLINE
    failures = 0
    reached = current["page"]
    # If overlap and target cannot fit in one budget, read the target first and
    # persist the outstanding overlap check before advancing (even at EOF).
    page = reached if current.get("direct") else max(1, reached - 1)
    while page <= MAX_PAGES:
        verifying = "verify" in current
        if verifying:
            page = current["verify"]
        current["page"] = max(page, reached)  # a failed overlap page never moves the checkpoint back
        try:
            rows = _read(repo, "/issues?" + urllib.parse.urlencode(dict(query, page=page)), stop)
        except _Deadline:
            if page == reached and page > 1:
                current["direct"] = True
            raise
        if not isinstance(rows, list):  # only an empty list ends the listing
            raise ValueError("malformed listing")
        for issue in rows:
            number = issue["number"]
            owner = db.execute("SELECT worker FROM forgejo_prs WHERE repo=? AND number=?", (key, number)).fetchone()
            if owner and owner[0] is None:
                continue
            queued = db.execute("SELECT 1 FROM forgejo_retries WHERE repo=? AND number=?", (key, number)).fetchone()
            if owner:
                try:
                    _observe(db, key, number, _observation(issue), now)
                    db.execute("DELETE FROM forgejo_retries WHERE repo=? AND number=?", (key, number))
                except UNREADABLE:  # this row is malformed, which says nothing about Forgejo's PR reads
                    if not queued:  # listing it again must not postpone its retry
                        _defer(db, key, number, now)
                continue
            if queued:
                continue  # _retry reads its current state when it is due
            started_read = time.monotonic()
            try:
                _record(db, repo, machine, number, now, stop, issue)
                failures = 0
            except _Deadline:
                # A trickling detail can exhaust every pass on this same row.
                if stop - started_read >= 10 or current.get("interrupted_detail") == number:
                    _defer(db, key, number, now)
                    current.pop("interrupted_detail", None)
                else:
                    current["interrupted_detail"] = number
                raise
            except UNREADABLE as error:
                _defer(db, key, number, now)
                failures += 1
                if failures == OUTAGE:  # Forgejo, not these PRs, is failing
                    raise OSError("consecutive PR reads failed") from error
        if verifying:
            current.pop("verify")
            end = current.pop("end", False)
            # With a full overlap, require an empty page bracketed by matching
            # predecessor reads. A row can move across that boundary in either
            # direction between calls. A short predecessor already covers it.
            if end:
                boundary = [row["number"] for row in rows]
                if len(rows) < query["limit"] or current.get("boundary") == boundary:
                    break
                current["boundary"] = boundary
            page = reached if end else reached + 1
            # Rows may have moved back into the target while its predecessor
            # was being checked. Cover it after the next page, including EOF.
            current["direct"] = True
            if page <= MAX_PAGES:
                current["page"] = page
        elif current.pop("direct", False):
            if rows:
                current.pop("boundary", None)
            current["verify"] = page - 1
            reached = page
            current["end"] = not rows
        elif not rows:
            break
        else:
            page += 1
        _save(db, key, state)
    else:
        raise ValueError("unbounded listing")  # the page cap is not the end of the listing
    # The next pass starts from when this one began, not when it ended.
    started = state.pop("pass")["started"]
    state["through"] = started
    # A complete listing shows every other PR unchanged up to when the pass began, except those whose
    # latest state is still unread.
    db.execute(
        "UPDATE prs SET observed=MAX(COALESCE(observed,0),?),checked=MAX(COALESCE(checked,0),?) "
        "WHERE repo=? AND landed IS NULL AND state IS NOT 'CLOSED' "
        "AND number NOT IN (SELECT number FROM forgejo_retries WHERE repo=?)",
        (started, started, key, key),
    )


def _retry(db, repo, machine, now):
    """Read queued PRs that are due, within their own budget so that a long pass cannot starve them."""
    stop = time.monotonic() + RETRY_SECONDS
    due = db.execute(
        "SELECT number FROM forgejo_retries WHERE repo=? AND due<=? ORDER BY due,number", (repo.key, now)
    ).fetchall()
    failures = 0
    for index, (number,) in enumerate(due):
        try:
            _record(db, repo, machine, number, now, stop)
            failures = 0
        except _Deadline:
            if index:
                return  # A later call reads this PR with a fresh budget.
            _defer(db, repo.key, number, now)  # Not even a whole budget suffices.
        except UNREADABLE:
            _defer(db, repo.key, number, now)
            failures += 1
        db.commit()
        if failures == OUTAGE:
            return


def refresh(db, machine, now, errors, env):
    repo = repository(env)
    key = repo.key
    db.execute("CREATE TABLE IF NOT EXISTS forgejo_prs(repo TEXT,number INTEGER,worker TEXT,PRIMARY KEY(repo,number))")
    db.execute(
        "CREATE TABLE IF NOT EXISTS forgejo_retries"
        "(repo TEXT,number INTEGER,attempts INTEGER,due REAL,PRIMARY KEY(repo,number))"
    )
    state = _checkpoint(db, key)
    # Earlier versions could record an owned PR's owner without its prs row: read such a PR again.
    orphans = """FROM forgejo_prs WHERE repo=? AND worker IS NOT NULL AND NOT EXISTS
        (SELECT 1 FROM prs WHERE prs.repo=forgejo_prs.repo AND prs.number=forgejo_prs.number)"""
    db.execute("INSERT OR IGNORE INTO forgejo_retries SELECT repo,number,0,? " + orphans, (now, key))
    db.execute("DELETE " + orphans, (key,))
    # An unfinished pass continues at once; finished passes, and incremental ones that failed, are spaced.
    current = state.get("pass")
    if (current and not current.get("failed")) or now - state.get("attempted", 0) >= INTERVAL:
        if not current:
            since = state["through"] - SLACK if state.get("through") else None
            state["pass"] = current = {"started": now, "since": since, "page": 1}
        current.pop("failed", None)
        state["attempted"] = now
        try:
            _list(db, repo, machine, now, state)
        except _Deadline:
            pass  # The next call resumes at this page.
        except UNREADABLE:
            errors.append("Forgejo PR observations unavailable; retaining last-known data")
            current["failed"] = current["since"] is not None
    _save(db, key, state)
    # Due retries run even after a failed listing: a page that stays broken must not hold them up.
    _retry(db, repo, machine, now)


SAFE = 2**53 - 1  # The state service's counters are JSON-safe integers.


def _pages(repo, path, stop):
    rows = []
    for page in range(1, 1000):
        batch = _read(repo, f"{path}?limit=50&page={page}", stop)
        if not batch:
            return rows
        rows.extend(batch)
    raise ValueError("unbounded listing")


def lean_loc(pull, files):
    """Lean lines of a PR's file listing, if it accounts for the PR's whole diff."""
    if (
        sum(f["additions"] for f in files) != pull["additions"]
        or sum(f["deletions"] for f in files) != pull["deletions"]
    ):
        return None  # A truncated listing must not pass for an exact count.
    lean = [f for f in files if f["filename"].endswith(".lean")]
    return dict(added=sum(f["additions"] for f in lean), deleted=sum(f["deletions"] for f in lean))


def review_passes(comments, head):
    """The scoreboards' cumulative round counters, reduced as the GitHub state service does."""
    count = boards = 0
    current = False
    for comment in comments:
        body = comment.get("body") or ""
        found = re.findall(SPEC["meta_pattern"], body)
        if SPEC["scoreboard"] not in body or not found:
            continue
        try:
            meta = json.loads(found[-1])
        except ValueError:
            continue  # An unparsable scoreboard carries no counter.
        if not isinstance(meta, dict) or meta.get("mode") == "init":
            continue
        value = meta.get("round")
        if type(value) is not int or not 0 <= value <= SAFE:
            return None
        count += value
        if count > SAFE:
            return None
        boards += 1
        current = current or bool(head and meta.get("head_sha") == head)
    return count if boards and current else None


def measure(db, now, errors, env):
    """Record LOC and review passes for this host's landed Forgejo PRs.

    The GitHub state service supplies these for GitHub PRs. Each landed PR costs a few
    reads, once: its final head and diff totals, its file listing and its comments.
    PRs never attempted come first; an incomplete or failed measurement is retried
    after RETRY seconds, oldest attempt first, so no PR blocks the others.
    """
    repo = repository(env)
    key = repo.key
    stop = time.monotonic() + MEASURE_SECONDS
    due = db.execute(
        """SELECT p.number,p.head FROM prs p LEFT JOIN pr_review_counts c ON c.repo=p.repo AND c.number=p.number
           WHERE p.repo=? AND p.landed IS NOT NULL AND (
             c.repo IS NULL OR c.head IS NOT p.head
             OR ((c.count IS NULL OR NOT EXISTS (SELECT 1 FROM pr_loc l
                    WHERE l.repo=p.repo AND l.number=p.number AND l.head=p.head))
                 AND c.checked<?))
           ORDER BY c.repo IS NOT NULL AND c.head IS p.head, c.checked, p.landed DESC LIMIT ?""",
        (key, now - RETRY, MEASURE_LIMIT),
    ).fetchall()
    for index, (number, head) in enumerate(due):
        loc = count = None
        unavailable = False
        try:
            pull = _read(repo, f"/pulls/{number}", stop)
            head = pull["head"]["sha"] or head
            loc = lean_loc(pull, _pages(repo, f"/pulls/{number}/files", stop))
            # Forgejo returns all of an issue's comments at once; it ignores paging here.
            count = review_passes(_read(repo, f"/issues/{number}/comments", stop), head)
        except _Deadline as error:
            if index:
                return  # A later pass measures this PR with a fresh budget.
            # Not even a whole pass suffices: back off as for a failure rather than block the others.
            unavailable = isinstance(error.__cause__, OSError)
        except urllib.error.HTTPError:
            pass  # This PR's reads failed; retry it later without blocking the others.
        except OSError:
            unavailable = True
        except (ValueError, KeyError, TypeError, AttributeError):
            pass  # This PR's data is malformed; retry it later.
        db.execute("UPDATE prs SET head=? WHERE repo=? AND number=? AND head IS NOT ?", (head, key, number, head))
        if loc is not None:
            db.execute(
                "INSERT OR REPLACE INTO pr_loc VALUES (?,?,?,?,?,?)",
                (key, number, head, loc["added"], loc["deleted"], now),
            )
        db.execute(
            "INSERT OR REPLACE INTO pr_review_counts(repo,number,head,count,observed,checked,basis) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                key,
                number,
                head,
                count,
                now if count is not None else None,
                now,
                "scoreboard-round-counters" if count is not None else "unavailable",
            ),
        )
        if unavailable:
            errors.append("Forgejo PR measurements unavailable; normal refresh will retry")
            return
        if time.monotonic() >= stop:
            return
