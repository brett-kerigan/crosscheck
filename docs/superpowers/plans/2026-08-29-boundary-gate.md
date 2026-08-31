# Boundary Gate Implementation Plan

> **For agentic workers:** Implement task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. Dispatch one Agent per independent task, or a Workflow when tasks fan out. State the rigor tier in every task brief — agents gold-plate by default. This repo has no `docs/rigor-policy.md`; tiers are stated per task below (HIGH = failing test first, watch it fail; NORMAL = test + implement + suite; LIGHT = no test steps).

**Goal:** Commit-granular cross-family review with a definitionally gated `git push`, plus a static findings page — per approved spec `docs/superpowers/specs/2026-08-29-boundary-gate-design.md`.

**Architecture:** Extract the per-turn pipeline into `review_core.py` (trigger-blind); add thin adapters `commit_hook.py` (async Stop-hook trigger, patch-id–keyed) and `push_gate.py` (fail-closed pre-push); `resolve.py` becomes the findings file's sole mutator (library + CLI, atomic); `findings_view.py` renders static `findings.html`.

**Tech Stack:** Python stdlib only. Tests: pytest style per `engine/tests/` conventions (sys.path insert, fake seats via `test_io_layer._patch` pattern, tmp git repos via subprocess).

**Working rules for every task:** run the full suite (`python -m pytest engine/tests -q`) before each commit; per-turn behavior is protected — any diff to existing per-turn semantics is a defect unless the spec names it. Builder commits at task boundaries; QA (codex) reviews each landing.

---

### Task 1: Relocate `_strip_ignored_sections` to `common.py` — NORMAL

**Files:** Modify `engine/common.py`, `engine/stop_hook.py`; Create `engine/tests/test_strip_sections.py`

- [ ] **Step 1: Write the test**

```python
# engine/tests/test_strip_sections.py
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import common  # noqa: E402

DIFF = ("diff --git a/x.py b/x.py\n+code\n"
        "diff --git a/notes.md b/notes.md\n+prose\n"
        "diff --git a/y.py b/y.py\n+more\n")

def test_strips_ignored_sections():
    out = common.strip_ignored_sections(DIFF, {".md"})
    assert "+code" in out and "+more" in out and "+prose" not in out

def test_noop_on_empty_inputs():
    assert common.strip_ignored_sections("", {".md"}) == ""
    assert common.strip_ignored_sections(DIFF, set()) == DIFF

def test_stop_hook_alias_points_at_common():
    import stop_hook
    assert stop_hook._strip_ignored_sections is common.strip_ignored_sections
```

- [ ] **Step 2: Move the function** — cut `_strip_ignored_sections` from `engine/stop_hook.py` (currently near the top, after `_append`) into `engine/common.py` as `strip_ignored_sections(diff, ignore_exts)` (same body, public name). In `stop_hook.py` replace the definition with `_strip_ignored_sections = common.strip_ignored_sections` at the same spot.
- [ ] **Step 3: Run** `python -m pytest engine/tests -q` — all green (new file included).
- [ ] **Step 4: Commit** `git commit -m "refactor: strip_ignored_sections moves to common (shared by both collectors)"`

### Task 2: Extract `review_core.py` — HIGH

**Files:** Create `engine/review_core.py`, `engine/tests/test_review_core.py`; Modify `engine/stop_hook.py`

- [ ] **Step 1: Write the failing equivalence test**

