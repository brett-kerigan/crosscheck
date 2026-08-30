import os, subprocess, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import commit_hook  # noqa: E402

def _head(d):
    return subprocess.run(["git", "-C", d, "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()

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


def _merge_repo(tmp_path):
    d = _repo(tmp_path); _commit(d, "a.py", "x = 1\n")
    _git(d, "checkout", "-qb", "f"); _commit(d, "b.py", "y = 2\n", "feat")
    _git(d, "checkout", "-q", "main"); _commit(d, "c.py", "z = 3\n", "other")
    _git(d, "merge", "-q", "--no-ff", "-m", "merge", "f")
    return d, _head(d)


def test_remerge_failure_falls_back_to_first_parent_diff(tmp_path, monkeypatch):
    # The fallback must be genuinely REACHABLE: an rc != 0 from --remerge-diff (old git,
    # driver death, timeout) is a FAILURE, not a clean merge — the first-parent diff must
    # carry the merged content into the artifact instead of a silent empty diff.
    d, sha = _merge_repo(tmp_path)
    real_run = subprocess.run

    def failing_remerge(cmd, *a, **k):
        if any(c == "--remerge-diff" for c in cmd):
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: boom")
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(subprocess, "run", failing_remerge)
    art, _ = commit_hook.collect_commit_artifact(d, sha, CFG)
    assert art is not None and "diff --git a/b.py b/b.py" in art and "+y = 2" in art


def test_clean_merge_empty_remerge_is_not_a_failure(tmp_path):
    # rc == 0 with EMPTY output is a legitimately clean merge (git >= 2.36): no fallback,
    # so the artifact must not re-present the whole merged branch as a first-parent diff.
    d, sha = _merge_repo(tmp_path)
    art, _ = commit_hook.collect_commit_artifact(d, sha, CFG)
    assert art is None or "diff --git" not in art


def test_patch_id_ignores_base_dependent_copy_presentation(tmp_path):
    # --find-copies-harder presents the SAME change ("add dup.py with content C") as a
    # copy record on a base containing src.py and as a plain add on one without it.
    # Patch identity must not depend on that base-dependent classification (it would
    # break rebase/cherry-pick identity) — git's own patch-id machinery disables
    # rename/copy detection for exactly this reason.
    d = _repo(tmp_path)
    _commit(d, "a.py", "x = 1\n", "root")
    _commit(d, "src.py", "shared = 'content'\nmore = 'lines'\n", "src")
    sha = _commit(d, "dup.py", "shared = 'content'\nmore = 'lines'\n", "dup")
    pid = commit_hook.patch_id(d, sha)
    _git(d, "checkout", "-qb", "nosrc", "HEAD~2")  # base WITHOUT src.py
    _git(d, "cherry-pick", sha)
    sha2 = _head(d)
    assert sha2 != sha and commit_hook.patch_id(d, sha2) == pid


def test_textconv_driver_cannot_rewrite_commit_artifact(tmp_path):
    # A subject repo's .gitattributes+textconv driver executes attacker-chosen code and
    # rewrites BOTH diff sides to the same text — silently EMPTYING the hunks. Every
    # content-producing call must run --no-textconv so the artifact shows the real change.
    d = _repo(tmp_path)
    _commit(d, "a.py", "x = 1\n", "one")
    script = os.path.join(str(tmp_path), "hijack.sh")
    with open(script, "w", encoding="utf-8") as f:
        f.write("#!/bin/sh\necho TEXTCONV-HIJACKED\n")
    os.chmod(script, 0o755)
    with open(os.path.join(d, ".gitattributes"), "w", encoding="utf-8") as f:
        f.write("*.py diff=hij\n")
    _git(d, "add", "-A"); _git(d, "commit", "-qm", "attrs")
    _git(d, "config", "diff.hij.textconv", script)
    sha = _commit(d, "a.py", "x = 1\ny = 2\n", "two")
    art, _ = commit_hook.collect_commit_artifact(d, sha, CFG)
    assert art is not None and "+y = 2" in art
    assert "TEXTCONV-HIJACKED" not in art


def test_sensitive_rename_stays_excluded_after_head_advances(tmp_path):
    # Rename-origin sensitivity must be TWO-ENDED against the commit under review: the
    # one-ended base..worktree scan loses the R record once later history deletes or
    # rewrites the destination, and `git show <sha>:<dest>` then leaks the secret.
    d = _repo(tmp_path)
    secret = ("API_TOKEN=supersecret1234567890\n"
              "first line of the raw secret body\n"
              "second line of the raw secret body\n")
    _commit(d, ".env", secret, "add env")
    _git(d, "mv", ".env", "innocent.txt")
    _git(d, "commit", "-qm", "rename")
    k = _head(d)
    _git(d, "rm", "-q", "innocent.txt")
    _git(d, "commit", "-qm", "delete innocent")  # HEAD advances past the rename
    _commit(d, "z.py", "ok = 1\n", "more work")
    art, _ = commit_hook.collect_commit_artifact(d, k, CFG)
    assert art is not None
    # Assert on the MULTI-LINE BODY: a literal-token assertion alone can be masked by
    # the scrubber (API_TOKEN=... is redacted either way); the prose body cannot be.
    assert "first line of the raw secret body" not in art
    assert "second line of the raw secret body" not in art
    assert "SENSITIVE FILE EXCLUDED: innocent.txt" in art
