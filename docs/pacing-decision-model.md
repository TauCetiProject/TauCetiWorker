# How the worker decides when to run, wait and spend

This page describes the decision rules as the code implements them, for anyone
designing an interface over them. [Quota and pacing](quota.md) covers
credentials and telemetry edge cases; this page covers the decisions. One
section compares the rules with the Prove.how screens (v2). The last section is
a proposal for a different rule; none of it is implemented.

Code references are to `tauceti_worker/`.

## Summary

- The worker makes one decision, between rounds: may a new round start now, and
  on which provider. It never interrupts a running round.
- For Codex, Claude and Antigravity (`agy`) subscriptions, a provider may start
  a round only while every usage window it reports is strictly under a pace
  line. The pace line is
  an allowed used% that rises with the elapsed fraction of the window.
- The worker sees only the account's total used%. It cannot tell its own usage
  from the owner's other use of the same account, and it cannot cap either.
- `auto` tries Codex first and Claude second. The order is fixed. Every other
  agent, including `agy`, runs only when named.
- Paid API work is a separate mode with a separate rule: a dollar balance that
  refills at a rate per hour. It has no window, no pace curve and no automatic
  hand-over from a subscription.

## Which rule applies to which provider

| Provider | Rule before a round starts | Source |
| --- | --- | --- |
| Codex subscription | Pace line on each reported window | `quota.py` |
| Claude subscription | Pace line on the 5-hour and weekly windows | `quota.py` |
| Antigravity subscription (`agy`) | Pace line on the 5-hour and weekly limits of each model group the round may use. Never chosen by `auto`; must be named | `quota.py` |
| Claude API (`--claude-billing api --budget`) | Dollar balance covers the next session's estimate | `budget.py` |
| Claude API without `--budget` | None | `loop.py` |
| Kiro, DeepSeek, MiniMax | None. Never chosen by `auto`; must be named | `loop.py:77` |

`tauceti usage` reads Kiro credits and OpenRouter balances for display only. It
does not affect any decision.

## The pace line

### Inputs

For each window the provider's usage endpoint reports:

- `used`: percent of the window's quota used, for the whole account.
- `elapsed`: percent of the window's duration that has passed, derived from the
  reset time.

Claude reports a 5-hour session window and a 7-day weekly window. Codex reports
one or two windows; the worker names each `session` (24 hours or shorter) or
`weekly` by its length. Antigravity reports a 5-hour and a weekly limit for each
model group. The worker reads the group of the authoring model and the group of
the review model, and both must have room.

### The curve

A curve is a list of `time%:budget%` points joined by straight lines. Points
`0:0` and `100:100` are added if omitted. The budget at the current `elapsed` is
the most the account may have used for a new round to start.

| Curve | Meaning |
| --- | --- |
| `60:40` (default) | 40% by 60% of the window, then a ramp to 100% at the reset |
| `0:0,100:100` | Clock rate: used% must be under elapsed% |
| `50:30` | 30% by the midpoint, then a ramp to 100% |
| `0:10,50:70,90:90` | 10% available at once, 70% by halfway, 90% at 90% |
| `0:50,100:50` | Flat 50%: never spend the second half |

Budgets of 100 or more mean no pace limit at that point. One curve applies to
both the session and the weekly window of a provider. Each provider can have its
own curve (`--pace-claude`, `--pace-codex`, `--pace-agy`); otherwise all use
`--pace`.

### Status of one window

`_classify_window` in `quota.py` assigns one status:

| Status | Condition | Starts a round? |
| --- | --- | --- |
| `under-pace` | `used < budget` | Yes |
| `at-budget` | `used == budget` | No (soft) |
| `over-pace` | `used > budget` | No (soft) |
| `exhausted` | `used >= 100`, or the provider says the limit is reached | No (hard) |
| `idle` | Claude or Antigravity reports no active window | Yes |
| `idle-blocked` | Idle, and the curve's budget is 0 at the start of a window | No (hard) |
| `absent`, `malformed`, `unknown` | The window is missing or unreadable | No (hard) |

Equality blocks because the next request costs something. Under the default
curve a window that has just opened has a budget of 0%, so it waits a few
minutes for the line to rise above its usage.

A provider is available only if it has at least one window and every window is
`under-pace` (or `idle`, for Claude and Antigravity). Any one window can hold the provider back.
In practice the 5-hour window blocks more often than the weekly one.

