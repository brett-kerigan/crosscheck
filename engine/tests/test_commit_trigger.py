"""Trigger main loop + coverage journal: frontier walk, patch-id keying, torn-journal
tolerance, in-flight claims, observer identity. review_core.review is mocked — no seats,
no spend (except the seat-error test, which mocks seats.run_seat under the real core)."""
import inspect, io, json, os, subprocess, sys, time, types
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import commit_hook, common, review_core, seats, stop_hook, stream  # noqa: E402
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
    monkeypatch.setattr(commit_hook, "CLAIMS", str(tmp_path / "claims"), raising=False)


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


def test_reviewed_patch_ids_per_repo_success_only(tmp_path, monkeypatch):
    # Coverage is keyed (repo_root, patch_id) and counts ONLY success outcomes:
    # parked-over-cap and error rows are reviews that never happened.
    monkeypatch.setattr(commit_hook, "COMMIT_REVIEWS", str(tmp_path / "cr.jsonl"))
    rows = [{"patch_id": "p1", "repo_root": "/A", "outcome": "audited"},
            {"patch_id": "p2", "repo_root": "/A", "outcome": "skipped-no-artifact"},
            {"patch_id": "p3", "repo_root": "/A", "outcome": "parked-over-cap"},
            {"patch_id": "p4", "repo_root": "/A", "outcome": "error"},
            {"patch_id": "p5", "repo_root": "/B", "outcome": "audited"}]
    with open(commit_hook.COMMIT_REVIEWS, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    assert commit_hook.reviewed_patch_ids("/A") == {"p1", "p2"}
    assert commit_hook.reviewed_patch_ids("/B") == {"p5"}
    assert commit_hook.reviewed_patch_ids("/C") == set()


def test_run_frontier_filters_covered_before_cap(tmp_path, monkeypatch):
    # Cap-then-filter starves commit cap+1 forever: once `cap` oldest commits are
    # covered, the capped window is exhausted by them and fresh commits never review.
    # Covered shas must be filtered FIRST, then the cap applied to what remains.
    calls = []
    _isolate(tmp_path, monkeypatch, calls)
    d = _repo(tmp_path)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    s2 = _commit(d, "b.py", "y = 2\n", "two")
    s3 = _commit(d, "c.py", "z = 3\n", "three")
    root = common.repo_root(d)
    with open(tmp_path / "commit_reviews.jsonl", "w", encoding="utf-8") as f:
        for s in (s1, s2):
            f.write(json.dumps({"patch_id": commit_hook.patch_id(d, s), "sha": s,
                                "task_id": "t", "repo_root": root,
                                "ts": "2026-08-29 10:00:00", "outcome": "audited"}) + "\n")
    commit_hook.run_frontier(d, CFG, cap=2)
    assert [c["source"]["commit"] for c in calls] == [s3]


def test_parked_outcome_is_retried_with_a_fresh_task_id(tmp_path, monkeypatch):
    # A parked row never covers its patch-id, so the same sha is genuinely re-reviewed —
    # and under a frozen clock only the ms-epoch + collision counter (resolve.add_override
    # id pattern) keeps the retry's task_id (artifact/audit filenames) from colliding.
    calls = []
    monkeypatch.setattr(commit_hook, "COMMIT_REVIEWS", str(tmp_path / "commit_reviews.jsonl"))
    monkeypatch.setattr(commit_hook, "ARTIFACTS", str(tmp_path / "artifacts"))

    def parked_review(task, artifact, config, source=None):
        calls.append(task["task_id"])
        return {"status": "parked-over-cap"}

    monkeypatch.setattr(review_core, "review", parked_review)
    monkeypatch.setattr(commit_hook.time, "time", lambda: 1756400000.0)  # frozen clock
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n")
    assert commit_hook.review_commit(d, sha, CFG) == {"status": "parked-over-cap"}
    assert commit_hook.review_commit(d, sha, CFG) == {"status": "parked-over-cap"}
    assert len(calls) == 2 and calls[0] != calls[1]
    rows = [json.loads(ln) for ln in
            open(tmp_path / "commit_reviews.jsonl", encoding="utf-8")]
    assert [r["outcome"] for r in rows] == ["parked-over-cap"] * 2
    assert rows[0]["task_id"] != rows[1]["task_id"]


def test_persisted_artifact_is_packet_capped_byte_identical(tmp_path, monkeypatch):
    # Artifact fidelity (QA round 3): findings.html renders artifacts/<task_id>.diff as
    # "exactly what both reviewers saw" — so the persisted file must be the PACKET-CAPPED
    # change (seats._fit_to_budget with the packet's own caps), truncation marker and all,
    # byte-identical to what build_packet handed the seats. Never the raw oversized diff.
    calls = []
    _isolate(tmp_path, monkeypatch, calls)
    d = _repo(tmp_path)
    big = "\n".join(f"x{i} = {i}" for i in range(400))
    sha = _commit(d, "a.py", big + "\n", "big change")
    cfg = {"ignore_exts": [".md"], "packet_caps": {"change_chars": 1500}}
    out = commit_hook.review_commit(d, sha, cfg)
    assert out is not None and len(calls) == 1
    persisted = open(calls[0]["source"]["artifact_path"], encoding="utf-8").read()
    assert "[REVIEW PACKET TRUNCATED" in persisted
    assert persisted == seats._fit_to_budget(calls[0]["artifact"], 1500)


def test_seat_error_journals_review_error_not_covered(tmp_path, monkeypatch):
    # A planned seat raising is NOT a completed cross-family review: the journal row must
    # say review_error (an uncovered outcome — the gate blocks it, the frontier retries it),
    # never "audited". Real review core; only the seat call itself is mocked to raise.
    monkeypatch.setattr(commit_hook, "COMMIT_REVIEWS", str(tmp_path / "commit_reviews.jsonl"))
    monkeypatch.setattr(commit_hook, "ARTIFACTS", str(tmp_path / "artifacts"))
    monkeypatch.setattr(commit_hook, "CLAIMS", str(tmp_path / "claims"), raising=False)
    monkeypatch.setattr(review_core, "FINDINGS", str(tmp_path / "findings.jsonl"))
    monkeypatch.setattr(review_core, "AUDITS_DIR", str(tmp_path / "audits"))
    monkeypatch.setattr(seats, "todays_spend", lambda ch, repo: 0.0)
    monkeypatch.setattr(stream, "emit", lambda *a, **k: None)
    clean = {"bug_found": False, "location": None, "defect_type": None,
             "defect_subject": None, "mechanism": None, "confidence": "high"}

    def flaky_seat(seat, packet, task_id, config, repo=None):
        if seat == "mini":
            raise RuntimeError("API down")
        return {"seat": seat, "model": "fake-" + seat, "parsed": dict(clean),
                "in_tokens": 1, "out_tokens": 1, "cost_est_usd": 0.0}

    monkeypatch.setattr(seats, "run_seat", flaky_seat)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n")
    cfg = {"ignore_exts": [".md"], "gemini_enabled": True, "daily_cap_usd": 3.0,
           "singleton_escalation_enabled": True,
           "packet_caps": {"change_chars": 40000},
           "seats": {"mini": {"family": "openai", "tier": "standard"},
                     "gemini": {"family": "google", "tier": "standard"}}, "repos": {}}
    out = commit_hook.review_commit(d, sha, cfg)
    assert out["status"] == "review_error"
    row = json.loads(open(tmp_path / "commit_reviews.jsonl",
                          encoding="utf-8").read().splitlines()[0])
    assert row["outcome"] == "review_error"
    # review_error must NOT cover: the sha stays on the frontier / blocks the gate
    assert commit_hook.reviewed_patch_ids(common.repo_root(d)) == set()


def test_fresh_claim_prevents_review_stale_claim_does_not(tmp_path, monkeypatch):
    # Two concurrent triggers (two sessions, or trigger + push sweep) must not both spend
    # on one (repo_root, patch_id): a FRESH claim file makes the second caller skip; a
    # claim older than CLAIM_STALE_S is a crash leftover and is broken, not honored.
    calls = []
    _isolate(tmp_path, monkeypatch, calls)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n")
    pid = commit_hook.patch_id(d, sha)
    claim = commit_hook._claim_path(common.repo_root(d), pid)
    os.makedirs(os.path.dirname(claim), exist_ok=True)
    open(claim, "w").close()                               # a concurrent reviewer holds it
    assert commit_hook.review_commit(d, sha, CFG) is None  # skip: no review…
    assert calls == []
    assert not os.path.exists(tmp_path / "commit_reviews.jsonl")  # …and no journal row
    assert os.path.exists(claim)                           # the holder's claim is untouched
    old = time.time() - commit_hook.CLAIM_STALE_S - 1
    os.utime(claim, (old, old))                            # crash leftover, not a live reviewer
    out = commit_hook.review_commit(d, sha, CFG)
    assert out is not None and len(calls) == 1             # stale claim broken, review ran
    assert not os.path.exists(claim)                       # and released afterwards


def test_old_claim_with_live_pid_is_honored_not_broken(tmp_path, monkeypatch):
    # QA round 4 blocker: a review legitimately running longer than CLAIM_STALE_S had its
    # claim broken on mtime alone and a second reviewer double-spent the same patch.
    # Stale-break now requires BOTH: mtime past CLAIM_STALE_S AND the recorded pid dead.
    calls = []
    _isolate(tmp_path, monkeypatch, calls)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n")
    pid = commit_hook.patch_id(d, sha)
    claim = commit_hook._claim_path(common.repo_root(d), pid)
    os.makedirs(os.path.dirname(claim), exist_ok=True)
    with open(claim, "w", encoding="utf-8") as f:  # a LIVE holder (this very process)
        json.dump({"pid": os.getpid(), "start_ts": "2026-08-29 10:00:00"}, f)
    old = time.time() - commit_hook.CLAIM_STALE_S - 60
    os.utime(claim, (old, old))                            # old, but the holder is alive
    assert commit_hook.review_commit(d, sha, CFG) is None  # honored: skip, no review
    assert calls == [] and os.path.exists(claim)


def test_dead_pid_stale_claim_is_broken(tmp_path, monkeypatch):
    # The crash leftover really IS broken: mtime past CLAIM_STALE_S and the recorded pid
    # no longer runs — the claim yields and the review proceeds.
    calls = []
    _isolate(tmp_path, monkeypatch, calls)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n")
    pid = commit_hook.patch_id(d, sha)
    claim = commit_hook._claim_path(common.repo_root(d), pid)
    os.makedirs(os.path.dirname(claim), exist_ok=True)
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()  # reaped: this pid is dead
    with open(claim, "w", encoding="utf-8") as f:
        json.dump({"pid": proc.pid, "start_ts": "2026-08-29 10:00:00"}, f)
    old = time.time() - commit_hook.CLAIM_STALE_S - 60
    os.utime(claim, (old, old))
    out = commit_hook.review_commit(d, sha, CFG)
    assert out is not None and len(calls) == 1  # dead holder: claim broken, review ran
    assert not os.path.exists(claim)            # and released afterwards


def test_release_after_takeover_leaves_new_owners_claim(tmp_path, monkeypatch):
    # Read-check-unlink: after a takeover (another process deemed our claim stale, broke
    # it, and re-claimed), our release must NOT unlink the new owner's claim file — that
    # would reopen the double-spend window the claim exists to close.
    monkeypatch.setattr(commit_hook, "CLAIMS", str(tmp_path / "claims"), raising=False)
    root, patch = "/repo", "p1"
    fd = commit_hook._claim(root, patch)
    assert fd is not None
    path = commit_hook._claim_path(root, patch)
    with open(path, "w", encoding="utf-8") as f:  # the takeover: a different pid owns it now
        json.dump({"pid": os.getpid() + 1, "start_ts": "2026-08-29 10:00:00"}, f)
    commit_hook._release_claim(fd, root, patch)
    assert os.path.exists(path)  # the new owner's claim survives our release
    assert json.loads(open(path, encoding="utf-8").read())["pid"] == os.getpid() + 1


def test_claim_file_records_pid_and_start_ts(tmp_path, monkeypatch):
    monkeypatch.setattr(commit_hook, "CLAIMS", str(tmp_path / "claims"), raising=False)
    fd = commit_hook._claim("/repo", "p1")
    assert fd is not None
    data = json.loads(open(commit_hook._claim_path("/repo", "p1"), encoding="utf-8").read())
    assert data["pid"] == os.getpid() and data["start_ts"]
    commit_hook._release_claim(fd, "/repo", "p1")
    assert not os.path.exists(commit_hook._claim_path("/repo", "p1"))


def test_task_id_carries_pid_and_stays_distinct_under_frozen_clock(tmp_path, monkeypatch):
    # Two PROCESSES sharing one engine tree can hit the same millisecond; the counter alone
    # only guards within one process's view of the journal. task_id carries os.getpid() so
    # concurrent processes cannot mint the same id, and the counter still disambiguates
    # same-process retries under a frozen clock.
    monkeypatch.setattr(commit_hook, "COMMIT_REVIEWS", str(tmp_path / "cr.jsonl"))
    monkeypatch.setattr(commit_hook.time, "time", lambda: 1756400000.0)
    sha = "a" * 40
    t1 = commit_hook._new_task_id(sha)
    assert f"_{os.getpid()}" in t1
    with open(tmp_path / "cr.jsonl", "w", encoding="utf-8") as f:
        f.write(json.dumps({"task_id": t1}) + "\n")
    t2 = commit_hook._new_task_id(sha)
    assert t2 != t1 and f"_{os.getpid()}" in t2


def test_drain_queue_passes_commit_source_through(tmp_path, monkeypatch):
    # The park path keeps commit identity in the queue record; drain passes it through to
    # review_core.review. Per-turn jobs have no source -> None -> behavior unchanged.
    seen = []

    def fake_review(task, artifact, config, source=None):
        seen.append((task["task_id"], source))
        return {"status": "audited", "n_flagged": 0}

    monkeypatch.setattr(review_core, "review", fake_review)
    monkeypatch.setattr(stop_hook, "QUEUE", str(tmp_path / "queue"))
    monkeypatch.setattr(stop_hook, "TASKS", str(tmp_path / "tasks.jsonl"))
    monkeypatch.setattr(commit_hook, "COMMIT_REVIEWS", str(tmp_path / "cr.jsonl"))
    monkeypatch.setattr(commit_hook, "CLAIMS", str(tmp_path / "claims"), raising=False)
    monkeypatch.setattr(seats, "todays_spend", lambda ch, repo: 0.0)
    os.makedirs(tmp_path / "queue")
    src = {"trigger": "commit", "commit": "abc", "patch_id": "p1",
           "artifact_path": "artifacts/t_commit.diff"}
    jobs = [("1.json", {"task": {"task_id": "t_turn", "cwd": str(tmp_path),
                                 "task_type": "logic"}, "artifact": "a"}),  # no source key
            ("2.json", {"task": {"task_id": "t_commit", "cwd": str(tmp_path),
                                 "task_type": "logic"}, "artifact": "b", "source": src})]
    for fn, job in jobs:
        with open(tmp_path / "queue" / fn, "w", encoding="utf-8") as f:
            json.dump(job, f)
    stop_hook.drain_queue({"daily_cap_usd": 3.0, "repos": {}})
    assert seen == [("t_turn", None), ("t_commit", src)]


def test_drained_commit_job_finalizes_as_commit_review(tmp_path, monkeypatch):
    # A parked commit review that later drains must become COVERAGE, not just a TASKS
    # row: journal row keyed by its patch-id (success outcome), duplicate classification,
    # and a re-rendered page — all via commit_hook.finalize_commit_review, the same
    # finalizer the synchronous path uses. Without it the patch-id stays uncovered and
    # the gate re-reviews (and re-spends) the same commit at push time.
    monkeypatch.setattr(review_core, "review",
                        lambda task, artifact, config, source=None:
                        {"status": "audited", "n_flagged": 0})
    monkeypatch.setattr(stop_hook, "QUEUE", str(tmp_path / "queue"))
    monkeypatch.setattr(stop_hook, "TASKS", str(tmp_path / "tasks.jsonl"))
    monkeypatch.setattr(commit_hook, "COMMIT_REVIEWS", str(tmp_path / "cr.jsonl"))
    monkeypatch.setattr(commit_hook, "CLAIMS", str(tmp_path / "claims"), raising=False)
    monkeypatch.setattr(seats, "todays_spend", lambda ch, repo: 0.0)
    renders = []
    fake = types.ModuleType("findings_view")
    fake.render = lambda: renders.append(1)
    monkeypatch.setitem(sys.modules, "findings_view", fake)
    os.makedirs(tmp_path / "queue")
    src = {"trigger": "commit", "commit": "c" * 40, "patch_id": "p_drained",
           "artifact_path": "artifacts/t_c1.diff"}
    job = {"task": {"task_id": "t_c1", "cwd": str(tmp_path), "task_type": "logic"},
           "artifact": "diff --git a/a.py b/a.py\n+x", "source": src}
    with open(tmp_path / "queue" / "j.json", "w", encoding="utf-8") as f:
        json.dump(job, f)
    stop_hook.drain_queue({"daily_cap_usd": 3.0, "repos": {}})
    rows = [json.loads(ln) for ln in open(tmp_path / "cr.jsonl", encoding="utf-8")]
    assert len(rows) == 1
    assert rows[0]["patch_id"] == "p_drained" and rows[0]["sha"] == "c" * 40
    assert rows[0]["outcome"] == "audited" and rows[0]["task_id"] == "t_c1"
    root = common.repo_root(str(tmp_path))
    assert "p_drained" in commit_hook.reviewed_patch_ids(root)  # covered now
    assert renders == [1]  # page regenerated


def test_parked_artifact_drains_byte_identical_to_persisted(tmp_path, monkeypatch):
    # End-to-end park fidelity (QA round 4): a 100k-char commit artifact parks over cap.
    # The queue record must hold the FITTED text — byte-equal to the persisted
    # artifacts/<task_id>.diff, truncation marker included — and the drained review's
    # packet must contain that exact text as its change section, so findings.html's
    # "exactly what reviewers saw" claim holds across a park/drain cycle.
    monkeypatch.setattr(commit_hook, "COMMIT_REVIEWS", str(tmp_path / "cr.jsonl"))
    monkeypatch.setattr(commit_hook, "ARTIFACTS", str(tmp_path / "artifacts"))
    monkeypatch.setattr(commit_hook, "CLAIMS", str(tmp_path / "claims"), raising=False)
    monkeypatch.setattr(review_core, "QUEUE", str(tmp_path / "queue"))
    monkeypatch.setattr(review_core, "FINDINGS", str(tmp_path / "findings.jsonl"))
    monkeypatch.setattr(review_core, "AUDITS_DIR", str(tmp_path / "audits"))
    monkeypatch.setattr(stop_hook, "QUEUE", str(tmp_path / "queue"))
    monkeypatch.setattr(stop_hook, "TASKS", str(tmp_path / "tasks.jsonl"))
    monkeypatch.setattr(stream, "emit", lambda *a, **k: None)
    d = _repo(tmp_path)
    big = "\n".join(f"x{i} = {i}" for i in range(9000))  # ~100k chars committed
    sha = _commit(d, "a.py", big + "\n", "big change")
    cfg = {"ignore_exts": [".md"], "gemini_enabled": True, "daily_cap_usd": 3.0,
           "singleton_escalation_enabled": True,
           "packet_caps": {"change_chars": 40000},
           "seats": {"mini": {"family": "openai", "tier": "standard"},
                     "gemini": {"family": "google", "tier": "standard"}}, "repos": {}}
    monkeypatch.setattr(seats, "todays_spend", lambda ch, repo: 99.0)  # over cap: park
    assert commit_hook.review_commit(d, sha, cfg) == {"status": "parked-over-cap"}
    [qfn] = os.listdir(tmp_path / "queue")
    job = json.load(open(tmp_path / "queue" / qfn, encoding="utf-8"))
    persisted = open(job["source"]["artifact_path"], encoding="utf-8").read()
    assert "[REVIEW PACKET TRUNCATED" in job["artifact"]
    assert job["artifact"] == persisted  # queued == persisted, byte-for-byte
    clean = {"bug_found": False, "location": None, "defect_type": None,
             "defect_subject": None, "mechanism": None, "confidence": "high"}
    packets = []

    def seat_ok(seat, packet, task_id, config, repo=None):
        packets.append(packet)
        return {"seat": seat, "model": "fake-" + seat, "parsed": dict(clean),
                "in_tokens": 1, "out_tokens": 1, "cost_est_usd": 0.0}

    monkeypatch.setattr(seats, "run_seat", seat_ok)
    monkeypatch.setattr(seats, "todays_spend", lambda ch, repo: 0.0)  # spend reset
    stop_hook.drain_queue(cfg)
    assert packets
    for p in packets:
        assert persisted in p  # the packet's change section byte-equals the artifact
    rows = [json.loads(ln) for ln in open(tmp_path / "cr.jsonl", encoding="utf-8")]
    assert [r["outcome"] for r in rows] == ["parked-over-cap", "audited"]


def test_drain_skips_patch_claimed_by_live_reviewer(tmp_path, monkeypatch):
    # QA round 4 blocker: drain_queue ran a parked commit job with NO (repo_root, patch_id)
    # claim, so it could review the same patch concurrently with the push sweep (double
    # spend). The drain must reacquire the claim first — held ⇒ skip AND leave the job
    # queued for a later drain, never lose it.
    seen = []
    monkeypatch.setattr(review_core, "review",
                        lambda task, artifact, config, source=None:
                        seen.append(task["task_id"]) or {"status": "audited", "n_flagged": 0})
    monkeypatch.setattr(stop_hook, "QUEUE", str(tmp_path / "queue"))
    monkeypatch.setattr(stop_hook, "TASKS", str(tmp_path / "tasks.jsonl"))
    monkeypatch.setattr(commit_hook, "COMMIT_REVIEWS", str(tmp_path / "cr.jsonl"))
    monkeypatch.setattr(commit_hook, "CLAIMS", str(tmp_path / "claims"), raising=False)
    monkeypatch.setattr(seats, "todays_spend", lambda ch, repo: 0.0)
    os.makedirs(tmp_path / "queue")
    root = common.repo_root(str(tmp_path))
    claim = commit_hook._claim_path(root, "p_held")
    os.makedirs(os.path.dirname(claim), exist_ok=True)
    with open(claim, "w", encoding="utf-8") as f:  # a live concurrent reviewer holds it
        json.dump({"pid": os.getpid(), "start_ts": "2026-08-29 10:00:00"}, f)
    job = {"task": {"task_id": "t_held", "cwd": str(tmp_path), "task_type": "logic"},
           "artifact": "diff --git a/a.py b/a.py\n+x",
           "source": {"trigger": "commit", "commit": "c" * 40, "patch_id": "p_held",
                      "artifact_path": "artifacts/t_held.diff"}}
    with open(tmp_path / "queue" / "j.json", "w", encoding="utf-8") as f:
        json.dump(job, f)
    stop_hook.drain_queue({"daily_cap_usd": 3.0, "repos": {}})
    assert seen == []                                        # no concurrent review
    assert os.path.isfile(tmp_path / "queue" / "j.json")     # still queued, not lost
    assert not os.path.exists(tmp_path / "cr.jsonl")         # and no coverage row
    assert os.path.exists(claim)                             # the holder's claim untouched


def test_legacy_format_claim_with_live_pid_is_honored(tmp_path, monkeypatch):
    # QA round 5 blocker: a pre-upgrade claim file ("<pid> <timestamp>", space-separated
    # leading pid — not JSON) parsed as "no readable pid" and fell into the mtime-only
    # stale rule, so a LIVE long-running reviewer's claim was broken and double-spent.
    # The legacy format must be parsed before falling back to mtime-only.
    calls = []
    _isolate(tmp_path, monkeypatch, calls)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n")
    pid = commit_hook.patch_id(d, sha)
    claim = commit_hook._claim_path(common.repo_root(d), pid)
    os.makedirs(os.path.dirname(claim), exist_ok=True)
    with open(claim, "w", encoding="utf-8") as f:
        f.write(f"{os.getpid()} 2026-08-29 10:00:00")  # pre-upgrade format, live holder
    old = time.time() - commit_hook.CLAIM_STALE_S - 60
    os.utime(claim, (old, old))                            # older than the window…
    assert commit_hook.review_commit(d, sha, CFG) is None  # …but live: honored
    assert calls == [] and os.path.exists(claim)


def _stale_corpse(claim, pid, age=60):
    """A verified-stale claim file: dead recorded pid, mtime past CLAIM_STALE_S."""
    os.makedirs(os.path.dirname(claim), exist_ok=True)
    with open(claim, "w", encoding="utf-8") as f:
        json.dump({"pid": pid, "start_ts": "2026-08-29 10:00:00"}, f)
    old = time.time() - commit_hook.CLAIM_STALE_S - age
    os.utime(claim, (old, old))


def test_outdated_stale_verdict_cannot_capture_a_completed_takeover(tmp_path, monkeypatch):
    # QA round 6 blocker (replaces test_aba_losing_contender_backs_off_and_does_not_review,
    # which pinned the rename/quarantine choreography): contender B judges the claim
    # stale, then A completes a full takeover — verify-stale, unlink, O_EXCL create,
    # under the adjudication mutex — before B acts. B's outdated verdict buys it
    # nothing: acting means re-verifying under the mutex, where A's claim is fresh and
    # live, so B backs off. A's claim survives byte-intact; nothing is renamed,
    # quarantined, or restored on the way out.
    calls = []
    _isolate(tmp_path, monkeypatch, calls)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n")
    pid = commit_hook.patch_id(d, sha)
    root = common.repo_root(d)
    claim = commit_hook._claim_path(root, pid)
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()  # reaped: a genuinely dead holder
    _stale_corpse(claim, proc.pid)
    assert commit_hook._claim_is_stale(claim)      # B's verdict — outdated in a moment
    tok_a = commit_hook._claim(root, pid)          # A's takeover completes first
    assert tok_a is not None
    assert not os.path.exists(commit_hook._mutex_path(root, pid))  # mutex: transition-scoped
    assert commit_hook.review_commit(d, sha, CFG) is None  # B re-verifies and backs off
    assert calls == []                                     # no review, no double spend
    holder = json.loads(open(claim, encoding="utf-8").read())
    assert holder == {"pid": tok_a["pid"], "start_ts": tok_a["start_ts"]}  # A's, intact
    assert [f for f in os.listdir(os.path.dirname(claim))
            if ".stale." in f or f.endswith(".adjud")] == []
    commit_hook._release_claim(tok_a, root, pid)
    assert not os.path.exists(claim)


def test_claim_contested_while_adjudication_in_flight(tmp_path, monkeypatch):
    # QA round 6: EVERY claim transition serializes on the per-(repo_root, patch_id)
    # adjudication mutex. While another contender's adjudication is in flight (a live
    # mutex file), a would-be taker must back off — even from a claim it judged stale.
    # No review runs; the corpse and the mutex are the in-flight adjudicator's to
    # settle, not ours to race.
    calls = []
    _isolate(tmp_path, monkeypatch, calls)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n")
    pid = commit_hook.patch_id(d, sha)
    root = common.repo_root(d)
    claim = commit_hook._claim_path(root, pid)
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    _stale_corpse(claim, proc.pid)                 # a verified-stale corpse…
    mutex = commit_hook._mutex_path(root, pid)
    with open(mutex, "w", encoding="utf-8") as f:  # …under live adjudication elsewhere
        json.dump({"pid": os.getpid(), "start_ts": "2026-08-30 10:00:00"}, f)
    assert commit_hook.review_commit(d, sha, CFG) is None  # contested: skip
    assert calls == []
    assert os.path.exists(claim) and os.path.exists(mutex)  # nothing of theirs touched


def test_fresh_create_contested_while_adjudication_in_flight(tmp_path, monkeypatch):
    # The canonical claim is ABSENT but an adjudication is in flight: contender C must
    # not O_EXCL a claim into the window someone else is deciding in — the fresh-create
    # transition serializes on the mutex like every other one. Contested: no claim, no
    # review (a queued job would stay queued).
    calls = []
    _isolate(tmp_path, monkeypatch, calls)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n")
    pid = commit_hook.patch_id(d, sha)
    root = common.repo_root(d)
    claim = commit_hook._claim_path(root, pid)
    os.makedirs(os.path.dirname(claim), exist_ok=True)
    mutex = commit_hook._mutex_path(root, pid)
    with open(mutex, "w", encoding="utf-8") as f:  # a live adjudicator holds the mutex
        json.dump({"pid": os.getpid(), "start_ts": "2026-08-30 10:00:00"}, f)
    assert commit_hook.review_commit(d, sha, CFG) is None  # contested: skip
    assert calls == []
    assert not os.path.exists(claim)               # C created nothing
    assert os.path.exists(mutex)                   # the adjudicator's mutex untouched


def test_dead_pid_adjudication_mutex_is_broken(tmp_path, monkeypatch):
    # A crashed adjudicator's mutex (recorded pid provably dead) must not wedge the
    # patch: the next contender breaks it — pid-death is the ONLY break rule
    # (adjudication is fast; no mtime-only break) — adjudicates normally, and the
    # transition cleans up after itself.
    calls = []
    _isolate(tmp_path, monkeypatch, calls)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n")
    pid = commit_hook.patch_id(d, sha)
    root = common.repo_root(d)
    claim = commit_hook._claim_path(root, pid)
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    _stale_corpse(claim, proc.pid)                 # a stale corpse to take over
    mutex = commit_hook._mutex_path(root, pid)
    with open(mutex, "w", encoding="utf-8") as f:  # left by a CRASHED adjudicator
        json.dump({"pid": proc.pid, "start_ts": "2026-08-30 10:00:00"}, f)
    out = commit_hook.review_commit(d, sha, CFG)
    assert out is not None and len(calls) == 1     # mutex broken, takeover ran, review ran
    assert not os.path.exists(claim)               # released afterwards
    assert not os.path.exists(mutex)               # and no mutex corpse left behind


def test_release_verifies_pid_and_start_ts_pair(tmp_path, monkeypatch):
    # Ownership token is the (pid, start_ts) PAIR: a same-pid claim with a different
    # start_ts (a recycled pid, or a later claim minted by this same process) is NOT
    # ours — release must leave it alone. pid-only verification unlinks it.
    monkeypatch.setattr(commit_hook, "CLAIMS", str(tmp_path / "claims"), raising=False)
    tok = commit_hook._claim("/repo", "p1")
    assert tok is not None
    path = commit_hook._claim_path("/repo", "p1")
    with open(path, "w", encoding="utf-8") as f:  # same pid, different start_ts
        json.dump({"pid": os.getpid(), "start_ts": "1999-01-01 00:00:00"}, f)
    commit_hook._release_claim(tok, "/repo", "p1")
    assert os.path.exists(path)  # not ours by the pair: survives our release


def test_takeover_leaves_only_the_claim_file(tmp_path, monkeypatch):
    # (Was test_takeover_cleans_own_quarantine_file, which pinned the .stale.* name.
    # The rename choreography is gone — QA round 6 — so the mutex equivalent holds:
    # after a stale takeover the claims dir holds ONLY the winner's claim file; the
    # short-lived .adjud mutex never outlives the transition, and release leaves the
    # dir empty.)
    monkeypatch.setattr(commit_hook, "CLAIMS", str(tmp_path / "claims"), raising=False)
    path = commit_hook._claim_path("/repo", "p1")
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    _stale_corpse(path, proc.pid)
    tok = commit_hook._claim("/repo", "p1")  # breaks the stale claim under the mutex
    assert tok is not None
    assert os.listdir(tmp_path / "claims") == [os.path.basename(path)]
    commit_hook._release_claim(tok, "/repo", "p1")
    assert os.listdir(tmp_path / "claims") == []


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
