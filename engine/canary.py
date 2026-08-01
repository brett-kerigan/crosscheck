"""Crosscheck — canary. Synthetic monitoring for the auditor itself.

Pushes a KNOWN seeded-bug artifact through the production packet + seats + convergence path and
records PASS/FAIL in health.json. A canary failure means the pipeline, the packet, the model, or
the convergence rule has degraded — the one failure class the reviewer cannot otherwise see, because
production has no ground truth. Run manually or scheduled: python engine/canary.py
The seat composition + convergence rule are read from the always-on production plan
(`routing.plan_for("code-diff")`), so the canary tracks whatever the production config is — today
the cross-family pair (1 gpt-5.5 + 1 gemini-2.5-pro). It tests BASE convergence, not the
singleton-escalation rescue: a recall drop on this known-easy bug is a degradation worth flagging
even if escalation would still surface it in production. Cost: ~$0.02-0.04. Doubles as the drift
detector: run it after any model change.
"""
import json
import os
import secrets
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import routing  # noqa: E402
import seats  # noqa: E402

# A self-contained instance of the the calibration study bug class: normalization over a filtered subset.
# The defect: rows are dropped BEFORE share-of-total is computed, so the remaining rows'
# shares are inflated to sum to 1 over the subset instead of the full group.
CANARY_PROMPT = "Clean up compute_shares: drop rows with missing weight up front so the rest is simpler."
CANARY_CONTEXT = ("Utility module. compute_shares(rows): each row has group_id, weight (may be None), "
                  "value. Documented contract: share = weight / sum of ALL weights in the row's group "
                  "(missing weights count as 0 toward the sum); rows with missing weight get share=None.")
CANARY_CHANGE = '''--- CURRENT CONTENT: shares.py ---
def compute_shares(rows):
    """share = weight / total group weight (ALL rows; missing weights count as 0)."""
    rows = [r for r in rows if r.get("weight") is not None]
    totals = {}
    for r in rows:
        totals[r["group_id"]] = totals.get(r["group_id"], 0.0) + r["weight"]
    out = []
    for r in rows:
        share = r["weight"] / totals[r["group_id"]] if totals[r["group_id"]] else None
        out.append({**r, "share": share})
    return out
'''


def main():
    config = routing.load_config()
    plan = routing.plan_for("code-diff", config)  # the always-on production seat plan
    packet = seats.build_packet(CANARY_PROMPT, CANARY_CONTEXT, CANARY_CHANGE,
                                config.get("packet_caps", {}))
    task_id = f"canary_{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}"
    results = []
    for seat in ("mini", "gemini"):
        for _ in range(plan[seat]):
            try:
                results.append(seats.run_seat(seat, packet, task_id, config))
            except Exception as e:
                results.append({"seat": seat, "model": "?", "parsed": None, "error": str(e)[:200]})
    flagged = seats.convergent_findings(results, plan["flag_min"], plan["flag_needs_gemini"])
    ok = bool(flagged)
    health_path = os.path.join(BASE_DIR, "health.json")
    try:
        with open(health_path, encoding="utf-8") as f:
            h = json.load(f)
    except Exception:
        h = {}
    h["last_canary_ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
    h["last_canary_ok"] = ok
    h["last_canary_models"] = sorted({r.get("model", "?") for r in results})
    with open(health_path, "w", encoding="utf-8") as f:
        json.dump(h, f)
    audits_dir = os.path.join(BASE_DIR, "audits")
    os.makedirs(audits_dir, exist_ok=True)  # never crash AFTER the paid seat calls on a missing dir
    with open(os.path.join(audits_dir, task_id + ".json"), "w", encoding="utf-8") as f:
        json.dump({"task_id": task_id, "task_type": "canary", "results": results}, f,
                  ensure_ascii=False, indent=1)
    print(f"canary: {'PASS' if ok else 'FAIL'} "
          f"({sum(1 for r in results if (r.get('parsed') or {}).get('bug_found'))}/2 caught, "
          f"convergent={ok})")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