Soft and hard differ in two ways. A soft block frees itself as time passes, and
`--ignore-quota` overrides it. A hard block does neither.

### When a waiting provider frees

`_next_eligible` computes the wake time from the blocking windows:

- A soft-blocked window frees when the line rises above its current usage,
  assuming usage stays flat. The worker adds up to 3 minutes so it wakes just
  past the crossing.
- An exhausted window frees at its reset.
- A soft-blocked window on a flat or falling curve frees only at its reset.

Example: weekly window, default curve, 50% used at 60.1% elapsed. The budget is
40%. The line reaches 50% at 66.7% elapsed, which is 6.6% of 168 hours, about
11 hours away. If anything else uses the account in that time, the crossing
moves later.

## Choosing a provider

`Quota.choose` in `quota.py`:

1. `--agent codex`, `--agent claude` or `--agent agy`: only that provider
   counts.
2. `--agent auto` (default): Codex if available, otherwise Claude, otherwise
   wait.

The order does not consider which account has more left. Choosing never sends a
model request. Within Codex, the default model falls back to a second model if
the first is unavailable; that is model availability, not pacing.

## The loop

`cmd_loop` in `loop.py` repeats these steps. Each worker runs one round at a
time.

1. Check fleet capacity. If the host is full, wait 5 seconds.
2. API budget mode only: check funding (see below).
3. Read usage and choose a provider. If none is available, wait and repeat.
4. Check GitHub's rate-limit budget. If low, wait for its reset.
5. Run one round as a child process. The round has a 6-hour safety timeout.
   Nothing stops it for pacing.
6. After a productive round, pause 2 seconds. After a round with no progress,
   back off 30 seconds, doubling to a 15-minute cap.

### While waiting for quota

| Event | Timing |
| --- | --- |
| Default recheck | Every 300 seconds (`TAUCETI_POLL`) |
| Known wake time | At that time plus 5 seconds, at most 1 hour ahead |
| Local check for a changed credential or a sibling's new reading | Every 25 seconds, no network |
| Usage endpoint asked to back off (HTTP 429) | Honors `Retry-After` up to 24 hours |

### How fresh the reading is

| Provider | Reading reused for | Hard expiry |
| --- | --- | --- |
| Claude | 20 minutes | 1 hour, or the earliest window reset |
| Codex | 10 minutes | The earliest window reset |
| Antigravity | 10 minutes | The earliest window reset |

During a Claude round the reading also updates without a request. Claude Code
emits a rate-limit event that restates both windows' usage from the model
response's headers, and the worker stores it as the credential's reading
(`note_claude_stream_windows`). It never lowers a stored figure for the same
window. Codex and Antigravity have no equivalent.

Workers on one host that share a credential share one reading. A cached reading
keeps the verdict from when it was taken: an old over-pace reading does not
become permission because time passed.

### Overshoot

Pacing limits when rounds start, not how much they use. Three things carry
usage past the line:

- A round that starts just under the line runs to completion, for up to 6 hours.
- Several workers can start on the same cached reading. There is no reservation
  between them.
- The account's other use is outside the worker's control.

The provider's own hard limit still applies during a round. A model refusal
for a subscription limit ends the round and blocks that credential for up to
15 minutes.

## Overrides

| Control | Effect |
| --- | --- |
| `--pace`, `--pace-claude`, `--pace-codex`, `--pace-agy` | Change the curve |
| `--ignore-quota` | Start despite a soft block, and despite a brief usage-endpoint outage. Needs an explicit `codex`, `claude` or `agy`. Hard blocks still wait |
| `--quota-cmd CMD` | Replace the whole decision with an external command |
| `workers disable ID` | Stop the worker at once, including its current round |
| `workers restart ID` | Restart after the current round |

In `workers.toml` the same controls are the fields `pace`, `pace_claude`,
`pace_codex`, `pace_agy`, `ignore_quota` and `enabled`. A changed field restarts the worker.

When usage cannot be read, the provider counts as unavailable, not free.

## Paid API budget

This applies to a worker configured with `agent = "claude"`,
`claude_billing = "api"` and `budget = true`. Such a worker rejects pace
settings and never uses a subscription. A subscription worker never uses the
API. OpenAI API billing is not implemented.

