# Architecture: structure beats capability

The thesis behind crosscheck is that the fixes for an AI agent's overconfidence live in the **structure
around the agent**, not in trusting a more capable agent. A more capable reviewer is still a single point
of correlated failure: when it is wrong, it is often confidently wrong, and asking it to check its own
work does not help. So the design spends its effort on structure.

Four structural commitments, in order of importance.

## 1. Cross-family independence

A flag requires agreement between two models from **different vendors** (one OpenAI, one Google). This is
the load-bearing idea. Two reviewers from the same family share training data and architecture, so they
share blind spots, and their mistakes correlate: when one hallucinates a defect, the other often
hallucinates the same one, and "they agree" means nothing. Two different families fail differently, so
agreement between them is informative. The cost is recall (a real bug only one family notices is dropped);
the benefit is that the surviving flags are trustworthy enough to read.

This is enforced in code: `routing.py` wires every code review as one OpenAI seat plus one Google seat,
and `seats.py` will not raise a flag unless the Google family is among those that converged
(`flag_needs_gemini=True`). It is not a convention a reviewer has to remember; it is the routing table.

## 2. Convergence on the same defect, matched deterministically

"Both models flagged a bug" is not enough. Two reviewers can each invent a different imaginary problem on
the same change. crosscheck raises a flag only when the two reports refer to the **same place and the same
mechanism**. That match is deterministic (a TF-IDF cosine over the mechanism text, see
[how-it-works.md](how-it-works.md)), not a third model's judgment, because a deterministic check has no
opinion to be talked out of.

## 3. The fix-writer is never the reviewer

Reviewers are fresh, blind, stateless API calls. They receive the change, the instruction that drove it,
and a context excerpt, and they answer one question. They do not see prior reviews, they do not carry
session state, and the agent that wrote the code is structurally excluded from reviewing it. Self-review
inherits the author's blind spot; independent review does not.

## 4. Deterministic checks over model judgment

Anywhere a rule can be enforced by code, it is. Task-type routing, the same-defect match, the daily cost
cap, the truncation guard, and the "a tag may raise the audit level but never lower it" rule are all
deterministic. Only the irreducibly judgmental part (is this code actually wrong?) is delegated to a model,
and even that is checked by a second, independent model. A documented norm that an agent is supposed to
remember is a norm that will eventually be forgotten; a rule routed by code is not.

## Commit-boundary mode: authority at exactly one boundary

The per-turn reviewer is an observer by design — advisory, never blocking, always exit 0 — and it
keeps that identity unchanged. Commit-boundary mode is the opt-in structural extension that gives
the same pipeline one point of authority, placed where work becomes shared: `git push`.

- **One pipeline, two triggers.** The review core (`review_core.py`) is trigger-blind: it accepts
  task metadata, an artifact, and a source-identity stamp, and never branches on who called it.
  The per-turn Stop hook and the commit trigger (`commit_hook.py`) are thin adapters over it, so
  the cross-family convergence rule is provably the same in both modes (equivalence-tested).
- **Coverage is keyed by patch-id, not sha.** `git patch-id --stable` is computed over the plain
  plumbing presentation of the change (`git diff-tree -p`, no rename/copy detection — the
  presentation git's own patch-id machinery assumes). The unit of review is the change itself: a
  clean rebase or cherry-pick keeps its review; a content-changing amend or squash is a new
  shipping unit and is re-reviewed (a rewrite that leaves the diff byte-equal — a message-only
  amend — keeps its review, because the shipping content is unchanged).
- **The push gate is definitional, not behavioral.** `push_gate.py` (a pre-push hook installed by
  `install_gate.py`) blocks while any open convergent finding exists for the repo, sweeps
  unreviewed commits through the same review synchronously at push time, and **fails closed**: an
  internal error blocks with `gate error (fail closed)` rather than passing silently — the
  deliberate inversion of the observer's always-exit-0. There are no modes or switches to soften
  it; only parameters.
- **The only bypass is recorded and single-use.** `resolve.py override <repo_root> "<reason>"` —
  reason mandatory, consumed exactly once, referenced by id in the push attestation. Structure
  again: the escape hatch exists, but it cannot be used silently or repeatedly.
- **The tamper claim is scoped honestly.** Locally the gate is **deterrence plus detection, not
  prevention**: `git push --no-verify` bypasses the hook, and the shim lives in agent-writable
  `.git/`. So the authority on which repos are gated is the engine-side, human-owned registry
  (`gate_installs.json`), the shim's hash is verified on every pass, and tampering is surfaced
  loudly (a `GATE-TAMPER` event and a degraded health line at every session start) rather than
  claimed impossible. The enforcement ceiling — a harness deny rule on `git push --no-verify` and
  a server-side pre-receive mirror — is documented as living outside this repo, per the claims
  discipline below.

## What this buys, and what it does not

It buys a **usable signal**: on the live run, the convergence rule turned a 76% raw alarm rate into a 5%
flag rate, and most survivors were real (see [case-study.md](case-study.md)).

It does not buy **completeness**. Convergence trades recall for precision on purpose. It also has one
failure mode it cannot catch by construction: when both models are fed the *same corrupted input*, they
can correlate on a *shared induced error* rather than on a real defect. That happened on the live run (a
review packet truncated mid-file made both reviewers misread the cut as a syntax error) and is documented
honestly in [limitations.md](limitations.md). The fix was structural (cut only at section and line
boundaries, and label the cutoff explicitly),
which is the same lesson as everything above: the failure was in the structure feeding the models, so the
fix went there too.

## Claims discipline

Every load-bearing claim in this repository is tagged as one of: **verified by code/test**, **measured on
the live run**, **author-judged**, or **demonstrated in a different regime / not yet proven**. The README
carries the summary table. The rule is that no claim is allowed to read as proven when it is only asserted.
That discipline is itself part of the architecture: an oversight tool that overstates its own evidence is
the first thing it should have caught.