```python
# engine/tests/test_review_core.py
import json, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import review_core, stop_hook, seats  # noqa: E402
from test_io_layer import VERDICT  # noqa: E402

def _fake_seats(results_log):
    def fake_run_seat(seat, packet, task_id, config, repo=None):
        results_log.append(seat)
        return {"seat": seat, "model": "fake-" + seat, "parsed": json.loads(VERDICT),
                "in_tokens": 1, "out_tokens": 1, "cost_est_usd": 0.0}
    return fake_run_seat

def _task(tmp_path):
    return {"task_id": "t_eq1", "cwd": str(tmp_path), "prompt": "fix the bug",
            "task_type": "logic", "session_id": "s"}

def _config():
    return {"enabled": True, "shadow": False, "gemini_enabled": True,
            "singleton_escalation_enabled": True, "daily_cap_usd": 3.0,
            "packet_caps": {"prompt_chars": 4000, "context_chars": 3000, "change_chars": 40000},
            "seats": {"mini": {"family": "openai", "tier": "standard"},
                      "gemini": {"family": "google", "tier": "standard"}}, "repos": {}}

def test_review_writes_legacy_finding_schema(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(seats, "run_seat", _fake_seats(calls))
    monkeypatch.setattr(seats, "todays_spend", lambda ch, repo: 0.0)
    monkeypatch.setattr(review_core, "FINDINGS", str(tmp_path / "findings.jsonl"))
    monkeypatch.setattr(review_core, "AUDITS_DIR", str(tmp_path / "audits"))
    out = review_core.review(_task(tmp_path), "diff --git a/a.py b/a.py\n+x", _config())
    assert out["status"] == "audited" and out["n_flagged"] == 1
    row = json.loads(open(tmp_path / "findings.jsonl").read().splitlines()[0])
    for key in ("finding_id", "ts", "task_id", "cwd", "repo_root", "task_type",
                "n_convergent", "seats", "location", "mechanism", "status"):
        assert key in row
    assert row["status"] == "open"
    assert "trigger" not in row  # per-turn rows keep the legacy schema exactly

def test_source_stamp_lands_on_finding_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(seats, "run_seat", _fake_seats([]))
    monkeypatch.setattr(seats, "todays_spend", lambda ch, repo: 0.0)
    monkeypatch.setattr(review_core, "FINDINGS", str(tmp_path / "findings.jsonl"))
    monkeypatch.setattr(review_core, "AUDITS_DIR", str(tmp_path / "audits"))
    review_core.review(_task(tmp_path), "diff --git a/a.py b/a.py\n+x", _config(),
                       source={"trigger": "commit", "commit": "abc123", "patch_id": "p1",
                               "artifact_path": "artifacts/t_eq1.diff"})
    row = json.loads(open(tmp_path / "findings.jsonl").read().splitlines()[0])
    assert row["trigger"] == "commit" and row["commit"] == "abc123" and row["patch_id"] == "p1"

def test_stop_hook_audit_delegates():
    assert stop_hook.audit.__wrapped__ is review_core.review
```

- [ ] **Step 2: Run to verify failure** `python -m pytest engine/tests/test_review_core.py -q` — FAIL: `ModuleNotFoundError: review_core`.
- [ ] **Step 3: Create `engine/review_core.py`** — move from `stop_hook.py`, verbatim except as noted: `audit()` (renamed `review(task, artifact, config, source=None)`), `_run_seat_logged`, `_seat_verdict_str`, `project_context`, `_append`, and the module constants they use (`BASE_DIR`, `FINDINGS`, `QUEUE`, plus new `AUDITS_DIR = os.path.join(BASE_DIR, "audits")` replacing the inline `audits_dir`). Imports: `json, os, sys, time`, then `encyclopedia`-free set: `routing, seats, stream, common`. The only body changes inside `review()`: use `AUDITS_DIR`; and where the finding row dict is built, add `**(source or {})` as the final key set before `"status": "open"` is applied (source keys must not be able to overwrite `status`: build the dict, then `row.update({k: v for k, v in (source or {}).items() if k not in row})`, then append). Everything else — shadow check, park/queue, packet, escalation, emits — byte-identical.
- [ ] **Step 4: Slim `stop_hook.py`** — delete the moved code; add `import review_core` and `import functools`; define:

```python
@functools.wraps(review_core.review)
def audit(task, artifact, config):
    return review_core.review(task, artifact, config)
```

`drain_queue` and `main()` keep calling `audit(...)` unchanged; `project_context` references become `review_core.project_context`; keep `_append` in stop_hook too (it also writes TASKS) or import it — keep a local `_append` (three lines) to avoid touching `TASKS` call sites.
- [ ] **Step 5: Run the full suite** `python -m pytest engine/tests -q` — all green, including the three new tests.
- [ ] **Step 6: Commit** `git commit -m "refactor: extract trigger-blind review_core from stop_hook (equivalence-tested)"`

### Task 3: Commit artifact collection + patch-id — HIGH

**Files:** Create `engine/commit_hook.py` (collection half), `engine/tests/test_commit_collect.py`

- [ ] **Step 1: Write the failing tests**

