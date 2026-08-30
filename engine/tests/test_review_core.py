import json, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import review_core, stop_hook, seats  # noqa: E402
from test_io_layer import VERDICT  # noqa: E402

def _fake_seats(results_log):
    # VERDICT's mechanism is the contentless "m", which _same_defect refuses to corroborate
    # (empty TF-IDF vector, by design) — give both seats a real mechanism so they converge.
    parsed = dict(json.loads(VERDICT),
                  mechanism="the comparison operator is reversed so it returns the lower score")

    def fake_run_seat(seat, packet, task_id, config, repo=None):
        results_log.append(seat)
        return {"seat": seat, "model": "fake-" + seat, "parsed": dict(parsed),
                "in_tokens": 1, "out_tokens": 1, "cost_est_usd": 0.0}
    return fake_run_seat

def _task(tmp_path):
    return {"task_id": "t_eq1", "cwd": str(tmp_path), "prompt": "fix the bug",
            "task_type": "logic", "session_id": "s"}

def _config():
    return {"enabled": True, "shadow": False, "gemini_enabled": True,
            "singleton_escalation_enabled": True, "daily_cap_usd": 3.0,
            "packet_caps": {"prompt_chars": 4000, "context_chars": 3000, "change_chars": 40000},
            "seats": {"mini": {"family": "openai", "tier": "standard"},
                      "gemini": {"family": "google", "tier": "standard"}}, "repos": {}}

def test_review_writes_legacy_finding_schema(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(seats, "run_seat", _fake_seats(calls))
    monkeypatch.setattr(seats, "todays_spend", lambda ch, repo: 0.0)
    monkeypatch.setattr(review_core, "FINDINGS", str(tmp_path / "findings.jsonl"))
    monkeypatch.setattr(review_core, "AUDITS_DIR", str(tmp_path / "audits"))
    out = review_core.review(_task(tmp_path), "diff --git a/a.py b/a.py\n+x", _config())
    assert out["status"] == "audited" and out["n_flagged"] == 1
    row = json.loads(open(tmp_path / "findings.jsonl").read().splitlines()[0])
    for key in ("finding_id", "ts", "task_id", "cwd", "repo_root", "task_type",
                "n_convergent", "seats", "location", "mechanism", "status"):
        assert key in row
    assert row["status"] == "open"
    assert "trigger" not in row  # per-turn rows keep the legacy schema exactly

def test_source_stamp_lands_on_finding_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(seats, "run_seat", _fake_seats([]))
    monkeypatch.setattr(seats, "todays_spend", lambda ch, repo: 0.0)
    monkeypatch.setattr(review_core, "FINDINGS", str(tmp_path / "findings.jsonl"))
    monkeypatch.setattr(review_core, "AUDITS_DIR", str(tmp_path / "audits"))
    review_core.review(_task(tmp_path), "diff --git a/a.py b/a.py\n+x", _config(),
                       source={"trigger": "commit", "commit": "abc123", "patch_id": "p1",
                               "artifact_path": "artifacts/t_eq1.diff"})
    row = json.loads(open(tmp_path / "findings.jsonl").read().splitlines()[0])
    assert row["trigger"] == "commit" and row["commit"] == "abc123" and row["patch_id"] == "p1"

def test_stop_hook_audit_delegates():
    assert stop_hook.audit.__wrapped__ is review_core.review
