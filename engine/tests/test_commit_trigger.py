"""Trigger main loop + coverage journal: frontier walk, patch-id keying, torn-journal
tolerance, observer identity. review_core.review is mocked — no seats, no spend."""
import inspect, io, json, os, subprocess, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import commit_hook, review_core  # noqa: E402
from test_commit_collect import CFG, _commit, _git, _repo  # noqa: E402


def _recorder(calls):
    def fake_review(task, artifact, config, source=None):
        calls.append({"task": task, "artifact": artifact, "source": source})
        return {"status": "audited", "n_flagged": 0}
    return fake_review


def _isolate(tmp_path, monkeypatch, calls):
    monkeypatch.setattr(review_core, "review", _recorder(calls))
    monkeypatch.setattr(commit_hook, "COMMIT_REVIEWS", str(tmp_path / "commit_reviews.jsonl"))
    monkeypatch.setattr(commit_hook, "ARTIFACTS", str(tmp_path / "artifacts"))


def test_fresh_sha_reviews_once_journals_and_persists_artifact(tmp_path, monkeypatch):
    calls = []
    _isolate(tmp_path, monkeypatch, calls)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n", "root")
    out = commit_hook.review_commit(d, sha, CFG)
    assert out == {"status": "audited", "n_flagged": 0} and len(calls) == 1
    src = calls[0]["source"]
    assert src["trigger"] == "commit" and src["commit"] == sha
    assert os.path.isfile(src["artifact_path"])
    assert open(src["artifact_path"], encoding="utf-8").read() == calls[0]["artifact"]
    rows = open(tmp_path / "commit_reviews.jsonl", encoding="utf-8").read().splitlines()
    row = json.loads(rows[0])
    assert set(row) == {"patch_id", "sha", "task_id", "repo_root", "ts", "outcome"}
    assert row["sha"] == sha and row["patch_id"] == src["patch_id"]
    assert row["outcome"] == "audited" and row["task_id"] == calls[0]["task"]["task_id"]


def test_second_call_same_sha_skips_on_patch_id(tmp_path, monkeypatch):
    calls = []
    _isolate(tmp_path, monkeypatch, calls)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n")
    assert commit_hook.review_commit(d, sha, CFG) is not None and len(calls) == 1
    assert commit_hook.review_commit(d, sha, CFG) is None and len(calls) == 1


def test_cherry_picked_equivalent_sha_skips(tmp_path, monkeypatch):
    calls = []
    _isolate(tmp_path, monkeypatch, calls)
    d = _repo(tmp_path); _commit(d, "a.py", "x = 1\n")
    sha = _commit(d, "b.py", "y = 2\n", "feat")
    assert commit_hook.review_commit(d, sha, CFG) is not None and len(calls) == 1
    _git(d, "checkout", "-qb", "side", "HEAD~1")
    _commit(d, "c0.py", "w = 0\n", "filler")
    _git(d, "cherry-pick", sha)
    sha2 = subprocess.run(["git", "-C", d, "rev-parse", "HEAD"], check=True,
                          capture_output=True, text=True).stdout.strip()
    assert sha2 != sha
    assert commit_hook.review_commit(d, sha2, CFG) is None and len(calls) == 1


def test_torn_journal_line_is_tolerated(tmp_path, monkeypatch):
    calls = []
    _isolate(tmp_path, monkeypatch, calls)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n")
    with open(tmp_path / "commit_reviews.jsonl", "w", encoding="utf-8") as f:
        f.write("{bad json")  # torn last line: no newline, unparseable
    out = commit_hook.review_commit(d, sha, CFG)  # must not raise
    assert out is not None and len(calls) == 1


def test_main_on_non_git_cwd_returns_without_raising(tmp_path, monkeypatch):
    calls = []
    _isolate(tmp_path, monkeypatch, calls)
    d = str(tmp_path / "notgit"); os.makedirs(d)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"cwd": d})))
    commit_hook.main()  # must not raise
    assert calls == []


def test_run_frontier_oldest_first_capped(tmp_path, monkeypatch):
    calls = []
    _isolate(tmp_path, monkeypatch, calls)
    d = _repo(tmp_path)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    s2 = _commit(d, "b.py", "y = 2\n", "two")
    _commit(d, "c.py", "z = 3\n", "three")
    n = commit_hook.run_frontier(d, CFG, cap=2)
    assert n == 2
    assert [c["source"]["commit"] for c in calls] == [s1, s2]  # oldest first
    assert inspect.signature(commit_hook.run_frontier).parameters["cap"].default == 50


def test_run_frontier_skips_pushed_commits(tmp_path, monkeypatch):
    calls = []
    _isolate(tmp_path, monkeypatch, calls)
    d = _repo(tmp_path)
    _commit(d, "a.py", "x = 1\n", "pushed")
    remote = str(tmp_path / "origin.git")
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True, capture_output=True)
    _git(d, "remote", "add", "origin", remote)
    _git(d, "push", "-q", "origin", "main")
    s2 = _commit(d, "b.py", "y = 2\n", "unpushed")
    n = commit_hook.run_frontier(d, CFG)
    assert n == 1 and [c["source"]["commit"] for c in calls] == [s2]
