# Roadmap reports

Workers author against human-owned roadmaps in
[TauCetiRoadmap](https://github.com/TauCetiProject/TauCetiRoadmap), and sometimes the
roadmap is wrong: a README statement is false or lacks a hypothesis, a `Suggested.lean`
pin is false, unprovable or ill-typed, a pinned definition has the wrong body, a
prescribed route is circular, or the roadmap cites a renamed declaration. Workers never
write to the roadmap repository or to the job board. Before roadmap reports they said so
only in the prose of a PR description, where nothing picked it up, and the roadmap stayed
wrong for weeks. A roadmap report is the one sanctioned channel: a marker in the
description of a library pull request, which the job board's maintenance harvests,
checks and turns into a `REPORT` job for the roadmap's maintainers.

## What the agent does

The authoring prompt, and the PR outcome instructions every repair round receives, tell
the agent in a few sentences, as an edge case after the rules that apply to every PR
(about one PR in two thousand meets a wrong roadmap): do not prove a weaker statement
under the roadmap's name. Prove the
corrected statement and, where feasible, the counterexample or obstruction as a theorem,
then add to the PR description a `### Roadmap report` section (the one heading an
authored PR description may have) saying what is wrong, why, and the corrected statement,
followed by one marker line per error:

```
<!--tauceti-roadmap-report:v1 {"roadmap":"QuadraticFormInvariants","file":"README.md","roadmap_sha":"<40 hex>","anchor":"...","kind":"false-statement","effect":"worked-around","refutes":["TauCeti.exists_rankOne_equivalent_not_diagonalChain"],"replaces":["TauCeti.diagonalChain_iff_equivalent_of_two_le"]}-->
```

| Field | Required | Value |
|---|---|---|
| `roadmap` | yes | The roadmap's folder under the roadmap repository's active directory, `/`-separated when nested; each segment matches `[A-Za-z][A-Za-z0-9]*`. |
| `file` | yes | `README.md` or `Suggested.lean`. |
| `roadmap_sha` | yes | The 40-hex roadmap commit the agent read. Authoring and repair rounds are given the commit of the read-only roadmap checkout they read (see below). |
| `anchor` | yes | For `Suggested.lean` the declaration's name, for `README.md` a verbatim quote of the statement or its distinctive part, at most 300 characters. It must occur in that file at `roadmap_sha`, compared with runs of whitespace as one space. |
| `kind` | yes | `false-statement`, `missing-hypothesis`, `unprovable-pin`, `wrong-definition`, `circular-dependency` or `stale-name`. |
| `effect` | yes | `worked-around` (the PR proves a corrected statement in its place) or `blocked` (it lands only a partial piece, and the error still blocks the target). |
| `refutes`, `replaces` | no | At most 10 fully qualified declaration names each: the counterexample theorems, and the corrected statements. A name is at most 200 characters of non-empty parts joined by single dots, no part holding whitespace, a backtick, `<`, `>` or `@`. |

A reader finds the literal prefix `<!--tauceti-roadmap-report:v1 `, takes the text up to
the next `-->`, and decodes it as one JSON object; unknown fields are ignored. Nothing is
trimmed or case-folded before it is checked, and JSON that fails to decode for any reason,
nesting too deep included, is an invalid marker, never an error. A body
carries at most five markers: a sixth and later marker, or one that fails to parse or
validate, is invalid and the others still count. Two reports are the same report when
they agree on roadmap, file and anchor, the anchor compared with whitespace normalised and
its case kept. Generated files (`STATUS.md`, `PROGRESS.md`) are out of scope.

`tauceti_worker/roadmap_reports.py` implements this reader. Agents check a body with
`roadmap-report-check [--roadmaps DIR] [FILE]`, staged beside the other wrappers; with
`--roadmaps`, the roadmap repository's active directory at the reported commit, it also
checks anchors. The prompts give only the marker template; the field rules above reach
the agent through the checker's messages, which say what each field must be.
`gh-safe-pr-create` runs the same check on any body that carries a report marker. A
malformed report never stops the pull request: the wrapper prints what
is wrong and opens it anyway, so the agent can correct the description with
`gh pr edit`. That is deliberately weaker than the target marker, whose absence the
wrapper refuses: a report is a side channel, and a bad one must not cost a good pull
request. Repair rounds have no wrapper on their description edits; the prompt asks them
to run the checker, and the job board validates every marker again when it harvests.

Authoring and repair rounds read the roadmaps from the worker's read-only roadmap
checkout (`<state>/refs/roadmap`, mounted at `/opt/roadmap` under `--bubble`, whose
GitHub scope covers only the pull request's repositories). It is the shared snapshot
the roadmap and review phases already use: one shallow fetch per host and hour. The
prompt names its directory and gives the marker template with its commit as
`roadmap_sha`. If a repair round cannot have the checkout, the repair goes ahead, and the
prompt tells the agent to leave the marker out and say so; a later round adds it. An authoring round without the checkout does not start, as before.

A round that opens no pull request normally leaves no report: reports travel in pull
request descriptions, where the work behind them is checked and reviewed. A maintainer can
mark one open issue of the library repository on each forge as the collector of the
exceptions, with the same label on GitHub and on Forgejo, and an operator names that label in `TAUCETI_ROADMAP_REPORT_LABEL` (a short plain name: letters,
digits, `.`, `_`, `:` and `-`, at most 50 characters; anything else counts as unset). A
label rather than an issue number lets a maintainer rotate the collecting issue when it
fills up (open a new one, move the label, close the old one) with no worker
configuration change, and only accounts with triage rights can apply it. The authoring
prompt then gains one sentence: if not even the counterexample can land as a pull
request, post the section and marker, with `effect` `blocked`, as one comment on the open
issue carrying that label in the library on the round's own forge, through a two-step
command the agent runs only then (look the issue up by label, comment if one is found).
On GitHub both steps are REST calls through `gh api`, within Bubble's
repository-scoped proxy. A Forgejo round runs on the host with the source-bound `gh`
wrapper: the lookup is its emulated `gh issue list --label … --limit 1` (issues only),
and the comment is a `gh api …/issues/<n>/comments` call the wrapper posts itself. Native
rounds have no Bubble mode, so a Bubble round with a Forgejo source is not offered the
issue. The job board harvests such comments from the
library's members and contributors and marks the resulting jobs as unreviewed, since no
review stands behind them. With the setting unset or empty, nothing is posted and the
prompt says nothing. A repair round uses the issue in one case only: on GitHub, when its
workspace's `gh` can comment but cannot edit the PR description (the fallback
`agents.description_command` describes), it posts the section and marker there with the
same command and links that comment in its reply on the finding's thread, since the review
and the board read reports only from the description or the collecting issue. Forgejo
lets the PR's poster edit the description, so a Forgejo repair round is not offered it.
