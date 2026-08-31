import json, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import review_core, stop_hook, seats  # noqa: E402
from test_io_layer import VERDICT  # noqa: E402

# The per-turn finding row's schema, EXACTLY — a subset check would let a broken extraction
# leak new keys (or drop old ones) into legacy rows unnoticed.
LEGACY_KEYS = {"finding_id", "ts", "task_id", "cwd", "repo_root", "task_type",
               "n_convergent", "seats", "location", "mechanism", "status"}

# The audit record's schema, EXACTLY, for the same reason.
AUDIT_KEYS = {"task_id", "task_type", "truncated", "escalation_enabled",
              "singleton_escalated", "escalation_seat", "results"}

def _fake_seats(results_log, packets_log=None):
    # VERDICT's mechanism is the contentless "m", which _same_defect refuses to corroborate
    # (empty TF-IDF vector, by design) — give both seats a real mechanism so they converge.
    parsed = dict(json.loads(VERDICT),
                  mechanism="the comparison operator is reversed so it returns the lower score")

    def fake_run_seat(seat, packet, task_id, config, repo=None):
        results_log.append(seat)
        if packets_log is not None:
            packets_log.append(packet)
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

ARTIFACT = "diff --git a/a.py b/a.py\n+x"

def test_review_writes_legacy_finding_schema(tmp_path, monkeypatch):
    calls, packets = [], []
    monkeypatch.setattr(seats, "run_seat", _fake_seats(calls, packets))
    monkeypatch.setattr(seats, "todays_spend", lambda ch, repo: 0.0)
    monkeypatch.setattr(review_core, "FINDINGS", str(tmp_path / "findings.jsonl"))
    monkeypatch.setattr(review_core, "AUDITS_DIR", str(tmp_path / "audits"))
    out = review_core.review(_task(tmp_path), ARTIFACT, _config())
    assert out["status"] == "audited" and out["n_flagged"] == 1
    # Routing equivalence: 'logic' falls back to code-diff → exactly 1 mini then 1 gemini,
    # in that order, and no escalation (both agree so no singleton).
    assert calls == ["mini", "gemini"]
    # Packet equivalence: each seat received a real packet built from the artifact.
    for p in packets:
        assert p and ARTIFACT in p and "fix the bug" in p
    # Audit record equivalence: the written audits/<task_id>.json keeps the legacy shape.
    audit_rec = json.loads(open(tmp_path / "audits" / "t_eq1.json").read())
    assert audit_rec["task_id"] == "t_eq1" and audit_rec["task_type"] == "logic"
    assert audit_rec["truncated"] is False
    assert audit_rec["escalation_enabled"] is True
    assert audit_rec["singleton_escalated"] is False and audit_rec["escalation_seat"] is None
    assert len(audit_rec["results"]) == 2
    assert [r["seat"] for r in audit_rec["results"]] == ["mini", "gemini"]
    assert [r["model"] for r in audit_rec["results"]] == ["fake-mini", "fake-gemini"]
    # Finding-row equivalence: key set EQUALS the legacy set — nothing added, nothing dropped.
    row = json.loads(open(tmp_path / "findings.jsonl").read().splitlines()[0])
    assert set(row) == LEGACY_KEYS
    for key in ("trigger", "commit", "patch_id", "artifact_path"):
        assert key not in row  # per-turn rows keep the legacy schema exactly
    assert row["status"] == "open"
    assert row["finding_id"] == "f_t_eq1_2"
    assert row["task_id"] == "t_eq1" and row["task_type"] == "logic"
    assert row["n_convergent"] == 2 and row["seats"] == ["gemini", "mini"]

def test_source_stamp_lands_on_finding_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(seats, "run_seat", _fake_seats([]))
    monkeypatch.setattr(seats, "todays_spend", lambda ch, repo: 0.0)
    monkeypatch.setattr(review_core, "FINDINGS", str(tmp_path / "findings.jsonl"))
    monkeypatch.setattr(review_core, "AUDITS_DIR", str(tmp_path / "audits"))
    # Colliding keys ride along deliberately: a source stamp must be additive-only and
    # must NEVER overwrite a legacy field — "status" stays open, task_id stays the task's.
    review_core.review(_task(tmp_path), ARTIFACT, _config(),
                       source={"trigger": "commit", "commit": "abc123", "patch_id": "p1",
                               "artifact_path": "artifacts/t_eq1.diff",
                               "status": "resolved", "task_id": "hijack"})
    row = json.loads(open(tmp_path / "findings.jsonl").read().splitlines()[0])
    assert row["trigger"] == "commit" and row["commit"] == "abc123" and row["patch_id"] == "p1"
    assert row["artifact_path"] == "artifacts/t_eq1.diff"
    assert row["status"] == "open"        # collision refused
    assert row["task_id"] == "t_eq1"      # collision refused
    assert set(row) == LEGACY_KEYS | {"trigger", "commit", "patch_id", "artifact_path"}

