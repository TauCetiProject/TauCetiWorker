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
landing; a queue closure is one when the source proves it, and carries as its
`revision` the landing commit that proof established, so an assessment can
settle it like a merge), so a round can write them where the queue reads them:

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
from a landing of the GitHub content repository, cited by its pull request
number, or of a repository whose merges land on the same mainline, cited by
the qualified key Progress's facts give it
(`forgejo:https://git.taucetiproject.org/taucetiproject/tauceti@1#7`). Those
repositories are Progress's `TAUCETI_PROGRESS_COMMIT_SOURCES`, read with the
same default (the Forgejo queue), so the Worker offers no ref the assessments
gate refuses. A landing anywhere else is left out of the state and the queue,
and its number never stands for another repository's pull request. The command
names how many such landings with a marker for a queued section it left out on
standard error:

```
audits queue: 1 landing(s) outside the repositories an assessment can cite left out of the marker evidence (an assessment record cites a target marker only in the GitHub content repository or a repository in TAUCETI_PROGRESS_COMMIT_SOURCES)
```

`audit_queue.marker_ref` makes a landing's ref and `audit_queue.ref_number`
reads one back for a source.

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

Several workers may audit as one account, so an audit round reserves one of the
day's audits before it runs the model. It takes the account's budget lease
(`audit-budget/<login>`, waiting up to a minute for another worker to finish),
and while holding it counts, in this order:

1. the audits the account's workers have under way: the unexpired
   `audit-slot/<login>/<Area>` leases, one that cannot be read included;
2. the account's open assessment pull requests of the last day, except those at
   a commit of a local audit branch, whose records are counted next;
3. the records on the roadmap's `main`, fetched again, and on the local audit
   branches.

An audit moves from its slot to a pull request to `main`, so one that moves
during the count is seen twice rather than missed. A slot in a roadmap with an
open assessment of the account's own is that pull request's audit and is counted
once; another account's pull request says nothing of the slot. If an audit is
left, the round takes the slot for the roadmap it is about to audit and then
gives the budget lease back, so of two workers after the last audit one gets it
and the other ends its round before any model run. The slot is renewed with the
roadmap's lease and released with it once the pull request is open or the round
ends without an assessment. A slot that runs out is not counted, so another
worker may have taken its audit even where its owner can still renew it. A round
whose slot or roadmap lease ran out at any time, on a suspended host for
example, therefore starts no model run and publishes nothing after that, and one
whose budget lease ran out during the count takes no slot. A worker that dies
holding either lease keeps it until it expires (25 minutes). Both are in the
claim repository, like the roadmap's lease: workers of one account that use
different claim repositories (`CLAIM_REPO`) see each other's audits only from
the pull request on.

## Audit rounds

An audit round takes one entry of the queue, has a model judge it with the
Progress repository's audit command (`tauceti-progress audit`), and opens the
assessment as a pull request to the roadmap repository. It is a sibling of the
progress-report round: the same pinned tool, the same host model run, the same
gates.

### When a round is eligible

- Audit rounds are on (`audits = true` in `workers.toml`, `--audits`,
  `TAUCETI_AUDITS=1`) and the daily budget is not 0.
- The attempt gap has passed: a day divided by the daily budget since the last
  attempt, so a budget of 30 spreads its rounds over the day. After three
  failed rounds in a row the next waits six hours.
- Audits are left today (`audits_remaining`), counted from the records in the
  worker's roadmap clone and its local `assess/*` branches. The survey counts
  from the clone as it stands; the round counts again after refreshing it.
- Every gate a round obeys applies as it does to the other kinds: admission,
  the host's load and capacity, provider quota and pacing, the account check,
  the agent binary on `PATH`.

`--only audit` with audit rounds off reports why instead of doing nothing.

### The steps

1. Refresh the inputs through the layers that fetch them already: the roadmap
   clone the round writes to (`origin/main`), the lists snapshot goals are read
   from (`TAUCETI_ROADMAP_LISTS_REF`), the content checkout (`prepare_checkout`)
   and the credit store (`credits.store_for`), whose local bare repository is
   the queue's claims clone.
   An assessment an earlier round committed and could not publish is published
   here, with no model run, and that ends the round (see Unpublished
   assessments).
