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
