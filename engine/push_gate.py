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
import stream  # noqa: E402

ATTESTATIONS = os.path.join(BASE_DIR, "push_attestations.jsonl")
Z40 = "0" * 40


def _range_shas(cwd, local_sha, remote_sha):
    # rev-list emits shas only — no diff content — so the --no-ext-diff guard that
    # content-producing calls need (see commit_hook._first_parent_diff) doesn't apply here.
    # rc-aware (QA round 4): common.git swallows a rev-list death or timeout into "" — an
    # EMPTY range — and the gate would attest a push whose commits it never enumerated.
    # Any failure here raises, and main()'s handler turns that into the fail-closed exit.
    if remote_sha and set(remote_sha) != {"0"}:
        rc, out = common.git_rc(cwd, "rev-list", f"{remote_sha}..{local_sha}")
    else:  # new ref: everything local that no remote-tracking ref already has
        rc, out = common.git_rc(cwd, "rev-list", local_sha, "--not", "--remotes")
    if rc != 0:
        raise RuntimeError("could not enumerate outgoing commits")
    return [s for s in out.splitlines() if s.strip()]


def attested_ref_heads(root):
    """{(remote, remote_ref): [attested pushed heads, oldest first]} for one repo, from
    the attestation journal — the per-(remote, ref) baseline both the gap checker
    (commit_hook.check_attestation_gap) and decide()'s interloper check compare against.
    Rows older than the ref_heads field carry no ref identity and cannot feed a per-ref
    comparison — skipped here; their pushed heads still form the migration-window weak
    baseline via legacy_attested_shas. Explicit --enroll-ref rows (install_gate, QA
    round 8) carry ref_heads too and feed the same baselines: enrollment IS the
    recorded human decision that establishes one."""
    heads = {}
    if os.path.isfile(ATTESTATIONS):
        with open(ATTESTATIONS, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if row.get("repo_root") != root:
                    continue
                for ref, sha in (row.get("ref_heads") or {}).items():
                    heads.setdefault((row.get("remote"), ref), []).append(sha)
    return heads


def legacy_attested_shas(root):
    """Union of pushed heads (local_shas/local_sha) from PRE-ref_heads attestation rows
    for one repo — the migration-window WEAK baseline (QA round 5). Legacy rows carry
    no ref identity, so the union can only UNDER-detect (a head reachable from any
    legacy push's head passes, whatever ref it was pushed to); callers must never
    clear a latch from a verdict built on it. Rows that carry ref_heads are excluded —
    they feed attested_ref_heads instead. DEFERRED rows are excluded in every format
    (QA round 8): a push recorded while its ref's history was unverifiable — rows
    carrying deferred_ref_heads, and the pre-round-8 supplemental/all-deferred rows
    marked deferred_refs — must never feed the union, because an unverified pushed
    head certifies nothing, its own ancestry included (the round-8 blocker: a
    deferred head reaching the union let the NEXT evaluation find the remote head
    covered, go conclusive, and absorb a bypass forever)."""
    shas = set()
    if os.path.isfile(ATTESTATIONS):
        with open(ATTESTATIONS, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if (row.get("repo_root") != root or row.get("ref_heads")
                        or row.get("deferred_ref_heads") or row.get("deferred_refs")):
                    continue
                shas.update(s for s in (row.get("local_shas") or []) if s)
                if row.get("local_sha"):
                    shas.add(row["local_sha"])
    return shas


def deferred_ref_heads(root):
    """{(remote, remote_ref): [deferred pushed heads, oldest first]} — refs still in
    the DEFERRED/unverified window (QA round 8). A deferred head is the pushed head
    of a gated push whose weak-baseline evaluation was inconclusive: recorded
    ref-stamped so the evaluators can tell the ref's own later pushes (inconclusive
    — enroll a baseline) from a genuine bypass (GATE-GAP), but certifying NOTHING —
    it feeds neither attested_ref_heads' baselines nor the weak legacy union.
    Journal order decides the window: any later row carrying ref_heads for the ref —
    a conclusive gated push, or an explicit install_gate --enroll-ref row — ends it,
    and older deferred entries are ignored from then on."""
    heads = {}
    if os.path.isfile(ATTESTATIONS):
        with open(ATTESTATIONS, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if row.get("repo_root") != root:
                    continue
                for ref in (row.get("ref_heads") or {}):
                    heads.pop((row.get("remote"), ref), None)
                for ref, sha in (row.get("deferred_ref_heads") or {}).items():
                    heads.setdefault((row.get("remote"), ref), []).append(sha)
    return heads


# Human cause line per uncovered outcome. ANY outcome outside COVERED_OUTCOMES — this
# table's rows and anything it has never heard of — blocks: uncovered is uncovered.
_UNCOVERED_CAUSE = {
    "parked-over-cap": ("daily cap reached before its review completed — raise cap_usd "
                        "for this repo or wait for spend to reset"),
    "shadow": ("repo is in shadow mode — reviews are logged but never run there; "
               "un-shadow the repo (or uninstall the gate)"),
    "no-audit-planned": "routing plans no reviewer seats for it — no review exists",
    "review_error": "reviewer error/offline — the review did not complete",
}


def decide(lines, cwd, config, remote=None):
    root = common.repo_root(cwd)
    attested = attested_ref_heads(root)
    dstate = deferred_ref_heads(root)  # refs whose recorded heads certify nothing (rd 8)
    legacy = None  # the weak legacy union, computed lazily when some ref needs it
    vcache = {}  # rev-parse verdicts shared across this push's weak-baseline checks
    shas = []
    heads = []  # each non-deletion line's pushed head, push order — attested below
    ref_heads = {}  # remote_ref -> pushed head: the gap checker's per-ref baseline
    deferred = []  # refs whose weak evaluation was INCONCLUSIVE this push (QA round 7)
    for ln in lines:
        parts = ln.split()
        if len(parts) != 4:
            continue
        _lref, local_sha, rref, remote_sha = parts
        if set(local_sha) == {"0"}:
            continue  # deletion: nothing new ships
        heads.append(local_sha)
        ref_heads[rref] = local_sha
        # Gate-time interloper detection (QA round 4): where this remote/ref HAS an
        # attestation history, a current remote head that is not among its attested
        # heads means commits were pushed around the gate (--no-verify, an ungated
        # clone) since our last gated pass — latch GATE-GAP now, even though the
        # bypassed commits are about to be absorbed as ancestors of this push (which
        # would hide them from the post-hoc ancestry check forever). Detection only:
        # the CURRENT push is still gated normally below.
        hist = attested.get((remote, rref), [])
        if set(remote_sha) != {"0"}:
            if hist and remote_sha not in hist:
                commit_hook.latch_gate_gap(
                    root, [rref],
                    f"⚠ {remote}/{rref} in {root} sits at {remote_sha[:12]}, a head no "
                    f"attested gated push to that ref recorded — commits were pushed "
                    f"around the gate (--no-verify, or an ungated clone). Detected, not "
                    f"prevented; the current push is still gated normally.")
            elif not hist:
                if legacy is None:
                    legacy = legacy_attested_shas(root)
                dheads = list(dict.fromkeys(dstate.get((remote, rref), [])))
                short = (rref[len("refs/heads/"):]
                         if rref.startswith("refs/heads/") else rref)
                if dheads:
                    # DEFERRED state (QA round 8): the ref's only recorded pushed
                    # heads were deferred — never verified against any baseline —
                    # and certify NOTHING, this push's ancestry included. A remote
                    # head within the deferred heads is the ref's own unverified
                    # window: warn (explicit enrollment is the remedy), defer
                    # again, no latch either way. A head escaping deferred+legacy
                    # heads is a fresh bypass: GATE-GAP as usual — and the ref
                    # STILL defers, because only an enrolled (or conclusive)
                    # baseline may end the window; a bypass must not end it with a
                    # baseline built on unverified ground. Any git failure stays
                    # inconclusive: defer, never a verdict.
                    dknown = commit_hook._verify_known_shas(cwd, dheads, vcache)
                    esc_d = (commit_hook._escapes_baseline(cwd, remote_sha, dknown)
                             if dknown else None)
                    gap = False
                    if esc_d:
                        lknown = commit_hook._verify_known_shas(cwd, sorted(legacy),
                                                                vcache)
                        known = (dknown + [a for a in lknown if a not in dknown]
                                 if lknown is not None else None)
                        esc_all = (commit_hook._escapes_baseline(cwd, remote_sha,
                                                                 known)
                                   if known else None)
                        gap = esc_all is True
                    deferred.append(rref)
                    if gap:
                        commit_hook.latch_gate_gap(
                            root, [rref],
                            f"⚠ {remote}/{rref} in {root} sits at {remote_sha[:12]},"
                            f" a head reachable from no attested or deferred pushed "
                            f"head — commits were pushed around the gate "
                            f"(--no-verify, or an ungated clone). Detected, not "
                            f"prevented; the current push is still gated normally.")
                    else:
                        stream.emit(
                            "GAP-CHECK",
                            f"⚠ gap check inconclusive for {remote}/{rref} in "
                            f"{root} — ref has unverified history (its recorded "
                            f"pushed heads were deferred, never verified) — enroll "
                            f"a baseline: python engine/install_gate.py "
                            f"--enroll-ref {root} {remote}/{short}; this push "
                            f"still gates normally and stays deferred",
                            repo_root=root, ref=rref)
                elif legacy:
                    # No ref-stamped history for this ref, but legacy attestation
                    # rows exist: the migration window (QA round 6). The weak
                    # legacy union has no ref identity, so membership means nothing
                    # — check the remote head BY ANCESTRY (the gap checker's own
                    # primitive). Not covered => a bypass slipped in during the
                    # window: latch NOW, before this push writes the ref's first
                    # ref-stamped baseline and absorbs it forever. Weak evidence
                    # latches, never clears.
                    commit_hook._warn_gate_migrate(root)  # weak-union evaluation: announce
                    known = commit_hook._verify_known_shas(cwd, sorted(legacy), vcache)
                    escapes = (commit_hook._escapes_baseline(cwd, remote_sha, known)
                               if known else None)
                    if escapes:
                        commit_hook.latch_gate_gap(
                            root, [rref],
                            f"⚠ {remote}/{rref} in {root} sits at {remote_sha[:12]}, a "
                            f"head reachable from no attested pre-upgrade push — commits "
                            f"were pushed around the gate during the migration window "
                            f"(--no-verify, or an ungated clone). Detected, not "
                            f"prevented; the current push is still gated normally.")
                    elif escapes is None:
                        # INCONCLUSIVE (QA round 7): every legacy sha is pruned or
                        # unknown to this clone (known == []), or a git helper failed
                        # (None from either). A checker's own failure is no verdict —
                        # but the old behavior still wrote this ref's FIRST ref-stamped
                        # baseline, absorbing an unverifiable window forever. Warn and
                        # DEFER the ref's ref_heads attestation to the next conclusive
                        # evaluation instead; the push itself still gates normally on
                        # its own commits below, other refs' rows are unaffected, and
                        # no latch moves either way.
                        deferred.append(rref)
                        stream.emit(
                            "GAP-CHECK",
                            f"⚠ gap check inconclusive — baseline not established for "
                            f"{remote}/{rref} in {root} (the weak legacy baseline could "
                            f"not be evaluated); this push still gates normally, and the "
                            f"ref's first per-ref attestation waits for the next "
                            f"conclusive evaluation", repo_root=root, ref=rref)
        shas += _range_shas(cwd, local_sha, remote_sha)
    reviewed = commit_hook.reviewed_patch_ids(root)
    swept = {}
    for sha in shas:  # sweep stragglers synchronously — the gate is the guarantee
        out = commit_hook.review_commit(cwd, sha, config, reviewed=reviewed)
        if out is None:
            continue  # review_commit's contract: None means the patch-id is already covered
        swept[sha] = out.get("status")
        if swept[sha] in commit_hook.COVERED_OUTCOMES:
            reviewed.add(commit_hook.patch_id(cwd, sha))  # dedupe within this push
    # The gate never silently passes: AFTER the sweep, recompute coverage for EVERY
    # outgoing sha. Coverage = the journal's success rows at entry plus this sweep's own
    # success outcomes (review_commit journals before returning, so the two agree).
    # Anything else — shadow, no-audit-planned, reviewer error, parked, an in-flight
    # concurrent claim — leaves the sha uncovered and blocks with its cause named.
    uncovered = [(sha, swept.get(sha)) for sha in shas
                 if commit_hook.patch_id(cwd, sha) not in reviewed]
    open_rows = [r for r in resolve._load()
                 if r.get("status") == "open" and r.get("repo_root") == root]
    # The override is THE bypass (single-use, reason on record): consumed once per push,
    # it lifts every block cause its own block messages name — uncovered commits included.
    override = resolve.consume_override(root) if (uncovered or open_rows) else None
    if uncovered and not override:
        head = (f"crosscheck gate: push blocked — {len(uncovered)} commit(s) in {root} "
                "lack a completed review:")
        rows = "\n".join(
            f"  {sha[:12]} — " + _UNCOVERED_CAUSE.get(
                status, f"no completed review on record (outcome: {status or 'none'})")
            for sha, status in uncovered)
        acts = ("\nnext:\n  fix the named cause and push again, or record an override:\n"
                f"  python engine/resolve.py override {root} \"<reason>\"")
        return 1, head + "\n" + rows + acts
    if open_rows and not override:
        head = (f"crosscheck gate: push blocked — {len(open_rows)} unresolved "
                f"convergent finding(s) in {root}")
        rows = "\n".join(f"  [{r['finding_id']}] {r.get('location', '?')[:80]} — "
                         f"{r.get('mechanism', '')[:120]}" for r in open_rows)
        acts = ("\nnext:\n  open engine/findings.html\n"
                "  python engine/resolve.py <finding_id> [wontfix <reason>]\n"
                f"  python engine/resolve.py override {root} \"<reason>\"")
        return 1, head + "\n" + rows + acts
    # remote + local_sha per spec §3. ref_heads maps each pushed remote_ref to its
    # head — the attestation-gap detector (commit_hook.check_attestation_gap) and
    # the interloper check above compare PER (remote, ref), so every ref of a
    # multi-branch push needs its own attested head. local_sha/local_shas stay for
    # legacy readers. A DEFERRED ref (unverified window, QA rounds 7–8) gets no
    # ref_heads entry this push — its pushed head is recorded REF-STAMPED but
    # segregated in deferred_ref_heads, which feeds neither attested_ref_heads'
    # baselines nor the weak legacy union (legacy_attested_shas skips rows carrying
    # it): an unverified push certifies nothing, its own ancestry included. The
    # record exists so the evaluators can tell the ref's own later pushes
    # (inconclusive — enroll a baseline) from a genuine bypass (GATE-GAP), and so
    # `install_gate.py --enroll-ref` knows the window it is closing.
    stamped = {r: h for r, h in ref_heads.items() if r not in deferred}
    att = {"repo_root": root, "remote": remote,
           "local_sha": heads[-1] if heads else None,
           "local_shas": heads, "ref_heads": stamped,
           "n_commits": len(shas),
           "override_id": (override or {}).get("override_id"),
           "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
    if deferred:
        att["deferred_ref_heads"] = {r: ref_heads[r] for r in sorted(set(deferred))}
    with open(ATTESTATIONS, "a", encoding="utf-8") as f:
        f.write(json.dumps(att, ensure_ascii=False) + "\n")
    ov = f" (override {override['override_id']})" if override else ""
    return 0, (f"crosscheck gate: {len(shas)} commit(s) reviewed, no open findings — "
               f"push allowed{ov}")


def main():
    try:
        config = routing.load_config()
        # pre-push hooks receive argv: <remote name> <remote url>
        remote = sys.argv[1] if len(sys.argv) > 1 else None
        code, msg = decide([ln for ln in sys.stdin.read().splitlines() if ln.strip()],
                           os.getcwd(), config, remote=remote)
        print(msg, file=sys.stderr)
        sys.exit(code)
    except SystemExit:
        raise
    except Exception as e:
        print(f"crosscheck gate error (fail closed): {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