2. Count the audits left; none left ends the round. This account's open
   assessment pull requests of the last day at commits no local audit branch is
   at (its other workers' audits) count too. This only ends a round early: step 6
   counts again, with the audits under way, when it reserves one.
3. Landings: the open and recently merged pull requests (`open_prs`,
   `merged_prs`), through `landing_facts`, of the round's source and of the
   worker's other one: a round bound to Forgejo reads GitHub's too, and one on
   GitHub reads Forgejo's when the worker works on both. A source that cannot
   be read ends the round without an error. A queue closure takes
   its landing commit from the queue proof (`target_queue_landing`) and the
   proving comment's time. The merged listing holds the latest 200 marker pull
   requests only, so every verified landing with a marker is kept in
   `audit/landings.json` in the worker's state as last observed (its number,
   state, base, parsed target markers, URL and author when known; its landing
   commit and time beside it) and each round adds the kept landings the
   listing no longer shows: evidence an assessment judged stays in the state
   calculation however many pull requests land after it. A pull request body
   can be edited after it lands, so whenever a listing row or a targeted read
   of a verified landing shows markers (compared as a set), state, base or URL
   other than the kept row's, the kept row takes them; the landing commit and
   time are kept as they were, since a landing does not move. A kept landing
   observed with no target marker at all keeps an empty marker list: it is no
   evidence from then on and no older copy of its markers comes back. A failed
   read, a read without a body, or a queue proof that fails changes nothing,
   since none of them can be told from a forge failure. A kept row is dropped
   when its pull request is seen open again, and a row the listing shows
   replaces it for that round. A pull request that an
   assessment of the queued goals cites as marker evidence and that is
   neither listed nor kept (a fresh state directory) is read with `pr_view`
   and kept from then on, each by the source its ref names.
   Older landings are found in the source's history (see Older landings) and
   read the same way.
   Those reads share one budget of 40 `pr_view` reads a source and round with the merge
   commit and time of merged rows whose marker names a section of the queued
   goals: the reads asked longest ago first and, on a
   tie, a rebuild first. The landings found in the history are apart from that
   order: they get the reads the others leave, and half the budget if the
   others leave less, so neither a long backlog of them nor the other reads
   can take all of it. Landing commits found are reused by later rounds
   without asking again, since a landing does not move, so each round spends
   its reads on unresolved rows and every cited or queued landing is resolved
   in time. Reads the budget has left re-read kept rows the listing no longer
   shows that a queued goal's assessment cites or whose marker names a section
   of the queued goals and that were neither observed nor asked for in a day,
   the one observed or asked least recently first. A failed read counts as
   asked and keeps the row as last observed, so a row read in one round goes
   behind every row not read since, and rows that keep failing take turns
   with the rest instead of taking the budget every round: each such row is
   read in time however many others fail. An edit made while a pull request
   is out of the listing is seen only when its row is next observed this way
   or listed again; with many such rows and little budget left, that can take
   several rounds. An edit that names another section is seen in the history
   too.
4. Statements: `tauceti-progress audit statements` (no arguments; through
   `TAUCETI_AUDIT_TOOL` when set) prints `source_commit:`, `statements_sha256:`
   and `path:`; it downloads only when the documentation build changed, so a
   call per round is cheap. On exit 0 the file at `path:` is the export
   declaration validity is checked against. When it exits 76 (the documentation
   is mid-deploy), fails, or names a file that cannot be read, the round uses
   the newest export an earlier audit plan kept beside it, and with none the
   queue is built without declaration validity. None of these fails or ends the
   round; its queue log line says which happened.
