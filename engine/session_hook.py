"""Crosscheck — SessionStart hook. Surface open convergent findings for THIS repo.

stdout becomes additionalContext in the new session (verified hook behavior). Max
`max_surfaced` findings; resolution is explicit:
`python engine/resolve.py <finding_id> [wontfix <reason>]` (wontfix requires the reason).
"""
import json
import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FINDINGS = os.path.join(BASE_DIR, "findings.jsonl")

sys.path.insert(0, BASE_DIR)
import routing  # noqa: E402


def _read_health():
    try:
        with open(os.path.join(BASE_DIR, "health.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _health_line():
    h = _read_health()
    fails = h.get("consecutive_failures", 0)
    warn = " ⚠ DEGRADED" if fails else ""
    return (f"crosscheck-health: last audit {h.get('last_audit_ts', 'never')} · "
            f"silent failures {fails}{warn} · canary "
            f"{'PASS' if h.get('last_canary_ok') else ('FAIL ⚠' if 'last_canary_ok' in h else 'never-run')} "
            f"({h.get('last_canary_ts', '—')})")


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # health/finding text must survive cp1252 consoles
        sys.stdin.reconfigure(encoding="utf-8")    # hook payload is UTF-8; Windows stdin defaults cp1252
    except Exception:
        pass
    try:
        payload = json.load(sys.stdin)
    except Exception:
        payload = {}
    print(_health_line())  # fail-VISIBLE — printed FIRST so a broken config can never silence it
    _h = _read_health()
    # gate_tamper is a per-repo latch dict ({root: ts}); the legacy single-latch form
    # (a ts string + gate_tamper_repo) still warns. One line per tampered repo.
    _t = _h.get("gate_tamper")
    _tampers = _t if isinstance(_t, dict) else (
        {_h.get("gate_tamper_repo", "a gated repo"): _t} if _t else {})
    for _repo in sorted(_tampers):
        print(f"⚠ GATE-TAMPER: pre-push shim modified or missing in "
              f"{_repo} — reinstall with engine/install_gate.py")
    # gate_gap: per-repo latch stamped by commit_hook.check_attestation_gap — a remote
    # head carrying commits no attested push recorded (a --no-verify bypass, detected).
    _g = _h.get("gate_gap")
    for _repo in sorted(_g if isinstance(_g, dict) else {}):
        print(f"⚠ GATE-GAP: a push to {_repo} bypassed the gate — its remote head carries "
              f"commits no attested push recorded (--no-verify?). "
              f"See engine/push_attestations.jsonl.")
    # gate_migrate: legacy-attestation migration window (per-repo, stamped by
    # commit_hook._warn_gate_migrate) — some ref(s) have only pre-upgrade attestation
    # rows (no per-ref heads), so bypass detection runs there on a weak legacy
    # baseline that can under-detect. Mixed repos (round 6) are still in the window,
    # so the wording matches the stream warning: "ref(s) with only …", never "repo".
    _m = _h.get("gate_migrate")
    for _repo in sorted(_m if isinstance(_m, dict) else {}):
        print(f"⚠ GATE-MIGRATE: {_repo} has ref(s) with only pre-upgrade attestation "
              f"rows (no per-ref heads) — bypass detection runs on a weak legacy "
              f"baseline (can under-detect), per ref, until each such ref's next "
              f"gated push restores per-ref coverage.")
    # Deferred/unverified refs (QA round 8): a ref whose only recorded pushed heads
    # were deferred (no baseline could be evaluated at push time) has UNVERIFIED
    # history, and unverified history never self-certifies — the warning stands
    # every session until a human enrolls a baseline, the recorded decision that
    # ends the window. Journal-derived (push_attestations.jsonl), not a health
    # latch, so it clears itself the moment an enrolled/conclusive row lands.
    try:
        import push_gate
        _roots = set()
        if os.path.isfile(push_gate.ATTESTATIONS):
            with open(push_gate.ATTESTATIONS, encoding="utf-8") as _f:
                for _line in _f:
                    try:
                        _r = json.loads(_line).get("repo_root")
                    except Exception:
                        continue
                    if _r:
                        _roots.add(_r)
        for _root in sorted(_roots):
            _drefs = push_gate.deferred_ref_heads(_root)
            for _remote, _ref in sorted(_drefs, key=lambda k: (str(k[0]), str(k[1]))):
                _short = (_ref[len("refs/heads/"):]
                          if _ref.startswith("refs/heads/") else _ref)
                print(f"⚠ GATE-UNVERIFIED: {_remote or '?'}/{_short} in {_root} has "
                      f"unverified history — its pushed heads were recorded while no "
                      f"baseline could be evaluated, and a deferred head certifies "
                      f"nothing. Enroll a human-verified baseline: python "
                      f"engine/install_gate.py --enroll-ref {_root} "
                      f"{_remote or '<remote>'}/{_short}")
    except Exception:
        pass
    try:
        config = routing.load_config()
    except Exception:
        return
    if not config.get("enabled", True):
        return
    import common
    cwd = payload.get("cwd") or os.getcwd()
    # Fail VISIBLY on a blind repo: the reviewer's detection is 100% git-based, so a non-git repo sees
    # NOTHING and every turn looks change-free. Warn at the top of the session rather than letting it
    # masquerade as clean. (Skip-listed repos won't reach this hook.)
    if not common.is_git_repo(cwd):
        print(f"Crosscheck ⚠ — {os.path.basename(cwd.rstrip(os.sep))} is NOT a git repo. Crosscheck is "
              f"BLIND to file changes here: code work will NOT be reviewed (turns log as change-free). "
              f"Run `git init` (+ an initial commit) to enable review.")
        return
    if not os.path.exists(FINDINGS):
        return
    root = common.repo_root(cwd).lower().replace("\\", "/")
    open_findings = []
    with open(FINDINGS, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue  # one torn/corrupt line must not hide every other open finding
            if r.get("status") != "open":
                continue
            f_root = (r.get("repo_root") or r.get("cwd", "")).lower().replace("\\", "/")
            if f_root == root:
                open_findings.append(r)
    if not open_findings:
        return
    n = config.get("max_surfaced", 3)
    lines = [f"Crosscheck — {len(open_findings)} unresolved convergent finding(s) on recent turns in this repo:"]
    for r in open_findings[-n:]:
        lines.append(f"- [{r['finding_id']}] ({r['task_type']}, {r['n_convergent']} seats agree) "
                     f"{r['location']} — {r['mechanism'][:200]}")
    lines.append("Resolve or dismiss: python engine/resolve.py <finding_id> "
                 "[wontfix <reason>] — wontfix requires a logged reason. "
                 "Per Crosscheck law: whoever fixes it does not audit the fix.")
    print("\n".join(lines))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
