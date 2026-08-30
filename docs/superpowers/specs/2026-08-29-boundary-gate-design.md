# Commit-boundary gate + findings view — design spec

Status: approved at CEO gate 2026-08-29 (guild pilot, PACT rulings R1–R6). Sources: two
independent designs (Claude family, OpenAI family), confronted; artifacts in the guild repo
under `pilot/2026-08-29-crosscheck-upgrade/`.

**One sentence:** a repo that adopts commit-boundary review has every commit reviewed by the
existing cross-family pipeline, keyed by patch-id, and `git push` is blocked while any open
convergent finding exists — resolvable only by a human through `resolve.py`.

## Goals / non-goals

Goals: commit-granular review through the unchanged convergence core; a definitionally gated
push boundary; a findings page that shows exactly what reviewers saw and what they said.
Non-goals: any change to per-turn behavior or its public claims; a server or JS in the view;
git-side trigger hooks; implementing the pre-receive mirror (documented as the enforcement
ceiling, not built here); configurable gate behavior (no modes — parameters only).

## Architecture

**Added** (all `engine/`, stdlib-only): `review_core.py`, `commit_hook.py`, `push_gate.py`,
`install_gate.py`, `findings_view.py`.
**Changed:** `stop_hook.py` (becomes a thin caller), `resolve.py` (override subcommand,
atomic write, view regeneration), `config.json` (parameters only), `session_hook.py`
(gate-tamper warning line), docs.
**Data** (engine tree, human-owned, append-only jsonl): `commit_reviews.jsonl`
(patch_id, sha, task_id, verdict, repo_root, ts), `push_attestations.jsonl`,
`overrides.jsonl`, `gate_installs.json`, `artifacts/<task_id>.diff`, generated
`findings.html`.

Data flow: commit lands → next Stop, `commit_hook` walks the unpushed frontier → unreviewed
patch-ids get artifacts built and reviewed via `review_core.review()` → findings/audits/
artifact persisted → at `git push`, `push_gate` sweeps stragglers synchronously, then decides
→ humans read `findings.html`, act through `resolve.py`, which regenerates the page.

## 1. `review_core.py` — the extraction (R1)

Move the orchestration currently inside `stop_hook.audit()` into
`review_core.review(task, artifact, config, source)`: packet construction
(`seats.build_packet`), routing (`routing.plan_for`), seat calls (`seats.run_seat`),
singleton escalation, `seats.convergent_findings`, audit-record and finding-row creation.
`review()` accepts data only — task metadata, artifact, changed paths, source identity
(`{"trigger": "turn"|"commit", ...stamp fields}`), output paths. It never branches on which
trigger called it; no behavior flags.

`stop_hook.py` keeps `collect_artifact()` and its exact contract — async, emits nothing to
stdout, always exits 0, never instructs the session — and calls `review_core.review()`.
Equivalence tests (below) prove per-turn routing, packets, escalation, convergence, and
schemas byte-match the pre-refactor behavior under mocked seats.

## 2. Commit trigger — `commit_hook.py` (R2)

- A **second Stop-hook entry** in human-owned `settings.json`. Not a git hook: nothing in
  agent-writable `.git/`, observer identity preserved (async, `stream.emit` only, exit 0
  always). The trigger is an optimization; the gate's sweep is the guarantee — a killed
  session or human commit outside a session is caught at push.
- Frontier: `git rev-list HEAD --not --remotes` via `common.git` (scoped env). For each sha
  whose `git patch-id --stable` is absent from `commit_reviews.jsonl`, build and review.
- **Artifact per commit** (reproducible from git objects, never the working tree):
  first-parent diff `common.git(cwd, "diff", "-M", "-C", "--find-copies-harder", sha+"^",
  sha, big=True)`; root commits diff from `common.EMPTY_TREE`; merge commits use
  `--remerge-diff` (evil-merge content only), first-parent as fallback (R6). Then the
  per-turn filter chain in the same order: `common.committed_rename_origins` →
  `common.filter_diff` (fail-closed) → `_strip_ignored_sections` (relocated to `common.py`,
  imported by both collectors) →
  content blobs via `git show sha:path` → `common.scrub` last. Same `packet_caps`. The
  commit message serves as the packet's "instruction that drove the change" — no new packet
  shape. `routing.derive_task_type(commit_msg, changed_paths, cwd, config)` as per-turn.
