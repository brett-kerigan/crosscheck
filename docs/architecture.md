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
