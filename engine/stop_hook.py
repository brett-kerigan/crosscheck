"""Crosscheck — Stop hook (async). Collect the turn's artifact, route, audit, ledger.

Runs after every assistant turn, off the critical path (async:true in settings). Emits nothing
to stdout and always exits 0: the reviewer observes and ledgers; it never instructs the session
(loop safety) and never blocks the agent under review. Findings surface at next SessionStart.
"""
import json
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TASKS = os.path.join(BASE_DIR, "tasks.jsonl")
FINDINGS = os.path.join(BASE_DIR, "findings.jsonl")
STATE = os.path.join(BASE_DIR, "state")
QUEUE = os.path.join(BASE_DIR, "queue")

sys.path.insert(0, BASE_DIR)
import encyclopedia  # noqa: E402
import routing  # noqa: E402
import seats  # noqa: E402
import stream  # noqa: E402
import common  # noqa: E402

_git = common.git


def _append(path, rec):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _strip_ignored_sections(diff, ignore_exts):
    """Drop whole per-file sections of a unified diff whose TARGET path has an ignored extension, so
    e.g. .md hunks never reach the reviewers (config `ignore_exts`). No regex — keyed on the
    'diff --git a/<path> b/<path>' section headers."""
    if not diff or not ignore_exts:
        return diff
    out, keep = [], True
    for line in diff.splitlines(keepends=True):
        if line.startswith("diff --git "):
            parts = line.rstrip("\n").split(" b/", 1)
            path = parts[1] if len(parts) == 2 else ""
            keep = os.path.splitext(path)[1].lower() not in ignore_exts
        if keep:
            out.append(line)
    return "".join(out)


def collect_artifact(cwd, pre_head, pre_content, config=None):
    head, signature, entries = common.content_snapshot(cwd)
    if head == pre_head and signature == pre_content:
        return None, []
    base = pre_head if pre_head else common.EMPTY_TREE  # unborn-repo turns still diff fully
    root = common.repo_root(cwd)
    # ignore_exts: file types the reviewer never reviews (docs etc.). A turn that touches ONLY these is
    # skipped (no spend); in a mixed change they're dropped from the packet so reviewers see only code.
    ignore_exts = {e.lower() for e in ((config or {}).get("ignore_exts") or [".md"])}

    def _ignored(p):
        return os.path.splitext(p)[1].lower() in ignore_exts
    # Diff against the PRE-turn head: covers work the turn committed (eternal-audit finding —
    # a committed turn leaves a clean tree, so porcelain alone reported nothing to audit).
    committed = [p for p in _git(cwd, "diff", "--name-only", "-z", base, big=True).split("\0") if p.strip()]
    untracked_rel = {rel for xy, _ap, rel, _o in entries if xy.startswith("??")}
    changed = sorted(set(committed) | {rel for _xy, _ap, rel, _o in entries})
    # If ONLY ignored files (e.g. docs/.md) changed, there is nothing to review — return `changed`
    # so the caller can say so precisely and the encyclopedia still records the docs edit.
    if changed and not any(not _ignored(p) for p in changed):
        return None, changed
    # Rename/copy laundering (audit-5/6, convergent): a sensitive file renamed or copied to an
    # innocent name must stay excluded — collect origins from working tree + committed history
    # FIRST, then filter the diff with that set. The diff itself runs with -M -C so rename/copy
    # headers carry their origin side. (Manual content copies are path-untraceable by
    # construction — the token scrubber is the last line for those.)
    sensitive_dest = {rel for _xy, _ap, rel, orig in entries
                      if orig and common.is_sensitive_path(orig)}
    sensitive_dest |= {dest for dest, orig in common.committed_rename_origins(cwd, base).items()
                       if common.is_sensitive_path(orig)}
    diff = _strip_ignored_sections(
        common.filter_diff(_git(cwd, "diff", "-M", "-C", "--find-copies-harder", base, big=True),
                                extra_sensitive=sensitive_dest),
        ignore_exts)
    # The diff alone is not auditable: without the surrounding file, an auditor can only check
    # compliance with the instruction (proven in acceptance testing — a seeded bug whose
    # instruction asked for it sailed past diff-only audits). Include full current content.
    # Sensitive files never enter the packet, in blobs OR diffs.
    files_blob = ""
    for tf in [p for p in changed if p not in untracked_rel and not _ignored(p)][:5]:
        if common.is_sensitive_path(tf) or tf in sensitive_dest:
            files_blob += f"\n--- SENSITIVE FILE EXCLUDED: {tf} ---\n"
            continue
        p = os.path.join(root, tf.replace("/", os.sep))
        try:
            if not os.path.islink(p) and os.path.isfile(p) and os.path.getsize(p) < 30000:
                with open(p, encoding="utf-8", errors="replace") as f:
                    files_blob += f"\n--- CURRENT CONTENT: {tf} ---\n" + f.read()
        except Exception:
            pass
    n_untracked = 0
    for xy, ap, rel, _orig in entries:
        if not xy.startswith("??") or n_untracked >= 10:
            continue
        for fp in common._expand(ap, cap=10):  # untracked DIRECTORIES are walked, not skipped
            if n_untracked >= 10:
                break
            relp = os.path.relpath(fp, root)
            if _ignored(relp):
                continue
            if common.is_sensitive_path(relp) or relp.replace(os.sep, "/") in sensitive_dest:
                files_blob += f"\n--- SENSITIVE FILE EXCLUDED: {relp} ---\n"
                continue
            try:
                if not os.path.islink(fp) and os.path.getsize(fp) < 20000:
                    with open(fp, encoding="utf-8", errors="replace") as f:
                        files_blob += f"\n--- NEW FILE: {relp} ---\n" + f.read()
                    n_untracked += 1
            except Exception:
                pass
    artifact = common.scrub((diff or "") + files_blob)
    return (artifact if artifact.strip() else None), changed


