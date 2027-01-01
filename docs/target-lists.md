# Target lists

A target list is a markdown file an operator writes to steer roadmap authoring
toward one goal that spans several roadmaps: the milestones on the way to it,
grouped by roadmap area, each naming the items that have to land first. A worker
given a list authors only from it. Every roadmap round it takes one open item
whose prerequisites have landed, claims it, and hands the agent that item.

Turn it on with `--roadmap-targets FILE`, `TAUCETI_ROADMAP_TARGETS`, or the
`roadmap_targets` key in `workers.toml`. Several workers, on one host or many,
may be given copies of the same list. Without the setting nothing changes.
A list works on whichever forge new pull requests go to (`--new-pr-forge`, see
[forgejo-worker.md](forgejo-worker.md)), and a worker that discovers both forges
reads both for the live view.
A worker that discovers only Forgejo still reads the GitHub content
repository's pull requests that carry a target marker, so a list carried over
from GitHub keeps its GitHub items in flight or done: one search of the 200 most
recently updated such pull requests per round, shared between workers of one
account on a host for two minutes, and, once that history is longer than 200,
up to two more searches for each candidate the listing does not settle, one for a
landing on the base branch and one for an open pull request on any branch, so an
older GitHub pull request that completed the item or still holds it is found. If GitHub cannot be read the round goes on
with the list's own marks for those items and logs why. Once the file marks
every GitHub-era item, set `TAUCETI_ROADMAP_TARGETS_GITHUB=0` (in the worker's
environment, or its `env` in `workers.toml`) to stop that read.

## Goals

A goal is a target list published in the roadmap repository: the file
`goals/NAME-items.md` that the repository generates from `goals/NAME.toml`.
`--goal NAME` (or `TAUCETI_GOAL`) authors from it:

```bash
tauceti work --loop --goal PadicSimpson
```

- Each roadmap round reads the file from the roadmap checkout it gives the agent,
  after refreshing that checkout, and does not refresh it again that round. The
  item is then chosen, claimed and assigned exactly as from `--roadmap-targets`.