def _scripted_seats(script, calls):
    """Seat fake that returns script[i] as the i-th call's parsed verdict (None = clean)."""
    def fake_run_seat(seat, packet, task_id, config, repo=None):
        calls.append(seat)
        parsed = script[len(calls) - 1]
        return {"seat": seat, "model": "fake-" + seat,
                "parsed": dict(parsed) if parsed else parsed,
                "in_tokens": 1, "out_tokens": 1, "cost_est_usd": 0.0}
    return fake_run_seat


def test_singleton_escalation_calls_missing_family_and_reconverges(tmp_path, monkeypatch):
    # Exactly ONE claimant among the initial seats -> the claim's missing-family seat is
    # pulled in and convergence RE-RUNS over all three results. The claimant is mini, so
    # the extra call is gemini; its corroboration makes the flag cross-family.
    claim = {"bug_found": True,
             "location": {"file": "a.py", "function": "f", "line": 3},
             "defect_type": "incorrect_logic", "defect_subject": "x",
             "mechanism": "the comparison operator is reversed so it returns the lower score",
             "confidence": "high"}
    clean = {"bug_found": False, "location": None, "defect_type": None,
             "defect_subject": None, "mechanism": None, "confidence": "high"}
    calls = []
    monkeypatch.setattr(seats, "run_seat", _scripted_seats([claim, clean, claim], calls))
    monkeypatch.setattr(seats, "todays_spend", lambda ch, repo: 0.0)
    monkeypatch.setattr(review_core, "FINDINGS", str(tmp_path / "findings.jsonl"))
    monkeypatch.setattr(review_core, "AUDITS_DIR", str(tmp_path / "audits"))
    out = review_core.review(_task(tmp_path), ARTIFACT, _config())
    assert calls == ["mini", "gemini", "gemini"]  # the escalation call actually happened
    assert out["status"] == "audited" and out["n_runs"] == 3
    assert out["singleton_escalated"] is True and out["n_flagged"] == 1
    audit_rec = json.loads(open(tmp_path / "audits" / "t_eq1.json").read())
    assert set(audit_rec) == AUDIT_KEYS  # exact key set: nothing added, nothing dropped
    assert audit_rec["singleton_escalated"] is True
    assert audit_rec["escalation_seat"] == "gemini"
    assert audit_rec["escalation_enabled"] is True
    assert len(audit_rec["results"]) == 3
    assert [r["seat"] for r in audit_rec["results"]] == ["mini", "gemini", "gemini"]
    row = json.loads(open(tmp_path / "findings.jsonl").read().splitlines()[0])
    assert row["n_convergent"] == 2 and row["seats"] == ["gemini", "mini"]


def test_packet_carries_project_context_and_budget_truncation(tmp_path, monkeypatch):
    calls, packets = [], []
    monkeypatch.setattr(seats, "run_seat", _fake_seats(calls, packets))
    monkeypatch.setattr(seats, "todays_spend", lambda ch, repo: 0.0)
    monkeypatch.setattr(review_core, "FINDINGS", str(tmp_path / "findings.jsonl"))
    monkeypatch.setattr(review_core, "AUDITS_DIR", str(tmp_path / "audits"))
    with open(tmp_path / "CLAUDE.md", "w", encoding="utf-8") as f:
        f.write("PROJECT-CTX-MARKER: repo conventions live here\n")
    big = "diff --git a/a.py b/a.py\n" + "\n".join(f"+line {i}" for i in range(400))
    cfg = _config()
    cfg["packet_caps"]["change_chars"] = 1200
    out = review_core.review(_task(tmp_path), big, cfg)
    assert out["truncated"] is True
    audit_rec = json.loads(open(tmp_path / "audits" / "t_eq1.json").read())
    assert set(audit_rec) == AUDIT_KEYS and audit_rec["truncated"] is True
    assert packets
    for p in packets:
        assert "PROJECT-CTX-MARKER" in p            # project context reaches every seat
        assert "[REVIEW PACKET TRUNCATED" in p      # the budget cut is marked, not silent
        assert "+line 399" not in p                 # and the over-budget tail really went


