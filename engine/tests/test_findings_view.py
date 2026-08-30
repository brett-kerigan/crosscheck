"""Static findings.html renderer: exact persisted artifact + both seat reports rendered,
hostile HTML escaped, legacy-finding placeholder, resolve commands copyable, and rendering
never mutates findings.jsonl."""
import json
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import findings_view  # noqa: E402
from test_io_layer import VERDICT  # noqa: E402

HOSTILE = "<script>alert(1)</script>"
TRUNC_LINE = ("[REVIEW PACKET TRUNCATED at the review budget — this is NOT the end of the "
              "file or diff. 120 of 999 chars shown; 879 omitted.]")
DIFF = ("diff --git a/a.py b/a.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-old = 1\n"
        f"+new = {HOSTILE}\n"
        + TRUNC_LINE + "\n")


def _seed(tmp_path, monkeypatch):
    findings = str(tmp_path / "findings.jsonl")
    audits = str(tmp_path / "audits")
    arts = str(tmp_path / "artifacts")
    out = str(tmp_path / "findings.html")
    os.makedirs(audits)
    os.makedirs(arts)
    art_path = os.path.join(arts, "c_abc_1.diff")
    with open(art_path, "w", encoding="utf-8") as f:
        f.write(DIFF)
    v = json.loads(VERDICT)
    audit = {"task_id": "c_abc_1", "task_type": "logic", "truncated": True,
             "escalation_enabled": True, "singleton_escalated": False,
             "escalation_seat": None,
             "results": [
                 {"seat": "mini", "model": "fake-mini-model",
                  "parsed": dict(v, mechanism="pool.map propagates " + HOSTILE),
                  "raw": VERDICT, "in_tokens": 100, "out_tokens": 50,
                  "cost_est_usd": 0.011},
                 {"seat": "gemini", "model": "fake-gemini-model",
                  "parsed": dict(v, mechanism="TransientError is no longer caught"),
                  "raw": VERDICT, "in_tokens": 90, "out_tokens": 40,
                  "cost_est_usd": 0.008}]}
    with open(os.path.join(audits, "c_abc_1.json"), "w", encoding="utf-8") as f:
        json.dump(audit, f, ensure_ascii=False)
    rows = [
        {"finding_id": "f_c_abc_1_2", "ts": "2026-08-29 16:12:07", "task_id": "c_abc_1",
         "cwd": "/repo", "repo_root": "/repo", "task_type": "logic", "n_convergent": 2,
         "seats": ["gemini", "mini"], "location": "a.py :: f :: line 3",
         "mechanism": "mech says " + HOSTILE, "status": "open", "trigger": "commit",
         "commit": "abc123def456", "patch_id": "p_1", "artifact_path": art_path},
        {"finding_id": "f_turn_1_2", "ts": "2026-08-29 15:00:00", "task_id": "t_turn1",
         "cwd": "/repo", "repo_root": "/repo", "task_type": "logic", "n_convergent": 2,
         "seats": ["gemini", "mini"], "location": "b.py :: g :: line 9",
         "mechanism": "legacy per-turn mechanism", "status": "open"},
        {"finding_id": "f_done_3", "ts": "2026-08-29 14:47:00", "task_id": "t_done",
         "cwd": "/repo", "repo_root": "/repo", "task_type": "logic", "n_convergent": 2,
         "seats": ["gemini", "mini"], "location": "c.py :: h :: line 1",
         "mechanism": "was fixed", "status": "resolved",
         "resolved_ts": "2026-08-29 15:30:00", "resolved_by": "t"}]
    with open(findings, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    monkeypatch.setattr(findings_view, "FINDINGS", findings)
    monkeypatch.setattr(findings_view, "AUDITS_DIR", audits)
    monkeypatch.setattr(findings_view, "ARTIFACTS", arts)
    monkeypatch.setattr(findings_view, "OUT", out)
    return findings, out


def test_hostile_input_arrives_escaped(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch)
    page = findings_view.render()
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<script" not in page  # static page: no script tag anywhere, hostile or ours


def test_both_seats_and_exact_diff_rendered(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch)
    page = findings_view.render()
    assert "fake-mini-model" in page and "fake-gemini-model" in page
    assert "pool.map propagates" in page
    assert "TransientError is no longer caught" in page
    # the exact persisted artifact, line by line, classed by prefix
    assert "diff --git a/a.py b/a.py" in page
    assert "-old = 1" in page and "+new = " in page
    assert 'class="ln-add"' in page and 'class="ln-del"' in page
    assert 'class="ln-meta"' in page
    assert "REVIEW PACKET TRUNCATED" in page and 'class="ln-trunc"' in page


def test_legacy_row_shows_placeholder(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch)
    page = findings_view.render()
    assert "artifact not persisted by the per-turn mode" in page
    assert "b.py :: g :: line 9" in page  # location/mechanism still shown for legacy rows
    assert "legacy per-turn mechanism" in page


def test_resolved_row_shows_status(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch)
    page = findings_view.render()
    assert "RESOLVED" in page


def test_three_resolve_commands_present(tmp_path, monkeypatch):
    _seed(tmp_path, monkeypatch)
    page = findings_view.render()
    assert "python engine/resolve.py f_c_abc_1_2" in page
    assert "python engine/resolve.py f_c_abc_1_2 wontfix" in page
    assert "python engine/resolve.py override /repo" in page


def test_render_writes_atomically_and_never_mutates_findings(tmp_path, monkeypatch):
    findings, out = _seed(tmp_path, monkeypatch)
    before = open(findings, "rb").read()
    page = findings_view.render()
    assert open(findings, "rb").read() == before  # byte-identical
    assert os.path.isfile(out) and not os.path.exists(out + ".tmp")
    assert open(out, encoding="utf-8").read() == page


def test_render_tmp_file_is_unique_per_call(tmp_path, monkeypatch):
    # Two concurrent renderers sharing the fixed name out+".tmp" can torn-write or unlink
    # each other's half-written page; tempfile.mkstemp in the target directory gives every
    # call its own temp file before the atomic os.replace.
    _seed(tmp_path, monkeypatch)
    seen = []
    real_replace = os.replace

    def recording_replace(src, dst):
        seen.append(src)
        real_replace(src, dst)

    monkeypatch.setattr(findings_view.os, "replace", recording_replace)
    findings_view.render()
    findings_view.render()
    assert len(seen) == 2 and seen[0] != seen[1]
    assert not [p for p in os.listdir(tmp_path) if ".tmp" in p]  # no temp residue


def test_run_frontier_rerenders_when_a_review_ran(tmp_path, monkeypatch):
    import commit_hook  # noqa: E402
    import review_core  # noqa: E402
    from test_commit_collect import CFG, _commit, _repo  # noqa: E402
    monkeypatch.setattr(review_core, "review",
                        lambda task, artifact, config, source=None:
                        {"status": "audited", "n_flagged": 0})
    monkeypatch.setattr(commit_hook, "COMMIT_REVIEWS",
                        str(tmp_path / "commit_reviews.jsonl"))
    monkeypatch.setattr(commit_hook, "ARTIFACTS", str(tmp_path / "arts"))
    renders = []
    fake = types.ModuleType("findings_view")
    fake.render = lambda: renders.append(1)
    monkeypatch.setitem(sys.modules, "findings_view", fake)
    d = _repo(tmp_path)
    _commit(d, "a.py", "x = 1\n", "root")
    assert commit_hook.run_frontier(d, CFG) == 1
    assert renders == [1]  # a review ran -> page regenerated once
    assert commit_hook.run_frontier(d, CFG) == 0
    assert renders == [1]  # nothing pending -> no re-render
