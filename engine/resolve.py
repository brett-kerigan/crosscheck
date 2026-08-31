"""Crosscheck — the findings file's sole mutator, as a library and a CLI.

usage: resolve.py <finding_id> [wontfix <reason...>]
       resolve.py override <repo_root> <reason...>

wontfix and override REQUIRE a logged reason — dismissal by the busiest node is the classic
alarm-fatigue death path, and an unlogged dismissal is invisible to the periodic blind
re-sample. Plain resolution takes an optional reason.

Every write is atomic (tmp + os.replace) under an advisory cross-process lock, and every
successful mutation regenerates findings.html when the renderer exists — the view's absence
or failure never blocks a resolution.
"""
import json
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FINDINGS = os.path.join(BASE_DIR, "findings.jsonl")
OVERRIDES = os.path.join(BASE_DIR, "overrides.jsonl")
LOCK_TIMEOUT_S = 2.0  # give a concurrent writer this long, then fail loudly
STALE_LOCK_S = 60.0  # a lock this old is a crash leftover, not a live writer


def _load(path=None):
    rows = []
    p = path or FINDINGS
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            for line in f:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return rows


def _acquire_lock(p):
    lock = p + ".lock"
    deadline = time.time() + LOCK_TIMEOUT_S
    while True:
        try:
            return os.open(lock, os.O_CREAT | os.O_EXCL)
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock) > STALE_LOCK_S:
                    os.unlink(lock)  # crash-stale: the holder is gone
                    continue
            except OSError:
                pass  # raced with the holder releasing it — just retry the open
            if time.time() >= deadline:
                raise TimeoutError(f"could not acquire {lock} within {LOCK_TIMEOUT_S}s")
            time.sleep(0.05)


def _release_lock(fd, p):
    os.close(fd)
    try:
        os.unlink(p + ".lock")
    except OSError:
        pass


def _write_rows(rows, path=None):
    """Atomic rewrite (tmp + os.replace). The caller MUST already hold the path's lock:
    every read-modify-write lives entirely inside one critical section, so a concurrent
    locked append (append_finding) can never land between a mutator's read and its
    rewrite and be silently erased."""
    p = path or FINDINGS
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, p)


def _rerender():
    try:
        import findings_view
        findings_view.render()
    except Exception:
        pass  # view is a renderer; its absence or failure never blocks a resolution


def append_finding(row, path=None):
    """Locked append for reviewer-side finding rows (review_core's write path). An append
    that went around the lock could land between a mutator's read and its rewrite and be
    lost to the rewrite; through the shared lock it either lands before the read (and is
    carried through) or waits for the rewrite (and survives after it). Appends never
    regenerate the view — batch callers render, exactly as the per-turn path always has."""
    p = path or FINDINGS
    fd = _acquire_lock(p)
    try:
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    finally:
        _release_lock(fd, p)


def _mutate(fid, want_status, updates):
    fd = _acquire_lock(FINDINGS)  # lock BEFORE the read: the full RMW is one critical section
    hit = False
    try:
        rows = _load()
        for r in rows:
            if r.get("finding_id") == fid and r.get("status") == want_status:
                r.update(updates)
                hit = True
        if hit:
            _write_rows(rows)
    finally:
        _release_lock(fd, FINDINGS)
    if hit:
        _rerender()
    return hit


def resolve(fid, status, reason=""):
    return _mutate(fid, "open", {"status": status,
                                 "resolved_ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                                 "resolved_by": os.environ.get("USER", "unknown"),
                                 **({"resolution_reason": reason[:500]} if reason else {})})


def mark_duplicate(fid, dup_of):
    return _mutate(fid, "open", {"status": "duplicate", "dup_of": dup_of})


def add_override(repo_root, reason):
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("override requires a reason")
    fd = _acquire_lock(OVERRIDES)  # lock before read: id allocation + append is one RMW
    try:
        rows = _load(OVERRIDES)
        taken = {r.get("override_id") for r in rows}
        oid, n = f"o_{int(time.time() * 1000)}", 1
        while oid in taken:  # two adds in one millisecond still get distinct ids
            oid, n = f"o_{int(time.time() * 1000)}_{n}", n + 1
        row = {"override_id": oid, "repo_root": repo_root, "reason": reason[:500],
               "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "consumed_ts": None}
        rows.append(row)
        _write_rows(rows, OVERRIDES)
    finally:
        _release_lock(fd, OVERRIDES)
    _rerender()
    return row


def consume_override(repo_root):
    fd = _acquire_lock(OVERRIDES)  # lock before read: two gates racing must not both consume
    hit = None
    try:
        rows = _load(OVERRIDES)
        for r in rows:  # file order is append order — the first hit is the oldest unconsumed
            if r.get("repo_root") == repo_root and not r.get("consumed_ts"):
                r["consumed_ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
                hit = r
                break
        if hit:
            _write_rows(rows, OVERRIDES)
    finally:
        _release_lock(fd, OVERRIDES)
    if hit:
        _rerender()
    return hit


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: resolve.py <finding_id> [wontfix <reason...>]\n"
                 "       resolve.py override <repo_root> <reason...>")
    if sys.argv[1] == "override":
        if len(sys.argv) < 3:
            sys.exit("usage: resolve.py override <repo_root> <reason...>")
        reason = " ".join(sys.argv[3:]).strip()
        if not reason:
            sys.exit("override requires a reason: resolve.py override <repo_root> "
                     "<why this push must go out unreviewed>")
        row = add_override(sys.argv[2], reason)
        print(f"override {row['override_id']} recorded for {row['repo_root']} (single-use)")
        return
    fid = sys.argv[1]
    if len(sys.argv) > 2 and sys.argv[2] == "wontfix":
        status, reason = "wontfix", " ".join(sys.argv[3:]).strip()
        if not reason:
            sys.exit("wontfix requires a reason: resolve.py <finding_id> wontfix <why this is not a defect>")
    else:
        status, reason = "resolved", " ".join(sys.argv[2:]).strip()
    if not os.path.exists(FINDINGS):
        sys.exit("no findings file yet — nothing to resolve")
    if not resolve(fid, status, reason):
        sys.exit(f"no open finding {fid}")
    print(f"{fid} -> {status}")


if __name__ == "__main__":
    main()