### State

One ledger per host, shared by all API workers (`budget.py`):

- `balance`: dollars. Raised by `tauceti budget --grant N`, set by
  `--set-grant N`.
- `rate`: dollars per hour added continuously, including while workers are
  stopped (`--grant-rate N`). There is no ceiling on accumulation.
- `pending`: the sum of estimates reserved by sessions still running.
- `available = balance - pending`.

### Admission

A session starts when all of these hold (`Budget.admit`):

1. The model is not in an API throughput cooldown.
2. If the model has no cost history, no other session of that model is running.
   One calibration session runs first.
3. `available > 0` and `available >= estimate`.
4. Workers that have waited longer for the same model can also be covered.

The estimate is the 75th percentile of the last 20 settled costs for that model
and phase. With no history it is the larger of $1 and the highest of the last
20 costs of any model.

When a session ends, its actual cost replaces the estimate. The budget never
cuts off a running session, so the balance can go negative; the rate repays
the deficit before more work starts. A funding wait rechecks at the computed
funding time, at most every 60 seconds.

If the ledger cannot be read or written, work continues without accounting.

If Anthropic refuses a call for low credit, API reviews pause for every worker
on the host for 5 minutes, doubling to 1 hour, and resume on the first success.

## Comparison with the Prove.how screens (v2)

The subscription numbers in the screens agree with the code:

| Screen | Shown | Code |
| --- | --- | --- |
| 05, "Save more for later" | 50% used, target 40%, 2d 19h to reset, next check in about 11 hours | Default curve `60:40` at 60.1% elapsed gives 40%; the line reaches 50% in 11.0 hours |
| 06, "30% used by midweek" | Today's target 44%, would wait | Curve `50:30` at 60.1% elapsed gives 44.2% |
| 06 | "Running tasks can cross the pacing line" | Correct |
| 03 | "Pacing cannot cap subscription use" | Correct |
| 04 | Claude Code works while Codex waits | Matches `auto`: Codex first, Claude second |

The slider on screen 06 maps to a one-point curve `50:X`. Presets map to named
curves.

These parts of the screens have no counterpart in the code:

| Screen element | Current behavior |
| --- | --- |
| Paid backup "only when no enabled subscription can take the work" | No hand-over exists. A worker is subscription or API for its lifetime |
| OpenAI API as the paid source | Only the Claude API has a budget |
| Weekly dollar budget with a reset and a pace target (screen 07) | The budget is a balance plus a refill rate. No week, no reset, no curve. $20 a week is roughly a rate of $0.119 an hour, but unspent money accumulates |
| "Budget below recorded spend stops new API work" | The nearest equivalent is `--set-grant`, which sets the balance directly |
| "Prove.how share ~12% estimated" | The pacer reads only the account total. Nothing measures the worker's share of a subscription |
| "Pause this source" for one provider | No per-provider switch. The controls are the worker's `agent` setting and `enabled` |
| "Pause all" | `workers disable` stops the current round at once and discards it. A pause that lets the round finish is `restart`-style draining, which is not exposed as a pause |
| Only the weekly window is shown | The 5-hour window gates as well, with the same curve, and is often the one blocking |
| One pace per source | Supported per provider, but the curve is shared by that provider's session and weekly windows |
| Third and fourth rings | Antigravity is paced but outside `auto`. Kiro and OpenRouter agents are unpaced and outside `auto` |

Behavior the screens do not yet show, which affects what a contributor sees:

- A provider can be blocked for reasons other than pace: exhausted, usage
  unreadable, credential expired, usage endpoint rate-limited, or a recent
  model refusal. Each has a different wait and a different remedy.
- "Next pace check in about 11 hours" holds only if the account's usage stays
  flat. The worker rechecks at least hourly.
- A reading can be up to 20 minutes old (Claude) or 10 minutes old (Codex,
  Antigravity).
- A newly opened window blocks briefly under any curve that starts at 0%.
- Other waits unrelated to quota: host capacity, GitHub rate limits, and
  back-off after rounds that made no progress.

## Proposed: the surplus model

Status: proposal. Nothing in this section is implemented, and the measurement
it depends on is untested.

### Goal

Give the project everything the owner would not have used, and reach each reset
with nothing left over. The owner keeps using the account as usual, and the
worker runs alongside. The owner's activity is not a reason to stop.