5. Build the queue over the goals (`TAUCETI_AUDIT_GOALS`, default every goal
   whose items file is a work list; a goal that is not assignable yet has no
   `tauceti-targets:v1` marker and is left out, and naming one fails the round).
   Each landing row names the repository its source reads: GitHub's are cited
   by number, a commit source's (see Target landings) by qualified key, and any
   other source's landings put no target marker in the queue. The queue log line ends with the count left
   out, in the command's words: `; 1 landing(s) outside the repositories an
   assessment can cite left out of the marker evidence (...)`.
6. Take the first entry that can be audited now. The exclusions below that
   need no further read run over the whole queue first, so entries that can
   never be audited do not hold back the ones behind them. The round then
   counts the account's audits and, if one is left, reserves it with the lease
   of the first roadmap that is free among the first 10 entries left (see Daily
   budget). The round's log line counts the entries passed over and names the
   first five with their reasons:
   - it has no evidence to cite (a `malformed-chain` entry whose chains are
     unreadable and that has no readable evidence, or one with marks only);
   - it lists more than 20 pieces of evidence;
   - one of its credits is not in the claims clone, so its record cannot be
     given (a credit at an earlier fingerprint of the section is cited like
     any other);
   - its evidence cannot be checked by the assessments gate: credits when the
     credit store is Forgejo's;
   - it cites a marker that landed, or a credit written at a revision, after
     the commit the fetched statements describe: the audit reads the library at
     that commit and would judge the work without its declarations;
   - an assessment pull request for the section's roadmap is open, from any
     account or fork (a head branch `assess/*/<Area>`): it appends to that
     roadmap's `ASSESSMENTS.md`, so a second one would collide with it once the
     first lands. The round lists the roadmap repository's open pull requests
     once (`gh pr list`, at most 1000; a longer listing fails the round). The
     survey's eligibility check reads local state only and does not see these;
     the round does;
   - an assessment of its roadmap landed after the round began, so the queue was
     built without it;
   - another worker holds its roadmap's lease (`audit-area/<Area>`, through
     the progress round's claim repository on GitHub, so workers of every
     account share it, whichever forge they work on). Every section of a roadmap at one revision publishes on the
     same branch, so the lease is the roadmap's, not the section's, and is
     held until publication ends;
   - this worker, or another of the account, has an assessment of its roadmap
     that is not published yet (see Unpublished assessments);
   - a round gave up on it within the last day (an hour when a marker it cites
     could not be read or is not on the documented history), at the same
     fingerprint and evidence;
   - it was answered `not-assessed` within the last 14 days (see Unanswered
     sections).
   Among entries of one reason, those whose credits were all written by other
   accounts come first. Marker authors are not read for this, since that is a
   read per marker.
7. Material: `python3 .github/scripts/gen_goals.py --material KEY` in the
   roadmap clone.
8. Evidence file (`tauceti-audit-evidence/v1`): each credit with its record
   from the claims clone; each marker with the author, title and body the
   `pr_view` of the source its ref names gives. A marker that cannot be read
   gives the entry up for an hour: without its author the record would say
   `independent: false`, which the assessments gate refuses once it reads the
   author itself. `context` beside `evidence` lists, as `{kind, ref}`, up to 20
   other verified landings whose target marker names the section, partial ones
   included, newest first in library order and those the round cannot place
   last. Landings newer than the commit the fetched statements describe are left
   out. Context is shown to the auditor and not judged, so it is not in the
   queue entry; a Progress version that does not read it ignores the key.
9. `audit plan` (on the entry alone, written as a one-entry queue without its
   `chains` and `marks`, which the command does not take), `audit facts`,
   `audit prompt`. The plan is given the branch the documented commit must be on:
   `origin/docgen`, or the mainline when the content repository has no such
   branch, as on Forgejo. Facts that place no pull request of a marker on the
   documented history end the round before the model runs. Exit 77 (the
   documentation site does not serve a file) is a wait, not an error.
10. The model writes its answer to one file in a fresh directory: the
    progress-report round's model path (`run_agent_host`, the worker's agent
    and authoring profile, on the host). The prompt fences the untrusted text;
    the round adds only where to write the answer. The roadmap's lease and the
    audit slot are renewed throughout, and checked before each model run.
11. `audit check`. A refused answer is sent back once with the refusal; a
    second refusal gives the entry up for a day, recorded with the reason.
    A refused answer writes no record, so it spends no audit.
12. `audit apply --auditor LOGIN` writes the record(s); the round commits them
    on `assess/<R7>/<Area>`, pushes the branch (to the roadmap repository when
    the account may push there, else to its fork, found by ancestry and made
    when there is none) and opens the pull request.
    Just before pushing it renews both leases, fetches the roadmap's `main`,
    lists the open assessment pull requests again and reads the branch; the push is
    conditional on that reading (`--force-with-lease`, create-only when the
    branch is absent), so a branch left by a closed pull request is replaced
    but one another publisher wrote meanwhile is not. A lapsed lease, an open
    assessment pull request for the roadmap, one that landed since the branch
    was made or a branch that moved ends the round: the local branch is removed, so nothing is published and no audit
    is spent, and the entry is not given up.

One entry per round, one pull request per entry. Batching entries of one
roadmap into one pull request would save pull requests but not model runs,
which are the cost; it would make one refused record hold back the others,
and a round would run for as many model calls as it batched.

### Older landings

The merged listing's 200 rows are a few hours of landings, so what landed before
a worker's first round, or while it was stopped, may never be in one. Each round
therefore also reads on through the closed pull requests of each source, least
recently updated first, at most 20 pages (`closed_prs_after`: 100 pull requests
a page on GitHub, one GraphQL point each; 50 on Forgejo, from the issue index).
At 72,000 and 23,000 closed pull requests (30 December 2026) that is about 37
and 24 rounds for the first pass, and a page or two a round afterwards.

- `history` in `audit/landings.json` holds each source's cursor. It moves only
  past a page that was read whole and is written before the round reads anything
  else, so a failed page or an interrupted round costs at most its own pages. A
  page that cannot be read does not end the round.
- Any update moves a pull request to the end, ahead of the cursor, so one that
  lands or is edited after it was passed comes up again. Rows updated in the last
  10 minutes are read again by the next round. The pass has no finished state:
  once it reaches the end, it follows what changes.
- An update while the pages are read does not make the pass skip another pull
  request. GitHub's cursor is a place in the order of updates, which does not
  move. Forgejo's is a time, and a second that fills a page is read by page
  number: an update to a row already read moves the rows after it up, some
  onto a page already read. So the cursor of such a second also names the last row
  read, and after each further page the one before it is read again (a second
  request for each of these pages). Until that page still ends with the last row
  read, the cursor does not leave the second: reading goes on after the rows now
  on that page, or from the start of the second if the last row read is not
  among them.
- A merged pull request or possible queue closure whose marker names a section
  is noted in `found` by number, unless the kept row already names all its
  sections. So a landing kept with the wrong section is noted when its marker is
  corrected, even if no listing shows the correction, and stays noted until it is
  read. A note is not evidence. When a queued goal has
  the section, the pull request itself is read, verified and kept as any other
  landing is, a queue closure by the queue's proof, so an older copy never
  replaces what a listing showed. One whose proof fails or cannot be read stays
  noted and is asked for once a day, or sooner when it is updated; it does not
  end the round. `updated` holds the update time each was noted at, since a row
  that comes up again is not always an update: the rows of the last 10 minutes
  do every round, and so do those of the last second read on Forgejo, whose
  `since` includes it.
- A marker is noted when its id is a section of the queued goals or has the form
  of a section key (`Area.1.2`), so a goal added later finds its older landings
  without a second pass. An older id of any other form is found only if it is a
  section of the queued goals when it is passed.

The searches of both forges are no substitute: GitHub's gives at most 1000 rows
and matches a marker's id only loosely, and Forgejo's index does not find it.

### Unanswered sections

The state function ignores a `not-assessed` verdict, so the section stays due
with the same evidence. A round passes it over while all of these hold:

- the latest assessment of the section at its current text is `not-assessed`;
- the entry's evidence is, as a set, the evidence of that assessment or of
  another `not-assessed` one since the last other verdict, made less than 14
  days ago (`NOT_ASSESSED_HOLD_S`);
- no marker for the section, partial or not, landed after the latest library
  revision those assessments judged at.

Evidence added or withdrawn, a landing marked for the section, or a changed
text therefore releases the section at once, and 14 days do otherwise. An
assessment does not record the context it was shown; its `revision` stands for
that, since an audit reads the library, and the markers in its history, at that
revision. Each release needs evidence or a landing no recent assessment covers,
so an unchanged section costs one model run in 14 days, also when workers that
see different landings ask in turn. Not noticed, and left to the 14 days: an
edit to the description or markers of a pull request that landed before, unless
it changes the evidence, and a changed declaration no marker names.

The round lists the open assessment pull requests before it refreshes the
roadmap clone, and reads the records of its local `assess/*` branches too, so
an answer counts while its pull request is open, as it merges, and once it is
on `main`.

### Unpublished assessments

The commit's branch, title and body are kept in `audit/pending/<Area>.json` in
the worker's state from before the push until the pull request is open. When
the push or the pull request fails, the round fails, and a later one takes the
roadmap's lease and publishes the same commit. Its audit slot, extended to a
day just before the push, stays meanwhile, so the account's other workers still
count it. When the claim repository cannot be read or written for that
extension, the slot may have run out and its audit be another worker's: nothing
is pushed, and the assessment waits for a later round too. The later round takes
the slot up again under the owner kept beside the commit; where the slot has
expired, it needs an audit left today like any other. If the slot or the roadmap's lease runs out again before the push, the
assessment waits for the next round. When a pull request with that head commit
exists already, open or not, only the receipt is dropped. The assessment is
dropped with its branch when it is more than a day old; when the worker's
account changed; when the roadmap's `ASSESSMENTS.md` changed on `main` since;
and when another assessment pull request for the roadmap is open. Either way its
slot is given back.

### Forges

The content is read on GitHub and Forgejo alike: `open_prs`, `merged_prs`,
`target_queue_landing`, `pr_view` and the content checkout. The roadmap
repository, the assessments gate and the leases are on GitHub for every worker,
so a round bound to a Forgejo source runs those steps (login, clone, listing,
lease, commit, push, pull request) with the worker's own GitHub credentials
(`worker_sources.shared_github_environment`), as roadmap authoring does its
target leases. A Forgejo-only worker (`--no-github --forgejo`) therefore needs
a GitHub login too; without one its audit rounds wait. A worker on both forges
is offered audits by its GitHub survey only, so they are paced once.