def capture_encyclopedia(task, changed, transcript, config):
    """Append this turn's immutable raw row to the encyclopedia (the librarian's source of truth).
    Deterministic, free, runs on EVERY turn regardless of shadow/audit — exception-proof."""
    if not config.get("encyclopedia_enabled", True):
        return
    try:
        root = common.repo_root(task["cwd"]) or task["cwd"]
        encyclopedia.append(
            ev=task["task_id"],
            ts=time.strftime("%Y-%m-%d %H:%M:%S"),
            session=task.get("session_id", ""),
            repo=os.path.basename(root.rstrip("/\\")),
            cwd=task["cwd"],
            prompt=task.get("prompt", ""),
            changed=changed,
            task_type=task.get("task_type", ""),
            transcript=transcript,
        )
    except Exception:
        pass


def project_context(cwd):
    for name in ("CLAUDE.md", "README.md"):
        p = os.path.join(cwd, name)
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8", errors="replace") as f:
                    return f.read()
            except Exception:
                pass
    return ""


def _seat_verdict_str(result):
    if result.get("error"):
        return f"ERROR: {result['error'][:80]}"
    parsed = result.get("parsed")
    if (parsed or {}).get("bug_found"):
        return f"BUG: {seats.location_str(parsed.get('location'))}"
    if parsed is not None:
        return "clean (no bug)"
    return "no parseable verdict"


def _run_seat_logged(seat, packet, task, config):
    """Run one auditor seat, timing it, and emit a human REVIEWER line to the live stream."""
    t0 = time.time()
    try:
        result = seats.run_seat(seat, packet, task["task_id"], config,
                                repo=routing.repo_name(task["cwd"], config))
    except Exception as e:
        result = {"seat": seat, "model": "?", "parsed": None, "error": str(e)[:200]}
    dt = time.time() - t0
    label = stream.seat_label(seat, result.get("model", "?"))
    toks = f"{stream.commas(result.get('in_tokens', 0))} in / {stream.commas(result.get('out_tokens', 0))} out"
    cost = result.get("cost_est_usd")
    cost_s = f"${cost:.3f}" if isinstance(cost, (int, float)) else "$?"
    stream.emit("REVIEWER", f"{label:<22} {toks:<26} {cost_s:>8}  {dt * 1000:6.0f}ms  → {_seat_verdict_str(result)}",
                seat=seat, model=result.get("model"), latency_ms=round(dt * 1000), task_id=task["task_id"])
    return result


