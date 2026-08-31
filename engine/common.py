"""Shared plumbing for the reviewer hooks: git snapshot + secrets guard.

Shaped by four eternal-audit rounds (2026-06-12):
#1 content-blind snapshots → mtime+size signature; #2 committed work escaping → HEAD compare;
#3 secrets exfiltration → sensitive blocklist + diff filtering (fail-closed) + token scrub;
#4 prompt-hook blocking → no content reads in snapshot; #5 quoted/non-ASCII paths → porcelain -z;
#6 repo-root vs cwd → --show-toplevel; #7 index locks → GIT_OPTIONAL_LOCKS=0; #8 untracked dirs
walked; #9 renames from sensitive paths → both diff sides checked.
"""
import hashlib
import os
import re
import subprocess

SENSITIVE_NAME = re.compile(
    r"(^|[\\/])(\.env[^\\/]*|[^\\/]*secret[^\\/]*|[^\\/]*credential[^\\/]*|id_rsa[^\\/]*|"
    r"[^\\/]*\.(pem|key|pfx|p12|keystore))$", re.I)

# token-ish long strings: provider key prefixes or 32+ chars of dense base64/hex
SECRET_TOKEN = re.compile(
    r"(sk-[A-Za-z0-9_\-]{16,}|sk-ant-[A-Za-z0-9_\-]{16,}|AIza[A-Za-z0-9_\-]{20,}|pplx-[A-Za-z0-9]{16,}|"
    r"gh[pousr]_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_\-]{16,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"(?:rk|sk)_(?:live|test)_[A-Za-z0-9]{16,}|whsec_[A-Za-z0-9]{16,}|npm_[A-Za-z0-9]{20,}|"
    r"AKIA[A-Z0-9]{12,}|eyJ[A-Za-z0-9_\-]{20,}\.[A-Za-z0-9_\-.]{20,}|"
    r"[A-Za-z0-9+/_\-]{32,}={0,2})")

# `KEY=...`, `TOKEN: ...`, `password = "..."` style assignments, redact the value regardless of shape.
SECRET_ASSIGN = re.compile(
    r"((?:api[_-]?key|secret|token|password|passwd|access[_-]?key)\s*[:=]\s*[\"']?)"
    r"([^\s\"',]{6,})", re.I)

def _scoped_git_env():
    """A MINIMAL environment for git subprocesses. The reviewer runs git against untrusted subject
    repos, and a crafted repo can make git execute attacker-chosen programs (external diff/textconv
    drivers, fsmonitor, hooks). Those children must NOT inherit unrelated secrets: an inherited
    OPENAI_API_KEY / GEMINI_API_KEY / *_TOKEN would be exfiltratable. So we pass only the variables
    git needs to run, plus drop any key/token/secret-looking var explicitly."""
    keep = {"PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP",
            "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA",
            "LANG", "LC_ALL", "TZ"}
    env = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if ku in keep or ku.startswith("GIT_"):
            if any(s in ku for s in ("KEY", "TOKEN", "SECRET", "PASSWORD")):
                continue  # never forward credentials, even GIT_-prefixed ones
            env[k] = v
    env["GIT_OPTIONAL_LOCKS"] = "0"   # observing must never lock the subject repo
    env["GIT_TERMINAL_PROMPT"] = "0"  # never block on a credential prompt
    return env


_GIT_ENV = _scoped_git_env()

# -c flags forced on EVERY git call so a subject repo's own config cannot run code:
#   no external diff/textconv driver, no fsmonitor hook, no hooks dir, raw UTF-8 paths.
_GIT_SAFE = ["-c", "core.quotePath=false", "-c", "core.fsmonitor=", "-c", "core.hooksPath=",
             "-c", "diff.external="]


def git(cwd, *args, big=False):
    # explicit utf-8: text=True alone decodes with the Windows locale codepage and mangles
    # CJK paths/content; quotePath off so headers carry raw UTF-8 paths comparable against -z output.
    try:
        r = subprocess.run(["git", *_GIT_SAFE, *args], cwd=cwd,
                           capture_output=True, encoding="utf-8", errors="replace",
                           timeout=30 if big else 5, env=_GIT_ENV)
        return r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""


