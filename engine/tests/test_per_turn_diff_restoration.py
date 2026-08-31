"""Per-turn collector must produce REAL diff hunks even when the subject repo forces
external diff / textconv drivers: the content-producing diff runs --no-ext-diff
--no-textconv (git's internal machinery), mirroring commit_hook._first_parent_diff's
precedent. Without it, a forced external diff dies, common.git swallows the failure into
"", and every per-turn artifact silently degrades to CURRENT CONTENT blobs — reviewers
never see what actually changed. The --name-only call needs nothing (no content is
produced, so no driver ever runs)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import common  # noqa: E402
import stop_hook  # noqa: E402
from test_commit_collect import _commit, _git, _repo  # noqa: E402

CFG = {"ignore_exts": [".md"]}


def _hostile_diff_config(d):
    """Repo-local hostile diff config: external diff forced to /bin/false, plus a
    .gitattributes textconv driver on *.py — both are attacker-writable in a subject repo."""
    _git(d, "config", "diff.external", "/bin/false")
    with open(os.path.join(d, ".gitattributes"), "w", encoding="utf-8") as f:
        f.write("*.py diff=hostile\n")
    _git(d, "config", "diff.hostile.textconv", "/bin/false")


def test_forced_empty_external_diff_still_yields_real_hunks(tmp_path, monkeypatch):
    d = _repo(tmp_path)
    pre_head = _commit(d, "a.py", "x = 1\n", "one")
    _hostile_diff_config(d)
    # GIT_EXTERNAL_DIFF is how /bin/false is FORCED on every git build: the scoped env
    # keeps GIT_* vars, and the env var outranks the `-c diff.external=` guard (verified:
    # git tries /bin/false and dies with it set, regardless of the -c empty override).
    monkeypatch.setattr(common, "_GIT_ENV",
                        {**common._GIT_ENV, "GIT_EXTERNAL_DIFF": "/bin/false"})
    with open(os.path.join(d, "a.py"), "a", encoding="utf-8") as f:
        f.write("y = 2\n")
    artifact, changed = stop_hook.collect_artifact(d, pre_head, "", CFG)
    assert "a.py" in (changed or [])
    assert artifact is not None
    # Real hunks, not just CURRENT CONTENT blobs: the hunk header and the +line both
    # come only from a live internal diff (the blob section carries no '+' prefixes).
    assert "@@" in artifact and "+y = 2" in artifact
