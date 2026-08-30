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
    # Cherry-pick onto a DIFFERENT base (the spec's rebase/cherry-pick scenario). Onto
    # its own parent, a same-second cherry-pick recreates the byte-identical commit
    # object (same tree/parent/message/timestamps) and sha2 == sha, testing nothing.
    _git(d, "checkout", "-qb", "side", "HEAD~1")
    _commit(d, "c0.py", "w = 0\n", "filler")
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