def git_rc(cwd, *args, big=False):
    """rc-aware sibling of git(): (returncode, stdout), same scoped env, same safe -c
    flags, same timeouts. git()'s empty-string-on-failure is the OBSERVER's contract —
    a caller that must fail closed (the push gate) or stay inconclusive (the gap
    checker) needs the death visible, not swallowed. A timeout or spawn failure
    returns rc 1 with empty output."""
    try:
        r = subprocess.run(["git", *_GIT_SAFE, *args], cwd=cwd,
                           capture_output=True, encoding="utf-8", errors="replace",
                           timeout=30 if big else 5, env=_GIT_ENV)
        return r.returncode, (r.stdout or "")
    except Exception:
        return 1, ""


EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # git's canonical empty tree


def repo_root(cwd):
    root = git(cwd, "rev-parse", "--show-toplevel").strip()
    return root if root else cwd


def is_git_repo(cwd):
    """True iff cwd is inside a git work tree. Crosscheck's change detection is 100% git-based, so a
    non-git repo is INVISIBLE — every turn looks change-free. Callers use this to fail VISIBLY
    (emit NOGIT / warn at session start) instead of silently reporting 'no changes'."""
    return bool(git(cwd, "rev-parse", "--git-dir").strip())


def porcelain_entries(cwd):
    """[(xy, abs_path, rel_path, orig_rel|None)] via `status --porcelain -z` — NUL-separated,
    never quoted, so spaces and non-ASCII (Japanese) filenames survive. Rename/copy entries
    carry their ORIGIN path (audit-5 finding: discarding it let a renamed .env launder its
    contents past the blob filter). Paths are repo-root-relative; joined against the real root."""
    try:
        r = subprocess.run(["git", *_GIT_SAFE, "status", "--porcelain", "-z"], cwd=cwd,
                           capture_output=True, timeout=10, env=_GIT_ENV)
        raw = r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""
    except Exception:
        raw = ""
    root = repo_root(cwd)
    out = []
    fields = raw.split("\0")
    i = 0
    while i < len(fields):
        f = fields[i]
        i += 1
        if len(f) < 4:
            continue
        xy, rel = f[:2], f[3:]
        orig = None
        if xy[0] in "RC" and i < len(fields):
            orig = fields[i]
            i += 1
        out.append((xy, os.path.join(root, rel.replace("/", os.sep)), rel, orig))
    return out


def committed_rename_origins(cwd, base):
    """{dest_rel: orig_rel} for renames/copies committed since base (audit-5 finding)."""
    try:
        r = subprocess.run(["git", *_GIT_SAFE, "diff", "--no-ext-diff", "--name-status", "-z",
                            "-M", "-C", "--find-copies-harder", base],
                           cwd=cwd, capture_output=True, timeout=30, env=_GIT_ENV)
        raw = r.stdout.decode("utf-8", "replace") if r.returncode == 0 else ""
    except Exception:
        raw = ""
    fields = raw.split("\0")
    out = {}
    i = 0
    while i < len(fields):
        st = fields[i]
        i += 1
        if not st:
            continue
        if st[0] in "RC" and i + 1 < len(fields):
            out[fields[i + 1]] = fields[i]
            i += 2
        else:
            i += 1
    return out


def content_snapshot(cwd):
    """(head, signature, entries): cheap working-tree signature — per dirty entry, its status
    plus mtime+size. No diff text, no content reads (a real snapshot blocked the prompt hook
    for seconds on large repos). Editing an already-dirty file moves its mtime; committed work
    is covered by the HEAD comparison; untracked dirs contribute their walked files."""
    head = git(cwd, "rev-parse", "HEAD").strip()
    entries = porcelain_entries(cwd)
    h = hashlib.sha1()
    for xy, ap, rel, _orig in entries:
        h.update(f"{xy}:{rel}".encode("utf-8", "replace"))
        for p in _expand(ap):
            try:
                st = os.stat(p)
                h.update(f"{st.st_mtime_ns}:{st.st_size}".encode())
            except Exception:
                pass
    signature = h.hexdigest() if entries else ""
    return head, signature, entries