def audit(task, artifact, config):
    plan = routing.plan_for(task["task_type"], config)
    n_calls = plan["mini"] + plan["gemini"]
    if n_calls == 0:
        return {"status": "no-audit-planned"}
    if routing.is_shadow(task["cwd"], config):
        # Shadow mode (calibration): the routing decision is made and logged, but the
        # seats are NOT called — zero spend. Per-repo override (routing.is_shadow) means a repo can
        # go live without un-shadowing the rest. Lets us measure how many turns a real session would
        # audit and project the cost before going live. Cost is projected from the per-seat costs
        # banked in the cost log, never theorized: reconcile against the billing ledger, not a model.
        stream.emit("SHADOW", f"would route → {n_calls} reviewer call(s) "
                    f"({plan['mini']} OpenAI + {plan['gemini']} Google) — NOT run (shadow mode)",
                    task_id=task["task_id"], task_type=task["task_type"],
                    n_would_run=n_calls, would_mini=plan["mini"], would_gemini=plan["gemini"])
        return {"status": "shadow", "n_would_run": n_calls,
                "would_mini": plan["mini"], "would_gemini": plan["gemini"]}
    repo = routing.repo_name(task["cwd"], config)
    cap = routing.cap_for(task["cwd"], config)
    if seats.todays_spend("live", repo) >= cap:
        os.makedirs(QUEUE, exist_ok=True)
        with open(os.path.join(QUEUE, task["task_id"] + ".json"), "w", encoding="utf-8") as f:
            json.dump({"task": task, "artifact": artifact[:60000]}, f, ensure_ascii=False)
        stream.emit("PARKED", f"daily ${cap:.2f} cap reached for {repo} — "
                    f"review queued, will run when spend allows")
        return {"status": "parked-over-cap"}
    caps = config.get("packet_caps", {})
    # a capped artifact is an INCOMPLETE audit, never a quiet one.
    truncated = len(artifact) > caps.get("change_chars", 40000)
    packet = seats.build_packet(task.get("prompt", ""), project_context(task["cwd"]),
                                artifact, caps)
    if truncated:
        stream.emit("CHANGED", f"⚠ change is large ({stream.commas(len(artifact))} chars) — "
                    f"trimmed to ~{stream.commas(caps.get('change_chars', 40000))} at section/line boundaries "
                    f"(reviewers told it's a budget cut, not EOF)")
    results = []
    for _ in range(plan["mini"]):
        results.append(_run_seat_logged("mini", packet, task, config))
    for _ in range(plan["gemini"]):
        results.append(_run_seat_logged("gemini", packet, task, config))
    flagged = seats.convergent_findings(results, plan["flag_min"], plan["flag_needs_gemini"])
    # at n=2 recall is p^2 and singletons die unconditionally.
    # One uncorroborated claim buys exactly one extra independent seat, then convergence re-runs.
    # Cross-family fix (2026-06-12): the extra seat is the MISSING family so a lone claim can
    # actually converge under flag_needs_gemini — a mini singleton corroborated by a second mini
    # never flags when a gemini member is required. Falls back to a mini duplicate when gemini is
    # disabled (legacy same-family config + A/B).
    escalated = False
    esc_seat = None
    # Escalation is a production feature, but it must be
    # MECHANICALLY disableable so a base-pair benchmark measures the clean 1+1 pair, not a recall
    # inflated by the +missing-family seat. Default ON (production); benchmark runs set it false in
    # their stamped config, the descriptive escalation-ON stratum sets it true.
    escalation_on = config.get("singleton_escalation_enabled", True)
    claimants = [r for r in results if (r.get("parsed") or {}).get("bug_found")]
    if escalation_on and not flagged and len(claimants) == 1:
        claim_seat = claimants[0].get("seat")
        gemini_ok = config.get("gemini_enabled", False)
        esc_seat = "gemini" if (claim_seat == "mini" and gemini_ok) else "mini"
        escalated = True
        stream.emit("ESCALATE", f"only {stream.seat_label(claim_seat, claimants[0].get('model', '?'))} "
                    f"flagged a bug — pulling in a {stream.seat_label(esc_seat, '')}reviewer for a second opinion")
        results.append(_run_seat_logged(esc_seat, packet, task, config))
        flagged = seats.convergent_findings(results, plan["flag_min"], plan["flag_needs_gemini"])
    audits_dir = os.path.join(BASE_DIR, "audits")
    os.makedirs(audits_dir, exist_ok=True)
    with open(os.path.join(audits_dir, task["task_id"] + ".json"), "w", encoding="utf-8") as f:
        json.dump({"task_id": task["task_id"], "task_type": task["task_type"],
                   "truncated": truncated, "escalation_enabled": escalation_on,
                   "singleton_escalated": escalated, "escalation_seat": esc_seat,
                   "results": results}, f, ensure_ascii=False, indent=1)
    for g in flagged:
        lead = g["members"][0]
        finding_id = f"f_{task['task_id']}_{len(g['members'])}"
        _append(FINDINGS, {
            "finding_id": finding_id,
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "task_id": task["task_id"], "cwd": task["cwd"],
            "repo_root": common.repo_root(task["cwd"]), "task_type": task["task_type"],
            "n_convergent": g["n_convergent"],
            "seats": sorted({m["seat"] for m in g["members"]}),
            "location": seats.location_str(lead["location"])[:300], "mechanism": lead["mechanism"][:600],
            "status": "open",
        })
        stream.emit("FLAG", f"{g['n_convergent']} reviewers agree → FLAG [{finding_id}]  "
                    f"{seats.location_str(lead['location'])[:120]}  — {lead['mechanism'][:140]}",
                    finding_id=finding_id, task_id=task["task_id"])

    n_claims = sum(1 for r in results if (r.get("parsed") or {}).get("bug_found"))
    if flagged:
        pass  # already announced per finding above
    elif n_claims == 0:
        stream.emit("CLEAN", "all reviewers say clean — no bug, no flag")
    else:
        stream.emit("DECISION", f"{n_claims} reviewer(s) flagged a bug but they did NOT independently "
                    f"agree on the same defect → no flag raised")
    stream.emit("SPEND", f"today (live, {repo}): ${seats.todays_spend('live', repo):.2f} / ${cap:.2f} cap")
    return {"status": "audited", "n_runs": len(results),
            "n_bug_claims": sum(1 for r in results if (r.get("parsed") or {}).get("bug_found")),
            "n_flagged": len(flagged), "truncated": truncated, "singleton_escalated": escalated}


