# Parked roadmap commits

A roadmap round is all-or-nothing: whatever it leaves unpushed is discarded by the next round's
checkout preparation. Parking is the one exception, for a narrow case: the round's commit is
finished, but the shared local verification stops in its `sources` phase on a file the commit does
not change, a fault in the installed guard or in `main` rather than in the work. On 3–4 Dec 2026
two rounds were lost this way to a TauCetiTools guard that rejected `set_option doc.verso true`
already on `main`.

Code: `tauceti_worker/roadmap_parking.py`, wired into `work_units.do_roadmap`. Prompts: the
parking paragraph in `prompts/roadmap.md` (both variants) and `prompts/roadmap-resume.md`.

## When it applies

Only host (non-Bubble) roadmap rounds with no target list, `--source`, umbrella or cross-source
inventory, since those constraints are not re-checked when a parked commit resumes. A `--goal`
round whose lists branch is unavailable falls back to an ordinary round in one of the goal's
areas and resumes only parked work from that fallback area.

Capture also needs a concrete host area: a pin, a Fleet focus, a goal fallback, or the area a
default/`auto` round drew. An empty or `any` round leaves the choice to the agent and does not
park.

## Capture

An eligible fresh authoring round with a concrete host area gets its own empty handoff directory
under `<state>/roadmap-parking/handoff/`. The agent commits as it would before pushing, writes its
PR body to that round's `body.md` and the blocking diagnostic to `reason.txt`. If the handoff
cannot be prepared, capture is disabled for that round and the round still runs. Unused empty
handoff directories are removed at the end of the round. After a round that published nothing,
the worker keeps the commit only if all hold:

- the checkout is clean and on this worker's `roadmap/<slug>-<worker>` branch, exactly one commit on
  the round's prepared base, changing only `TauCeti/` files;
- the body is nonempty and carries exactly one `tauceti-target` marker, counted as occurrences
  rather than distinct keys;
- the recorded designated area is the concrete roadmap the host pinned or drew. The body is not
  parsed for an area. A wildcard such as `any` is never stored;
- the marker's target id passes the shared target-slug check;
- the worker's own run of the `sources` phase (TauCetiTools, isolated Python; seconds, no build)
  fails, every output line is a recognised finding or progress line, and every cited file is a
  tracked library file on the base that the commit does not change.

It then stores, for each changed `TauCeti/` path, the base blob id (or `absent`), the post-image
mode, and the full post-image bytes, plus `message.txt` taken from the raw commit object,
`body.md`, and a SHA-256 of that canonical manifest, under
`<state>/roadmap-parking/parked/<id>/`. Capture reads blobs with `git cat-file` and `git ls-tree`.
Records in an earlier format, or whose digest, branch, head, citations or launch counter are
damaged, are quarantined. A missing `checked_at` is treated as oldest and does not quarantine
the record.

## Resume

At the start of an eligible round, before authoring, the worker looks for parked records only when
the parked directory can be read and holds at least one record. An unreadable directory is logged
and the round authors fresh work. It takes at most one record due for a recheck (hourly). A goal
fallback is restricted to the area it drew. Resume uses the scope already selected for the round,
not the area a later authoring draw chose for the ordinary prompt. A focused or pinned round
resumes only records whose designated area is that pin. A global round without a goal keeps to
the current core selection: both the designated area and the target focus must be current core
areas. `--all-roadmaps`, or a repository that marks no roadmap core, leaves every area eligible.
A global round does not gain a Fleet exception or a README-prerequisite exception at resume time.
The effective skip list applies to both the designated area and the target focus; an explicit pin
still overrides the skip of that pinned area.

