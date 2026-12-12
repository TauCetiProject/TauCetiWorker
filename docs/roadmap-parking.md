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
inventory, since those constraints are not re-checked when a parked commit resumes.

## Capture

The agent commits as it would before pushing, writes its PR body to the round's handoff directory
(`<state>/roadmap-parking/handoff/body.md`) and the blocking diagnostic to `reason.txt`. After a
round that published nothing, the worker keeps the commit only if all hold:

- the checkout is clean and on this worker's `roadmap/<slug>-<worker>` branch, exactly one commit on
  the round's prepared base, changing only `TauCeti/` files;
- the body carries exactly one `tauceti-target` marker;
- the worker's own run of the `sources` phase (TauCetiTools, isolated Python; seconds, no build)
  fails, every output line is a recognised finding or progress line, and every cited file is a
  tracked library file on the base that the commit does not change.

It then stores `change.patch`, `body.md` and `record.json` under
`<state>/roadmap-parking/parked/<id>/`.

## Resume

At the start of an eligible round, before authoring, the worker takes at most one record due for a
recheck (hourly) whose designated area matches the round (any area when the round is unrestricted).
Without launching an agent it checks that no open or merged pull request carries the marker, applies
the patch detached on the prepared base, reruns `sources`, and takes the authoring claim. If any
step fails, the checkout is restored exactly as prepared (the round stops if that cannot be
confirmed). If all pass, the commit gets a fresh local branch and the agent runs
`prompts/roadmap-resume.md`: full local verification on current `main`, then the usual
`git-safe-push` and `gh-safe-pr-create`.

## Limits and recovery

A record gets two agent launches and lives seven days. Records that expire, run out of launches,
no longer apply, are superseded by an open or merged pull request, or have been published move to
`<state>/roadmap-parking/expired/<id>/` with a `retired_because` field; nothing is deleted. To
recover one by hand, `git am` its `change.patch` on `main` and use its `body.md`.
