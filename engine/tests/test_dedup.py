"""Commit-path dedup: the commit adapter reclassifies its own just-written open rows
against OLDER open findings for the same repo via resolve.mark_duplicate — recorded (DUP
event), never silent. The per-turn path never dedups. review_core.review is mocked to
append a finding row exactly as a real flag would — no seats, no spend."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import commit_hook  # noqa: E402
import common  # noqa: E402
import resolve  # noqa: E402
import review_core  # noqa: E402
import stop_hook  # noqa: E402
import stream  # noqa: E402
from test_commit_collect import CFG, _commit, _repo  # noqa: E402

LOC = "a.py :: line 3"
MECH = "off-by-one loop bound skips the final element"


def _seed_old(path, repo_root):
    row = {"finding_id": "f_old_1", "ts": "2026-08-28 10:00:00", "task_id": "t_old",
           "cwd": repo_root, "repo_root": repo_root, "task_type": "logic",
           "n_convergent": 2, "seats": ["gemini", "mini"], "location": LOC,
           "mechanism": MECH, "status": "open"}
    with open(path, "w", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _flagging_review(findings_path, location, mechanism):
    """Mimic review_core.review raising one flag: same row shape, same source-stamp merge."""
    def fake_review(task, artifact, config, source=None):
        row = {"finding_id": f"f_{task['task_id']}_2", "ts": "2026-08-29 10:00:00",
               "task_id": task["task_id"], "cwd": task["cwd"],
               "repo_root": common.repo_root(task["cwd"]), "task_type": task["task_type"],
               "n_convergent": 2, "seats": ["gemini", "mini"], "location": location,
               "mechanism": mechanism, "status": "open"}
        row.update({k: v for k, v in (source or {}).items() if k not in row})
        with open(findings_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return {"status": "audited", "n_flagged": 1}
    return fake_review


def _isolate(tmp_path, monkeypatch, location=LOC, mechanism=MECH):
    p = str(tmp_path / "findings.jsonl")
    monkeypatch.setattr(resolve, "FINDINGS", p)
    monkeypatch.setattr(commit_hook, "COMMIT_REVIEWS", str(tmp_path / "commit_reviews.jsonl"))
    monkeypatch.setattr(commit_hook, "ARTIFACTS", str(tmp_path / "artifacts"))
    monkeypatch.setattr(commit_hook, "CLAIMS", str(tmp_path / "claims"), raising=False)
    monkeypatch.setattr(review_core, "review", _flagging_review(p, location, mechanism))
    return p


def _rows(path):
    return [json.loads(line) for line in open(path, encoding="utf-8").read().splitlines()]


def test_matching_new_row_becomes_duplicate_of_older(tmp_path, monkeypatch):
    p = _isolate(tmp_path, monkeypatch)
    events = []
    monkeypatch.setattr(stream, "emit", lambda kind, line, **f: events.append((kind, f)))
    d = _repo(tmp_path)
    sha = _commit(d, "a.py", "x = 1\n", "root")
    _seed_old(p, common.repo_root(d))
    out = commit_hook.review_commit(d, sha, CFG)
    assert out["status"] == "audited"
    rows = _rows(p)
    old = next(r for r in rows if r["finding_id"] == "f_old_1")
    new = next(r for r in rows if r["finding_id"] != "f_old_1")
    assert new["status"] == "duplicate" and new["dup_of"] == "f_old_1"
    assert new["trigger"] == "commit"  # source stamp survives the reclassification
    assert old["status"] == "open" and "dup_of" not in old  # older row untouched
    assert any(k == "DUP" and f.get("dup_of") == "f_old_1" for k, f in events)  # never silent


def test_different_location_both_stay_open(tmp_path, monkeypatch):
    p = _isolate(tmp_path, monkeypatch, location="b.py :: line 40",
                 mechanism="missing null check on config load")
    d = _repo(tmp_path)
    sha = _commit(d, "a.py", "x = 1\n", "root")
    _seed_old(p, common.repo_root(d))
    commit_hook.review_commit(d, sha, CFG)
    rows = _rows(p)
    assert len(rows) == 2 and all(r["status"] == "open" for r in rows)


def test_per_turn_path_never_dedups(tmp_path, monkeypatch):
    p = _isolate(tmp_path, monkeypatch)  # same LOC/MECH — the commit path WOULD dedup this
    d = _repo(tmp_path)
    _commit(d, "a.py", "x = 1\n", "root")
    _seed_old(p, common.repo_root(d))
    task = {"task_id": "t_new", "cwd": d, "prompt": "fix the bug",
            "task_type": "logic", "session_id": "s"}
    out = stop_hook.audit(task, "diff --git a/a.py b/a.py\n+x", CFG)
    assert out["status"] == "audited"
    rows = _rows(p)
    assert len(rows) == 2 and [r["status"] for r in rows] == ["open", "open"]