```python
# engine/tests/test_commit_collect.py
import os, subprocess, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import commit_hook  # noqa: E402

def _git(cwd, *a):
    subprocess.run(["git", "-C", cwd, *a], check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})

def _repo(tmp_path):
    d = str(tmp_path / "r"); os.makedirs(d); _git(d, "init", "-q", "-b", "main"); return d

def _commit(d, name, content, msg="c"):
    p = os.path.join(d, name); os.makedirs(os.path.dirname(p), exist_ok=True)
    open(p, "w").write(content); _git(d, "add", "-A"); _git(d, "commit", "-qm", msg)
    return subprocess.run(["git", "-C", d, "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()

CFG = {"ignore_exts": [".md"], "packet_caps": {"change_chars": 40000}}

def test_root_commit_reviews_against_empty_tree(tmp_path):
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n", "root")
    art, changed = commit_hook.collect_commit_artifact(d, sha, CFG)
    assert art and "a.py" in art and changed == ["a.py"]

def test_md_only_commit_yields_no_artifact(tmp_path):
    d = _repo(tmp_path); _commit(d, "a.py", "x = 1\n")
    sha = _commit(d, "notes.md", "prose\n", "docs")
    art, changed = commit_hook.collect_commit_artifact(d, sha, CFG)
    assert art is None and changed == ["notes.md"]

def test_patch_id_stable_across_cherry_pick_changed_by_amend(tmp_path):
    d = _repo(tmp_path); _commit(d, "a.py", "x = 1\n")
    sha = _commit(d, "b.py", "y = 2\n", "feat")
    pid = commit_hook.patch_id(d, sha)
    _git(d, "checkout", "-qb", "side", "HEAD~1")
    _git(d, "cherry-pick", sha)
    sha2 = subprocess.run(["git", "-C", d, "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    assert commit_hook.patch_id(d, sha2) == pid and sha2 != sha
    open(os.path.join(d, "b.py"), "a").write("z = 3\n")
    _git(d, "add", "-A"); _git(d, "commit", "-q", "--amend", "--no-edit")
    sha3 = subprocess.run(["git", "-C", d, "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    assert commit_hook.patch_id(d, sha3) != pid

def test_sensitive_rename_stays_excluded(tmp_path):
    d = _repo(tmp_path); _commit(d, ".env", "SECRET=abc123\n", "add env")
    _git(d, "mv", ".env", "settings_notes.txt")
    _git(d, "commit", "-qm", "rename")
    sha = subprocess.run(["git", "-C", d, "rev-parse", "HEAD"], check=True,
                         capture_output=True, text=True).stdout.strip()
    art, _ = commit_hook.collect_commit_artifact(d, sha, CFG)
    assert art is None or "SECRET=abc123" not in art

def test_merge_commit_does_not_crash(tmp_path):
    d = _repo(tmp_path); _commit(d, "a.py", "x = 1\n")
    _git(d, "checkout", "-qb", "f"); _commit(d, "b.py", "y = 2\n", "feat")
    _git(d, "checkout", "-q", "main"); _commit(d, "c.py", "z = 3\n", "other")
    _git(d, "merge", "-q", "--no-ff", "-m", "merge", "f")
    sha = subprocess.run(["git", "-C", d, "rev-parse", "HEAD"], check=True,
                         capture_output=True, text=True).stdout.strip()
    art, changed = commit_hook.collect_commit_artifact(d, sha, CFG)
    assert isinstance(changed, list)  # artifact may be None (clean merge) — must not raise
```

- [ ] **Step 2: Run to verify failure** — FAIL: `ModuleNotFoundError: commit_hook`.
- [ ] **Step 3: Implement the collection half of `engine/commit_hook.py`**

