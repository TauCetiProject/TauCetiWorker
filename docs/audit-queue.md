# Audit queue

An audit is an assessment of one section of a [goal](target-lists.md#goals):
an auditor compares the section's evidence (landed pull requests carrying its
target marker, [credits](credits.md)) with the section's whole text and records
a verdict in the roadmap's `ASSESSMENTS.md`. The audit queue says which sections
need one, in the order to take them.

```bash
tauceti audits queue --roadmap ~/roadmap --goal PadicSimpson \
    --claims ~/claims.git --landings landings.json \
    --statements statements.json.gz --content ~/content --limit 30 --out queue.json
```

The command reads only the local inputs it is given and contacts no forge:

| Input | What is read |
| --- | --- |
| `--roadmap DIR` | `TauCetiRoadmap/<Area>/ASSESSMENTS.md` and `Completed/<Area>/ASSESSMENTS.md` (assessments), `goals/fingerprint-changes/*.toml` (fingerprint classifications), and which roadmaps are archived |
| `--lists DIR` | the checkout goals are read from, `goals/NAME-items.md` (default: `--roadmap`); `--goal NAME` (repeatable) or `--all-goals` |
| `--claims DIR` | a local clone holding the credit refs, `refs/tauceti-credits/v1/*` (`git fetch <claims> '+refs/tauceti-credits/v1/*:refs/tauceti-credits/v1/*'`) |
| `--landings FILE` | a `tauceti-target-landings/v1` file, below |
| `--statements FILE` | a `tauceti-statements/v1` export, `statements.json.gz` |
| `--content DIR` | a content checkout; library revisions are placed along the first-parent history of `--content-ref` (default `HEAD`) |

An input left out is named on standard error, and the queue is computed without
it. Items without a fingerprint and its rule are left out and named.

## What makes a section due

Each section is judged by `effective` in TauCetiTools' `section_state`, from its
target markers, credit chains (with their pair state now), assessments,
classifications and the validity of the declarations its evidence was judged
by; a section it calls due for audit becomes an entry, with its reason and the
evidence behind that reason. Each credit chain carries `window_spent`
(`credits.PairState.window_spent`, computed by `pair_state` from the same
records and clock): whether some credit of the pair has ever been expired or
unconfirmed, including one confirmed or withdrawn since, that is, whether its
window ended while a credit had neither a withdrawal nor a confirmation by
another account dated by then. A pair whose window is spent keeps a new live
credit at an editorially equal text from holding the section again. The
worker decides nothing about a section itself, so this branch needs a
TauCetiTools checkout that has `tauceti_tools/section_state.py`.

An assessment settles what it covers: a section is not due again while an
assessment of the same section, text and evidence exists at a library revision
that holds all the material it cites. That rule is the state function's, through
the assessments it is given; the assessment records are the queue's only memory.

## The queue file

```json
{"schema": "tauceti-audit-queue/v1", "entries": [
  {"key": "Alg.1.1", "fp": "302be7b1582b", "fp_rule": 1, "reason": "unreviewed-marker",
   "evidence": [{"kind": "credit", "ref": "<credit record commit>"}, {"kind": "marker", "ref": "102"}],
   "chains": ["refs/tauceti-credits/v1/Alg/Alg.1.1/1/302be7b1582b"],
   "last_assessed": {"revision": "<library commit>", "id": "<assessment record id>"}}
]}
```

- `fp` is the shown form, the first 12 hex digits, as lists, credits, markers
  and assessment records carry it.
- `evidence` is the evidence behind the reason, the state function's
  `due_evidence`, in the form of `audit plan --evidence KIND:REF`: a credit by
  its record's commit, a target marker by its pull request number in the GitHub
  content repository (below). At most 20,
  one record's limit, credits first, oldest first. For `conflicting-assessments`
  it is every piece the unsettled disputing assessments name, never cut, since
  only an assessment naming all of them settles the dispute.
- `chains`, on a `malformed-chain` entry, names the unreadable credit chains by
  ref. No assessment can cite one, so such an entry's `evidence` is instead the
  section's readable evidence: its credits at the current fingerprint that are
  not withdrawn and its landed, verified, complete target markers.
