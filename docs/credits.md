# Credits

A credit records that a section of a [goal](target-lists.md#goals) is already in
the library: named pull requests that landed, named declarations, or existing
Mathlib material cover it. A worker writes one when a round handed that section
finds it already there. While a credit is live the section is not handed out
again, but it is not done: what depends on it waits until another account
confirms the credit. Credits exist only for items with a fingerprint (an `fp:`
clause under a `fingerprint-rule` line); every rule below is about one section
and one fingerprint, which this page calls a pair.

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
Nothing is deleted: lease clean-up (`claim.sh gc`) removes only
`refs/tauceti-claims/*`, and an expired or withdrawn credit stays as history.

## What the records amount to

| Records of a pair | State | The item |
| --- | --- | --- |
| none | `none` | as without credits |
| an unconfirmed credit inside the pair's window | `live` | not handed out; not done |
| a credit confirmed by an account other than its author | `confirmed` | done, and it does not expire |
| credits, none live or confirmed | `expired` | as without credits |
| every credit withdrawn | `withdrawn` | as without credits |
| a record that cannot be read | `malformed` | not handed out; not done; a round left with nothing eligible ends as `no-progress` naming the chain |

- **One automatic credit per pair.** A pair's window ends at the earliest
  `expires_at` of any of its credits, withdrawn ones included. A credit holds
  the item only inside that window, so a later credit, whatever evidence it
  names, cannot extend the delay; one recorded after the window ended is kept as
  `unconfirmed` and counts once it is confirmed.
- **A withdrawal outranks a confirmation**, whichever was written first.
- **A confirmation by the credit's author counts for nothing.** Fleets that
  share one account need another account, or a person, to confirm.
- **A credit for another fingerprint holds nothing.** When the section's text
  changes, its old credits stay as history.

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

- each pull request must have landed on the content base, by the checks that
  complete a list item (merged there, or closed by the queue with a verified
  landing); one that has not, or cannot be read, refuses the finding;
- each `TauCeti` declaration must be declared in a Lean file at `revision` when
  the worker's checkout has that commit; when it does not, the declaration is
  recorded with `checked: false`. `Mathlib` declarations are recorded unchecked.

It then writes the credit, with the worker's account as author. A round whose
credit is recorded is a completed round with the outcome `credited`. A finding
that fails a check, or one this worker cannot record (it leases outside the
shared claims repository, or the store cannot be reached), records nothing: the
round ends as `no-progress`, and its outcome text, in the log, carries the
finding (evidence and coverage) and why it was not recorded. Each finding also
leaves a `credit_finding` activity receipt. A round that also opened a pull
request keeps the outcome that pull request gives it. Checking costs one pull-request read per
named pull request, a local `git grep` per declaration, and one fetch and one
push for the credit.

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
with everything the section requires, and the record names you. `--json` prints
the states as JSON. Each command reads the whole credit prefix once (one fetch);
a write is one more push.
