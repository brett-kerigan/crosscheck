"""Crosscheck — pre-push gate installer (human-run).

usage: install_gate.py <repo_root>
       install_gate.py --enroll-ref <repo_root> <remote>/<branch>

Writes a 3-line sh shim exec-ing push_gate.py to .git/hooks/pre-push and registers its
sha256 in gate_installs.json — the engine-side, human-owned registry is the authority on
which repos are gated, never the agent-writable .git/. Refuses foreign hooks and shadowed
repos. Completes with a loud warning naming the enforcement controls it does NOT provide:
the shim is deterrence + detection locally; prevention is harness deny rules and a
server-side pre-receive mirror. Spec: docs/superpowers/specs/2026-08-29-*.md §3.

--enroll-ref (QA round 8): a ref in DEFERRED/unverified state — its recorded pushed
heads were deferred because no baseline could be evaluated — never certifies its own
history. Enrollment is the recorded HUMAN decision that does: it writes an explicit
baseline attestation for the ref at its current remote-tracking head and ends the
deferred window.
"""
import hashlib
import json
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import common  # noqa: E402
import routing  # noqa: E402

GATE_INSTALLS = os.path.join(BASE_DIR, "gate_installs.json")
HEALTH = os.path.join(BASE_DIR, "health.json")
SHIM_MARK = "crosscheck push gate"


def shim_text():
    # sys.executable is BAKED at install time: a bare `python` may not exist on PATH
    # (macOS ships python3 only) or resolve to a different interpreter/env at push time —
    # and a gate that cannot start is a push that silently isn't gated.
    return ("#!/bin/sh\n"
            f"# {SHIM_MARK} — installed by engine/install_gate.py; do not edit\n"
            f"exec \"{sys.executable}\" \"{os.path.join(BASE_DIR, 'push_gate.py')}\" \"$@\"\n")


def hook_path(repo_root):
    return os.path.join(repo_root, ".git", "hooks", "pre-push")