def _expand(path, cap=20):
    """A porcelain entry may be a collapsed untracked DIRECTORY — walk it (bounded).
    Symlinks are never followed (audit-10 finding: an innocently-named link can point at
    secrets outside the audited tree)."""
    if os.path.islink(path):
        return []
    if os.path.isfile(path):
        return [path]
    if os.path.isdir(path):
        found = []
        for base, _dirs, files in os.walk(path):
            for fn in files:
                found.append(os.path.join(base, fn))
                if len(found) >= cap:
                    return found
        return found
    return []


SENSITIVE_ANY = re.compile(
    r"(^|[\\/ ])(\.env[^\\/ ]*|[^\\/ ]*secret[^\\/ ]*|[^\\/ ]*credential[^\\/ ]*|id_rsa[^\\/ ]*|"
    r"[^\\/ ]*\.(pem|key|pfx|p12|keystore))($|[\\/ \"])", re.I)


_SENSITIVE_DIR = re.compile(r"^(\.env[^ ]*|.*secret.*|.*credential.*|\.ssh|\.aws|\.gnupg)$", re.I)


def is_sensitive_path(path):
    if SENSITIVE_NAME.search(path or ""):
        return True
    # files INSIDE sensitive directories (secrets/api.txt) — audit-9 finding
    parts = re.split(r"[\\/]", path or "")
    return any(_SENSITIVE_DIR.match(c) for c in parts[:-1])


def header_mentions_sensitive(line, extra=frozenset()):
    """Fail-closed check for diff header lines whose path parsing is ambiguous (paths can
    legally contain ' b/' when quotePath is off — audit-8 finding)."""
    if SENSITIVE_ANY.search(line or ""):
        return True
    return any(x and x in line for x in extra)


def scrub(text):
    """Redact token-like strings before anything leaves the machine. Best-effort: covers known
    provider prefixes, long high-entropy runs, and key/token/password assignments. It cannot catch
    every custom secret shape (see docs/limitations.md), so it is a backstop, not a guarantee."""
    t = SECRET_TOKEN.sub("[REDACTED-TOKEN]", text or "")
    t = SECRET_ASSIGN.sub(r"\1[REDACTED-SECRET]", t)
    return t


def strip_ignored_sections(diff, ignore_exts):
    """Drop whole per-file sections of a unified diff whose TARGET path has an ignored extension, so
    e.g. .md hunks never reach the reviewers (config `ignore_exts`). No regex — keyed on the
    'diff --git a/<path> b/<path>' section headers."""
    if not diff or not ignore_exts:
        return diff
    out, keep = [], True
    for line in diff.splitlines(keepends=True):
        if line.startswith("diff --git "):
            parts = line.rstrip("\n").split(" b/", 1)
            path = parts[1] if len(parts) == 2 else ""
            keep = os.path.splitext(path)[1].lower() not in ignore_exts
        if keep:
            out.append(line)
    return "".join(out)


def filter_diff(diff, extra_sensitive=frozenset()):
    """Drop per-file sections of a unified diff for sensitive paths. FAIL-CLOSED: unparseable
    headers are excluded; renames/copies are excluded if EITHER side is sensitive OR either
    side is in extra_sensitive (rename/copy destinations of sensitive origins, computed by the
    caller — audit-6 finding: filtering before that set existed let committed copies of secrets
    through as innocent-looking new-file diffs)."""
    out, keep = [], True
    for line in (diff or "").splitlines(keepends=True):
        if line.startswith("diff --git "):
            if header_mentions_sensitive(line, extra_sensitive):
                keep = False  # fail-closed: ambiguous headers can hide sensitive paths
            else:
                m = re.search(r'^diff --git "?a/(.+?)"? "?b/(.+?)"?\s*$', line)
                if m:
                    a_path, b_path = m.group(1), m.group(2)
                    keep = not (is_sensitive_path(a_path) or is_sensitive_path(b_path)
                                or a_path in extra_sensitive or b_path in extra_sensitive)
                else:
                    keep = False
            if not keep:
                out.append("--- SENSITIVE-OR-UNPARSEABLE FILE DIFF EXCLUDED ---\n")
        if keep:
            out.append(line)
    return "".join(out)
