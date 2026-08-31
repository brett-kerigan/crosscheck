"""Fail-closed pre-push gate: stdin line parsing (update, new branch, deletion),
synchronous straggler sweep before deciding, one open set per repo, cap-block cause,
recorded single-use override, attestation rows, internal error => exit 1.
review_commit is mocked or patch-id-skipped — no seats, no spend."""
import io
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import types

import commit_hook  # noqa: E402
import common  # noqa: E402
import install_gate  # noqa: E402
import push_gate  # noqa: E402
import resolve  # noqa: E402
import review_core  # noqa: E402
import routing  # noqa: E402
import stream  # noqa: E402
from test_commit_collect import CFG, _commit, _git, _repo  # noqa: E402

Z40 = "0" * 40


def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(resolve, "FINDINGS", str(tmp_path / "findings.jsonl"))
    monkeypatch.setattr(resolve, "OVERRIDES", str(tmp_path / "overrides.jsonl"))
    monkeypatch.setattr(commit_hook, "COMMIT_REVIEWS", str(tmp_path / "commit_reviews.jsonl"))
    monkeypatch.setattr(commit_hook, "ARTIFACTS", str(tmp_path / "artifacts"))
    monkeypatch.setattr(commit_hook, "CLAIMS", str(tmp_path / "claims"), raising=False)
    monkeypatch.setattr(push_gate, "ATTESTATIONS", str(tmp_path / "push_attestations.jsonl"))


