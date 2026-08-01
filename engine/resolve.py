"""Mark a Crosscheck finding resolved (default) or wontfix.

usage: resolve.py <finding_id> [wontfix <reason...>]
wontfix REQUIRES a logged reason — dismissal by the busiest node is
the classic alarm-fatigue death path, and an unlogged dismissal is invisible to the periodic
blind re-sample. Plain resolution takes an optional reason.
"""
import json
import os
import sys
import time

FINDINGS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "findings.jsonl")


def main():
    if len(sys.argv) < 2:
        sys.exit("usage: resolve.py <finding_id> [wontfix <reason...>]")
    fid = sys.argv[1]
    if len(sys.argv) > 2 and sys.argv[2] == "wontfix":
        status, reason = "wontfix", " ".join(sys.argv[3:]).strip()
        if not reason:
            sys.exit("wontfix requires a reason: resolve.py <finding_id> wontfix <why this is not a defect>")
    else:
        status, reason = "resolved", " ".join(sys.argv[2:]).strip()
    if not os.path.exists(FINDINGS):
        sys.exit("no findings file yet — nothing to resolve")
    rows = []
    hit = False
    with open(FINDINGS, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("finding_id") == fid and r.get("status") == "open":
                r["status"] = status
                r["resolved_ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
                if reason:
                    r["resolution_reason"] = reason[:500]
                hit = True
            rows.append(r)
    if not hit:
        sys.exit(f"no open finding {fid}")
    with open(FINDINGS, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"{fid} -> {status}")


if __name__ == "__main__":
    main()
