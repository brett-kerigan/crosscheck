"""Crosscheck — commit-boundary trigger (async adapter). Observer identity: async, silent,
always exits 0, never instructs the session. The push gate is the guarantee; this is the
optimization that keeps the frontier reviewed. Spec: docs/superpowers/specs/2026-08-29-*.md"""
import hashlib, json, os, subprocess, sys, time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import common, install_gate, resolve, routing, review_core, seats, stream  # noqa: E402

COMMIT_REVIEWS = os.path.join(BASE_DIR, "commit_reviews.jsonl")
ARTIFACTS = os.path.join(BASE_DIR, "artifacts")
HEALTH = os.path.join(BASE_DIR, "health.json")
_git = common.git


def _stamp_health(**kv):
    """Read-modify-write on health.json (stop_hook._read_health pattern): the reviewer is
    fail-VISIBLE, so a degraded state must land where session_hook prints every session."""
    try:
        with open(HEALTH, encoding="utf-8") as f:
            h = json.load(f)
    except Exception:
        h = {}
    h.update(kv)
    try:
        with open(HEALTH, "w", encoding="utf-8") as f:
            json.dump(h, f)
    except Exception:
        pass


def verify_gate(cwd):
    """Tamper DETECTION, never prevention (spec §3): gate_installs.json — engine-side,
    human-owned — is the authority on which repos are gated. Absent from the registry →
    True (not a gated repo). Present → the shim on disk must hash to the registered
    sha256; deletion or mismatch emits GATE-TAMPER, stamps health.json (session_hook
    warns at every SessionStart), and returns False."""
    root = common.repo_root(cwd)
    try:
        with open(install_gate.GATE_INSTALLS, encoding="utf-8") as f:
            entry = json.load(f).get(root)
    except Exception:
        entry = None
    if not entry:
        return True
    try:
        with open(install_gate.hook_path(root), "rb") as f:
            actual = hashlib.sha256(f.read()).hexdigest()
    except OSError:
        actual = None  # deleted shim is tamper, same as a rewritten one
    if actual == entry.get("shim_sha256"):
        return True
    stream.emit("GATE-TAMPER", f"⚠ pre-push shim modified or missing in {root} — the push "
                f"gate is NOT enforcing there. Reinstall: python engine/install_gate.py {root}",
                repo_root=root)
    _stamp_health(gate_tamper=time.strftime("%Y-%m-%d %H:%M:%S"), gate_tamper_repo=root)
    return False


def _parents(cwd, sha):
    line = _git(cwd, "rev-list", "--parents", "-n", "1", sha).strip()
    return line.split()[1:] if line else []


def _first_parent_diff(cwd, sha):
    parents = _parents(cwd, sha)
    base = parents[0] if parents else common.EMPTY_TREE
    # --no-ext-diff: common._GIT_SAFE sets `-c diff.external=` and this git treats the
    # empty value as an external diff COMMAND ("fatal: external diff died"), which
    # common.git swallows into "". Forcing the internal machinery (the guard's intent)
    # is the same precedent common.committed_rename_origins already uses.
    if len(parents) >= 2:
        # evil-merge content only (git >= 2.36). common.git NEVER raises — any failure
        # (git < 2.36, timeout) returns "" exactly like a clean merge, mirroring how
        # stop_hook treats git() output. Either way there is no evil-merge content to
        # review; the changed-paths listing still comes from the first-parent diff.
        return _git(cwd, "show", "--no-ext-diff", "--remerge-diff", "--format=", sha,
                    big=True), base
    return _git(cwd, "diff", "--no-ext-diff", "-M", "-C", "--find-copies-harder",
                base, sha, big=True), base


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


def _mark_commit_duplicates(task_id, repo_root):
    """Commit-path dedup (spec §2, R6): reclassify THIS review's just-written open rows
    against older open findings for the same repo — same place (seats._same_locus) AND same
    problem (seats._same_defect), the exact matchers convergent_findings uses. A match becomes
    status:"duplicate" via resolve.mark_duplicate (the findings file's only mutator) and is
    announced on the stream — recorded, never silent, reports never discarded. The per-turn
    path never calls this; the core gains no dedup parameter (R1 discipline)."""
    rows = resolve._load()
    new_rows = [r for r in rows if r.get("task_id") == task_id and r.get("status") == "open"]
    for row in new_rows:
        locus = seats.parse_location(row.get("location"))
        for old in rows:
            if (old.get("status") == "open" and old.get("repo_root") == repo_root
                    and old.get("task_id") != task_id
                    and seats._same_locus(locus, seats.parse_location(old.get("location")),
                                          seats.LINE_TOLERANCE)
                    and seats._same_defect(row.get("mechanism"), old.get("mechanism"))):
                if resolve.mark_duplicate(row["finding_id"], old["finding_id"]):
                    stream.emit("DUP", f"[{row['finding_id']}] duplicates open "
                                f"[{old['finding_id']}] — marked duplicate, not re-raised",
                                finding_id=row["finding_id"], dup_of=old["finding_id"],
                                task_id=task_id)
                break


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
        if outcome.get("n_flagged"):
            _mark_commit_duplicates(task_id, common.repo_root(cwd))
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
    verify_gate(cwd)  # tamper check on every pass — fail-visible, never blocking here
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