```python
"""Crosscheck — commit-boundary trigger (async adapter). Observer identity: async, silent,
always exits 0, never instructs the session. The push gate is the guarantee; this is the
optimization that keeps the frontier reviewed. Spec: docs/superpowers/specs/2026-08-29-*.md"""
import json, os, subprocess, sys, time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import common, routing, review_core, stream  # noqa: E402

COMMIT_REVIEWS = os.path.join(BASE_DIR, "commit_reviews.jsonl")
ARTIFACTS = os.path.join(BASE_DIR, "artifacts")
_git = common.git


def _parents(cwd, sha):
    line = _git(cwd, "rev-list", "--parents", "-n", "1", sha).strip()
    return line.split()[1:] if line else []

def _first_parent_diff(cwd, sha):
    parents = _parents(cwd, sha)
    base = parents[0] if parents else common.EMPTY_TREE
    if len(parents) >= 2:
        try:  # evil-merge content only; git >= 2.36
            d = _git(cwd, "show", "--remerge-diff", "--format=", sha, big=True)
            return d, base
        except Exception:
            pass
    return _git(cwd, "diff", "-M", "-C", "--find-copies-harder", base, sha, big=True), base

def patch_id(cwd, sha):
    diff, _ = _first_parent_diff(cwd, sha)
    out = subprocess.run(["git", "patch-id", "--stable"], input=diff, text=True,
                         capture_output=True, cwd=cwd)
    return out.stdout.split()[0] if out.stdout.strip() else "empty_" + sha[:12]

def collect_commit_artifact(cwd, sha, config):
    """Commit analog of stop_hook.collect_artifact: reproducible from git objects only."""
    ignore_exts = {e.lower() for e in ((config or {}).get("ignore_exts") or [".md"])}
    _ignored = lambda p: os.path.splitext(p)[1].lower() in ignore_exts
    diff, base = _first_parent_diff(cwd, sha)
    changed = [p for p in _git(cwd, "diff", "--name-only", "-z", base, sha,
                               big=True).split("\0") if p.strip()]
    if changed and not any(not _ignored(p) for p in changed):
        return None, changed
    sensitive_dest = {dest for dest, orig in
                      common.committed_rename_origins(cwd, base).items()
                      if common.is_sensitive_path(orig)}
    diff = common.strip_ignored_sections(
        common.filter_diff(diff, extra_sensitive=sensitive_dest), ignore_exts)
    files_blob = ""
    for tf in [p for p in changed if not _ignored(p)][:5]:
        if common.is_sensitive_path(tf) or tf in sensitive_dest:
            files_blob += f"\n--- SENSITIVE FILE EXCLUDED: {tf} ---\n"
            continue
        try:  # committed state, never the working tree
            blob = _git(cwd, "show", f"{sha}:{tf}", big=True)
            if len(blob) < 30000:
                files_blob += f"\n--- CURRENT CONTENT: {tf} ---\n" + blob
        except Exception:
            pass
    artifact = common.scrub((diff or "") + files_blob)
    return (artifact if artifact.strip() else None), changed
```

