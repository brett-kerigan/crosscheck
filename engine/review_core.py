"""Crosscheck — trigger-blind review core: packet, routing, seats, convergence, ledger.

Extracted from stop_hook.audit() so the per-turn Stop hook and the commit-boundary trigger
share one pipeline. `review()` accepts data only — task metadata, artifact, config, and an
optional source-identity stamp — and never branches on which trigger called it.
Spec: docs/superpowers/specs/2026-08-29-boundary-gate-design.md
"""
import json
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FINDINGS = os.path.join(BASE_DIR, "findings.jsonl")
QUEUE = os.path.join(BASE_DIR, "queue")
AUDITS_DIR = os.path.join(BASE_DIR, "audits")

sys.path.insert(0, BASE_DIR)
import routing  # noqa: E402
import seats  # noqa: E402
import stream  # noqa: E402
import common  # noqa: E402
import resolve  # noqa: E402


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


def review(task, artifact, config, source=None):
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
    caps = config.get("packet_caps", {})
    if seats.todays_spend("live", repo) >= cap:
        os.makedirs(QUEUE, exist_ok=True)
        with open(os.path.join(QUEUE, task["task_id"] + ".json"), "w", encoding="utf-8") as f:
            # source rides along so a parked COMMIT review drains as a commit review
            # (trigger/commit/patch_id stamp intact) — per-turn parks record None.
            # The artifact is stored FITTED (seats._fit_to_budget at the packet's own
            # change cap): bounded AND byte-faithful — truncation marker at a line
            # boundary, never a silent [:60000] slice — and fitting an already-fitted
            # text is a no-op, so the drained packet's change section stays
            # byte-identical to the persisted artifacts/<task_id>.diff (QA round 4).
            json.dump({"task": task,
                       "artifact": seats._fit_to_budget(artifact,
                                                        caps.get("change_chars", 40000)),
                       "source": source}, f, ensure_ascii=False)
        stream.emit("PARKED", f"daily ${cap:.2f} cap reached for {repo} — "
                    f"review queued, will run when spend allows")
        return {"status": "parked-over-cap"}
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
    os.makedirs(AUDITS_DIR, exist_ok=True)
    with open(os.path.join(AUDITS_DIR, task["task_id"] + ".json"), "w", encoding="utf-8") as f:
        json.dump({"task_id": task["task_id"], "task_type": task["task_type"],
                   "truncated": truncated, "escalation_enabled": escalation_on,
                   "singleton_escalated": escalated, "escalation_seat": esc_seat,
                   "results": results}, f, ensure_ascii=False, indent=1)
    for g in flagged:
        lead = g["members"][0]
        finding_id = f"f_{task['task_id']}_{len(g['members'])}"
        row = {
            "finding_id": finding_id,
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "task_id": task["task_id"], "cwd": task["cwd"],
            "repo_root": common.repo_root(task["cwd"]), "task_type": task["task_type"],
            "n_convergent": g["n_convergent"],
            "seats": sorted({m["seat"] for m in g["members"]}),
            "location": seats.location_str(lead["location"])[:300], "mechanism": lead["mechanism"][:600],
            "status": "open",
        }
        # Source-identity stamp (trigger/commit/patch_id/artifact_path). Additive only:
        # source keys must never overwrite the legacy schema — "status" stays "open".
        row.update({k: v for k, v in (source or {}).items() if k not in row})
        # Locked append (resolve owns the findings lock): a resolver rewriting the file
        # concurrently can never lose this row to its read-modify-write.
        resolve.append_finding(row, path=FINDINGS)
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
    # n_errors / n_parsed are seat-health DATA, not a behavior flag (R1 discipline): the
    # core never branches on them and per-turn callers ignore them. The commit adapter
    # reads them to journal review_error — a review with an errored or verdict-less seat
    # is not a completed cross-family review and must never count as push coverage.
    return {"status": "audited", "n_runs": len(results),
            "n_bug_claims": sum(1 for r in results if (r.get("parsed") or {}).get("bug_found")),
            "n_flagged": len(flagged), "truncated": truncated, "singleton_escalated": escalated,
            "n_errors": sum(1 for r in results if r.get("error")),
            "n_parsed": sum(1 for r in results if r.get("parsed") is not None)}
