# Pre-ship hardening review

Before publishing, the engine was put through an adversarial review across six independent lenses
(core logic, concurrency, error handling, input/encoding, security, API/cost/tests). Findings were
verified against the source, then the real ones were fixed with a regression test per bug class. The
offline suite went from 0 discoverable tests to **32 passing tests**.

A second adversarial pass before publication (a different model family reviewing the whole repo, not
the diff) found three more: the retired-model-tier flag was documented but never enforced, the packet
truncator could still cut mid-line when a single line exceeded the whole budget, and several docs
claimed guarantees the code did not make. Those are fixed and covered by the last four tests.

This document is the "found and fixed before shipping" trail. Each entry: severity, where, the
trigger, and the fix.

## Release-blockers (found and fixed)

These would have made the published tool fail immediately. Two were introduced by the public re-carve
itself and caught by the review, which is exactly what the pass is for.

| Sev | Issue | Trigger | Fix | Test |
|---|---|---|---|---|
| BLOCKER | `stream.py` not in the repo | Any hook import (`prompt_hook`/`stop_hook`) | Added the module (it was untracked in the source repo, like the logs) | `test_smoke_imports` |
| BLOCKER | `encyclopedia.py` not in the repo | `stop_hook` import | Added the module | `test_smoke_imports` |
| BLOCKER | Config seat keys `openai`/`google` did not match the code's `mini`/`gemini` lookup | First live (`shadow:false`) review → `KeyError` | Renamed config seat keys to `mini`/`gemini` | `test_io_layer` (run_seat for both seats) |

## High severity (fixed)

| Sev | Issue | Trigger | Fix | Test |
|---|---|---|---|---|
| High | Cross-family invariant bypassable | In a multi-seat plan (3 OpenAI + 2 Google), two **same-family** seats agreeing raised a flag, the correlated-error case the rule exists to defeat | Require **both** families present in a group, not merely one Google seat | `test_cross_family_required...` |
| High | git subprocesses inherited the full environment, including API keys, and ran external diff drivers | A malicious reviewed repo ships a `.git/config` external diff/textconv driver or fsmonitor hook → code runs with inherited `OPENAI_API_KEY`/`GEMINI_API_KEY` | Scope the git env to a minimal allowlist, drop any `*KEY*`/`*TOKEN*`/`*SECRET*`; force `-c core.fsmonitor= -c core.hooksPath= -c diff.external=` and `--no-ext-diff` | (manual) |
| High | stdin not forced to UTF-8 (Windows defaults cp1252) | A non-ASCII prompt (e.g. Japanese) → `UnicodeDecodeError` swallowed → the turn is silently never reviewed | `sys.stdin.reconfigure(encoding="utf-8")` in all three hooks | verified with a Japanese payload |

## Medium severity (fixed)

| Sev | Issue | Trigger | Fix | Test |
|---|---|---|---|---|
| Med | Gemini response parsed assuming `candidates[0].content.parts` | A safety-blocked / empty / MAX_TOKENS candidate → `KeyError` | Defensive parse, degrade to empty text | `test_gemini_safety_blocked` |
| Med | Missing usage block booked a silent $0 cost | A 200 with no `usage` → $0 row → daily cap never triggers while real money is spent | Fall back to a char-based token estimate and flag the row `tokens_est=True` | `test_missing_usage_is_flagged` |
| Med | User prompt stored unscrubbed to `tasks.jsonl` / `state` / `encyclopedia` | A secret pasted into a prompt lands in plaintext at rest | `common.scrub()` the prompt before any write | verified with a secret payload |
| Med | Repo matched by raw substring | A repo named `app` captured `.../appendix/...`, applying the wrong repo's shadow flag and cap (could silently take a repo live) | Match on a path **segment**, longest wins | `test_routing` |
| Med | `scrub()` only caught a fixed prefix list | `KEY=`/`TOKEN=`/`password=` assignments and several provider prefixes passed through to the model | Widened the regex + added assignment redaction (still best-effort, see Limitations) | (manual) |

## Low severity (fixed)

- **Unguarded `json.loads` over shared append-only logs** (`todays_spend`, `session_hook`, `resolve`):
  one torn line from a concurrent append broke cap accounting / hid all findings. Wrapped each per-line
  parse in `try/except: continue`.
- **Unknown `[tt:...]` tag stored verbatim** as the task_type. Now only known task types are honored
  (`test_unknown_tag_ignored`).
- **`canary.py` crashed after the paid calls** on a missing `audits/` dir, and used a collision-prone
  task_id. Added `makedirs(exist_ok=True)` before the write and a random id suffix.
- **`resolve.py` crashed** on a missing/corrupt findings file. Added guards.
- **Missing API key raised a cryptic `KeyError`.** Now a clear `RuntimeError` (`test_missing_key`).
- **API timeout lowered** 420s → 180s to shrink the worst-case hang window.
- **`session_id` sanitized** before use in file paths (path-traversal defense).
- **Health line now prints before config load** in `session_hook`, so a broken config cannot silence
  the fail-visible health output.

## Verified and found safe (no change needed)

The reviewers confirmed these hold, which is worth recording:

- **Scrub is applied on every egress path** (`build_packet` ends in `common.scrub`; the over-cap queue
  stores the already-scrubbed artifact).
- **Sensitive files are excluded** from diffs and content blobs, including rename/copy laundering and
  symlink escape (fail-closed on unparseable diff headers).
- **The prompt-injection fence token** is `secrets.token_hex` generated *after* the audited content
  exists, so reviewed code cannot forge the closing marker.
- **The Stop hook cannot block or crash the session**: it is async, wrapped, and always exits 0.
- **Network errors and non-200s degrade per-seat**, and convergence proceeds on the surviving seats.
- **All file writes specify `encoding="utf-8"`**, and stdout is reconfigured to UTF-8 before printing
  model text.

## Known limitations NOT fixed in this pass (documented, not hidden)

These are real and intentionally deferred; they are also in [docs/limitations.md](docs/limitations.md)
as help-wanted.

- **The daily cost cap is a soft start-gate, not a hard ceiling.** It is checked once before a turn
  runs; with concurrent sessions the read-modify-write on the ledger can let total spend overshoot by
  up to one plan per session. A cross-process file lock / reservation row is the proper fix.
- **The prompt→stop state handoff can race** under overlapping async turns (a new prompt can clobber a
  pending turn's snapshot). The fix is a per-turn handoff rather than a single per-session state file.
- **Reviewer calls run sequentially**, so latency sums across seats. Running them concurrently (and
  keeping the lower timeout) would cut wall-clock to ~max(seat).
- **Logs grow unbounded.** `todays_spend` re-reads the whole ledger each call. Daily rotation / a
  cached daily total is future work.
- **`scrub()` is best-effort.** It cannot catch every custom secret shape; it is a backstop, not a
  guarantee. The reviewed payload is intentionally sent to OpenAI and Google.
- **The aggregate spend line does not surface `price_est`.** Per-row estimates are flagged in the
  ledger, but the human-facing SPEND total renders estimated and confirmed prices the same way.