### Why the pace line misses this goal

- It reads only the account total. Heavy use by the owner early in a window
  looks the same as heavy use by the worker and stops the worker, even when the
  owner will leave plenty unused.
- It releases the reserve late. The default holds back 60% of the allowance for
  the last 40% of the window. A worker limited by its own speed and by the
  5-hour window may not be able to spend that in the time left.
- The line reaches 100% only at the reset, so some allowance always expires.

### The rule

For each window, before starting a round:

```
surplus = allowance left - owner's forecast use before the reset - margin
```

Start a round if the surplus in every window covers the round's expected cost.
All amounts are percent of the window's allowance.

| Term | Meaning | Source |
| --- | --- | --- |
| Allowance left | 100 minus the account's used% | The usage reading the worker has today |
| Owner's forecast use | What the owner is likely to use from now to the reset, at a cautious level | The owner's history (new) |
| Margin | A fixed reserve for the owner | A setting (new) |
| Round's expected cost | What one round typically adds to used% | Measured per round (new) |

The owner's activity changes the forecast and nothing else. As the reset
approaches, the forecast falls toward zero and the worker spends what remains.

### Worked example

Weekly window, day 3. The account is at 35%: the owner used 25% and the worker
10%.

| Quantity | Amount |
| --- | --- |
| Allowance left | 65% |
| Owner's typical use from here to the reset | 20% |
| Cautious forecast | 30% |
| Surplus | 35% |

The worker runs. If the owner then has a heavy day, the forecast rises and the
surplus shrinks. Under today's default curve the same account stops at day 3
only if the total is at or over about 29%, so this account would be waiting.

### What it needs that the code lacks

1. **The worker's own share of usage.** Read the account's used% before and
   after each round and attribute the difference to the round. This is wrong
   when the owner or another worker uses the account during the round. Possible
   corrections, none checked against a live account:
   - Calibrate tokens to used% from rounds that ran with no other use, then
     estimate each round from its token counts.
   - For Claude, use the rate-limit events the worker already reads during a
     round. They give the account total after each model response, so the steps
     between a round's own responses can be attributed to it more closely than
     one before-and-after pair. They are still account totals: use by the owner
     between two responses lands in the same step. Codex and Antigravity have
     no such feed.
   - The owner's share is the account total minus the worker's share.
2. **A history.** The worker keeps only the latest reading per credential. The
   forecast needs readings over time, with the worker's share, for several
   windows.
3. **A forecast.** For each point in the window, the owner's use from that point
   to the reset in past windows, taken at a chosen percentile. A high percentile
   protects the owner; a low one donates more.
4. **The worker's top speed.** The most the worker can add to used% per hour,
   given round length and the 5-hour window. If the surplus exceeds what the
   worker can spend before the reset, it should already be running flat out,
   and the excess will expire regardless.
5. **A reservation between workers.** Several workers on one account must not
   each spend the same surplus. The API budget's `pending` total is the model.

### The 5-hour window

The same rule applies, with a short history and its own margin. Without a
margin the worker can use up the session and lock the owner out for hours while
the week still has room. The owner's use in the next few hours is harder to
forecast than their use over a week, so this margin matters more than the
weekly one.

### What the contributor sets

- One dial from "protect my use" to "donate the most". It sets the forecast's
  percentile and the margin.
- "I need it now": stop starting rounds until the owner turns it off or the
  window resets.

The interface can then show three amounts for each window: used by the owner,
used by the project, and expected to be left for the owner.

### Costs

- **It will sometimes be wrong.** In a window where the owner uses far more than
  usual, the worker will have spent allowance the owner wanted. The dial sets
  how often.
- **It needs history.** With no history there is no forecast. Until a few
  windows are recorded, the worker would use the pace line.
- **It depends on the share estimate.** If the worker's share is wrong, the
  owner's history and the forecast are wrong too.
- **It still only gates starts.** A running round can overshoot, as today.
- **A change in the owner's habits takes several windows to show.**

### Open questions

- How accurate is before-and-after differencing on a real account, and how
  coarse is the provider's used% (whole percent steps make small rounds
  invisible)?
- How fine are the figures in Claude's rate-limit events, and is there any
  per-response source for Codex or Antigravity?
- How many windows of history give a usable forecast?
- Should the forecast account for day of week and time of day?
