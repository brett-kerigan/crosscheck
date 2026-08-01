"""Crosscheck — unified human-readable event stream.

One tailable log of every step the reviewer takes, in plain English: a prompt is stamped, the
change is classified, each independent reviewer returns a verdict (with tokens/cost/latency),
the agree-or-not decision is made, a flag is (or isn't) raised, and the running daily spend is
shown. This is the single place a human watches the reviewer work in real time.

Two files, same events:
  - stream.log    human-readable, one line per step
  - stream.jsonl  structured mirror of the same events, for tooling

Append-only and exception-proof: logging must never hurt the session, so every write is wrapped
and any failure is swallowed.
"""
import json
import os
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STREAM_LOG = os.path.join(BASE_DIR, "stream.log")
STREAM_JSONL = os.path.join(BASE_DIR, "stream.jsonl")


def emit(kind: str, line: str, **fields) -> None:
    """Append one event to both the human log and the structured mirror. Never raises.

    Timestamps carry millisecond precision (HH:MM:SS.mmm) so step-to-step latency can be read
    straight off the log."""
    now = time.time()
    ms = int((now % 1) * 1000)
    try:
        clock = time.strftime("%H:%M:%S", time.localtime(now)) + f".{ms:03d}"
        with open(STREAM_LOG, "a", encoding="utf-8") as f:
            f.write(f"{clock}  {kind:<9} {line}\n")
    except Exception:
        pass
    try:
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)) + f".{ms:03d}"
        rec = {"ts": ts, "epoch_ms": int(now * 1000), "kind": kind, "msg": line, **fields}
        with open(STREAM_JSONL, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


# ---- humanizers: turn internal codes into plain English for the log ----

_TASK_TYPE_HUMAN = {
    "code-diff": "code change",
    "config-change": "config change",
    "findings-communication": "docs/notes change",
    "watched-path": "change to a watched path (high stakes)",
    "results-finalization": "results finalization (high stakes)",
    "code-review": "code review",
    "discussion": "discussion only",
}

# seat slot -> the model family it resolves to
_SEAT_FAMILY = {"mini": "OpenAI", "gemini": "Google"}


def task_type_human(task_type: str, n_reviewers: int, needs_agreement: bool) -> str:
    base = _TASK_TYPE_HUMAN.get(task_type, task_type)
    if n_reviewers == 0:
        return f"{base} — no review needed"
    agree = " (both must independently agree to flag)" if needs_agreement and n_reviewers >= 2 else ""
    who = "1 reviewer" if n_reviewers == 1 else f"{n_reviewers} independent reviewers"
    return f"{base} -> {who}{agree}"


def seat_label(seat: str, model: str) -> str:
    return f"{_SEAT_FAMILY.get(seat, seat)} {model}"


def commas(n) -> str:
    try:
        return f"{int(n):,}"
    except Exception:
        return str(n)