def main():
    try:
        sys.stdin.reconfigure(encoding="utf-8")  # hook payload is UTF-8; Windows stdin defaults cp1252
    except Exception:
        pass
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return
    if payload.get("stop_hook_active"):
        return
    config = routing.load_config()
    if not config.get("enabled", True):
        return
    cwd = payload.get("cwd") or os.getcwd()
    transcript = payload.get("transcript_path", "")  # pointer for the librarian (recovers chat-only decisions)
    if any(s.lower() in cwd.lower().replace("\\", "/") for s in config.get("skip_repos", [])):
        return
    session = payload.get("session_id", "unknown")
    state_path = os.path.join(STATE, f"{session}.json")
    if not os.path.isfile(state_path):
        return
    with open(state_path, encoding="utf-8") as f:
        task = json.load(f)
    try:
        os.remove(state_path)  # one audit per stamped prompt, even if Stop re-fires
    except Exception:
        pass

    _t0 = time.time()
    artifact, changed = collect_artifact(task["cwd"], task.get("pre_head", ""),
                                         task.get("pre_content", task.get("pre_dirty", "")), config)
    scan_ms = (time.time() - _t0) * 1000
    task["task_type"] = routing.derive_task_type(task.get("prompt", ""), changed, task["cwd"], config)
    capture_encyclopedia(task, changed, transcript, config)  # every turn, incl. no-change discussion
    if artifact is None:
        repo_name = os.path.basename(task["cwd"].rstrip(os.sep))
        # A non-git repo is INVISIBLE to git-based detection — "no changes" would be a LIE there
        # (it can't see ANY change). Fail VISIBLY: a non-git repo must never masquerade as clean.
        if not common.is_git_repo(task["cwd"]):
            stream.emit("NOGIT", f"⚠ {repo_name} is NOT a git repo — the reviewer is BLIND to file "
                        f"changes here (every turn looks change-free). Run `git init` to enable review.",
                        repo=repo_name, task_id=task["task_id"])
            _append(TASKS, {"task_id": task["task_id"], "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "stage": "stop", "task_type": "discussion", "audit": "blind-no-git",
                            "session_id": task.get("session_id"), "prompt_excerpt": task.get("prompt", "")[:80]})
            _write_health(audited=False)
            return
        why = (f"only non-reviewable files changed ({', '.join(changed[:3])}) → nothing to review"
               if changed else "no file changes this turn → nothing to review")
        stream.emit("SKIP", f"{why}  [{repo_name}]")
        _append(TASKS, {"task_id": task["task_id"], "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "stage": "stop", "task_type": "discussion", "audit": "skipped-no-artifact",
                        "session_id": task.get("session_id"), "prompt_excerpt": task.get("prompt", "")[:80]})
        _write_health(audited=False)
        return
    _plan = routing.plan_for(task["task_type"], config)
    _n = _plan["mini"] + _plan["gemini"]
    _files = ", ".join(changed[:4]) + (f" +{len(changed) - 4} more" if len(changed) > 4 else "")
    stream.emit("CHANGED", f"{_files or '(working tree)'}  →  "
                f"{stream.task_type_human(task['task_type'], _n, _plan.get('flag_needs_gemini', False))}  "
                f"(scan {scan_ms:.0f}ms)",
                task_id=task["task_id"], task_type=task["task_type"], changed=changed[:40], scan_ms=round(scan_ms))
    outcome = audit(task, artifact, config)
    _append(TASKS, {"task_id": task["task_id"], "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "stage": "stop", "task_type": task["task_type"],
                    "changed_paths": changed[:40], "artifact_chars": len(artifact), **outcome})
    _write_health(audited=(outcome.get("status") == "audited"))
    drain_queue(config)


