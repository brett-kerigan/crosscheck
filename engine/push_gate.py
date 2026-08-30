"""Crosscheck — pre-push gate. The identity flip: the observer never blocks; the gate
never silently passes. Exit 1 on ANY internal error (fail closed).
Spec: docs/superpowers/specs/2026-08-29-boundary-gate-design.md §3.
"""
import json
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import commit_hook  # noqa: E402
import common  # noqa: E402
import resolve  # noqa: E402
import routing  # noqa: E402

ATTESTATIONS = os.path.join(BASE_DIR, "push_attestations.jsonl")
Z40 = "0" * 40


def _range_shas(cwd, local_sha, remote_sha):
    # rev-list emits shas only — no diff content — so the --no-ext-diff guard that
    # content-producing calls need (see commit_hook._first_parent_diff) doesn't apply here.
    if remote_sha and set(remote_sha) != {"0"}:
        out = common.git(cwd, "rev-list", f"{remote_sha}..{local_sha}")
    else:  # new ref: everything local that no remote-tracking ref already has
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
            continue  # deletion: nothing new ships
        shas += _range_shas(cwd, local_sha, remote_sha)
    reviewed = commit_hook.reviewed_patch_ids(root)
    parked = False
    for sha in shas:  # sweep stragglers synchronously — the gate is the guarantee
        out = commit_hook.review_commit(cwd, sha, config, reviewed=reviewed)
        if out is None:
            continue
        status = out.get("status")
        if status in commit_hook.COVERED_OUTCOMES:
            reviewed.add(commit_hook.patch_id(cwd, sha))  # dedupe within this push
        elif status == "parked-over-cap":
            # Cap detection is THE SWEEP'S OWN outcome, not a journal scan: parked rows
            # never cover, so this sweep just retried every previously-parked sha in
            # range — a still-parked one blocks NOW; a successful retry unblocks with
            # no human action (a stale journal row can no longer block forever).
            parked = True
    open_rows = [r for r in resolve._load()
                 if r.get("status") == "open" and r.get("repo_root") == root]
    # The override is THE bypass (single-use, reason on record): consumed once per push,
    # it lifts every block cause its own block messages name — the cap block included.
    override = resolve.consume_override(root) if (parked or open_rows) else None
    if parked and not override:
        return 1, ("crosscheck gate: push blocked — daily cap reached before review "
                   "completed. Raise cap_usd for this repo or record an override:\n"
                   f"  python engine/resolve.py override {root} \"<reason>\"")
    if open_rows and not override:
        head = (f"crosscheck gate: push blocked — {len(open_rows)} unresolved "
                f"convergent finding(s) in {root}")
        rows = "\n".join(f"  [{r['finding_id']}] {r.get('location', '?')[:80]} — "
                         f"{r.get('mechanism', '')[:120]}" for r in open_rows)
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
    return 0, (f"crosscheck gate: {len(shas)} commit(s) reviewed, no open findings — "
               f"push allowed{ov}")


def main():
    try:
        config = routing.load_config()
        code, msg = decide([ln for ln in sys.stdin.read().splitlines() if ln.strip()],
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