- A file that is missing, unreadable, malformed or without a
  [target-list marker](#the-file) this worker reads stops the round with a message naming it.
  It never counts as a goal with nothing eligible.
- When the goal has no eligible item (the `no-eligible-target` outcome below),
  the round instead authors as under `--roadmap-only AREA`, in one area drawn at
  random from the areas the goal's items belong to that are roadmap areas now and
  not in `--roadmap-skip`. A skipped area is never drawn; when every one of the
  goal's areas is skipped or not a roadmap area, the round ends without a model,
  naming them. A pinned `--roadmap-only AREA` is used when it is one of the goal's
  areas (it wins over the skip list, as everywhere) and otherwise ends the round;
  an umbrella narrows the draw to its current members. Such a round holds no
  host-side claim, so its agent claims in the ordinary claim namespace, as any
  ordinary round's does.
- `--goal-only` (or `TAUCETI_GOAL_ONLY=1`) leaves that fallback out: a round with
  no eligible item ends as it would under `--roadmap-targets`.
- `--goal` and `--roadmap-targets` are exclusive. Maintenance priority for listed
  pull requests (below) applies to `--roadmap-targets` only.
- A persistent worker takes a goal from the `goal` and `goal_only` keys in
  `workers.toml` (or `tauceti workers add --goal NAME [--goal-only]`); see
  [workers](workers.md). A worker manager that does not know the keys loads no
  worker from definitions naming them, so check for `goal: 1` (below) before
  writing them.
- The generated lists on the roadmap repository's default branch can trail its
  READMEs. `TAUCETI_ROADMAP_LISTS_REF=lists` reads the roadmap checkout from the
  `lists` branch instead: the default branch's tree with the lists regenerated,
  plus a root file `.lists-source` naming the default-branch commit it was built
  from, which is the commit PR markers record. It is fetched on the same hourly
  shallow refresh, into its own host-wide mirror beside the default branch's, so
  it costs one more small mirror on disk. When a refresh cannot fetch the branch:
  - if the remote answers and does not list the branch (a repository that has
    not published one), the checkout is the default branch, goal rounds assign
    from its lists as without the setting, and one line says so;
  - otherwise (the network, the remote, or a branch it lists that still fails)
    the last snapshot is kept, branch or default as above, and one line says
    so; later refreshes retry;
  - with no snapshot kept, the checkout is the default branch for readers other
    than goal rounds, and one line says so. A goal round assigns nothing from
    it: under `--goal-only` it ends without a model (`no-progress`), naming the
    branch; under `--goal` it falls back to an ordinary round as when nothing is
    eligible, drawing its area from the goal's areas in that checkout.

## The file

```markdown
# Law of large numbers
<!-- tauceti-targets:v1 -->
Goal: the strong law for i.i.d. integrable variables. Everything before the
first `## ` heading is shown to the agent with the items of its area.

## MeasureTheory
- [x] `borel-cantelli` — both Borel–Cantelli lemmas (serves: G1)
- [ ] `kolmogorov-zero-one` — tail events have probability 0 or 1 (serves: G2; needs: `borel-cantelli`)

## Probability
- [~] `truncation-bounds` — variance bounds for truncated variables (needs: none; in flight: #1234)
- [ ] `strong-law` — the strong law (serves: G1; needs: `borel-cantelli`, `truncation-bounds`)
> A line that is not an item is ignored.

## Notes (not targets)
- [ ] `second-moment-route` — nothing under this heading is a target
```

- The `<!-- tauceti-targets:v1 -->` marker, or `v2` for [the format without saved
  completion](#format-v2), is required. A file without one is not a target list, and
  the worker stops rather than author against it, as it does at a marker of a version
  it does not read or at markers of two versions.
- A `## ` heading that is a roadmap directory name (letters, digits, `-`, `_`)
  opens that area. Under any other `## ` heading nothing is a target.
- An item is `- [ ]` (open), `- [~]` (in flight) or `- [x]` (done), then the
  slug as the first backtick token, then ` — ` and a description. Slugs are
  unique across the file. A slug becomes the claim key `author/<Area>/<slug>`
  and the `id` of the pull request's target marker, so it should not change
  once work has started. Slugs use letters, digits, `_`, `-` and `.`, start
  with a letter or digit, and contain neither `..` nor a trailing `.lock` or `.`.
  This keeps them valid both in Git claim refs and in target markers.
- A trailing parenthesised group holds `key: value` clauses separated by `;`,
  with no parentheses inside. `needs:` is a comma list of slugs from any area,
  or `none`. `partial: #N, #M` names merged GitHub pull requests that did not
  complete the item; a Forgejo pull request is named by its URL, in any case. Every other clause is passed to the agent as written.
- `fp: <hex>` is the section fingerprint the list was generated with, under the
  rule a `<!-- fingerprint-rule: N -->` line gives once for the file. `held:
  <reason>` on a `[~]` item says the list's author keeps it from being assigned,
  and `archived: <path>` on a `[x]` item that its roadmap is archived. All are
  passed to the agent like any other clause; see
  [sections with fingerprints](#sections-with-fingerprints) for what they change.
- `ctx: <digest>` is the digest of the text the section inherits from its roadmap and
  layer, which fingerprint rule 2 leaves out of `fp:`. It is not shown to the agent, and a
  change of it changes no item's status; the [audit queue](audit-queue.md) reads it.
- Malformed item lines, empty/invalid or duplicate slugs, undefined `needs:`
  references and dependency cycles reject the list before any model starts.
  Prerequisites may appear later in the file or in another area.

The file is read at the start of each roadmap round, so an edit takes effect on
the next round. The worker never writes to it.

### Format v2

A file with `<!-- tauceti-targets:v2 -->` in place of the `v1` line saves no
completion. It is read as above, with these differences:

- the `fingerprint-rule` line and an `fp:` clause on every item are required;
- `[~]` is used only with a `held:` clause and `[x]` only with an `archived:` clause,
  and an item with neither is `[ ]`;
- there is no `partial:` clause: a landing is partial when its marker says so, and one
  whose marker wrongly says full is rejected by an assessment.

A file that breaks one of these is refused, naming the item. An item's state then
comes [from evidence alone](#sections-with-fingerprints). A worker from before this
format refuses the file as not a target list, so it cannot take a landing that an
assessment has since rejected for completion; from a `v1` file it would. Published
lists are `v1` until the maintainers switch them.

## Live statuses

The marks in the file go stale between edits, so each round overlays them (a list
whose items carry fingerprints works [as below](#sections-with-fingerprints)):

- An open pull request, on any forge the worker discovers, whose body carries
  `<!--tauceti-target:v1 {"focus":"<Area>","id":"<slug>"}-->` puts that item in
  flight.
- A merged one, into the branch the worker authors against
  (`TAUCETI_BASE_BRANCH`, default `main`), marks it done, unless its marker also says `"partial":true` or
  the item's `partial:` clause names the pull request. A pull request closed by the queue counts only with verified landing evidence
  on the configured base branch. A `[Merged by Bors] - ` title is only a hint:
  on GitHub the queue App’s canonical landing record must name an ancestor of
  the base; on Forgejo that landed commit must also bind the exact forge,
  repository ID and PR in its queue trailers and contain a nonempty change.
  Missing or forged proof never unlocks dependent work. For older queue
  landings without verifiable records, an operator can explicitly mark `[x]`.
  Native comparisons exceeding the client’s response bound also establish no
  completion; they do not stall the whole source. Per-item searches remain bounded
  (30 matching PRs), so exceptionally long partial-PR histories may likewise need
  an explicit operator completion. Source response bounds remain enforced.

When the item has an `fp:` clause, the marker the worker asks for also records
it, the file's rule and the commit of the roadmap checkout the agent is given:
`{"focus":"<Area>","id":"<slug>","fp":"<hex>","fp_rule":2,"ctx":"<digest>","roadmap_sha":"<sha>"}`,
`ctx` when the item has one. Markers are read with or without these fields. A list whose items carry
fingerprints takes their statuses from
[the records about each section](#sections-with-fingerprints); the rest of this
section is about lists without them, which never read those records.

The overlay only moves an item forward: `[x]` in the file stays done and `[~]`
stays in flight until the file changes. The merged side reads, on each forge,
the 200 most recent pull requests merged into the base branch that carry a target marker (on GitHub
the most recently updated, on Forgejo the most recently created among the closed
pull requests its client's page bound reaches). A marker counts whatever the
spacing of its JSON. An older
landing is searched by item before eligibility is computed for any unresolved
prerequisite, so it continues to unlock dependent items after leaving this recent
window. Candidate items are also checked before assignment. These reads preserve
partial-marker, explicit `partial:` and base-branch checks. Complete recent
listings avoid these per-item reads, and completed/in-flight items do not trigger
searches for their own prerequisites. A round searches at most 40 unresolved
prerequisites, the least recently searched in the round's repositories first
(one never searched in one of them counts as unsearched), keeping 10 of the 40 for
those that still wait on others; the log says when the limit applies. The
worker records each search and each landing it finds, with the repository
searched, in `target-prerequisites.json` in its state directory, so a landing
found in one round counts in the next without another search, and a list with P
pending prerequisites is searched through in about P/30 rounds. A recorded
landing counts only in a round that searches the repository that showed it: one
found in the GitHub history is set aside while `TAUCETI_ROADMAP_TARGETS_GITHUB=0`
and counts again when the read is back. It no longer counts once the item's
clauses, the list's `fingerprint-rule` line or the base branch change, and is
searched again after seven days, whether or not another item still needs it,
and dropped if the search no longer finds it.
An unreadable record is ignored. Ticking `[x]` in the
file records an operator completion and avoids repeated historical lookups.

## Sections with fingerprints

On a list whose items carry `fp:` and whose file names the rule (every
[goal](#goals)), an item's status is the effective state of its section, computed
by `tauceti_tools.section_state.effective`, the function the
[audit queue](audit-queue.md) uses, from the same records. Each round reads:

- target markers of open and landed pull requests, on every forge the round reads;
- [credits](credits.md), with one fetch of the credit store;
- assessments (`<Area>/ASSESSMENTS.md`) and reviewed fingerprint changes
  (`goals/fingerprint-changes/*.toml`), from the round's roadmap checkout.

An item whose section is done unlocks what needs it; nothing else does.

| The records say | The item is |
| --- | --- |
| its roadmap is archived | done |
| a confirmed credit; or an assessment confirms a landing or credit, at a library revision that holds it | done, a `held:` item included |
| a landed complete marker, in a `v1` file | [done](#landings-in-a-v1-file), unless a record says otherwise |
| a landed complete marker for the current text, or with no fingerprint, that nothing has confirmed, in a `v2` file | in flight: not handed out, and what needs it waits (`landed: awaiting review or assessment`) |
| a live credit | in flight (`credit: awaiting confirmation`) |
| an open pull request, complete or partial | in flight |
| a credit chain that cannot be read | in flight until it is repaired (`credit: record unreadable, held until repaired`) |
| an assessment finds the section incomplete, and nothing landed since | open again (`assessed: what landed does not complete it`), and what needs it waits |
| an assessment rejects a piece of evidence | as the remaining evidence leaves it |
| evidence for an earlier text, by a change classified `editorial` | as if it were for the current text |
| evidence only for an earlier text, by a `strengthened` change or, in a `v2` file, by any the records do not classify | open (`landed for an earlier text of the section`) |
| a confirmed landing in a repository the round did not read | in flight (`landed, as far as is known: the repository it landed in was not read`) |
| only partial landings, landings a `partial:` clause names, expired or withdrawn credits, or nothing | open |

- **Saved marks.** In a `v1` file the list's own marks still count. `[x]` makes an
  item done until an assessment of its current text finds the section incomplete or
  rejects evidence for it: a mark names neither its evidence nor the text it was
  made for, so either verdict ends it, and evidence that still stands completes the
  item without it. `[~]`, with `held:` or without, keeps an open item from being
  handed out.
- <a id="landings-in-a-v1-file"></a>**Landings in a `v1` file.** A verified complete
  landing makes its item done and unlocks what needs it, whichever text of the section
  its marker records and whether or not it records one, with nothing confirming it. What
  ends that:
  - an assessment that rejects it or finds the section incomplete, of the section's
    current text or of the text the marker records. A landing after an `incomplete`
    verdict holds its item until it is assessed;
  - a `strengthened` change leading to the current text, unless the marker records a
    text from after the change.

  A `held:` item is done only by a landing that records its current text, or one
  carried to it by `editorial` changes. In a `v2` file a landing completes nothing until
  an assessment confirms it or it is known to have been reviewed against the section.
- **A reopened item** is assigned although a pull request landed for it, and the
  prompt says so and points to the assessment.
- **An item this worker's account already credited**, under the same fingerprint or one
  that `editorial` changes or a conversion carry to it, is not handed to it again while
  that credit waits for confirmation (`credit: this worker's account already reported it
  complete, awaiting confirmation`), unless an assessment has since judged the section.
- **Assessments are placed on the library's history.** When a listed section has an
  assessment that confirms, rejects or finds it incomplete, the round fetches the
  content base once and reads its first-parent history, for the order of the
  assessments' revisions and the commit each pull request landed as. Otherwise it
  does not.
- **What a round does not check:** whether the declarations a confirmation relied
  on still say the same thing (the audit queue does, given a statements export), and
  which reviewer compared a landing with its section. A whole-roadmap `[[roadmap]]`
  classification does not name its sections, so evidence from before such a change
  counts as for an earlier text the records do not classify; the log says how many there are.
- **Records of an earlier fingerprint rule** count through a `[[conversion]]` entry of
  `goals/fingerprint-changes/`, which gives the two fingerprints of one text. The log names each
  record that nothing converts as `KEY FP ROADMAP_COMMIT`, the input of TauCetiRoadmap's
  `convert_fingerprints.py`; until it is converted or audited it is evidence for an earlier text.

Records that cannot be read never stand for none. A credit store, a pull request
listing, a queue proof, the content history, or an `ASSESSMENTS.md` or
classification file that is unavailable or malformed ends the round as
`no-progress`, naming it. The GitHub history that a round discovering only Forgejo
also reads is not required: when it cannot be read the round goes on, and says so in
its log. The landings kept from it in earlier rounds still count. Two kinds of landing
are then known but not read: one an assessment confirms that the round could not see (with
`TAUCETI_ROADMAP_TARGETS_GITHUB=0` too), and one GitHub lists whose queue proof cannot be
read. An item that such a landing, had it been read, would complete or hold is not handed
out, and what needs it waits. Assessments, fingerprint changes, a marker's
`"partial":true` and the item's `partial:` clause count for it as for any other landing:
one that a later audit rejects or finds incomplete, say, holds nothing. Any other GitHub
landing is then unknown to the round, as on a list without fingerprints.

A credit chain that cannot be read holds only its own item; when the round finds
nothing eligible, at first or after its candidates' own searches, and such a chain
holds an item in its scope, or a prerequisite such an item still needs in any area, it
ends as `no-progress` naming the chain and its problem, never as `no-eligible-target`,
so neither a goal round nor one under `--roadmap-targets-fallback` falls back to an
ordinary round.

Each round reads one open and one landed listing per forge, a queue proof for each
listed landing that is evidence for one of the list's sections and was not proven
before, one search per candidate tried, and at most 40 searches for older landings:
first of items whose kept landing is a week old, then of those whose confirming
assessment cites a landing not seen yet, then, in a `v1` file, of any other unfinished
prerequisite of an open item, the least recently searched first and none twice a day.
In a `v2` file a landing alone unlocks nothing, so that last group is not searched.
Verified landings are kept in `goal-landings.json` in the worker's state directory;
one not seen for seven days is searched for again and dropped if it is not found, and
each counts only in a round that reads the repository that showed it. One whose pull
request is listed as open again is dropped at once, and that pull request counts as any
other open one does.

## Selection

An item is eligible when it is open under the live view and every item it needs
is done. With no area pinned, the worker considers every area that has an
eligible item, minus `--roadmap-skip`, in random order, and each area's items
in file order. `--roadmap-only AREA` restricts it to that area, and an
[umbrella](umbrellas.md) to its members that are roadmap areas now, outside
`--roadmap-skip`. Fleet roadmap focus does not apply to a worker with a list, and items are
taken whether or not their roadmap is core.

For each candidate in turn the worker first searches each forge's closed pull
requests for that slug's marker (on Forgejo, the keyword search), and passes over an item that a merged pull request of
any age completed, logging the pull request so the file can be ticked. On a list
[with fingerprints](#sections-with-fingerprints) that search can also show that a
pull request, its description edited or itself open again, no longer completes another
item it names; a candidate that needs that item is passed over too. The worker then
acquires `author/<Area>/<slug>` in its
[claim namespace](reference.md#the-claim-namespace) and keeps the lease renewed
until the round ends. Author claims stay in that GitHub namespace when the pull
request goes to Forgejo, as all author leases do. A candidate another worker holds is passed over. A claim
that cannot be registered does not stop the round. The claim is cooperative: it
keeps workers that share a list off each other's items, and the live view
covers the rest.

A round tries at most eight candidates. One that passes over all eight with
more remaining leaves the next for the following round to start at (in
`target-scan.json` in the worker's state directory), and a round that started
there leaves the candidate after the one it took: the scan carries on round the
candidates, back to the head after the last, so when more items are eligible
than one round tries, each gets its turn. A round that starts at the head and
takes an item, or that tries every candidate, leaves nothing, and the next
starts at the head.

When the list offers nothing (every open item waits on its needs or is in
flight, or eight candidates in a row were passed over) the round ends with that
reason, no model is started, and the loop backs off as after any round without
progress. The same happens when pull requests cannot be read. Of these, only a
list with no eligible item under its live statuses (open items all waiting on
needs, in flight, or outside the round's areas, or none open) ends the round as
`no-eligible-target` in the activity record; a failed read and a scan that passed
over its candidates stay `no-progress`, since neither shows the list has run out. Maintenance and
review are unaffected by the list.

### Open work when the list offers nothing

With `--roadmap-targets-fallback`, `TAUCETI_ROADMAP_TARGETS_FALLBACK=1`, or
`roadmap_targets_fallback = true` in `workers.toml`, a round the list offers
nothing (the cases above: no eligible item, or every one tried is claimed, has
landed or needs an item no longer done) authors as a worker without a list would: an
area of its own choosing (Fleet roadmap focus still does not apply),
no assigned item and no author claim. Its pull request carries the ordinary
agent-chosen marker, which counts toward an item only if it names that item's
area and slug, as from any other worker. The round is admitted by the same rules
as any authoring round, `max_open_prs` among them, and logs
`→ ROADMAP open work (--roadmap-targets-fallback): <why>`. Every round asks the
list first, so the next round the list offers an item is targeted again. A file
that cannot be read or is not a target list, pull requests that cannot be
read, and nothing eligible while an [unreadable credit chain](#sections-with-fingerprints)
holds an item still author nothing. Off by default; without a list it does nothing,
and a goal (above) falls back on its own terms instead.

A roadmap round under a list costs, on each forge it reads, one listing of
open pull requests, one search for recent landings, and one search per candidate
tried, plus one item search per unresolved prerequisite missing from the recent
landings (at most 40; a list with fingerprints reads
[less](#sections-with-fingerprints)), and one claim push per candidate. The GitHub searches are shared
between workers of one account on a host for two minutes.

## What the agent sees

The roadmap prompt gains one bullet at the top of "Choose a target": the
assigned slug and area, the instruction to author that item or a prerequisite
inside the same roadmap and nothing else, the exact marker for the pull request
body (with `"partial":true` when the pull request lands only part of the item),
and the area's items with their live statuses under the file's preamble.
For an item with a fingerprint the bullet also says how to
report the section as [already in the library](credits.md#how-a-round-records-one)
instead of opening a pull request.
When the area's entries exceed 32 kB, the prompt carries the assigned entry and
the entries it needs instead, or the assigned entry alone when those are also
too large.
`gh-safe-pr-create` refuses a body that does not carry the assigned item's
marker; in a Forgejo round its `gh pr create` goes through the source-bound
`gh`, so the check is the same on both forges.

## Runtime status

While an authoring round runs, the worker's runtime status file carries
`roadmap_target`, the item as `<Area>/<slug>`. The loop clears it between
rounds. An open-work round leaves it empty and says why in `target`.

## Fleet inspection contract

`tauceti _targets-inspect --file /absolute/path/targets.md` reads and validates
the file offline and emits `tauceti-target-list/v1` JSON with canonical items,
areas and saved-file summary counts. It performs no forge, credential or model
reads. Invalid files exit nonzero with a diagnostic rather than a success object.
Fleet uses this interface from a compatible Worker runtime instead of duplicating
the grammar. Its counts describe the file; the worker round additionally overlays
forge evidence. `_fleet-protocol` and the running manager advertise
`targets_inspect: 1`, `roadmap_targets: 1`, `roadmap_targets_fallback: 1` and
`goal: 1`; the last means the `goal` and `goal_only` worker definition keys are
understood. `targets_format: 2` is the newest list format the runtime reads, and the
inspection's `format` is the file's own.

## Maintenance priority

A configured list also gives the account's marked pull requests priority within
`rebase`, `fix-ci`, `fix`, and own-PR `review` queues. Complete and partial target
markers both count when their area and id name an item in the file, including
items marked done: their PRs may still need repair or review. Other authors'
review positions and automatic Mathlib bump priority stay unchanged. Listed work
never jumps across stages: an unlisted rebase still precedes a listed fix, and
lint repair and progress reports keep their existing order. Unlisted eligible
pull requests remain available after the listed ones.

Priority uses the current source's surveyed PR inventory. For a compact GitHub
survey, an optional mirror inventory supplies marker bodies only when the PR
number and head match; unavailable coverage keeps the ordinary ordering without
a direct GitHub fallback. A native source uses its own markers, so equal numbers
on another forge do not confer priority. In a mixed-source round, stage selection
across sources remains unchanged; the selected source's candidates are ordered
within that stage. `--pr` still limits which candidates can run. If the file
cannot be read or parsed, maintenance keeps its usual order and logs the reason;
roadmap authoring retains the foundation's stricter file validation.
