# Credits

A credit records that a section of a [goal](target-lists.md#goals) is already in
the library: named pull requests that landed, named declarations, or existing
Mathlib material cover it. A worker writes one when a round handed that section
finds it already there. While a credit is live the section is not handed out
again, but it is not done: what depends on it waits until another account
confirms the credit. Credits exist only for items with a fingerprint (an `fp:`
clause under a `fingerprint-rule` line); every rule below is about one section
and one fingerprint, which this page calls a pair. Credits and target landings
are audited from the [audit queue](audit-queue.md).

## Records

Credits live in the shared claims repository beside the author leases, one
chain of commits per pair:

```text
refs/tauceti-credits/v1/<area>/<slug>/<fp_rule>/<fp>
```

Each commit is one record: an empty tree and a JSON message whose `schema` is
`tauceti-credit/v1`. Its parent is the record before it, so the ref's history is
the pair's history. There are three kinds:

- `credit`: `focus`, `id`, `fp`, `fp_rule` (which must be the ref's pair),
  `content` (`repository` and the full `revision` inspected), `evidence`
  (`pulls` as `{number, url}`, `declarations` as `{name, in, checked}` with `in`
  `TauCeti` or `Mathlib`, a `mathlib` note, and `coverage`, how the cited
  material covers the whole section), `author`, `created_at`, `expires_at` (at
  most 30 days later), and optionally `worker` and `roadmap_sha`.
- `confirmation`: the `credit` (its record id), the `reviewer`, the fixed
  `statement` "compared the cited declarations with the whole section", `at`
  and an optional `note`.
- `withdrawal`: the `credit`, `by`, `reason` and `at`.

Records are added with a compare-and-swap push on the pair's ref, so a write
that did not read the newest record is refused and has to read and decide again.
A push whose answer is lost counts as written when its commit is anywhere in the
pair's chain, even after another writer has appended to it, so it is not made twice.
Nothing is deleted: lease clean-up (`claim.sh gc`) removes only
`refs/tauceti-claims/*`, and an expired or withdrawn credit stays as history.

## What the records amount to

Credits are one kind of record about a section; an assessment or a landing can also
decide what becomes of the item
([sections with fingerprints](target-lists.md#sections-with-fingerprints)).

| Records of a pair | State | The item |
| --- | --- | --- |
| none | `none` | as without credits |
| an unconfirmed credit inside the pair's window | `live` | not handed out; not done |
| a credit confirmed by an account other than its author | `confirmed` | done, and it does not expire |
| credits, none live or confirmed | `expired` | as without credits |
| every credit withdrawn | `withdrawn` | as without credits |
| a record that cannot be read | `malformed` | not handed out; not done; a round left with nothing eligible ends as `no-progress` naming the chain when the item is in its scope or something in scope still needs it |

- **One automatic credit per pair.** A pair's window ends at the earliest
  `expires_at` of any of its credits, withdrawn ones included. A credit holds
  the item only inside that window, so a later credit, whatever evidence it
  names, cannot extend the delay; one recorded after the window ended is kept as
  `unconfirmed` and counts once it is confirmed. Pairs whose texts `editorial`
  changes or conversions join share one window: once one of them has spent it, a
  new credit at another holds nothing until it is confirmed.
- **A withdrawal outranks a confirmation**, whichever was written first.
- **A confirmation by the credit's author counts for nothing.** Fleets that
  share one account need another account, or a person, to confirm.
- **A credit for another fingerprint holds nothing.** When the section's text
  changes, its old credits stay as history, unless the change is classified
  `editorial`. A credit made under an earlier fingerprint rule counts for the same
  text through its conversion
  ([sections with fingerprints](target-lists.md#sections-with-fingerprints)).

The state depends only on what the records say (pair, times, accounts), never
on the order in which they arrived.

## How a round records one

When a round is assigned an item with a fingerprint, its assignment also tells
the agent that a section already in the library in full gets no pull request:
the agent writes a finding file instead (`finding.json` in a directory the
worker gives it, mounted read-write in Bubble) naming the TauCeti `revision` it
inspected, the `pulls` merged into `main`, the `declarations` with where each
is (`TauCeti` or `Mathlib`), a `mathlib` note when that is the evidence, and
`coverage`, which takes the section's requirements one by one. A section that
is only partly there gets no finding.

After an agent that exits normally, the worker checks the finding:

- `revision` must be the content base or one of its ancestors, as the worker's
  checkout has the base after fetching it once more from the selected content
  repository by its URL, never through a remote the agent could have changed
  (its `origin` is also set back to that repository, as before a round); a revision that is not, or a checkout that
  cannot fetch the base, refuses the finding. A Bubble
  round's content clone is the round's own and is gone when it ends, so its
  finding is checked in a clone the host makes and fetches itself
  (`refs/content-evidence` in the worker's state, no working tree), never in
  the host's round checkout, which a Bubble-only worker does not have;
- `pulls` are pull request numbers (`41` or `#41`); a URL is accepted only when
  it is the selected content repository's own URL for that pull request, and
  any other refuses the finding;
- each pull request must have landed on the content base, by the checks that
  complete a list item (merged there, or closed by the queue with a verified
  landing), and its merge commit, when the checkout knows it, must be in
  `revision`; one that has not landed, cannot be read, or landed after
  `revision` refuses the finding;
- a `TauCeti` declaration is recorded `checked: true` only when a scan of the
  Lean files at `revision` finds a declaration line for its full name, under
  its enclosing `namespace` blocks (a qualified `end Outer.Inner` closes both).
  Anything else, including names Lean generates (structure fields, for
  example), and anything after an `end` the scan cannot match to the scopes
  open at that point, is recorded `checked: false`.
  `Mathlib` declarations are recorded unchecked.

It then writes the credit, with the worker's account as author, and reads the
section's credits back. A credit that holds the section (its window is open) makes
the round a completed round with the outcome `credited`. One recorded after its
window ended holds nothing; the round's text says so, and its outcome is
`credit-queued`: the credit waits for another account to confirm it. A finding
that fails a check, or one this worker cannot record (it leases outside the
shared claims repository, or the store cannot be reached), records nothing: the
round ends as `no-progress`, and its outcome text, in the log, carries the
finding (evidence and coverage) and why it was not recorded. Each finding also
leaves a `credit_finding` activity receipt. A round that also opened a pull
request keeps the outcome that pull request gives it. Checking costs one fetch
of the content base, one pull-request read per named pull request, a local
`git grep` per declaration, and one fetch and two reads of the credit store
around one push.

A worker does not take again a section its own account has already reported
complete under the same fingerprint, or one that `editorial` changes or a
conversion carry to it: when the credits at those fingerprints hold nothing and
one of them, not withdrawn, was written by this worker's account, the item is
skipped for this worker (the listing marks it, and a round that finds nothing
else eligible says how many). The store's records are this memory; nothing is
kept locally. Other accounts are still offered the section, and a withdrawn
credit does not count.

## Which repository

By default credits live in `TauCetiProject/tauceti-claims` on GitHub
(`TAUCETI_CLAIMS_REPO`), the [claim namespace](reference.md#the-claim-namespace)
the author leases use. Every worker reads it. Only a worker whose claim
namespace is that repository writes to it: one that has fallen back to its fork,
or pins another `CLAIM_REPO`, reads credits but cannot record one, and reports
its finding in its round's outcome instead. `TAUCETI_CREDIT_FORGE=forgejo` (or
`tauceti credits --forge forgejo`) uses the shared lease repository of the
worker's Forgejo source instead, under the same rules; a source that keeps its
leases in its own repository has none to write to. The store is read and
written with Git alone (`ls-remote`, `fetch`, `push`), with a private cache
under the worker's state directory.

## `tauceti credits`

```bash
tauceti credits list                              # every pair with records, and its state
tauceti credits list --targets goals/LLN-items.md # the list's items that have records
tauceti credits show Probability/P.2.2            # every record of one section
tauceti credits confirm 545f8a8e --compared-whole-section --note "..."
tauceti credits withdraw 545f8a8e --reason "..."
```

`confirm` and `withdraw` take a credit's record id or seven or more of its first
digits. `confirm` refuses the credit's own author, and requires
`--compared-whole-section`: you state that you compared the cited declarations
with everything the section requires, and the record names you. `list --targets`
shows the credits at each item's fingerprint and at those that the `editorial`
changes and conversions of the roadmap checkout holding the list carry to it; an
item whose only records are for other fingerprints is `none`. `--json` prints
the states as JSON. Each command reads the whole credit prefix once (one fetch);
a write is one more push. On GitHub the commands act as `--github-account LOGIN`
(or `TAUCETI_GITHUB_ACCOUNT`) when given, as `tauceti work` does, and that login
is the reviewer or withdrawer the record names; with `--forge forgejo` they use
the Forgejo source's credential and select no GitHub account.
