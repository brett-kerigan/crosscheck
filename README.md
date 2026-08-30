# crosscheck

**A code-review gate that raises a bug only when two independent model families agree on the same defect.**

One model reviewing code is noisy: it cries "bug" on most changes, and you stop reading. crosscheck
runs two reviewers from different vendors (an OpenAI model and a Google model) on every code change,
and raises a flag only when both independently point at the *same* defect. Disagreement is treated as
noise and suppressed.

In one week of real use on a private project, that rule turned **347 individual "bug" alarms into 15
flags**:

![Cross-family convergence funnel](docs/img/funnel.png)

The point is structural, not about model quality: a single reviewer (either vendor alone) alarmed on
**76% of code changes**. Requiring two independent families to converge cut that to **5%**, and most of
what survived was real. You do not need a smarter model to get a usable signal; you need independent
agreement.

> Honest caveat up front: this is a **case study, not a benchmark**. We can measure how many alarms the
> convergence rule suppressed and what the survivors were, but we have **no ground truth on what both
> models missed** (recall is unmeasured). See [docs/limitations.md](docs/limitations.md).

---

## The problem

LLM code reviewers are individually overconfident. Run one on every change and it flags style nits,
imagined edge cases, and plausible-but-wrong defects often enough that the output becomes noise. Lowering
its sensitivity makes it miss real bugs instead. There is no single-reviewer threshold that is both quiet
on clean code and alert on real bugs.

## The approach

Put the fix in the **structure around the reviewers**, not in trusting a better reviewer:

1. **Two independent families.** One OpenAI model, one Google model. Different training, different blind
   spots, so their *errors* are largely uncorrelated.
2. **Converge on the same defect.** A flag is raised only if both families independently report a defect
   *and* those reports refer to the same place and the same mechanism (matched deterministically, see
   [docs/how-it-works.md](docs/how-it-works.md)). Either model alone flagging is suppressed.
3. **The fix-writer never reviews its own fix.** Reviewers are fresh, blind, stateless API calls. They see
   the change and the instruction that drove it, nothing else.
4. **Deterministic checks over model judgment** wherever a deterministic check exists (routing, the
   same-defect match, the cost cap, the truncation guard are all code, not prompts).

## One real example

On the live run, both families independently flagged the same defect in a job runner: a comment promised
that one component's failure would be isolated, but the code called it without the guard, so a single
transient failure would crash the entire job. The comment claimed isolation; the code did not deliver it.
Both models caught the contradiction; it was fixed. Full anonymized write-up: [docs/case-study.md](docs/case-study.md).

## How to run it

crosscheck is wired into [Claude Code](https://claude.com/claude-code) as three hooks (it reviews each
turn of an agent coding session). It also runs in **shadow mode** by default, where it routes and logs
every turn but never calls a model, so you can size the spend at $0 before going live.

```bash
cp .env.example .env             # add OPENAI_API_KEY and GEMINI_API_KEY
python -m pip install -e ".[dev]"  # the engine itself is stdlib-only; this just adds pytest
python -m pytest engine/tests    # offline tests (no network, no spend)
```

Wire the three hooks into a Claude Code project's `settings.json` (`UserPromptSubmit`, `Stop`,
`SessionStart`) pointing at `engine/prompt_hook.py`, `engine/stop_hook.py`, `engine/session_hook.py`. Set
`shadow: false` per repo in `engine/config.json` to spend real money. See
[docs/how-it-works.md](docs/how-it-works.md) for the wiring detail.

### Gating pushes (optional commit-boundary mode)

A live (non-shadow) repo can additionally gate `git push`: every reviewable unpushed commit — one
whose change reaches beyond ignored file types (docs-only commits are journaled as covered without
spend) — is reviewed by the same cross-family pipeline (keyed by patch-id, so a clean rebase
re-reviews nothing), and the push is blocked while any open convergent finding exists — resolvable
only by a human. A commit whose review cannot complete (reviewer offline, cap reached, shadowed
repo) blocks the push with that cause named: uncovered means blocked, never silently passed.
Add a second `Stop` hook entry pointing at `engine/commit_hook.py` so commits are reviewed as they
land (the gate sweeps anything missed at push time), then install the gate:

```bash
python engine/install_gate.py <repo_root>   # writes .git/hooks/pre-push; refuses shadowed repos
```

When the gate blocks, read the generated `engine/findings.html`, then act through `resolve.py`
(the findings file's only write path):

```bash
python engine/resolve.py <finding_id>                      # mark resolved (optional reason)
python engine/resolve.py <finding_id> wontfix "<reason>"   # dismissal requires a logged reason
python engine/resolve.py override <repo_root> "<reason>"   # single-use, recorded gate bypass
```

Scope, honestly: locally this is deterrence + detection — `git push --no-verify` bypasses the hook,
and tampering with it is detected and warned, not prevented. Real enforcement is a harness deny
rule on `--no-verify` plus a server-side pre-receive mirror (see
[docs/how-it-works.md](docs/how-it-works.md)).

## What is proven vs. what is a case study

This distinction is kept deliberately sharp (full map in [docs/architecture.md](docs/architecture.md)):

| Claim | Status |
|---|---|
| A flag requires two cross-family models to agree on the same defect | **Verified by code + offline test** |
| Routing, escalation, cost cap, truncation guard, injection-hardened packet | **Verified by code + offline test** |
| The convergence rule suppressed 347 alarms to 15 on Project X | **Measured** (from that run's logs) |
| Of 15 flags, 10 were real defects | **Author-judged** on the live run (no independent oracle) |
| Catch rate / quiet-on-clean-code | **Demonstrated in a controlled seeded-bug study**, not proven in production; recall unmeasured |
| Resistance to prompt injection in reviewed code | **Hardened and unit-tested for structure; suppression resistance not yet measured** |

## Status

This is a working prototype extracted from a larger personal project, published as an engineering
portfolio piece. The per-turn reviewer is **advisory only** — it appends findings to a log and never
edits the code it reviews — while the opt-in commit-boundary gate holds real authority at one
boundary: it can block a normal `git push` until a human resolves, wontfixes, or overrides the
findings (it still never edits code, and `--no-verify` bypasses it locally, detected not prevented). Before publishing, the engine went through a six-lens adversarial review; the findings and
fixes are documented in [HARDENING.md](HARDENING.md). Contributions and the open evaluation questions
are in [docs/limitations.md](docs/limitations.md).

## License

MIT. See [LICENSE](LICENSE).