def _load_registry():
    try:
        with open(GATE_INSTALLS, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _write_registry(reg):
    tmp = GATE_INSTALLS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(reg, f, ensure_ascii=False, indent=1)
    os.replace(tmp, GATE_INSTALLS)


def tamper_latches(health):
    """{repo_root: ts} tamper latches from a health dict, tolerating the legacy
    single-latch form (gate_tamper=<ts string> + gate_tamper_repo=<root>)."""
    t = (health or {}).get("gate_tamper")
    if isinstance(t, dict):
        return dict(t)
    if t:
        return {(health or {}).get("gate_tamper_repo") or "?": t}
    return {}


def _clear_tamper(root):
    """A successful (re)install ends THIS repo's tamper state, so its latch must clear —
    the GATE-TAMPER warning's own printed remedy IS this reinstall, and a warning that
    survives its remedy trains humans to ignore it. Repo-scoped (QA round 3): the latch
    is a per-repo dict, and reinstalling repo B never clears repo A's standing warning.
    Other health fields are untouched."""
    try:
        with open(HEALTH, encoding="utf-8") as f:
            h = json.load(f)
    except Exception:
        return
    latches = tamper_latches(h)
    if root not in latches:
        return
    del latches[root]
    if latches:
        h["gate_tamper"] = latches
        if h.get("gate_tamper_repo") == root:  # legacy pointer follows a surviving latch
            h["gate_tamper_repo"] = sorted(latches)[0]
    else:
        h.pop("gate_tamper", None)
        h.pop("gate_tamper_repo", None)
    try:
        with open(HEALTH, "w", encoding="utf-8") as f:
            json.dump(h, f)
    except Exception:
        pass


def install(repo_root, config=None):
    config = config if config is not None else routing.load_config()
    root = common.repo_root(repo_root)
    if not common.is_git_repo(root):
        sys.exit(f"refusing: {repo_root} is not a git repo — there is no push to gate")
    if routing.is_shadow(root, config):
        sys.exit("refusing: repo is in shadow mode — commit reviews would never complete "
                 "there and the fail-closed gate would block every push (spec §2 "
                 "amendment). Un-shadow the repo first.")
    hook = hook_path(root)
    content = shim_text()
    if os.path.exists(hook):
        with open(hook, encoding="utf-8", errors="replace") as f:
            existing = f.read()
        if SHIM_MARK not in existing:
            sys.exit(f"refusing: a foreign pre-push hook exists at {hook} — not "
                     f"overwriting it. Chain the crosscheck shim into it manually, "
                     f"or move it aside and re-run.")
    os.makedirs(os.path.dirname(hook), exist_ok=True)
    with open(hook, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    os.chmod(hook, 0o755)
    reg = _load_registry()
    reg[root] = {"shim_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
                 "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
    _write_registry(reg)
    _clear_tamper(root)  # the install succeeded: the remedy ends THIS repo's tamper warning
    print(f"crosscheck gate installed: {hook}")
    print(f"registered (shim sha256) in {GATE_INSTALLS} — the registry, not .git/, "
          f"is the authority on which repos are gated")
    print("⚠ scope: DETERRENCE and DETECTION, not prevention — `git push --no-verify` "
          "bypasses the shim locally; tampering is detected and warned, not stopped.")
    print("missing enforcement controls (not installed by this tool):")
    print("  - harness deny rule on `git push --no-verify`")
    print("  - server-side pre-receive mirror (the real enforcement ceiling)")
    return hook


def enroll_ref(repo_root, spec):
    """Explicit human enrollment (QA round 8): record a baseline attestation row for
    one remote ref at its CURRENT remote-tracking head. Deferred heads certify
    nothing on their own; this row is the recorded human decision that ends the
    ref's deferred/unverified window — deferred_ref_heads entries before it are
    ignored from then on (push_gate.deferred_ref_heads), and every subsequent
    evaluation runs conclusively on the enrolled baseline. rc-aware: refuses when
    the remote-tracking ref cannot be resolved — an unfetched remote, a typo, or a
    git failure must never enroll a guessed head."""
    root = common.repo_root(repo_root)
    remote, _, branch = spec.partition("/")
    if branch.startswith("refs/heads/"):
        branch = branch[len("refs/heads/"):]
    if not remote or not branch:
        sys.exit("usage: install_gate.py --enroll-ref <repo_root> <remote>/<branch>")
    rc, out = common.git_rc(root, "rev-parse", "--verify", "--quiet",
                            f"refs/remotes/{remote}/{branch}^{{commit}}")
    head = out.strip().splitlines()[0].strip() if out.strip() else ""
    if rc != 0 or not head:
        sys.exit(f"refusing: cannot resolve refs/remotes/{remote}/{branch} in {root} "
                 f"(git rev-parse rc={rc}) — fetch the remote (or check the ref name) "
                 f"and re-run; enrollment records a real current head, never a guess")
    import push_gate  # lazy: heavy import chain, needed only for the journal path
    ref = "refs/heads/" + branch
    row = {"repo_root": root, "remote": remote, "ref_heads": {ref: head},
           "enrolled": True,
           "enrolled_by": os.environ.get("USER") or os.environ.get("USERNAME") or "?",
           "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
    with open(push_gate.ATTESTATIONS, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"baseline enrolled: {remote}/{branch} in {root} at {head[:12]} — recorded "
          f"by {row['enrolled_by']}. The ref's deferred/unverified window is closed; "
          f"bypass detection for it is conclusive from here.")
    return row


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "--enroll-ref":
        enroll_ref(sys.argv[2], sys.argv[3])
        return
    if len(sys.argv) != 2:
        sys.exit("usage: install_gate.py <repo_root>\n"
                 "       install_gate.py --enroll-ref <repo_root> <remote>/<branch>")
    install(sys.argv[1])


if __name__ == "__main__":
    main()