- Finding rows gain `commit`, `patch_id`, `trigger:"commit"`; the scrubbed packet diff is
  persisted to `artifacts/<task_id>.diff` (what the view renders). A
  `commit_reviews.jsonl` row is written whether or not findings result.
- **Coverage keying — patch-id, never sha:** clean rebase/cherry-pick ⇒ same patch-id ⇒ no
  re-review, no re-spend. Amend/squash ⇒ new patch-id ⇒ reviewed as the new shipping unit.
- **Dedup (commit path only, R6):** after its review completes, the commit adapter
  reclassifies its own just-written rows against *older* open findings for this
  `repo_root` using the existing deterministic matcher (`seats._same_locus` AND
  `seats._same_defect`); a match becomes `status:"duplicate", dup_of:<id>` — recorded,
  never silent, reports never discarded. The mutation is performed by
  `resolve.mark_duplicate()` — `resolve.py` is the findings file's only mutator, as a
  library as well as a CLI. The gate counts only `open`. The core gains no dedup
  parameter (R1 discipline).
- Spend: existing per-repo caps apply unchanged via `routing.cap_for` /
  `seats.todays_spend`.
- **Shadow is incompatible with commit-boundary mode** (amended after code read:
  `routing.is_shadow` is consulted inside the shared pipeline, so a shadowed repo would
  never complete commit reviews and the fail-closed gate would block every push).
  `install_gate.py` refuses to install into a shadowed repo; per-turn/commit overlap in a
  live repo is handled by dedup and the shared cap.

## 3. Push gate — `push_gate.py` + `install_gate.py` (R3, R5)

- **Install** (`python engine/install_gate.py <repo_root>`, human-run): writes a 3-line sh
  shim exec-ing `python <abs>/engine/push_gate.py` to `.git/hooks/pre-push` (chmod +x);
  refuses to overwrite a foreign hook; records `{repo_root, shim_sha256, ts}` in
  `gate_installs.json` — the engine-side registry is the authority on which repos are
  gated, never the agent-writable `.git/`. Install completes with a loud warning listing
  any missing enforcement controls (harness deny rule on `git push --no-verify`;
  pre-receive mirror) and prints the deterrence-not-prevention scope.
- **Check** (per `<local_ref> <local_sha> <remote_ref> <remote_sha>` stdin line; range
  `remote_sha..local_sha`, `EMPTY_TREE` base for new refs; deletions skip):
  1. every commit's patch-id present in `commit_reviews.jsonl`, else review it
     **synchronously now** through the identical path (sequential, cap-checked, no human
     interaction);
  2. zero `status:"open"` findings for this `repo_root` — **one repo, one open set** (R3):
     per-turn findings included; findings outlive history rewrites; a rewrite is not a
     resolution. (Recorded dissent: reachability-scoped blocking. Revisit trigger: gate
     fatigue appearing in the pilot ledger.)
- **Pass:** append attestation `{remote, local_sha, n_commits, override_id|null, ts}`,
  exit 0. **Fail:** exit 1; stderr names the cause and the exact next commands —
  `crosscheck gate: push blocked — N unresolved convergent finding(s) in <repo>`, one line
  per finding (`[f_…] location — mechanism[:120]`), then `open findings.html` /
  `python engine/resolve.py <id> [wontfix <reason>]` /
  `python engine/resolve.py override <repo_root> <reason>`. Over-cap and offline sweeps
  block with their own named cause. Any internal exception: exit 1, `gate error (fail
  closed)` — the deliberate identity flip from the observer's always-exit-0.
- **Override:** `resolve.py override <repo_root> <reason…>` — reason mandatory, single-use
  row in `overrides.jsonl`; the gate consumes it (`consumed_ts`) and the attestation
  records `override_id`. The only bypass; no env var, config switch, or magic commit
  message exists.
- **Tamper (detect, never claim prevent):** `commit_hook` and `session_hook` verify the
  shim's sha256 against `gate_installs.json` on every pass — mismatch/deletion emits a
  `GATE-TAMPER` stream event, degrades `health.json`, and warns at every SessionStart.
  Attestation-gap detection: remote head advanced past the last attested sha ⇒ same loud
  warning. Docs state plainly that `--no-verify` bypass is possible locally and that the
  enforcement ceiling is harness deny rules + a server-side pre-receive mirror.

## 4. Findings view — `findings_view.py` (R4)

- **Static `findings.html`**, atomically regenerated: after each review batch and after
  every successful `resolve.py` write. No server, no JS, no second write path — the
  resolution affordance is the printed, copyable `resolve.py` command. All dynamic text
  passes `html.escape` (reviewer output derives from attacker-influenceable code); no
  external assets; inline CSS only.
