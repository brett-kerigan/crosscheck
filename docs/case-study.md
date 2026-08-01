# Case study: one week live on Project X

This is the first real-money evidence for crosscheck. It ran live for one week on **Project X**, a private
Python project under active, high-churn development (an agent coding session editing it many times a day).
Every number here comes from that run's own billing ledger and per-turn records.

**Read this as a case study, not a benchmark.** It shows the convergence rule doing what it is designed to
do on real work, at a known cost. It does **not** establish a catch rate, because there is no independent
oracle for what both models missed. The honest gaps are in [limitations.md](limitations.md).

## What it cost

![Daily spend on Project X](img/spend_by_day.png)

| | |
|---|---|
| Total spend | **$34.21** over 7 days |
| Billed reviewer calls | 371 (171 OpenAI at $14.29, 200 Google at $19.91) |
| Reviewer calls attempted | 709 |
| Code turns reviewed | 298 (about $0.11 per reviewed change) |
| Tokens | 4.8M in / 2.8M out |
| Latency per reviewer call | median 72s, max 357s |

Cost scaled with churn and never hit the $10/day cap. The single busiest day came closest at $9.83.
(The $34.21 total is the unrounded ledger figure. The per-vendor and per-day numbers are each rounded to
the cent, so they sum to $34.20; the missing cent is rounding, not an unaccounted charge.)

**Why attempted and billed differ.** The routing plan asked for 709 reviewer calls across the week; 371
were actually billed. The gap is vendor rate limiting, not accounting: calls that were rejected or shed
before the model ran cost nothing and produced no verdict (see
[limitations.md](limitations.md)). Every dollar figure here is anchored on the **billing ledger**, not on
the number of calls the router intended to make, which is why the per-turn cost uses 371 and not 709.

## The convergence funnel

![Convergence funnel](img/funnel.png)

Of 604 prompts captured in the week, 298 reached the reviewers. The other 306 never went to a model and
cost $0: 272 were discussion turns where no code changed, which the router sends to a zero-reviewer plan,
and the remaining 34 were captured but filtered out before review. Of the 298 that were reviewed, 185 ran
at two reviewers and 113 escalated to three when only one family initially flagged.

Across those 298 turns, the two models **individually** reported a bug **347 times**. After requiring
cross-family agreement on the same defect, **15 flags** were raised:

- A single reviewer (either family alone) would have alarmed on **226 of 298 turns (76%)**. That is alarm
  fatigue; nobody reads a reviewer that flags three changes in four.
- Convergence cut that to **15 of 298 (5.0%)**, suppressing 211 turns' worth of non-agreeing alarms.

This is the central result, and it is a **measured** property of the run (it comes straight from the
per-turn `n_bug_claims` vs `n_flagged` records), independent of anyone's judgment about whether the flags
were correct.

## What the 15 flags were

![Findings by disposition](img/findings.png)

Dispositions below are the project owner's calls, not an independent oracle (so treat the 10/15 as
indicative, not as a verified precision figure):

- **5 flags, one real bug, fixed.** The same defect was caught on five separate iterations until it was
  fixed: a job runner whose comment promised that one component's failure would be isolated, but which
  called that component without the guard, so a single transient failure (network, dependency) would crash
  the entire job instead of degrading one part. Both families independently caught the comment-versus-code
  contradiction.
- **5 flags, real, still open.** Distinct real defects, including a **temporal data-leakage** bug (a
  computation that let future data influence a result that is supposed to use only past data) and a
  **malformed external API call** that would make every request fail.
- **5 flags, correlated false positives.** All five were the same failure mode: when a changed file was
  truncated mid-file to fit the review budget, **both** reviewers read the cut point as a syntax error and
  correlated on a phantom defect. This is the one case where cross-family independence does not protect you,
  because the error was induced by feeding both models the same corrupted input. It was fixed structurally:
  the packet is now cut at section and line boundaries, never mid-line, and carries an explicit marker
  telling the reviewer the cutoff is a budget limit and not the end of the file. See
  [limitations.md](limitations.md).

## Reading the precision

| Bucket | Count |
|---|---|
| Real and actionable (fixed + open) | 10 / 15 |
| Correlated false positive (since fixed at the source) | 5 / 15 |
| Indicative precision after the truncation fix | 10 / 10 |

The honest version: convergence delivered a low enough flag rate to be readable (5%), and on this run the
flags that survived were mostly real. The cost of that precision is recall we **cannot** measure here, and
the 10/15 is the owner's judgment, not a blind adjudication. Both caveats are real and are not hidden.

## Reproducing the figures

`python docs/make_charts.py` regenerates all three figures from the anonymized aggregate numbers above.