Without launching an agent it checks that no open or merged pull request carries the marker. One
merged listing is used for both the marker check and coverage. A truncated listing that cannot
prove absence defers the record and records the recheck time. Among records eligible for this
round's scope, the worker picks the one with the oldest `checked_at` (a missing time counts as
oldest; ties break by directory name). A record is ineligible when it is expired, exhausted,
superseded or published, even if moving it to `expired/` failed; an existing retirement reason
is never overwritten. `checked_at` is written before the duplicate check and the guard. If that
write fails, the record is skipped for this process and the next candidate is tried. A merged
partial marker does not complete the target, matching target-list semantics. The first eligible
superseded record ends the scan and the round authors fresh work. The worker verifies the digest
and retires the record as published when a publication ref or remote branch for it already
exists. It resumes only when every captured path on current main still has the captured base
mode and blob, or is still absent. If main already equals the authored result, mode included,
the record is retired as integrated. Any other change, including a deletion, a mode change or
an edit of a touched file, retires the record as superseded. The commit is then built with a
temporary index, `hash-object`, `write-tree` and `commit-tree`. Resume Git commands disable
hooks and system attributes, and the worktree is rewritten from the raw blobs. After checkout
and again immediately before launch, HEAD must be that commit, exactly one commit on main, with
a clean index and worktree. It reruns `sources` and takes
the authoring claim. Holds for the designated area and focus are read before the resume branch is
checked out. A claim-namespace lookup failure keeps the record and continues to ordinary
authoring. If a resume is abandoned after the claim is taken, that claim is released before
fresh authoring. Everything between checking out the resume branch and the agent launch restores
the prepared checkout on failure (the round stops if that cannot be confirmed). If all pass, the
commit gets a fresh local branch and the agent runs
`prompts/roadmap-resume.md`: full local verification on current `main`, then the usual
`git-safe-push` and `gh-safe-pr-create`. The launch is charged when that resume is prepared. Only
an `AdmissionUnavailable` or `AgentLaunchUnavailable` raised before the agent process starts
refunds the attempt and restores the prepared checkout. A returned refusal, a guardian exit, or a
failure after the process starts stays charged; the two-launch cap and seven-day expiry bound
that cost. Damaged records are quarantined, not resumed. Older records whose stored area is a
wildcard are left for manual recovery. A snapshot digest is mandatory.

## Trust model

The worker's own checkout and local Git configuration (hooks, filters, attributes, smudge/clean,
core.* settings) are trusted. Resume does not defend against a hostile local Git setup.

## Limits and recovery

A record gets two agent launches and lives seven days. Only a typed pre-start refusal raised
before the agent process starts is refunded. A returned refusal costs an attempt. Records that expire, run out of launches, no longer apply, are already on
main, are superseded by an open or merged pull request, or have been published move to
`<state>/roadmap-parking/expired/<id>/` with a `retired_because` field; damaged records move to
`<state>/roadmap-parking/quarantine/<id>/`. Nothing is deleted. To recover one by hand, write
each stored post-image onto `main` only where the base blob still matches, commit with
`message.txt`, and use its `body.md`.

## Known limitations

- R7-3: a failed or racing branch lookup can overwrite an existing resume ref.
- R7-4: a directory replacing a captured file, or the reverse, is not compared as a tree change.
- R7-5: a malformed stored resume branch can abort the round instead of quarantining that record.
- R7-6: a surviving `refs/tauceti/published/push/` ref is not treated as publication evidence.
- R7-7: publication checks guess retry branch names instead of using the recorded attempts.
- R7-8: a very large snapshot is read in full before age, scope and cooldown are applied.
- R7-9: replay reads snapshot bytes again after the digest check.
- R7-10: the stored designated area is not covered by the snapshot digest.
- R7-11: a commit message in a non-UTF-8 encoding can change subject when replayed.
- R7-12: capture still reads a shortened branch name, and a raw-byte branch can be quarantined later.
- R4-4: a fault-injected exception can misreport a started process as a pre-start failure and refund it.
- R4-9: stored citations are checked only for non-blank strings.
- F1: a repository filter that errors on an unrelated tracked file can abort a resume or restore.
- F2: after a still-red guard, restoring a path that changed type (file↔directory or a symlink) can fail and stop fresh authoring for that round.