- **Index:** open findings first, then duplicate/resolved/wontfix. Per row: id, repo, ts,
  task_type, `n_convergent` + seats, commit short-sha (commit rows), location, mechanism
  excerpt, status chip. Header: `session_hook._health_line()` content + per-repo gate
  status (installed / TAMPER) + open/resolved/wontfix counts.
- **Detail card:** (1) ids, repo_root, commit sha + first message line, patch_id, ts,
  status, `dup_of`/override linkage; (2) convergence panel — cross-family badge,
  `n_convergent`, participating seats, the rule stated ("same place: `_same_locus`; same
  problem: `_same_defect`"), never recomputed; (3) **the exact persisted
  `artifacts/<task_id>.diff`** rendered mono with ±hunk coloring and truncation markers —
  never a fresh re-diff (legacy per-turn findings without a persisted artifact show
  "artifact not persisted by the per-turn mode" plus location/mechanism); (4) both seat
  reports side by side from `audits/<task_id>.json`: model id, bug_found, location
  (`seats.location_str`), defect_type/subject, full mechanism, confidence,
  tokens/cost/latency, raw scrubbed report, errors; non-claiming and escalation seats
  below; (5) resolution panel — existing resolution metadata, or the copyable commands.

## 5. `resolve.py` changes

Sole mutation path retained. Adds: atomic replace + advisory cross-process lock; fields
`resolution`, `resolution_reason`, `resolved_ts`, `resolved_by`; the `override` subcommand
(§3); calls `findings_view.render()` only after its own successful write. Existing
resolve/wontfix semantics unchanged (wontfix reason stays mandatory).

## 6. Test plan (offline; tmp git repos via subprocess; seats mocked per `test_io_layer._patch`; no network, no spend)

| File | Proves |
|---|---|
| `test_review_core.py` | both triggers produce identical routing/packets/escalation/convergence/audit/finding schemas; per-turn byte-equivalence with pre-refactor behavior |
| `test_commit_collect.py` | root/normal/merge (`--remerge-diff` + fallback) diffs; rename-laundering excluded; `.md`-only commit skipped; patch-id stable across cherry-pick, changed by amend/squash; blobs from committed state; Unicode/binary paths; deterministic artifacts |
| `test_commit_trigger.py` | frontier walk; skip-if-reviewed; no duplicate seat calls per patch-id; torn jsonl rows tolerated; always exit 0 |
| `test_push_gate.py` | stdin parsing (new branch, update, deletion, multiple refs, force-push); open finding blocks with id + command in stderr; clean range attests + exit 0; synchronous sweep; internal exception ⇒ exit 1; cap-block message; override consumed exactly once |
| `test_install_gate.py` | shim written + hash registered; refuses to overwrite a foreign pre-push hook; warning output lists each missing enforcement control |
| `test_resolve_override.py` | mandatory reason; single-use; recorded; ordinary resolve/wontfix regression; concurrent-lock; atomic replace; view regenerated after write only |
| `test_dedup.py` | matching open finding ⇒ `duplicate`+`dup_of`; non-matching ⇒ `open`; per-turn path untouched |
| `test_findings_view.py` | exact stored diff + both reports rendered; convergence metadata preserved; hostile HTML escaped; rendering never mutates `findings.jsonl`; legacy-finding placeholder |
| `test_smoke_imports.py` | extended with the five new modules |

## 7. Risks

1. **Bypass/tamper** — shim-hash + attestation-gap detection surfaced every session;
   deny-rule and pre-receive mirror documented as the real ceiling; the "gated" claim is
   never made beyond what is enforced.
2. **Stale blockers → gate fatigue → rubber-stamp resolves** — duplicate suppression,
   precision-first convergence (measured 5% flag rate), copyable one-command resolution,
   mandatory logged reasons; pilot ledger watches for fatigue (R3 revisit trigger).
3. **Large/truncated commit diffs** — `seats._fit_to_budget` markers preserved into the
   persisted artifact and rendered prominently; deterministic caps; pathological cases in
   `test_commit_collect.py`.

## 8. Documentation updates

`docs/how-it-works.md` and `docs/architecture.md` gain the commit-boundary sections; every
existing per-turn claim ("advisory, never blocks the session, exits 0") stays verbatim —
authority exists only at the push boundary, and the tamper scope is stated in the honest
form (deterrence and detection locally; prevention server-side).