HEALTH = os.path.join(BASE_DIR, "health.json")


def _write_health(audited: bool):
    """the reviewer must be fail-VISIBLE. Every successful Stop pass
    heartbeats; session_hook prints the health line every session; the canary updates its own
    fields. Failures are counted by the __main__ handler — silent, but no longer invisible."""
    h = _read_health()
    h["last_stop_ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
    if audited:
        h["last_audit_ts"] = h["last_stop_ts"]
    h["consecutive_failures"] = 0
    try:
        with open(HEALTH, "w", encoding="utf-8") as f:
            json.dump(h, f)
    except Exception:
        pass


def _read_health():
    try:
        with open(HEALTH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _health_failure():
    h = _read_health()
    h["consecutive_failures"] = h.get("consecutive_failures", 0) + 1
    h["last_failure_ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(HEALTH, "w", encoding="utf-8") as f:
            json.dump(h, f)
    except Exception:
        pass


def drain_queue(config, max_jobs=2):
    """Run parked (over-cap) jobs once spend allows — the design promised draining; the
    acceptance e2e proved parking without it strands jobs forever."""
    # No global shadow guard here: audit() gates spend per-repo (routing.is_shadow), so a parked
    # job from a LIVE repo still drains while shadow repos never park in the first place.
    if not os.path.isdir(QUEUE):
        return
    for fn in sorted(os.listdir(QUEUE))[:max_jobs]:
        path = os.path.join(QUEUE, fn)
        try:
            with open(path, encoding="utf-8") as f:
                job = json.load(f)
            cwd = job["task"]["cwd"]
            # Per-repo cap: a job only drains once ITS repo is back under budget. Skip (don't stop) —
            # another queued job may belong to a different repo that still has room.
            if seats.todays_spend("live", routing.repo_name(cwd, config)) >= routing.cap_for(cwd, config):
                continue
            os.remove(path)  # claim before running; a crash loses one job, never double-runs it
            outcome = audit(job["task"], job["artifact"], config)
            _append(TASKS, {"task_id": job["task"]["task_id"], "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                            "stage": "drain", "task_type": job["task"]["task_type"], **outcome})
        except Exception:
            pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        _health_failure()  # still exits 0 (never block the throne) — but the death is counted
    sys.exit(0)
