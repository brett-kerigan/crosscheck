# Limitations and open questions

The honest gaps are a feature of this write-up, not an omission. crosscheck is an oversight tool; an
oversight tool that overstates its own evidence is exactly the failure it exists to catch. Here is what is
**not** proven, and where help is wanted.

## What is not measured

- **Recall is unknown.** The case study measures how many alarms convergence suppressed and what the
  survivors were. It does not, and cannot from that data, measure what **both** models missed. Convergence
  trades recall for precision by design, so the missed-bug rate is the most important open number and it is
  currently unmeasured.
- **The "10 of 15 real" figure is author-judged.** Dispositions were the project owner's calls, not a blind
  adjudication by an independent party. Treat it as indicative, not as a verified precision number.
- **Catch and quiet rates were measured in a different regime.** A separate controlled study used
  deliberately planted bugs in a code artifact that was reviewed **with a written specification present**.
  The live tool reviews changes **without** that specification. That regime difference is real, so the
  controlled-study numbers demonstrate the mechanism works but do not transfer as a production catch rate.
- **Prompt-injection resistance is hardened but not measured.** The review packet fences untrusted code and
  treats reviewer-directed text as a finding, and the structure is unit-tested. Whether that actually
  *prevents suppression* under adversarial inputs was never measured. The structure exists; the resistance
  is a hypothesis.
- **Hook latency is not yet benchmarked.** The prompt and surface hooks make no model calls and are meant
  to be fast, but the p50/p95 overhead has not been measured and published.

## Known failure modes

- **Correlated error on shared corrupted input.** Cross-family independence protects against *independent*
  model errors. It does **not** protect when both models are handed the same corrupted input: on the live
  run, a review packet truncated mid-file made both reviewers misread the cut as a syntax error and
  converge on a phantom defect (5 of 15 flags). Fixed at the source by cutting the packet only at section
  and line boundaries and labelling the cutoff explicitly, but the general lesson stands: anything that
  corrupts the shared input defeats convergence.
- **Repeated flags on an unfixed defect.** A real defect that is not fixed gets re-flagged every turn that
  touches the file (one real bug accounted for 5 of the 15 flags). This is arguably correct behavior, but a
  dedup/snooze policy would reduce noise.
- **Vendor rate limits, not cost, are the practical ceiling.** On the live run, the daily $10 cap was never
  the binding constraint; the Google model's request-rate limits were, especially with several concurrent
  sessions sharing one machine. Concretely, the router asked for 709 reviewer calls and 371 were billed:
  roughly half were shed before the model ran. A turn that loses a seat this way is reviewed by fewer
  reviewers than its plan intended, so the convergence requirement is applied to a thinner panel. That
  weakens the guarantee on those turns, and the run does not measure how often it happened per turn.

## Scope

- crosscheck is **advisory only**. It appends findings to a log and never edits the reviewed code. Blocking
  or auto-fixing modes are explicitly out of scope for this version.
- It is wired for [Claude Code](https://claude.com/claude-code) hooks. The review engine (`engine/seats.py`,
  `engine/routing.py`) is independent of that harness, but the hook entry points assume it.

## Help wanted

These are the open evaluations that would turn case-study evidence into real evidence:

1. **A recall harness.** A corpus of changes with known-planted bugs, reviewed **without** a spec (matching
   production), to measure how often convergence misses a real bug. This is the single most valuable
   contribution.
2. **A blind precision adjudication.** Re-judge a sample of flags with an independent party (ideally a third
   model family plus a human), so precision stops being author-judged.
3. **An adversarial injection suite.** Inputs engineered to make a reviewer return "clean," to measure
   whether the hardened packet actually resists suppression.
4. **A latency benchmark.** Drive each hook N times with mocked seats and publish p50/p95 harness overhead.
5. **More families.** The convergence rule generalizes beyond two vendors. Adding a third independent family
   and measuring the precision/recall trade is open.

If you take one on, the figures and aggregate numbers in [case-study.md](case-study.md) are the baseline to
beat.