def test_park_path_keeps_commit_identity_in_queue_record(tmp_path, monkeypatch):
    # A parked commit review must come back as a COMMIT review when it drains: the queue
    # record carries {"task", "artifact", "source"} — losing source would re-run the job
    # as a per-turn review (no trigger/commit/patch_id stamp on its finding rows).
    monkeypatch.setattr(seats, "run_seat", _fake_seats([]))
    monkeypatch.setattr(seats, "todays_spend", lambda ch, repo: 99.0)  # over cap -> park
    monkeypatch.setattr(review_core, "QUEUE", str(tmp_path / "queue"))
    src = {"trigger": "commit", "commit": "abc123", "patch_id": "p1",
           "artifact_path": "artifacts/t_eq1.diff"}
    out = review_core.review(_task(tmp_path), ARTIFACT, _config(), source=src)
    assert out == {"status": "parked-over-cap"}
    job = json.load(open(tmp_path / "queue" / "t_eq1.json", encoding="utf-8"))
    assert set(job) == {"task", "artifact", "source"}
    assert job["source"] == src and job["artifact"] == ARTIFACT
    # per-turn park: no source -> None recorded, drain behavior unchanged
    out2 = review_core.review(dict(_task(tmp_path), task_id="t_eq2"), ARTIFACT, _config())
    assert out2 == {"status": "parked-over-cap"}
    job2 = json.load(open(tmp_path / "queue" / "t_eq2.json", encoding="utf-8"))
    assert set(job2) == {"task", "artifact", "source"} and job2["source"] is None


def test_park_path_stores_fitted_artifact_not_raw_slice(tmp_path, monkeypatch):
    # QA round 4 blocker: the park path stored artifact[:60000] — a raw slice that cuts
    # mid-line with no marker and differs from the seats._fit_to_budget text persisted to
    # artifacts/<task_id>.diff. The queued artifact must be the FITTED text: bounded AND
    # byte-faithful (truncation marker, section/line boundaries, a genuine prefix).
    monkeypatch.setattr(seats, "run_seat", _fake_seats([]))
    monkeypatch.setattr(seats, "todays_spend", lambda ch, repo: 99.0)  # over cap -> park
    monkeypatch.setattr(review_core, "QUEUE", str(tmp_path / "queue"))
    big = "diff --git a/a.py b/a.py\n" + "\n".join(f"+line {i}" for i in range(11000))
    assert len(big) > 100_000
    cfg = _config()
    out = review_core.review(_task(tmp_path), big, cfg)
    assert out == {"status": "parked-over-cap"}
    job = json.load(open(tmp_path / "queue" / "t_eq1.json", encoding="utf-8"))
    fitted = seats._fit_to_budget(big, cfg["packet_caps"]["change_chars"])
    assert job["artifact"] == fitted
    assert "[REVIEW PACKET TRUNCATED" in job["artifact"]
    assert len(job["artifact"]) <= cfg["packet_caps"]["change_chars"]
    # Fitting an already-fitted text is a NO-OP — this is what makes the drained packet's
    # change section byte-identical to the persisted artifact (build_packet re-fits).
    assert seats._fit_to_budget(fitted, cfg["packet_caps"]["change_chars"]) == fitted


def test_outcome_carries_seat_health_data_per_turn_behavior_unchanged(tmp_path, monkeypatch):
    # One planned seat errors: the outcome REPORTS it (n_errors / n_parsed — data, not a
    # behavior flag). Status stays "audited" and nothing raises: the per-turn caller
    # ignores the health data; only the commit adapter journals review_error from it.
    clean = {"bug_found": False, "location": None, "defect_type": None,
             "defect_subject": None, "mechanism": None, "confidence": "high"}

    def flaky_seat(seat, packet, task_id, config, repo=None):
        if seat == "mini":
            raise RuntimeError("API down")
        return {"seat": seat, "model": "fake-" + seat, "parsed": dict(clean),
                "in_tokens": 1, "out_tokens": 1, "cost_est_usd": 0.0}

    monkeypatch.setattr(seats, "run_seat", flaky_seat)
    monkeypatch.setattr(seats, "todays_spend", lambda ch, repo: 0.0)
    monkeypatch.setattr(review_core, "FINDINGS", str(tmp_path / "findings.jsonl"))
    monkeypatch.setattr(review_core, "AUDITS_DIR", str(tmp_path / "audits"))
    out = review_core.review(_task(tmp_path), ARTIFACT, _config())
    assert out["status"] == "audited"  # per-turn semantics unchanged: no reclass, no raise
    assert out["n_runs"] == 2 and out["n_errors"] == 1 and out["n_parsed"] == 1
    # and a fully healthy review reports zero errors with every verdict parsed
    monkeypatch.setattr(seats, "run_seat", _fake_seats([]))
    out2 = review_core.review(dict(_task(tmp_path), task_id="t_eq9"), ARTIFACT, _config())
    assert out2["n_errors"] == 0 and out2["n_parsed"] == out2["n_runs"]


def test_stop_hook_audit_delegates(monkeypatch):
    # Behavioral, not identity: audit() must actually CALL review_core.review with its own
    # args (no source) and return its value — __wrapped__ alone can't prove the call happens.
    seen = []
    sentinel = {"status": "sentinel"}

    def fake_review(task, artifact, config, source=None):
        seen.append((task, artifact, config, source))
        return sentinel
    monkeypatch.setattr(review_core, "review", fake_review)
    task, config = {"task_id": "t_d1"}, {"k": "v"}
    out = stop_hook.audit(task, "the artifact", config)
    assert out is sentinel
    assert seen == [(task, "the artifact", config, None)]
