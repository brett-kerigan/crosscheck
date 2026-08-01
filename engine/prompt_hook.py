"""Crosscheck — UserPromptSubmit hook. Stamp the task, snapshot the repo, exit fast.

Reads the hook payload on stdin; appends one task record; stores per-session pending state
so stop_hook.py can compute what the turn produced. Budget: <200ms. Never blocks on failure —
any exception exits 0 silently (the reviewer must never hurt the hand that holds it).
"""
import json
import os
import re
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TASKS = os.path.join(BASE_DIR, "tasks.jsonl")
STATE = os.path.join(BASE_DIR, "state")

sys.path.insert(0, BASE_DIR)
import common  # noqa: E402
import stream  # noqa: E402


def _safe_id(s: str) -> str:
    """Filesystem-safe token for path components (defends against a hostile session_id with / .. \\)."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(s or "unknown"))[:64]


def main():
    try:
        sys.stdin.reconfigure(encoding="utf-8")  # hook payload is UTF-8; Windows stdin defaults cp1252
    except Exception:
        pass
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return
    cwd = payload.get("cwd") or os.getcwd()
    session = _safe_id(payload.get("session_id", "unknown"))
    prompt = common.scrub((payload.get("prompt") or "")[:4000])  # scrub before it touches disk
    task_id = f"{time.strftime('%Y%m%d_%H%M%S')}{int(time.time() * 1000) % 1000:03d}_{session[:12]}"

    _t0 = time.time()
    head, content_hash, _ = common.content_snapshot(cwd)
    snap_ms = (time.time() - _t0) * 1000

    rec = {"task_id": task_id, "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "session_id": session,
           "cwd": cwd, "prompt": prompt, "pre_head": head, "pre_content": content_hash}
    os.makedirs(STATE, exist_ok=True)
    with open(os.path.join(STATE, f"{session}.json"), "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False)
    with open(TASKS, "a", encoding="utf-8") as f:
        f.write(json.dumps({**rec, "stage": "prompt"}, ensure_ascii=False) + "\n")

    excerpt = prompt.strip().replace("\n", " ")[:70]
    stream.emit("PROMPT", f'"{excerpt}"  [{os.path.basename(cwd.rstrip("/"))}]  (snapshot {snap_ms:.0f}ms)',
                repo=os.path.basename(cwd.rstrip("/")), session=session, task_id=task_id, snapshot_ms=round(snap_ms))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