- `marks` names due saved marks, which an assessment record cannot cite.
- `last_assessed`, when the current text has an assessment, names the latest.
- Order: by the reason's place in `section_state.REASONS`; within a reason, the
  section whose evidence is oldest first (a credit's `created_at`, a landing's
  `merged_at`; evidence of unknown age counts as oldest), so no section waits
  behind newer ones forever; then by key. `--limit N` keeps the first N.

## Target landings

The worker learns that a pull request landed from its forge listings
(`targets.verified_landings`). `audit_queue.landing_facts(rows, source)` turns
those rows into landing rows with the same verification (a merged row is a
landing; a queue closure is one when the source proves it), so a round can
write them where the queue reads them:

```json
{"schema": "tauceti-target-landings/v1", "base": "main", "pulls": [
  {"number": 102, "state": "MERGED", "baseRefName": "main", "body": "...", "verified": true,
   "revision": "<landing commit>", "merged_at": 1765000000, "reviewer": "<login>"}
], "revisions": {"<commit>": 1}}
```

`source`, `url`, `revision`, `merged_at` (seconds since the epoch) and
`reviewer` (who compared the landing with the whole section) are optional, as
is `revisions`, positions of library commits for a caller without a content
checkout.

`source` names the repository the pull request belongs to, as
`host/owner/name` (with any path the forge is served under) in any case;
`landing_facts` writes the repository its source reads. A row without it
belongs to the repository of its `url`, and a row without either to the GitHub
content repository, as GitHub's listings give it. A target marker is evidence
only from a landing of the GitHub content repository: an assessment record
cites a marker by pull request number there, the only form its gate reads, so
a landing anywhere else, a native Forgejo pull request included, is left out
of the state and the queue, and its number never stands for the GitHub pull
request that has it. The command names how many such landings with a marker
for a queued section it left out on standard error:

```
audits queue: 1 landing(s) outside the GitHub content repository left out of the marker evidence (an assessment record cites a target marker only by its pull request number in the GitHub content repository)
```

`audit_queue.marker_ref` is where a landing's ref is made, so a record format
that names a forge as well is one change there.

A pull request's `partial:` clause in the goal's item makes its landing
partial, as it does for the target list: `#N`, the list's form for a GitHub
pull request, names number N, and a URL names the pull request at that URL (any
case, no trailing slash), whether the row has that `url` or none (GitHub's
listings give none), so the same pull request is partial or not however much
of it the source supplied.

## Declaration validity

A confirmation stands only while the declarations it relied on say the same
thing. With `--statements`, each piece of evidence is checked against its
baseline: the confirming assessments of it at the latest library revision, by
position on the `--content` history, among those of the section's current text
or of a text editorial changes carry to it (`section_state.carried_texts`, the
state function's own rule: a change classified both ways carries nothing). A confirmation
of another text, such as a later assessment of an earlier, weaker text, stays
in the assessments the state function reads as history but is never a baseline,
so it cannot hide that a declaration the current text's confirmation relied on
changed. A re-audit therefore replaces what earlier
confirmations recorded, and a statement that changed and was then reconfirmed
is not due again. Confirmations at revisions the history does not place are a
baseline only while no confirmation of that evidence is placed; the state
function counts no confirmation it cannot place, so such a record cannot reopen
evidence a placed re-audit settled. Each TauCeti declaration the baseline
recorded with a `statement_sha256` is looked up by name in the export: a missing
name is `removed`, a different hash `changed`, and the evidence is due again as
`declaration-changed`, checked at the export's `source_commit`. Mathlib
declarations, and declarations recorded without a hash, are not checked; a
baseline recording none leaves its evidence unchecked. Validity is a list of
providers (`Inputs.validity`), each given the section, its assessments, the
revision positions and the section's classifications; a second one, for a statement that is unchanged while what
it rests on changed, would sit beside this one.

## Fingerprint classifications

`[[section]]` entries are read as they are. A `[[roadmap]]` entry is bound to its
set of changes by a digest alone, so the sections it covers cannot be read from
it; the command names such entries on standard error and they classify nothing
here.

## Daily budget

`TAUCETI_AUDITS_PER_DAY` (default 30; `0` turns audits off) bounds how many
assessments one auditor account records in a day. The count is taken from the
records themselves, as the worker counts its own credits: assessments whose
`auditor` is the account and whose `at` falls in the last 24 hours, each record
once, read from the roadmap checkout and from any audit branch held locally
(`audit_queue.assessment_records_at`). `audit_queue.audits_remaining` gives what
is left.
