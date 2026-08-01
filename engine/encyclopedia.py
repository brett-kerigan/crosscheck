"""Crosscheck — encyclopedia: the raw, deterministic capture tier.

One append-only row per turn, written in plain Python with NO model call and no judgment. It is a
high-fidelity raw record of what happened each turn (the prompt, the changed files, the task type,
and a pointer to the full transcript), independent of whether the turn was reviewed.

DESIGN: this file is IMMUTABLE append-only. Rows are never edited or deleted, so the raw record is
permanent and can never be corrupted by a rewrite. It captures EVERY turn, including pure-discussion
turns with no file changes (a conversational decision lives in the transcript, not a diff, so the
`transcript` pointer is what lets that be recovered later).

Centralized on purpose: all reviewed repos write to this one file (with a `repo` field), so the
reviewed projects never gain a dependency on this tool's internals.
"""
import json
import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENCYCLOPEDIA = os.path.join(BASE_DIR, "encyclopedia.jsonl")


def append(ev, ts, session, repo, cwd, prompt, changed, task_type, transcript):
    """Append one raw turn-event. Deterministic and exception-proof — must never block the session.
    Returns the row written (or None on failure)."""
    rec = {
        "ev": ev,
        "ts": ts,
        "session": session,
        "repo": repo,
        "cwd": cwd,
        "prompt": prompt,
        "changed": changed,
        "task_type": task_type,
        "transcript": transcript,
    }
    try:
        with open(ENCYCLOPEDIA, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec
    except Exception:
        return None


def read_all(repo=None):
    """Read every raw row (optionally filtered to one repo)."""
    if not os.path.isfile(ENCYCLOPEDIA):
        return []
    rows = []
    with open(ENCYCLOPEDIA, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if repo is None or r.get("repo") == repo:
                rows.append(r)
    return rows