def _journal(d, sha, outcome="audited"):
    row = {"patch_id": commit_hook.patch_id(d, sha), "sha": sha, "task_id": "t_j",
           "repo_root": common.repo_root(d), "ts": "2026-08-29 10:00:00", "outcome": outcome}
    with open(commit_hook.COMMIT_REVIEWS, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _seed_finding(repo_root, fid="f_1", status="open"):
    row = {"finding_id": fid, "status": status, "repo_root": repo_root,
           "location": "a.py :: line 3", "mechanism": "off-by-one loop bound"}
    with open(resolve.FINDINGS, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _line(sha, remote_sha=Z40, ref="refs/heads/main"):
    return f"{ref} {sha} {ref} {remote_sha}"


# --- (a) open finding blocks with the id and all three next actions ----------------------

def test_open_finding_blocks_with_id_and_all_three_commands(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n", "root")
    _journal(d, sha)
    root = common.repo_root(d)
    _seed_finding(root)
    code, msg = push_gate.decide([_line(sha)], d, CFG)
    assert code == 1
    assert "push blocked" in msg and "f_1" in msg
    assert "findings.html" in msg                    # next action 1: read the page
    assert "resolve.py <finding_id>" in msg          # next action 2: resolve / wontfix
    assert f"resolve.py override {root}" in msg      # next action 3: recorded override


# --- (b) clean reviewed range passes and attests -----------------------------------------

def test_clean_reviewed_range_passes_and_attests(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n", "root")
    _journal(d, sha)
    root = common.repo_root(d)
    _seed_finding(root, fid="f_done", status="resolved")  # non-open never blocks
    _seed_finding("/somewhere/else", fid="f_other")       # another repo's open never blocks
    code, msg = push_gate.decide([_line(sha)], d, CFG)
    assert code == 0 and "push allowed" in msg
    att = json.loads(open(push_gate.ATTESTATIONS, encoding="utf-8").read().splitlines()[0])
    assert att["repo_root"] == root and att["n_commits"] == 1
    assert att["override_id"] is None and att["ts"]


# --- (c) unreviewed commits are swept synchronously, before deciding ---------------------

def test_unreviewed_commits_swept_synchronously_before_deciding(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    d = _repo(tmp_path)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    s2 = _commit(d, "b.py", "y = 2\n", "two")
    _journal(d, s1)  # s1 already reviewed; s2 is the straggler
    swept = []

    def fake_review_commit(cwd, sha, config, reviewed=None):
        swept.append(sha)
        if commit_hook.patch_id(cwd, sha) in (reviewed or set()):
            return None
        _seed_finding(common.repo_root(cwd), fid="f_swept")  # the sweep finds a bug
        return {"status": "audited", "n_flagged": 1}

    monkeypatch.setattr(commit_hook, "review_commit", fake_review_commit)
    code, msg = push_gate.decide([_line(s2)], d, CFG)
    assert s2 in swept                     # straggler reviewed now, synchronously
    assert code == 1 and "f_swept" in msg  # and its finding decides THIS push


# --- (d) line parsing: deletions skipped; new-branch and update ranges -------------------

def test_deletion_lines_are_skipped(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n", "root")
    swept = []
    monkeypatch.setattr(commit_hook, "review_commit",
                        lambda cwd, s, config, reviewed=None: swept.append(s))
    code, _ = push_gate.decide([f"refs/heads/gone {Z40} refs/heads/gone {sha}"], d, CFG)
    assert code == 0 and swept == []
    att = json.loads(open(push_gate.ATTESTATIONS, encoding="utf-8").read().splitlines()[0])
    assert att["n_commits"] == 0


def test_new_branch_and_update_ranges(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    d = _repo(tmp_path)
    s1 = _commit(d, "a.py", "x = 1\n", "pushed")
    remote = str(tmp_path / "origin.git")
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True, capture_output=True)
    _git(d, "remote", "add", "origin", remote)
    _git(d, "push", "-q", "origin", "main")
    _git(d, "checkout", "-qb", "feature")
    s2 = _commit(d, "b.py", "y = 2\n", "feat")
    swept = []

    # The fake completes each review (a covered outcome): since the uncovered-blocks fix,
    # a fake returning None without journal coverage would itself block the push.
    def fake_review_commit(cwd, s, config, reviewed=None):
        swept.append(s)
        return {"status": "audited", "n_flagged": 0}

    monkeypatch.setattr(commit_hook, "review_commit", fake_review_commit)
    # new branch: remote sha all zeros -> rev-list local --not --remotes
    code, _ = push_gate.decide([f"refs/heads/feature {s2} refs/heads/feature {Z40}"], d, CFG)
    assert code == 0 and swept == [s2]  # the already-pushed base commit is not in range
    swept.clear()
    # update: real remote sha -> rev-list remote..local
    code, _ = push_gate.decide([f"refs/heads/main {s2} refs/heads/main {s1}"], d, CFG)
    assert code == 0 and swept == [s2]


# --- (e) override: consumed exactly once, recorded in the attestation --------------------

def test_override_consumed_exactly_once(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n", "root")
    _journal(d, sha)
    root = common.repo_root(d)
    _seed_finding(root)
    ov = resolve.add_override(root, "hotfix outage push")
    code, msg = push_gate.decide([_line(sha)], d, CFG)
    assert code == 0 and ov["override_id"] in msg
    att = json.loads(open(push_gate.ATTESTATIONS, encoding="utf-8").read().splitlines()[-1])
    assert att["override_id"] == ov["override_id"]
    code2, msg2 = push_gate.decide([_line(sha)], d, CFG)  # single-use: already consumed
    assert code2 == 1 and "f_1" in msg2


# --- (f) internal error => exit 1, fail closed -------------------------------------------

def test_main_fail_closed_on_internal_error(monkeypatch, capsys):
    monkeypatch.setattr(routing, "load_config", lambda: {})

    def boom(lines, cwd, config):
        raise RuntimeError("registry corrupt")

    monkeypatch.setattr(push_gate, "decide", boom)
    monkeypatch.setattr(sys, "stdin",
                        io.StringIO(f"refs/heads/main {'a' * 40} refs/heads/main {Z40}\n"))
    with pytest.raises(SystemExit) as ei:
        push_gate.main()
    assert ei.value.code == 1
    assert "gate error (fail closed)" in capsys.readouterr().err


# --- (f2) git failure enumerating the range fails CLOSED, never open ---------------------

def test_rev_list_failure_fails_closed_with_no_attestation(tmp_path, monkeypatch, capsys):
    # QA round 4 blocker: common.git swallows a rev-list death (rc 128, a timeout) into ""
    # — an EMPTY range — and decide() would attest a push whose commits it never
    # enumerated. The range call must be rc-aware; any failure takes the fail-closed path.
    _isolate(tmp_path, monkeypatch)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n", "root")
    _journal(d, sha)
    monkeypatch.setattr(routing, "load_config", lambda: CFG)
    monkeypatch.setattr(common, "git_rc", lambda cwd, *a, **k: (128, ""), raising=False)
    monkeypatch.setattr(sys, "stdin", io.StringIO(_line(sha) + "\n"))
    with pytest.raises(SystemExit) as ei:
        push_gate.main()
    assert ei.value.code == 1
    err = capsys.readouterr().err
    assert "gate error (fail closed)" in err
    assert "could not enumerate outgoing commits" in err
    assert not os.path.exists(push_gate.ATTESTATIONS)  # a blocked push never attests


# --- (g) a sweep parked over cap blocks with the cap cause named -------------------------
# (Reworked with success-only coverage: a parked journal row no longer marks the sha
# covered, so the sweep RETRIES it — the block signal is the sweep's own outcome, not a
# journal scan. The cause, message, and override-lifts-it semantics are unchanged.)

def test_sweep_parked_over_cap_blocks_until_override(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n", "root")
    _journal(d, sha, outcome="parked-over-cap")  # a past run parked it: NOT covered
    root = common.repo_root(d)
    monkeypatch.setattr(commit_hook, "review_commit",  # the retry parks again (still over cap)
                        lambda cwd, s, config, reviewed=None: {"status": "parked-over-cap"})
    code, msg = push_gate.decide([_line(sha)], d, CFG)
    assert code == 1 and "cap" in msg and f"override {root}" in msg
    # the block message's own remedy must work: a recorded override lifts THIS block too
    ov = resolve.add_override(root, "outage — pushing with the review parked")
    code2, msg2 = push_gate.decide([_line(sha)], d, CFG)
    assert code2 == 0 and ov["override_id"] in msg2


# --- (h) the gate never silently passes: every outgoing sha must be covered --------------

def test_shadow_repo_blocks_naming_shadow_instead_of_attesting(tmp_path, monkeypatch):
    # QA round 3 blocker: gate installed while the repo was live, repo later flipped to
    # shadow. The sweep's review returns {"status": "shadow"} (seats never run) and the
    # journal row is not a covered outcome — decide() must BLOCK naming shadow as the
    # cause, never attest an unreviewed push.
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(stream, "emit", lambda *a, **k: None)  # hermetic: no stream writes
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n", "root")
    shadow_cfg = {**CFG, "shadow": True, "repos": {}}
    code, msg = push_gate.decide([_line(sha)], d, shadow_cfg)
    assert code == 1 and "shadow" in msg
    assert not os.path.exists(push_gate.ATTESTATIONS)  # no attestation for a blocked push


def test_review_error_outcome_blocks_naming_reviewer_error(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n", "root")
    monkeypatch.setattr(commit_hook, "review_commit",
                        lambda cwd, s, config, reviewed=None: {"status": "review_error"})
    code, msg = push_gate.decide([_line(sha)], d, CFG)
    assert code == 1 and "reviewer error" in msg
    assert not os.path.exists(push_gate.ATTESTATIONS)


def test_any_uncovered_outcome_blocks_with_named_cause(tmp_path, monkeypatch):
    # Uncovered is uncovered: even an outcome the cause table has never heard of blocks.
    for outcome, needle in [("no-audit-planned", "no review"),
                            ("weird-future-status", "no completed review")]:
        _isolate(tmp_path, monkeypatch)
        d = _repo(tmp_path / outcome); sha = _commit(d, "a.py", "x = 1\n", "root")
        monkeypatch.setattr(commit_hook, "review_commit",
                            lambda cwd, s, config, reviewed=None, o=outcome: {"status": o})
        code, msg = push_gate.decide([_line(sha)], d, CFG)
        assert code == 1 and needle in msg, (outcome, msg)


def test_override_lifts_an_uncovered_block_too(tmp_path, monkeypatch):
    # The override is THE bypass: it must lift the uncovered-commit block the same way it
    # lifts the open-findings and cap blocks (its own block message names it as the remedy).
    _isolate(tmp_path, monkeypatch)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n", "root")
    root = common.repo_root(d)
    monkeypatch.setattr(commit_hook, "review_commit",
                        lambda cwd, s, config, reviewed=None: {"status": "review_error"})
    ov = resolve.add_override(root, "reviewer outage — pushing anyway")
    code, msg = push_gate.decide([_line(sha)], d, CFG)
    assert code == 0 and ov["override_id"] in msg


def test_previously_parked_sha_is_retried_and_success_unblocks(tmp_path, monkeypatch):
    # Parked rows are not covered, so the sweep naturally retries them — and a successful
    # retry lifts the cap block with no human action (the starved-forever failure mode).
    _isolate(tmp_path, monkeypatch)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n", "root")
    _journal(d, sha, outcome="parked-over-cap")
    retried = []

    def review_ok(cwd, s, config, reviewed=None):
        if commit_hook.patch_id(cwd, s) in (reviewed or set()):
            return None
        retried.append(s)
        return {"status": "audited", "n_flagged": 0}

    monkeypatch.setattr(commit_hook, "review_commit", review_ok)
    code, msg = push_gate.decide([_line(sha)], d, CFG)
    assert retried == [sha]  # the parked sha was genuinely re-reviewed by the sweep
    assert code == 0 and "push allowed" in msg


# --- (i) attestation records the pushed head; gap detection catches --no-verify ----------

def test_attestation_gap_detection(tmp_path, monkeypatch):
    # Spec §3: attestations carry {remote, local_sha, ...}, and for a gated repo a
    # remote-tracking head made of commits no attested push recorded means a push
    # bypassed the gate (--no-verify, foreign clone) — GATE-GAP, health latch, session
    # warning (the GATE-TAMPER pattern). A normal attested push stays silent, and a
    # later attested push that carries the head clears the latch.
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(install_gate, "GATE_INSTALLS", str(tmp_path / "gate_installs.json"))
    monkeypatch.setattr(commit_hook, "HEALTH", str(tmp_path / "health.json"))
    events = []
    monkeypatch.setattr(stream, "emit", lambda kind, line, **f: events.append(kind))
    d = _repo(tmp_path); s1 = _commit(d, "a.py", "x = 1\n", "one")
    root = common.repo_root(d)
    remote = str(tmp_path / "origin.git")
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True, capture_output=True)
    _git(d, "remote", "add", "origin", remote)
    _git(d, "push", "-q", "origin", "main")  # no pre-push hook installed here: safe
    with open(tmp_path / "gate_installs.json", "w", encoding="utf-8") as f:
        json.dump({root: {"shim_sha256": "n/a for this test", "ts": "t"}}, f)  # gated repo
    _journal(d, s1)
    code, _msg = push_gate.decide([f"refs/heads/main {s1} refs/heads/main {Z40}"], d, CFG,
                                  remote="origin")
    assert code == 0
    att = json.loads(open(push_gate.ATTESTATIONS, encoding="utf-8").read().splitlines()[-1])
    assert att["remote"] == "origin" and att["local_sha"] == s1  # the spec's fields
    assert commit_hook.check_attestation_gap(d) is True  # attested push: silent
    assert "GATE-GAP" not in events
    s2 = _commit(d, "b.py", "y = 2\n", "sneak")
    _git(d, "push", "-q", "--no-verify", "origin", "main")  # the bypass under detection
    assert commit_hook.check_attestation_gap(d) is False
    assert "GATE-GAP" in events
    health = json.load(open(tmp_path / "health.json", encoding="utf-8"))
    assert root in health["gate_gap"]
    _journal(d, s2)  # a later attested push carrying the head is the remedy
    code, _msg = push_gate.decide([f"refs/heads/main {s2} refs/heads/main {s1}"], d, CFG,
                                  remote="origin")
    assert code == 0
    assert commit_hook.check_attestation_gap(d) is True
    health = json.load(open(tmp_path / "health.json", encoding="utf-8"))
    assert root not in health.get("gate_gap", {})


def test_gap_check_skips_ungated_repo_and_empty_baseline(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(install_gate, "GATE_INSTALLS", str(tmp_path / "gate_installs.json"))
    monkeypatch.setattr(commit_hook, "HEALTH", str(tmp_path / "health.json"))
    events = []
    monkeypatch.setattr(stream, "emit", lambda kind, line, **f: events.append(kind))
    d = _repo(tmp_path); _commit(d, "a.py", "x = 1\n", "one")
    remote = str(tmp_path / "origin.git")
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True, capture_output=True)
    _git(d, "remote", "add", "origin", remote)
    _git(d, "push", "-q", "origin", "main")
    assert commit_hook.check_attestation_gap(d) is True  # not gated: nothing promised
    with open(tmp_path / "gate_installs.json", "w", encoding="utf-8") as f:
        json.dump({common.repo_root(d): {"shim_sha256": "x", "ts": "t"}}, f)
    assert commit_hook.check_attestation_gap(d) is True  # gated, but nothing attested yet
    assert events == []


def _gated_remote(tmp_path, monkeypatch):
    """Shared gap-test scaffolding: tmp repo + bare origin, registered as gated, HEALTH
    and stream isolated. Returns (repo_dir, repo_root, events)."""
    monkeypatch.setattr(install_gate, "GATE_INSTALLS", str(tmp_path / "gate_installs.json"))
    monkeypatch.setattr(commit_hook, "HEALTH", str(tmp_path / "health.json"))
    events = []
    monkeypatch.setattr(stream, "emit", lambda kind, line, **f: events.append((kind, line)))
    d = _repo(tmp_path)
    root = common.repo_root(d)
    remote = str(tmp_path / "origin.git")
    subprocess.run(["git", "init", "-q", "--bare", remote], check=True, capture_output=True)
    _git(d, "remote", "add", "origin", remote)
    with open(tmp_path / "gate_installs.json", "w", encoding="utf-8") as f:
        json.dump({root: {"shim_sha256": "n/a for this test", "ts": "t"}}, f)
    return d, root, events


def test_no_verify_push_hidden_under_another_refs_attested_head_is_caught(tmp_path, monkeypatch):
    # QA round 4 blocker: detection compared each remote head against the UNION of all
    # attested heads, so a --no-verify push to ref B whose commits happened to sit under
    # ref A's attested history was invisible. Comparison is per (remote, ref) now: a push
    # to B counts only against heads attested FOR B.
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    _journal(d, s1)
    code, _ = push_gate.decide([f"refs/heads/main {s1} refs/heads/main {Z40}"], d, CFG,
                               remote="origin")
    assert code == 0
    _git(d, "push", "-q", "origin", "main")
    _git(d, "branch", "feature")  # feature gets its own gated push + attestation at s1
    code, _ = push_gate.decide([f"refs/heads/feature {s1} refs/heads/feature {Z40}"], d,
                               CFG, remote="origin")
    assert code == 0
    _git(d, "push", "-q", "origin", "feature")
    s2 = _commit(d, "b.py", "y = 2\n", "two")
    _journal(d, s2)
    code, _ = push_gate.decide([f"refs/heads/main {s2} refs/heads/main {s1}"], d, CFG,
                               remote="origin")
    assert code == 0
    _git(d, "push", "-q", "origin", "main")
    assert commit_hook.check_attestation_gap(d) is True  # every ref at an attested head
    assert "GATE-GAP" not in [k for k, _l in events]
    # The bypass: feature is force-fed s2 with --no-verify. s2 IS attested — but for
    # refs/heads/main. The old union check stayed silent here; per-ref must catch it.
    _git(d, "push", "-q", "--no-verify", "origin", "main:feature")
    assert commit_hook.check_attestation_gap(d) is False
    assert "GATE-GAP" in [k for k, _l in events]
    health = json.load(open(tmp_path / "health.json", encoding="utf-8"))
    assert root in health["gate_gap"]


def test_gap_check_git_failure_is_inconclusive_never_latches_or_clears(tmp_path, monkeypatch):
    # A detector must not turn its own failure into a verdict: any git failure during the
    # check makes it INCONCLUSIVE — warn, return None, keep every latch exactly as it was
    # (an existing latch is not cleared; no new latch is set).
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    _journal(d, s1)
    code, _ = push_gate.decide([f"refs/heads/main {s1} refs/heads/main {Z40}"], d, CFG,
                               remote="origin")
    assert code == 0
    _git(d, "push", "-q", "origin", "main")
    with open(tmp_path / "health.json", "w", encoding="utf-8") as f:
        json.dump({"gate_gap": {root: "2026-08-29 10:00:00"}}, f)  # a real past gap latch
    monkeypatch.setattr(common, "git_rc", lambda cwd, *a, **k: (128, ""))
    assert commit_hook.check_attestation_gap(d) is None  # neither clean nor gap
    assert any("inconclusive" in line for _k, line in events)
    assert "GATE-GAP" not in [k for k, _l in events]
    health = json.load(open(tmp_path / "health.json", encoding="utf-8"))
    assert health["gate_gap"] == {root: "2026-08-29 10:00:00"}  # latch NOT cleared
    with open(tmp_path / "health.json", "w", encoding="utf-8") as f:
        json.dump({}, f)  # and from a clean slate…
    assert commit_hook.check_attestation_gap(d) is None
    health = json.load(open(tmp_path / "health.json", encoding="utf-8"))
    assert health.get("gate_gap", {}) == {}  # …no new latch either


def test_interloper_push_detected_at_next_gated_push(tmp_path, monkeypatch):
    # Gate-time interloper detection (QA round 4): a --no-verify push moved the remote
    # head to a sha no attested push to that ref recorded. The NEXT gated push sees that
    # head on its pre-push line, latches GATE-GAP immediately — the interloping commits
    # were pushed around the gate — and still gates the current push normally.
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    _journal(d, s1)
    code, _ = push_gate.decide([f"refs/heads/main {s1} refs/heads/main {Z40}"], d, CFG,
                               remote="origin")
    assert code == 0
    _git(d, "push", "-q", "origin", "main")
    s2 = _commit(d, "b.py", "y = 2\n", "sneak")     # pushed around the gate
    _git(d, "push", "-q", "--no-verify", "origin", "main")
    s3 = _commit(d, "c.py", "z = 3\n", "three")
    _journal(d, s2); _journal(d, s3)
    events.clear()
    code, msg = push_gate.decide([f"refs/heads/main {s3} refs/heads/main {s2}"], d, CFG,
                                 remote="origin")
    assert code == 0 and "push allowed" in msg      # the current push gates normally
    assert "GATE-GAP" in [k for k, _l in events]    # and the interloper latched
    health = json.load(open(tmp_path / "health.json", encoding="utf-8"))
    assert root in health["gate_gap"]


def test_gap_check_ignores_refs_with_no_attestation_history(tmp_path, monkeypatch):
    # Zero-attestation refs stay silent: a ref never gated-pushed promised nothing, so a
    # --no-verify push creating it raises no gap (and no false alarm on fresh installs).
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    _journal(d, s1)
    code, _ = push_gate.decide([f"refs/heads/main {s1} refs/heads/main {Z40}"], d, CFG,
                               remote="origin")
    assert code == 0
    _git(d, "push", "-q", "origin", "main")
    _git(d, "push", "-q", "--no-verify", "origin", "main:wild")  # never-attested ref
    assert commit_hook.check_attestation_gap(d) is True
    assert "GATE-GAP" not in [k for k, _l in events]


def _legacy_row(root, sha, remote="origin"):
    """A pre-ref_heads attestation row, as the pre-upgrade gate wrote them."""
    with open(push_gate.ATTESTATIONS, "a", encoding="utf-8") as f:
        f.write(json.dumps({"repo_root": root, "remote": remote, "local_sha": sha,
                            "local_shas": [sha], "n_commits": 1, "override_id": None,
                            "ts": "2026-08-01 10:00:00"}, ensure_ascii=False) + "\n")


def test_bypass_after_legacy_rows_before_ref_heads_latches(tmp_path, monkeypatch):
    # QA round 5 blocker: legacy rows (no ref_heads) were silently discarded, so a
    # bypass push in the migration window — after upgrade, before any ref-stamped row —
    # was invisible. The union of legacy local_shas is a WEAK baseline: a remote head
    # carrying commits reachable from none of them latches GATE-GAP.
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    _legacy_row(root, s1)
    _git(d, "push", "-q", "origin", "main")
    assert commit_hook.check_attestation_gap(d) is True  # head under the union: clean
    assert "GATE-GAP" not in [k for k, _l in events]
    s2 = _commit(d, "b.py", "y = 2\n", "sneak")
    _git(d, "push", "-q", "--no-verify", "origin", "main")  # bypass, still no ref_heads row
    assert commit_hook.check_attestation_gap(d) is False    # the weak union catches it
    assert "GATE-GAP" in [k for k, _l in events]
    health = json.load(open(tmp_path / "health.json", encoding="utf-8"))
    assert root in health["gate_gap"]


def test_legacy_only_history_fires_one_time_migrate_warning(tmp_path, monkeypatch):
    # First ref_heads-era evaluation of a legacy-only repo: one GATE-MIGRATE stream
    # warning, recorded in health.json so it fires exactly once across evaluations.
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    _legacy_row(root, s1)
    _git(d, "push", "-q", "origin", "main")
    assert commit_hook.check_attestation_gap(d) is True
    assert [k for k, _l in events].count("GATE-MIGRATE") == 1
    health = json.load(open(tmp_path / "health.json", encoding="utf-8"))
    assert root in health["gate_migrate"]  # the recorded fact that makes it one-time
    assert commit_hook.check_attestation_gap(d) is True
    assert [k for k, _l in events].count("GATE-MIGRATE") == 1  # not re-fired


def test_gate_time_interloper_on_weak_legacy_baseline_latches(tmp_path, monkeypatch):
    # QA round 6 blocker: during the migration window (legacy rows, no ref-stamped row
    # for the ref yet) a --no-verify push moved the remote head; the NEXT gated push
    # then wrote the FIRST ref-stamped baseline on top of it, absorbing the interloper
    # forever — decide()'s membership check only ran where ref_heads history existed.
    # decide() must check the pre-push remote head against the weak legacy union BY
    # ANCESTRY and latch GATE-GAP before attesting; the current push still gates
    # normally. The sequence: legacy row H1 → --no-verify push H2 → gated push H3.
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    s1 = _commit(d, "a.py", "x = 1\n", "one")       # H1: the legacy-attested head
    _legacy_row(root, s1)
    _git(d, "push", "-q", "origin", "main")
    s2 = _commit(d, "b.py", "y = 2\n", "sneak")     # H2: pushed around the gate
    _git(d, "push", "-q", "--no-verify", "origin", "main")
    s3 = _commit(d, "c.py", "z = 3\n", "three")     # H3: the next gated push
    _journal(d, s3)
    events.clear()
    code, msg = push_gate.decide([f"refs/heads/main {s3} refs/heads/main {s2}"], d, CFG,
                                 remote="origin")
    assert code == 0 and "push allowed" in msg      # the current push gates normally
    assert "GATE-GAP" in [k for k, _l in events]    # the interloper latched, not absorbed
    assert "GATE-MIGRATE" in [k for k, _l in events]  # weak-union evaluation announced
    health = json.load(open(tmp_path / "health.json", encoding="utf-8"))
    assert root in health["gate_gap"]


def test_gate_time_weak_baseline_covered_head_stays_silent(tmp_path, monkeypatch):
    # The counterpart: a remote head REACHABLE from the legacy union is exactly what
    # the migration window promises — no latch (the weak union can only under-detect,
    # never false-alarm on covered heads).
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    _legacy_row(root, s1)
    _git(d, "push", "-q", "origin", "main")         # remote head == the legacy head
    s2 = _commit(d, "b.py", "y = 2\n", "two")
    _journal(d, s2)
    events.clear()
    code, _ = push_gate.decide([f"refs/heads/main {s2} refs/heads/main {s1}"], d, CFG,
                               remote="origin")
    assert code == 0
    assert "GATE-GAP" not in [k for k, _l in events]


def test_inconclusive_weak_check_defers_first_ref_stamped_baseline(tmp_path, monkeypatch):
    # QA round 7 (recording reworked in round 8): migration window, and the weak
    # evaluation for the ref is INCONCLUSIVE (here: every legacy sha is
    # pruned/unknown to this clone). The round-7 behavior: warn, push still allowed
    # (it gates normally on its own commits), NO ref_heads row for the ref, latches
    # untouched. Round 8 changes only the RECORDING: the deferred pushed head lands
    # ref-stamped in deferred_ref_heads on the attestation row — never in the weak
    # legacy union, because an unverified push must not certify its own ancestry
    # (the round-8 blocker), and never as a supplemental legacy-format row.
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    _legacy_row(root, "f" * 40)          # a legacy promise this clone cannot verify
    _git(d, "push", "-q", "origin", "main")
    s2 = _commit(d, "b.py", "y = 2\n", "two")
    _journal(d, s2)
    code, msg = push_gate.decide([f"refs/heads/main {s2} refs/heads/main {s1}"], d, CFG,
                                 remote="origin")
    assert code == 0 and "push allowed" in msg           # the push itself proceeds
    assert any(k == "GAP-CHECK" and "inconclusive — baseline not established" in line
               for k, line in events)                    # warned, with the cause
    assert "GATE-GAP" not in [k for k, _l in events]     # latches untouched…
    health = json.load(open(tmp_path / "health.json", encoding="utf-8"))
    assert root not in health.get("gate_gap", {})        # …either way
    assert push_gate.attested_ref_heads(root) == {}      # no ref_heads row for the ref
    assert push_gate.deferred_ref_heads(root) == {
        ("origin", "refs/heads/main"): [s2]}             # recorded ref-stamped, deferred
    assert s2 not in push_gate.legacy_attested_shas(root)  # NEVER in the weak union
    rows = [json.loads(ln) for ln in open(push_gate.ATTESTATIONS, encoding="utf-8")]
    assert len(rows) == 2                                # legacy seed + ONE gate row:
    assert rows[-1]["deferred_ref_heads"] == {"refs/heads/main": s2}
    assert rows[-1]["ref_heads"] == {}                   # no supplemental row, no stamp


def test_mixed_push_defers_only_the_inconclusive_ref(tmp_path, monkeypatch):
    # The deferral is per-ref: in a multi-ref push where one ref's weak evaluation is
    # inconclusive, the other ref's ref-stamped attestation is unaffected and the
    # deferred ref gets no ref_heads entry — its pushed head lands in
    # deferred_ref_heads instead (round 8: never the weak union, never a
    # supplemental row). The next evaluation of the deferred ref is INCONCLUSIVE
    # with the enroll remedy — not a false GATE-GAP escape of this push's own gated
    # commits, and not a clean verdict either (unverified never self-certifies).
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    _legacy_row(root, "f" * 40)          # a legacy promise this clone cannot verify
    _journal(d, s1)
    code, _ = push_gate.decide([f"refs/heads/main {s1} refs/heads/main {Z40}"], d, CFG,
                               remote="origin")  # main gains a ref-stamped baseline
    assert code == 0
    _git(d, "push", "-q", "origin", "main")
    _git(d, "push", "-q", "origin", "main:feature")  # feature exists remotely, unstamped
    s2 = _commit(d, "b.py", "y = 2\n", "two")
    _journal(d, s2)
    events.clear()
    code, msg = push_gate.decide(
        [f"refs/heads/main {s2} refs/heads/main {s1}",
         f"refs/heads/main {s2} refs/heads/feature {s1}"], d, CFG, remote="origin")
    assert code == 0 and "push allowed" in msg
    assert any(k == "GAP-CHECK" and "refs/heads/feature" in line
               and "baseline not established" in line for k, line in events)
    attested = push_gate.attested_ref_heads(root)
    assert attested[("origin", "refs/heads/main")] == [s1, s2]  # main: unaffected
    assert ("origin", "refs/heads/feature") not in attested     # feature: deferred
    assert push_gate.deferred_ref_heads(root) == {
        ("origin", "refs/heads/feature"): [s2]}                 # ref-stamped record
    assert s2 not in push_gate.legacy_attested_shas(root)       # excluded from union
    _git(d, "push", "-q", "origin", "main:main", "main:feature")
    events.clear()
    assert commit_hook.check_attestation_gap(d) is None  # unverified: inconclusive…
    assert "GATE-GAP" not in [k for k, _l in events]     # …but never a false escape
    assert any(k == "GAP-CHECK" and "origin/feature" in line and "--enroll-ref" in line
               for k, line in events)                    # the remedy is named


def test_deferred_head_never_certifies_bypassed_history(tmp_path, monkeypatch):
    # QA round 8 blocker: legacy baseline unavailable → H2 pushed --no-verify → gated
    # H3 deferred → next push. The old recording put H3's pushed head into the WEAK
    # legacy union (a supplemental legacy-format row), so the next evaluation found
    # the remote head (H3) covered, went conclusive, and stamped a first ref_heads
    # baseline — the deferred push had certified its own unverified ancestry, and
    # the bypassed H2 was absorbed forever with no warning left standing. Now a
    # deferred head certifies NOTHING: the next push warns "unverified history —
    # enroll a baseline", writes no baseline, and latches nothing for the ref's own
    # pushed heads; the ref stays unverified until a human enrolls.
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    _legacy_row(root, "f" * 40)                     # legacy baseline unavailable here
    _git(d, "push", "-q", "origin", "main")
    s2 = _commit(d, "b.py", "y = 2\n", "sneak")     # H2: pushed around the gate
    _git(d, "push", "-q", "--no-verify", "origin", "main")
    s3 = _commit(d, "c.py", "z = 3\n", "three")     # H3: the gated push that defers
    _journal(d, s3)
    code, _ = push_gate.decide([f"refs/heads/main {s3} refs/heads/main {s2}"], d, CFG,
                               remote="origin")
    assert code == 0
    assert push_gate.deferred_ref_heads(root) == {
        ("origin", "refs/heads/main"): [s3]}         # H3 recorded deferred, ref-stamped
    _git(d, "push", "-q", "origin", "main")          # H3 lands, absorbing H2
    s4 = _commit(d, "d.py", "w = 4\n", "four")       # the NEXT push
    _journal(d, s4)
    events.clear()
    code, msg = push_gate.decide([f"refs/heads/main {s4} refs/heads/main {s3}"], d, CFG,
                                 remote="origin")
    assert code == 0 and "push allowed" in msg       # its own commits gate normally
    assert any(k == "GAP-CHECK" and "unverified history" in line
               and "--enroll-ref" in line for k, line in events)  # warned, remedy named
    assert "GATE-GAP" not in [k for k, _l in events]  # no false gap for its own pushes
    assert push_gate.attested_ref_heads(root) == {}   # STILL no baseline: H3's ancestry
    assert push_gate.legacy_attested_shas(root) == {"f" * 40}  # never treated as covered
    health = json.load(open(tmp_path / "health.json", encoding="utf-8"))
    assert root not in health.get("gate_gap", {})     # latches untouched
    _git(d, "push", "-q", "origin", "main")
    events.clear()
    assert commit_hook.check_attestation_gap(d) is None  # checker agrees: no verdict
    assert any(k == "GAP-CHECK" and "unverified history" in line
               and "--enroll-ref" in line for k, line in events)
    health = json.load(open(tmp_path / "health.json", encoding="utf-8"))
    assert root not in health.get("gate_gap", {})


def test_bypass_escaping_deferred_heads_still_latches_gate_gap(tmp_path, monkeypatch):
    # A deferred ref is not a free-for-all: a remote head ESCAPING the deferred+legacy
    # heads is a fresh bypass and latches GATE-GAP as usual — at the checker and at
    # the next gated push alike — while the ref itself STAYS deferred (a bypass must
    # not end the unverified window with a baseline built on unverified ground).
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    _legacy_row(root, "f" * 40)
    _git(d, "push", "-q", "origin", "main")
    s2 = _commit(d, "b.py", "y = 2\n", "two")        # the gated push that defers
    _journal(d, s2)
    code, _ = push_gate.decide([f"refs/heads/main {s2} refs/heads/main {s1}"], d, CFG,
                               remote="origin")
    assert code == 0
    _git(d, "push", "-q", "origin", "main")          # remote at the deferred head s2
    s3 = _commit(d, "c.py", "z = 3\n", "sneak")      # bypass ON TOP of the deferred head
    _git(d, "push", "-q", "--no-verify", "origin", "main")
    events.clear()
    assert commit_hook.check_attestation_gap(d) is False  # escapes deferred+legacy
    assert "GATE-GAP" in [k for k, _l in events]
    health = json.load(open(tmp_path / "health.json", encoding="utf-8"))
    assert root in health["gate_gap"]
    s4 = _commit(d, "d.py", "w = 4\n", "four")       # gate-time sees it too
    _journal(d, s4)
    events.clear()
    code, msg = push_gate.decide([f"refs/heads/main {s4} refs/heads/main {s3}"], d, CFG,
                                 remote="origin")
    assert code == 0 and "push allowed" in msg       # current push still gates normally
    assert "GATE-GAP" in [k for k, _l in events]     # the escape latched at the gate
    assert push_gate.attested_ref_heads(root) == {}  # and the ref STILL has no baseline


def test_enroll_ref_ends_deferred_window_and_evaluation_is_conclusive(tmp_path, monkeypatch):
    # QA round 8: explicit enrollment is the recorded human decision that ends a
    # ref's unverified window. It writes a ref-stamped baseline row (enrolled: true,
    # enrolled_by, ts) at the CURRENT remote-tracking head; deferred entries before
    # it are ignored, the every-session warning stops, and every subsequent
    # evaluation — checker and gate alike — is conclusive.
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    monkeypatch.setenv("USER", "qa8-human")
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    _legacy_row(root, "f" * 40)
    _git(d, "push", "-q", "origin", "main")
    s2 = _commit(d, "b.py", "y = 2\n", "two")
    _journal(d, s2)
    code, _ = push_gate.decide([f"refs/heads/main {s2} refs/heads/main {s1}"], d, CFG,
                               remote="origin")
    assert code == 0
    _git(d, "push", "-q", "origin", "main")          # remote-tracking head: s2
    events.clear()
    assert commit_hook.check_attestation_gap(d) is None    # before: warns, no verdict
    assert any("unverified history" in line for _k, line in events)
    row = install_gate.enroll_ref(d, "origin/main")
    assert row["enrolled"] is True and row["enrolled_by"] == "qa8-human" and row["ts"]
    last = json.loads(open(push_gate.ATTESTATIONS,
                           encoding="utf-8").read().splitlines()[-1])
    assert last["ref_heads"] == {"refs/heads/main": s2}    # the CURRENT remote head
    assert last["enrolled"] is True and last["enrolled_by"] == "qa8-human"
    assert push_gate.deferred_ref_heads(root) == {}        # window closed
    assert push_gate.attested_ref_heads(root) == {
        ("origin", "refs/heads/main"): [s2]}               # baseline established
    events.clear()
    assert commit_hook.check_attestation_gap(d) is True    # conclusive now
    assert not any("unverified history" in line for _k, line in events)
    s3 = _commit(d, "c.py", "z = 3\n", "three")
    _journal(d, s3)
    events.clear()
    code, msg = push_gate.decide([f"refs/heads/main {s3} refs/heads/main {s2}"], d, CFG,
                                 remote="origin")          # the next gated push
    assert code == 0 and "push allowed" in msg
    assert events == []                                    # no warning, no deferral
    assert push_gate.attested_ref_heads(root)[("origin", "refs/heads/main")] == [s2, s3]


def test_enroll_ref_refuses_unresolvable_remote_ref(tmp_path, monkeypatch):
    # Enrollment must record a real current head, never a guess: an unfetched or
    # mistyped remote-tracking ref refuses, and so does a git failure (rc-aware —
    # common.git's empty-on-death would otherwise enroll an empty head).
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    _commit(d, "a.py", "x = 1\n", "one")
    with pytest.raises(SystemExit) as ei:
        install_gate.enroll_ref(d, "origin/nope")    # no such remote-tracking ref
    assert "cannot resolve" in str(ei.value)
    assert not os.path.exists(push_gate.ATTESTATIONS)  # nothing enrolled
    with pytest.raises(SystemExit):                  # malformed spec refuses too
        install_gate.enroll_ref(d, "origin")
    _git(d, "push", "-q", "origin", "main")          # resolvable now — but a git
    monkeypatch.setattr(common, "git_rc", lambda cwd, *a, **k: (128, ""))
    with pytest.raises(SystemExit) as ei2:           # failure is rc-aware: refuse
        install_gate.enroll_ref(d, "origin/main")
    assert "cannot resolve" in str(ei2.value)
    assert not os.path.exists(push_gate.ATTESTATIONS)


def test_mixed_ref_stamped_and_legacy_state_still_fires_migrate_warning(tmp_path, monkeypatch):
    # QA round 6 should-fix: the migrate warning fired only when the repo had ZERO
    # ref-stamped rows anywhere. Mixed state — main ref-stamped, another ref still
    # evaluating on the weak legacy union — is the same migration window for that
    # other ref and must be announced the same way: per evaluation, health-guarded to
    # once per repo.
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    _legacy_row(root, s1)
    _journal(d, s1)
    code, _ = push_gate.decide([f"refs/heads/main {s1} refs/heads/main {Z40}"], d, CFG,
                               remote="origin")     # main gains a ref-stamped baseline
    assert code == 0
    _git(d, "push", "-q", "origin", "main")
    _git(d, "push", "-q", "--no-verify", "origin", "main:feature")  # legacy-only ref
    events.clear()
    assert commit_hook.check_attestation_gap(d) is True  # clean — feature on the union
    assert [k for k, _l in events].count("GATE-MIGRATE") == 1
    health = json.load(open(tmp_path / "health.json", encoding="utf-8"))
    assert root in health["gate_migrate"]           # established despite mixed state
    assert commit_hook.check_attestation_gap(d) is True
    assert [k for k, _l in events].count("GATE-MIGRATE") == 1  # health-guarded: once


def test_weak_legacy_baseline_never_clears_an_existing_latch(tmp_path, monkeypatch):
    # The weak union can only under-detect: a clean verdict built on it must NEVER
    # clear an existing GATE-GAP latch.
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    _legacy_row(root, s1)
    _git(d, "push", "-q", "origin", "main")
    with open(tmp_path / "health.json", "w", encoding="utf-8") as f:
        json.dump({"gate_gap": {root: "2026-08-29 10:00:00"}}, f)  # a real past latch
    assert commit_hook.check_attestation_gap(d) is True  # clean — on the weak union
    health = json.load(open(tmp_path / "health.json", encoding="utf-8"))
    assert health["gate_gap"] == {root: "2026-08-29 10:00:00"}  # latch survives


def test_fully_pruned_baseline_is_inconclusive_and_preserves_latch(tmp_path, monkeypatch):
    # QA round 5 blocker: when EVERY attested head for a ref is pruned/unknown to git,
    # the ref was silently skipped and a "clean" pass would CLEAR a real latch. A
    # vanished baseline is not a clean slate: the check is INCONCLUSIVE — a warning
    # names the ref, the latch survives, nothing is cleared.
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    _journal(d, s1)
    code, _ = push_gate.decide([f"refs/heads/main {s1} refs/heads/main {Z40}"], d, CFG,
                               remote="origin")
    assert code == 0
    _git(d, "push", "-q", "origin", "main")
    # Rewrite the attestation so main's ONLY attested head is unknown to git (pruned).
    rows = [json.loads(ln) for ln in open(push_gate.ATTESTATIONS, encoding="utf-8")]
    rows[-1]["ref_heads"] = {"refs/heads/main": "f" * 40}
    rows[-1]["local_sha"], rows[-1]["local_shas"] = "f" * 40, ["f" * 40]
    with open(push_gate.ATTESTATIONS, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    with open(tmp_path / "health.json", "w", encoding="utf-8") as f:
        json.dump({"gate_gap": {root: "2026-08-29 10:00:00"}}, f)  # an existing latch
    assert commit_hook.check_attestation_gap(d) is None  # inconclusive, not clean
    assert any(k == "GAP-CHECK" and "origin/main" in line for k, line in events)
    health = json.load(open(tmp_path / "health.json", encoding="utf-8"))
    assert health["gate_gap"] == {root: "2026-08-29 10:00:00"}  # latch survives


def test_partially_pruned_baseline_still_checks_on_surviving_heads(tmp_path, monkeypatch):
    # Dropping INDIVIDUAL pruned heads stays allowed while at least one verified head
    # remains — the surviving baseline still decides, cleanly and conclusively.
    _isolate(tmp_path, monkeypatch)
    d, root, events = _gated_remote(tmp_path, monkeypatch)
    s1 = _commit(d, "a.py", "x = 1\n", "one")
    _journal(d, s1)
    code, _ = push_gate.decide([f"refs/heads/main {s1} refs/heads/main {Z40}"], d, CFG,
                               remote="origin")
    assert code == 0
    _git(d, "push", "-q", "origin", "main")
    with open(push_gate.ATTESTATIONS, "a", encoding="utf-8") as f:  # one pruned head too
        f.write(json.dumps({"repo_root": root, "remote": "origin", "local_sha": "e" * 40,
                            "local_shas": ["e" * 40],
                            "ref_heads": {"refs/heads/main": "e" * 40}, "n_commits": 1,
                            "override_id": None, "ts": "2026-08-29 09:00:00"}) + "\n")
    assert commit_hook.check_attestation_gap(d) is True  # s1 survives and covers main
    assert "GATE-GAP" not in [k for k, _l in events]


# --- (j) a sweep that ran a review leaves a fresh findings page ---------------------------

def test_sweep_that_reviews_rerenders_findings_view(tmp_path, monkeypatch):
    # The block/pass message points the human at findings.html, so a sweep that ran any
    # review must leave the page fresh. The render rides in
    # commit_hook.finalize_commit_review, which every swept review passes through.
    _isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(review_core, "review",
                        lambda task, artifact, config, source=None:
                        {"status": "audited", "n_flagged": 0})
    renders = []
    fake = types.ModuleType("findings_view")
    fake.render = lambda: renders.append(1)
    monkeypatch.setitem(sys.modules, "findings_view", fake)
    d = _repo(tmp_path); sha = _commit(d, "a.py", "x = 1\n", "root")
    code, _msg = push_gate.decide([_line(sha)], d, CFG)
    assert code == 0 and renders == [1]
