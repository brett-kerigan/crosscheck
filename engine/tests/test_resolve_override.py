"""resolve.py as the findings file's sole mutator: CLI regression, mark_duplicate,
single-use overrides, atomic locked writes, view regeneration on successful writes only."""
import json
import os
import sys
import threading
import time
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import resolve  # noqa: E402


def _seed(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def _rows(path):
    return [json.loads(line) for line in open(path, encoding="utf-8").read().splitlines()]


def _findings(tmp_path, monkeypatch):
    p = str(tmp_path / "findings.jsonl")
    monkeypatch.setattr(resolve, "FINDINGS", p)
    _seed(p, [{"finding_id": "f_1", "status": "open", "repo_root": "/r",
               "location": "a.py", "mechanism": "m1"},
              {"finding_id": "f_2", "status": "open", "repo_root": "/r",
               "location": "b.py", "mechanism": "m2"}])
    return p


# --- (a) CLI regression -----------------------------------------------------------------

def test_cli_resolves_open_finding(tmp_path, monkeypatch, capsys):
    p = _findings(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "argv", ["resolve.py", "f_1"])
    resolve.main()
    rows = _rows(p)
    assert rows[0]["status"] == "resolved" and rows[0]["resolved_ts"]
    assert rows[1]["status"] == "open" and "resolved_ts" not in rows[1]
    assert "f_1 -> resolved" in capsys.readouterr().out


def test_cli_wontfix_with_reason_records_it(tmp_path, monkeypatch):
    p = _findings(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "argv", ["resolve.py", "f_2", "wontfix", "known", "false", "alarm"])
    resolve.main()
    row = _rows(p)[1]
    assert row["status"] == "wontfix" and row["resolution_reason"] == "known false alarm"


def test_cli_wontfix_without_reason_exits(tmp_path, monkeypatch):
    p = _findings(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "argv", ["resolve.py", "f_1", "wontfix"])
    with pytest.raises(SystemExit):
        resolve.main()
    assert _rows(p)[0]["status"] == "open"


def test_cli_unknown_fid_exits(tmp_path, monkeypatch):
    _findings(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "argv", ["resolve.py", "f_nope"])
    with pytest.raises(SystemExit):
        resolve.main()


# --- (b) mark_duplicate -----------------------------------------------------------------

def test_mark_duplicate_flips_only_target(tmp_path, monkeypatch):
    p = _findings(tmp_path, monkeypatch)
    assert resolve.mark_duplicate("f_2", "f_1") is True
    rows = _rows(p)
    assert rows[1]["status"] == "duplicate" and rows[1]["dup_of"] == "f_1"
    assert rows[0]["status"] == "open" and "dup_of" not in rows[0]


def test_mark_duplicate_needs_an_open_row(tmp_path, monkeypatch):
    p = _findings(tmp_path, monkeypatch)
    assert resolve.mark_duplicate("f_2", "f_1") is True
    assert resolve.mark_duplicate("f_2", "f_1") is False  # already duplicate, not open


# --- (c) overrides ----------------------------------------------------------------------

def test_override_add_consume_single_use(tmp_path, monkeypatch):
    ov = str(tmp_path / "overrides.jsonl")
    monkeypatch.setattr(resolve, "OVERRIDES", ov)
    row = resolve.add_override("/repo", "hotfix outage")
    assert row["override_id"].startswith("o_") and row["consumed_ts"] is None
    on_disk = _rows(ov)[0]
    assert on_disk["override_id"] == row["override_id"] and on_disk["reason"] == "hotfix outage"
    assert resolve.consume_override("/other") is None  # wrong repo consumes nothing
    got = resolve.consume_override("/repo")
    assert got["override_id"] == row["override_id"] and got["consumed_ts"]
    assert resolve.consume_override("/repo") is None  # single-use
    assert _rows(ov)[0]["consumed_ts"]


def test_consume_returns_oldest_unconsumed(tmp_path, monkeypatch):
    monkeypatch.setattr(resolve, "OVERRIDES", str(tmp_path / "overrides.jsonl"))
    r1 = resolve.add_override("/repo", "first")
    r2 = resolve.add_override("/repo", "second")
    assert r1["override_id"] != r2["override_id"]
    assert resolve.consume_override("/repo")["override_id"] == r1["override_id"]
    assert resolve.consume_override("/repo")["override_id"] == r2["override_id"]


def test_override_reason_mandatory(tmp_path, monkeypatch):
    ov = str(tmp_path / "overrides.jsonl")
    monkeypatch.setattr(resolve, "OVERRIDES", ov)
    with pytest.raises(ValueError):
        resolve.add_override("/repo", "   ")
    assert not os.path.exists(ov)


def test_cli_override_subcommand(tmp_path, monkeypatch, capsys):
    ov = str(tmp_path / "overrides.jsonl")
    monkeypatch.setattr(resolve, "OVERRIDES", ov)
    monkeypatch.setattr(sys, "argv", ["resolve.py", "override", "/repo", "emergency", "fix"])
    resolve.main()
    assert _rows(ov)[0]["reason"] == "emergency fix"
    assert "recorded" in capsys.readouterr().out


def test_cli_override_without_reason_exits(tmp_path, monkeypatch):
    ov = str(tmp_path / "overrides.jsonl")
    monkeypatch.setattr(resolve, "OVERRIDES", ov)
    monkeypatch.setattr(sys, "argv", ["resolve.py", "override", "/repo"])
    with pytest.raises(SystemExit):
        resolve.main()
    assert not os.path.exists(ov)


# --- (d) atomic, locked writes ----------------------------------------------------------

def test_findings_parse_completely_after_library_calls(tmp_path, monkeypatch):
    p = _findings(tmp_path, monkeypatch)
    assert resolve.resolve("f_1", "resolved") is True
    assert resolve.mark_duplicate("f_2", "f_1") is True
    for line in open(p, encoding="utf-8"):
        json.loads(line)  # every line parses — no torn/partial writes
    assert not os.path.exists(p + ".tmp") and not os.path.exists(p + ".lock")


def test_stale_lock_is_broken(tmp_path, monkeypatch):
    p = _findings(tmp_path, monkeypatch)
    lock = p + ".lock"
    open(lock, "w").close()
    os.utime(lock, (time.time() - 120, time.time() - 120))  # crash leftover
    assert resolve.resolve("f_1", "resolved") is True
    assert not os.path.exists(lock)


def test_live_lock_blocks_write_and_file_is_untouched(tmp_path, monkeypatch):
    p = _findings(tmp_path, monkeypatch)
    monkeypatch.setattr(resolve, "LOCK_TIMEOUT_S", 0.1)
    open(p + ".lock", "w").close()  # fresh lock: a live writer holds it
    with pytest.raises(TimeoutError):
        resolve.resolve("f_1", "resolved")
    assert _rows(p)[0]["status"] == "open"
    os.unlink(p + ".lock")


def test_concurrent_append_survives_resolver_rewrite(tmp_path, monkeypatch):
    # The lost-append (QA round 3): resolver reads, a reviewer appends a finding, resolver
    # rewrites from its stale read — the append vanishes. Fixed by read-modify-write fully
    # inside the lock plus a LOCKED append path (append_finding): the appender must wait
    # for the rewrite, so its row lands after and survives. The interleave is forced by
    # firing the appender from inside the resolver's read.
    p = _findings(tmp_path, monkeypatch)
    new_row = {"finding_id": "f_new", "status": "open", "repo_root": "/r",
               "location": "c.py", "mechanism": "m3"}
    state = {}
    real_load = resolve._load

    def racing_load(path=None):
        rows = real_load(path)
        if "thread" not in state:
            t = threading.Thread(target=lambda: resolve.append_finding(new_row))
            state["thread"] = t
            t.start()
            t.join(timeout=0.5)
            # The resolver holds the lock across its read: the appender must still be
            # WAITING here (pre-fix it appended instantly — and was then rewritten away).
            state["appender_blocked"] = t.is_alive()
        return rows

    monkeypatch.setattr(resolve, "_load", racing_load)
    assert resolve.resolve("f_1", "resolved") is True
    state["thread"].join(timeout=5)
    assert not state["thread"].is_alive()
    assert state["appender_blocked"] is True
    rows = _rows(p)
    ids = [r["finding_id"] for r in rows]
    assert "f_new" in ids  # the append survived the concurrent rewrite
    assert next(r for r in rows if r["finding_id"] == "f_1")["status"] == "resolved"
    assert not os.path.exists(p + ".lock")


def test_append_finding_appends_without_rendering(tmp_path, monkeypatch):
    # append_finding is the reviewer's write path: locked, append-only, and it never
    # regenerates the view (batch callers render once per batch, matching today's
    # per-turn behavior where appends have never been render points).
    p = _findings(tmp_path, monkeypatch)
    calls = []
    fake = types.ModuleType("findings_view")
    fake.render = lambda: calls.append(1)
    monkeypatch.setitem(sys.modules, "findings_view", fake)
    resolve.append_finding({"finding_id": "f_3", "status": "open"})
    rows = _rows(p)
    assert rows[-1]["finding_id"] == "f_3" and len(rows) == 3
    assert calls == [] and not os.path.exists(p + ".lock")


# --- (e) view regeneration --------------------------------------------------------------

def test_render_called_on_each_successful_mutation_only(tmp_path, monkeypatch):
    _findings(tmp_path, monkeypatch)
    monkeypatch.setattr(resolve, "OVERRIDES", str(tmp_path / "overrides.jsonl"))
    calls = []
    fake = types.ModuleType("findings_view")
    fake.render = lambda: calls.append(1)
    monkeypatch.setitem(sys.modules, "findings_view", fake)
    assert resolve.resolve("f_1", "resolved") is True
    assert len(calls) == 1
    assert resolve.mark_duplicate("f_2", "f_1") is True
    assert len(calls) == 2
    resolve.add_override("/repo", "why")
    assert len(calls) == 3
    assert resolve.consume_override("/repo") is not None
    assert len(calls) == 4
    assert resolve.resolve("f_nope", "resolved") is False  # failed mutation
    assert len(calls) == 4  # no render on failure


def test_missing_findings_view_is_completely_silent(tmp_path, monkeypatch):
    _findings(tmp_path, monkeypatch)
    # None in sys.modules makes `import findings_view` raise — the real module exists
    # now (Task 9), so absence must be simulated, not just un-cached (a bare delitem
    # would re-import the real renderer and write the real findings.html mid-test).
    monkeypatch.setitem(sys.modules, "findings_view", None)
    assert resolve.resolve("f_1", "resolved") is True  # no raise, no output