(If `common.git` raises on empty output vs returning "", match `stop_hook`'s existing usage — read `common.py:git` once before writing this and mirror its error behavior exactly.)
- [ ] **Step 4: Run** `python -m pytest engine/tests/test_commit_collect.py -q` — PASS (5 tests).
- [ ] **Step 5: Full suite, then commit** `git commit -m "feat: commit artifact collection + stable patch-id (object-reproducible, scrubbed)"`

### Task 4: Trigger main loop + coverage journal — HIGH

**Files:** Modify `engine/commit_hook.py`; Create `engine/tests/test_commit_trigger.py`

- [ ] **Step 1: Write the failing tests** — cover, with `review_core.review` monkeypatched to a recorder returning `{"status": "audited", "n_flagged": 0}`: (a) `review_commit` on a fresh sha calls review once, appends a `commit_reviews.jsonl` row `{patch_id, sha, task_id, repo_root, ts, outcome}` and persists `artifacts/<task_id>.diff`; (b) second call same sha → zero review calls (patch-id hit); (c) cherry-picked equivalent sha → zero calls; (d) torn last line in the journal is tolerated (append `"{bad json"` then call — no raise); (e) `main()` with a payload for a non-git cwd returns without raising; (f) `run_frontier` reviews oldest-first over `git rev-list HEAD --not --remotes --reverse`, capped at 50. Use the tmp-repo helpers from `test_commit_collect.py` (import them).
- [ ] **Step 2: Verify failure**, then **Step 3: implement** the second half of `commit_hook.py`:

```python
def reviewed_patch_ids():
    pids = set()
    if os.path.isfile(COMMIT_REVIEWS):
        with open(COMMIT_REVIEWS, encoding="utf-8") as f:
            for line in f:
                try:
                    pids.add(json.loads(line)["patch_id"])
                except Exception:
                    continue
    return pids

def review_commit(cwd, sha, config, reviewed=None):
    pid = patch_id(cwd, sha)
    if pid in (reviewed if reviewed is not None else reviewed_patch_ids()):
        return None
    msg = _git(cwd, "log", "-1", "--format=%B", sha).strip()
    task_id = f"c_{sha[:10]}_{int(time.time())}"
    artifact, changed = collect_commit_artifact(cwd, sha, config)
    task = {"task_id": task_id, "cwd": cwd, "prompt": msg, "session_id": "commit",
            "task_type": routing.derive_task_type(msg, changed, cwd, config)}
    outcome = {"status": "skipped-no-artifact"}
    if artifact:
        os.makedirs(ARTIFACTS, exist_ok=True)
        art_path = os.path.join(ARTIFACTS, task_id + ".diff")
        with open(art_path, "w", encoding="utf-8") as f:
            f.write(artifact)
        outcome = review_core.review(task, artifact, config,
                                     source={"trigger": "commit", "commit": sha,
                                             "patch_id": pid, "artifact_path": art_path})
    with open(COMMIT_REVIEWS, "a", encoding="utf-8") as f:
        f.write(json.dumps({"patch_id": pid, "sha": sha, "task_id": task_id,
                            "repo_root": common.repo_root(cwd),
                            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "outcome": outcome.get("status")}, ensure_ascii=False) + "\n")
    return outcome

def run_frontier(cwd, config, cap=50):
    shas = [s for s in _git(cwd, "rev-list", "HEAD", "--not", "--remotes",
                            "--reverse").splitlines() if s.strip()][:cap]
    reviewed = reviewed_patch_ids()
    for sha in shas:
        out = review_commit(cwd, sha, config, reviewed=reviewed)
        if out is not None:
            reviewed.add(patch_id(cwd, sha))
    return len(shas)

def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return
    config = routing.load_config()
    if not config.get("enabled", True):
        return
    cwd = payload.get("cwd") or os.getcwd()
    if not common.is_git_repo(cwd):
        return
    if routing.is_shadow(cwd, config):
        return  # commit mode requires a live repo (spec §2 amendment); install refuses too
    run_frontier(cwd, config)

if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)  # observer identity: never block, never instruct
```

- [ ] **Step 4: Run new tests, then full suite.**  **Step 5: Commit** `git commit -m "feat: commit trigger — frontier walk, patch-id coverage journal, observer identity"`

### Task 5: `resolve.py` rework — sole mutator library + override — HIGH

**Files:** Rewrite `engine/resolve.py`; Create `engine/tests/test_resolve_override.py`

- [ ] **Step 1: Failing tests** — (a) CLI regression: open finding → `resolved` with `resolved_ts` (build a 2-row findings file, run `resolve.main()` with patched `sys.argv`); wontfix without reason exits; (b) `mark_duplicate("f_2", "f_1")` flips only f_2 to `{"status": "duplicate", "dup_of": "f_1"}`; (c) `add_override(root, "why")` appends to `overrides.jsonl`; `consume_override(root)` returns it once and stamps `consumed_ts` — second call returns `None`; reason mandatory; (d) writes are atomic: after any library call, the findings file parses line-by-line completely; (e) every successful mutation calls `findings_view.render` when importable (monkeypatch a fake module in `sys.modules`), and no call happens on a failed mutation.
- [ ] **Step 2: Verify failure.** **Step 3: Implement** — keep the CLI contract exactly (`resolve.py <fid> [wontfix <reason...>]`) and add `override <repo_root> <reason...>`. Library core:

```python
def _load(path=None):
    rows = []
    p = path or FINDINGS
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            for line in f:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return rows

def _write(rows, path=None):
    p = path or FINDINGS
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, p)
    _rerender()

def _rerender():
    try:
        import findings_view
        findings_view.render()
    except Exception:
        pass  # view is a renderer; its absence or failure never blocks a resolution

def _mutate(fid, want_status, updates):
    rows = _load(); hit = False
    for r in rows:
        if r.get("finding_id") == fid and r.get("status") == want_status:
            r.update(updates); hit = True
    if hit:
        _write(rows)
    return hit

def resolve(fid, status, reason=""):
    return _mutate(fid, "open", {"status": status,
                                 "resolved_ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                                 "resolved_by": os.environ.get("USER", "unknown"),
                                 **({"resolution_reason": reason[:500]} if reason else {})})

def mark_duplicate(fid, dup_of):
    return _mutate(fid, "open", {"status": "duplicate", "dup_of": dup_of})
```

`add_override`/`consume_override` mirror `_load`/`_write` against `OVERRIDES = os.path.join(BASE_DIR, "overrides.jsonl")` with rows `{override_id: "o_"+ts, repo_root, reason, ts, consumed_ts: None}`; consume selects the oldest unconsumed row for the repo_root, stamps `consumed_ts`, rewrites atomically, returns the row. A simple advisory lock guards `_write`: `fd = os.open(p + ".lock", os.O_CREAT | os.O_EXCL)` retried for ≤2 s, released in `finally` with `os.close` + `os.unlink` (crash-stale locks older than 60 s are removed).
- [ ] **Step 4: Run tests + full suite.** **Step 5: Commit** `git commit -m "feat: resolve.py is the findings mutator — atomic, locked, override subcommand"`

### Task 6: Commit-path dedup via `resolve.mark_duplicate` — HIGH

**Files:** Modify `engine/commit_hook.py` (`review_commit`); Create `engine/tests/test_dedup.py`

- [ ] **Step 1: Failing tests** — seed findings.jsonl with an older open row at location L/mechanism M; run `review_commit` (review_core mocked to append a new open row at L/M with the source stamp, mimicking a real flag); assert the new row became `duplicate` with `dup_of` = old id and the old row is untouched. Second case: different location → both rows stay `open`. Third: per-turn path (`stop_hook.audit`) never dedups — call it with the same mock and assert both rows `open`.
- [ ] **Step 2: Verify failure.** **Step 3: Implement** — in `review_commit`, after a successful `review(...)` with `n_flagged > 0`: load findings rows; for each row with `task_id == task["task_id"]` and `status == "open"`, scan older rows (`status == "open"`, same `repo_root`, different `task_id`) with `seats._same_locus(seats.parse_location(row["location"]), seats.parse_location(old["location"]))` and `seats._same_defect(row["mechanism"], old["mechanism"])` — on match, `resolve.mark_duplicate(row["finding_id"], old["finding_id"])` and `stream.emit("DUP", ...)`. (Check `seats.py` for the exact matcher signatures first — `_same_locus`/`_same_defect` per the designs; if `parse_location` doesn't exist, match on the stored `location` strings the way `seats.convergent_findings` does internally, reusing its helpers rather than re-implementing.)
- [ ] **Step 4: Tests + suite.** **Step 5: Commit** `git commit -m "feat: commit-path dedup — duplicate rows via resolve.mark_duplicate, never silent"`

### Task 7: `push_gate.py` — fail-closed pre-push — HIGH

**Files:** Create `engine/push_gate.py`, `engine/tests/test_push_gate.py`

- [ ] **Step 1: Failing tests** — drive `push_gate.decide(lines, cwd, config)` directly (pure function; `main()` is a thin stdin/exit wrapper): (a) open finding for this repo_root → returns `(1, message)` with the finding id and all three next-action commands in the message; (b) no open findings, all patch-ids reviewed → `(0, ...)` and an attestation row appended; (c) unreviewed commit in range → synchronous `commit_hook.review_commit` call happens (mock records it) before deciding; (d) deletion lines (`local_sha` all zeros) skipped; new-branch lines (remote all zeros) use `rev-list local --not --remotes`; (e) consumed override → `(0, ...)`, attestation carries `override_id`, second push without new override blocks again; (f) `decide` raising internally → `main()` prints `gate error (fail closed)` and exits 1 (monkeypatch `decide` to raise); (g) reviewed-but-parked (`outcome: "parked-over-cap"` in journal) → blocks with the cap cause named.
- [ ] **Step 2: Verify failure.** **Step 3: Implement** `engine/push_gate.py`:

```python
"""Crosscheck — pre-push gate. The identity flip: the observer never blocks; the gate
never silently passes. Exit 1 on ANY internal error (fail closed)."""
import json, os, sys, time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import common, commit_hook, resolve, routing  # noqa: E402

ATTESTATIONS = os.path.join(BASE_DIR, "push_attestations.jsonl")
Z40 = "0" * 40

def _range_shas(cwd, local_sha, remote_sha):
    if remote_sha and set(remote_sha) != {"0"}:
        out = common.git(cwd, "rev-list", f"{remote_sha}..{local_sha}")
    else:
        out = common.git(cwd, "rev-list", local_sha, "--not", "--remotes")
    return [s for s in out.splitlines() if s.strip()]

def decide(lines, cwd, config):
    root = common.repo_root(cwd)
    shas = []
    for ln in lines:
        parts = ln.split()
        if len(parts) != 4:
            continue
        _lref, local_sha, _rref, remote_sha = parts
        if set(local_sha) == {"0"}:
            continue  # deletion
        shas += _range_shas(cwd, local_sha, remote_sha)
    reviewed = commit_hook.reviewed_patch_ids()
    for sha in shas:  # sweep stragglers synchronously — the gate is the guarantee
        commit_hook.review_commit(cwd, sha, config, reviewed=reviewed)
    parked = [json.loads(l) for l in open(commit_hook.COMMIT_REVIEWS, encoding="utf-8")
              ] if os.path.isfile(commit_hook.COMMIT_REVIEWS) else []
    if any(r.get("outcome") == "parked-over-cap" and r.get("repo_root") == root
           for r in parked):
        return 1, ("crosscheck gate: push blocked — daily cap reached before review "
                   "completed. Raise cap_usd for this repo or record an override:\n"
                   f"  python engine/resolve.py override {root} \"<reason>\"")
    open_rows = [r for r in resolve._load()
                 if r.get("status") == "open" and r.get("repo_root") == root]
    override = resolve.consume_override(root) if open_rows else None
    if open_rows and not override:
        head = (f"crosscheck gate: push blocked — {len(open_rows)} unresolved "
                f"convergent finding(s) in {root}")
        rows = "\n".join(f"  [{r['finding_id']}] {r.get('location','?')[:80]} — "
                         f"{r.get('mechanism','')[:120]}" for r in open_rows)
        acts = ("\nnext:\n  open engine/findings.html\n"
                "  python engine/resolve.py <finding_id> [wontfix <reason>]\n"
                f"  python engine/resolve.py override {root} \"<reason>\"")
        return 1, head + "\n" + rows + acts
    with open(ATTESTATIONS, "a", encoding="utf-8") as f:
        f.write(json.dumps({"repo_root": root, "n_commits": len(shas),
                            "override_id": (override or {}).get("override_id"),
                            "ts": time.strftime("%Y-%m-%d %H:%M:%S")},
                           ensure_ascii=False) + "\n")
    ov = f" (override {override['override_id']})" if override else ""
    return 0, f"crosscheck gate: {len(shas)} commit(s) reviewed, no open findings — push allowed{ov}"

def main():
    try:
        config = routing.load_config()
        code, msg = decide([l for l in sys.stdin.read().splitlines() if l.strip()],
                           os.getcwd(), config)
        print(msg, file=sys.stderr)
        sys.exit(code)
    except SystemExit:
        raise
    except Exception as e:
        print(f"crosscheck gate error (fail closed): {e}", file=sys.stderr)
        sys.exit(1)

if __name__ == "__main__":
    main()
```

- [ ] **Step 4: Tests + full suite.** **Step 5: Commit** `git commit -m "feat: fail-closed pre-push gate — sweep, one open set, recorded single-use override"`

### Task 8: `install_gate.py` + tamper detection — HIGH

**Files:** Create `engine/install_gate.py`, `engine/tests/test_install_gate.py`; Modify `engine/commit_hook.py`, `engine/session_hook.py`

- [ ] **Step 1: Failing tests** — (a) install into a tmp repo writes `.git/hooks/pre-push` (executable, contains the absolute `push_gate.py` path) and registers `{repo_root: {shim_sha256, ts}}` in `gate_installs.json`; (b) refuses when a foreign pre-push exists (non-crosscheck content → SystemExit, hook untouched); (c) refuses when `routing.is_shadow` is true for the repo; (d) install output lists each missing enforcement control (the deny-rule and pre-receive lines appear); (e) `commit_hook.verify_gate(cwd)` with a tampered shim returns False and emits (capture `stream.emit` with a monkeypatch) a `GATE-TAMPER` event and stamps `health.json`.
- [ ] **Step 2: Verify failure.** **Step 3: Implement** — `install_gate.py` (~60 lines): shim content is

```sh
#!/bin/sh
# crosscheck push gate — installed by engine/install_gate.py; do not edit
exec python "<ABS_ENGINE>/push_gate.py" "$@"
```

`sha256` via `hashlib.sha256(shim_bytes).hexdigest()`; registry read/modify/write atomic like `resolve._write`. `verify_gate(cwd)` in `commit_hook.py`: look up `common.repo_root(cwd)` in `gate_installs.json` — absent → True (not a gated repo); present → recompute the shim hash; missing file or mismatch → `stream.emit("GATE-TAMPER", ...)`, set `health.json["gate_tamper"] = ts` (read-modify-write via `stop_hook._read_health` pattern), return False. Call `verify_gate` at the top of `commit_hook.main()`. In `session_hook.py`, find where the health line is printed and add one line when `gate_tamper` is set: `⚠ GATE-TAMPER: pre-push shim modified or missing in <repo> — reinstall with engine/install_gate.py` (read `session_hook.py` first and match its output style exactly).
- [ ] **Step 4: Tests + full suite.** **Step 5: Commit** `git commit -m "feat: gate installer + fail-visible tamper detection (shim hash, session warning)"`

### Task 9: `findings_view.py` — static renderer — NORMAL

**Files:** Create `engine/findings_view.py`, `engine/tests/test_findings_view.py`

- [ ] **Step 1: Tests** — build a findings file with one commit-trigger open row (with `artifact_path` pointing at a written fake diff containing `<script>alert(1)</script>` and a truncation marker line) + its audit json with two seat results (reuse `test_io_layer.VERDICT`), one legacy per-turn row (no artifact_path), one resolved row. `render()` then assert on the HTML string: hostile input arrives escaped (`&lt;script&gt;` present, `<script>alert` absent); both seat models and mechanisms present; the exact diff text present; legacy row shows `artifact not persisted by the per-turn mode`; resolved row shows its status; the three resolve command strings present; `findings.jsonl` byte-identical before/after render.
- [ ] **Step 2: Implement** — pure functions: `render(findings_path=..., audits_dir=..., artifacts_dir=..., out_path=engine/findings.html)` → builds the page and atomically writes (tmp + `os.replace`); `render_index(rows)`, `render_finding(row, audit, artifact_text)` return strings. Every dynamic value passes `html.escape`. The CSS and page structure are already designed and approved: copy the `<style>` block and section markup verbatim from `~/projects/guild/pilot/2026-08-29-crosscheck-upgrade/findings-mockup.html` (the approved mockup — it was built under the shipped page's constraints for exactly this purpose), replacing the mock data with the rendered rows and dropping the `mocknote` span. Diff lines are classed by prefix: `+`→`ln-add`, `-`→`ln-del`, `diff --git`/`@@`→`ln-meta`, the `⋯` budget marker→`ln-trunc`. Wire the two render call sites: `resolve._rerender()` already calls it (Task 5); add a `findings_view.render()` call (guarded try/except) at the end of `commit_hook.run_frontier` when any review ran.
- [ ] **Step 3: Tests + full suite.** **Step 4: Commit** `git commit -m "feat: static findings.html renderer — exact artifacts, both seats, escaped everything"`

### Task 10: Smoke, docs, wrap — LIGHT

- [ ] Extend `engine/tests/test_smoke_imports.py` `MODULES` list with `review_core`, `commit_hook`, `push_gate`, `install_gate`, `findings_view`.
- [ ] `docs/how-it-works.md` + `docs/architecture.md`: add a "Commit-boundary mode" section each (trigger, patch-id keying, gate semantics, override, tamper scope in the honest form); verify by grep that every pre-existing per-turn claim sentence is still present verbatim (`git diff docs/ | grep '^-'` must remove nothing).
- [ ] `README.md`: one short section under "How to run it" — install command, what gating means, the three resolve commands.
- [ ] Full suite green → `git commit -m "docs: commit-boundary mode — gated pushes, honest tamper scope"`.

---

## Self-review (performed at planning)

**Spec coverage:** §1→Task 2; §2→Tasks 3, 4, 6 (+shadow amendment in Task 4 `main()` and Task 8 install refusal); §3→Tasks 7, 8; §4→Task 9; §5→Task 5; §6→the eight test files map to Tasks 1–9; §7 risks→Tasks 8 (tamper), 6 (dedup/fatigue), 3 (truncation markers flow through artifact persistence); §8→Task 10. No uncovered requirement found.
**Placeholders:** none — two deliberate read-before-write notes remain (Task 3 `common.git` error behavior; Task 6 matcher signatures; Task 8 session_hook style) which instruct verification against real code, not deferral.
**Type consistency:** `review_core.review(task, artifact, config, source=None)` used identically in Tasks 2, 4, 6; `review_commit(cwd, sha, config, reviewed=None)` in 4, 6, 7; `resolve._load/_write/mark_duplicate/add_override/consume_override` in 5, 6, 7; journal row keys (`patch_id`, `sha`, `task_id`, `repo_root`, `ts`, `outcome`) consistent across 4 and 7.
