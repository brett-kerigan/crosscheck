"""Crosscheck — static findings.html renderer (spec §4, R4).

Read-only over findings.jsonl / audits/ / artifacts/: this module renders, it never
mutates — resolve.py is the sole write path, and the page's only affordance is the
printed, copyable resolve.py command. No server, no JS, no external assets; every
dynamic value passes html.escape (reviewer output derives from attacker-influenceable
code); the write is atomic (tmp + os.replace). CSS and section markup come verbatim
from the approved mockup (guild pilot 2026-08-29-crosscheck-upgrade), mock data
replaced with real rows. Spec: docs/superpowers/specs/2026-08-29-boundary-gate-design.md
"""
import hashlib
import html
import json
import os
import sys
import tempfile

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)
import seats  # noqa: E402

FINDINGS = os.path.join(BASE_DIR, "findings.jsonl")
AUDITS_DIR = os.path.join(BASE_DIR, "audits")
ARTIFACTS = os.path.join(BASE_DIR, "artifacts")
OUT = os.path.join(BASE_DIR, "findings.html")

_STATUS_ORDER = {"open": 0, "duplicate": 1, "resolved": 2, "wontfix": 3}

# Approved mockup's <style>, verbatim (mocknote rule dropped with its span); the final
# `.seat details` rules are the one addition — the spec's raw-report rendering, kept
# in-system (mono, panel, line tokens).
STYLE = """
  :root {
    --ground: #F6F7F6; --panel: #FFFFFF; --panel2: #EFF2F0;
    --ink: #1C2321; --dim: #6C7A76; --line: #D8DEDB;
    --accent: #3A6B6E; --flag: #B33A3A; --flag-bg: #F6E9E9;
    --ok: #3E7A4E; --ok-bg: #E9F1EB; --warn: #8A6D2F; --warn-bg: #F3EDDD;
    --add-bg: #E8F1EA; --add-ink: #2F5E3C; --del-bg: #F4E7E7; --del-ink: #8A3B3B;
    --mono: ui-monospace, "SF Mono", SFMono-Regular, Menlo, Consolas, monospace;
    --ui: -apple-system, system-ui, "Segoe UI", sans-serif;
  }
  @media (prefers-color-scheme: dark) {
    :root:not([data-theme="light"]) {
      --ground: #101413; --panel: #171C1A; --panel2: #1D2422;
      --ink: #D9E0DD; --dim: #8A9792; --line: #2B3330;
      --accent: #6FABAE; --flag: #D97A7A; --flag-bg: #2A1B1B;
      --ok: #7CB98A; --ok-bg: #182319; --warn: #C9A96A; --warn-bg: #262115;
      --add-bg: #16241A; --add-ink: #8FC49C; --del-bg: #291717; --del-ink: #D08C8C;
    }
  }
  :root[data-theme="dark"] {
    --ground: #101413; --panel: #171C1A; --panel2: #1D2422;
    --ink: #D9E0DD; --dim: #8A9792; --line: #2B3330;
    --accent: #6FABAE; --flag: #D97A7A; --flag-bg: #2A1B1B;
    --ok: #7CB98A; --ok-bg: #182319; --warn: #C9A96A; --warn-bg: #262115;
    --add-bg: #16241A; --add-ink: #8FC49C; --del-bg: #291717; --del-ink: #D08C8C;
  }
  body { background: var(--ground); color: var(--ink); font-family: var(--ui);
         font-size: 14px; line-height: 1.5; margin: 0; }
  a { color: var(--accent); }
  a:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  .wrap { max-width: 980px; margin: 0 auto; padding: 24px 20px 56px; }
  .eyebrow { font-family: var(--ui); font-size: 11px; letter-spacing: 0.09em;
             text-transform: uppercase; color: var(--dim); }
  header.page { display: flex; flex-wrap: wrap; align-items: baseline; gap: 10px 16px;
                border-bottom: 1px solid var(--line); padding-bottom: 14px; }
  header.page h1 { font-family: var(--mono); font-size: 17px; font-weight: 600;
                   letter-spacing: 0.02em; margin: 0; }
  .healthline { font-family: var(--mono); font-size: 12px; color: var(--dim); flex: 1 1 100%; }
  .chip { display: inline-block; font-family: var(--mono); font-size: 11px; padding: 2px 8px;
          border-radius: 3px; border: 1px solid var(--line); background: var(--panel2); }
  .chip.gate-ok { color: var(--ok); border-color: var(--ok); background: var(--ok-bg); }
  .chip.open { color: var(--flag); border-color: var(--flag); background: var(--flag-bg); font-weight: 600; }
  .chip.resolved { color: var(--ok); background: var(--ok-bg); }
  .chip.dup { color: var(--warn); background: var(--warn-bg); }
  .counts { font-family: var(--mono); font-size: 12px; color: var(--dim); }
  .counts b { color: var(--flag); }

  section { margin-top: 28px; }
  section > .eyebrow { display: block; margin-bottom: 8px; }
  .tablewrap { overflow-x: auto; border: 1px solid var(--line); border-radius: 4px; background: var(--panel); }
  table { border-collapse: collapse; width: 100%; font-family: var(--mono); font-size: 12.5px; }
  th { text-align: left; font-family: var(--ui); font-size: 11px; letter-spacing: 0.07em;
       text-transform: uppercase; color: var(--dim); font-weight: 600;
       padding: 8px 12px; border-bottom: 1px solid var(--line); white-space: nowrap; }
  td { padding: 8px 12px; border-bottom: 1px solid var(--line); white-space: nowrap;
       font-variant-numeric: tabular-nums; }
  tr:last-child td { border-bottom: none; }
  tr.is-open td { background: var(--flag-bg); }

  .card { border: 1px solid var(--line); border-radius: 4px; background: var(--panel); margin-top: 10px; }
  .card > div { padding: 14px 16px; border-bottom: 1px solid var(--line); }
  .card > div:last-child { border-bottom: none; }
  .metagrid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
              gap: 10px 18px; font-family: var(--mono); font-size: 12.5px; }
  .metagrid .k { display: block; font-family: var(--ui); font-size: 10.5px; letter-spacing: 0.07em;
                 text-transform: uppercase; color: var(--dim); margin-bottom: 2px; }

  .converge { display: flex; flex-wrap: wrap; align-items: center; gap: 10px 14px; background: var(--flag-bg); }
  .badge { font-family: var(--mono); font-weight: 700; font-size: 12.5px; color: var(--flag);
           border: 1.5px solid var(--flag); border-radius: 3px; padding: 3px 10px; letter-spacing: 0.04em; }
  .converge .rule { font-size: 12px; color: var(--dim); flex: 1 1 320px; }

  pre.diff { margin: 0; font-family: var(--mono); font-size: 12.5px; line-height: 1.55;
             overflow-x: auto; background: var(--panel2); border-radius: 3px; padding: 10px 0; }
  pre.diff span { display: block; padding: 0 12px; white-space: pre; }
  .ln-add { background: var(--add-bg); color: var(--add-ink); }
  .ln-del { background: var(--del-bg); color: var(--del-ink); }
  .ln-meta { color: var(--accent); }
  .ln-trunc { color: var(--warn); background: var(--warn-bg); font-style: italic; }

  .seats { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
  @media (max-width: 720px) { .seats { grid-template-columns: 1fr; } }
  .seat { border: 1px solid var(--line); border-radius: 3px; background: var(--panel2);
          padding: 12px 14px; min-width: 0; }
  .seat h3 { margin: 0 0 8px; font-family: var(--ui); font-size: 11px; letter-spacing: 0.08em;
             text-transform: uppercase; color: var(--accent); font-weight: 700; }
  .seat dl { margin: 0; font-family: var(--mono); font-size: 12px; }
  .seat dt { float: left; clear: left; width: 92px; color: var(--dim); }
  .seat dd { margin: 0 0 4px 100px; overflow-wrap: break-word; }
  .seat .mech { font-family: var(--ui); font-size: 13px; margin: 8px 0 0; clear: both;
                border-top: 1px dashed var(--line); padding-top: 8px; }
  .seat .stats { clear: both; margin-top: 8px; font-family: var(--mono); font-size: 11px;
                 color: var(--dim); font-variant-numeric: tabular-nums; }

  .resolve p { margin: 0 0 8px; color: var(--dim); font-size: 13px; }
  .cmd { font-family: var(--mono); font-size: 12.5px; background: var(--panel2);
         border: 1px solid var(--line); border-radius: 3px; padding: 7px 10px;
         margin-top: 6px; overflow-x: auto; white-space: pre; user-select: all; }
  footer { margin-top: 30px; font-family: var(--mono); font-size: 11px; color: var(--dim); }

  .seat details { margin-top: 8px; clear: both; }
  .seat details summary { cursor: pointer; font-family: var(--mono); font-size: 11px;
                          color: var(--dim); }
  .seat details pre { margin: 6px 0 0; font-family: var(--mono); font-size: 11px;
                      white-space: pre-wrap; overflow-wrap: anywhere; background: var(--panel);
                      border: 1px solid var(--line); border-radius: 3px; padding: 8px 10px;
                      max-height: 260px; overflow: auto; }
"""

FOOTER = ("<footer>generated by engine/findings_view.py · regenerated after each review "
          "batch and each resolve.py write · static file, no scripts, no network</footer>")

RULE_TEXT = ("Flag rule: both families independently reported a defect at the same place "
             "(<code>_same_locus</code>) with the same problem (<code>_same_defect</code>). "
             "This panel restates the stored verdict; it never recomputes it.")


def _esc(v):
    return html.escape(str(v if v is not None else ""))


def _load_rows(path):
    rows = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue  # a torn line must not blank the whole page
    return rows


def _chip(status, dup_of=None):
    s = (status or "?").lower()
    if s == "open":
        return '<span class="chip open">OPEN</span>'
    if s == "duplicate":
        return f'<span class="chip dup">DUP → {_esc(dup_of or "?")}</span>'
    if s == "resolved":
        return '<span class="chip resolved">RESOLVED</span>'
    if s == "wontfix":
        return '<span class="chip dup">WONTFIX</span>'
    return f'<span class="chip">{_esc(status)}</span>'


def _seat_family(seat):
    """Human family label for a seat key, from config; falls back to the seat name."""
    try:
        import routing
        fam = (routing.load_config().get("seats", {}).get(seat, {}) or {}).get("family", "")
        return {"openai": "OpenAI", "google": "Google"}.get(fam, fam) or str(seat)
    except Exception:
        return str(seat)


def _health_text():
    try:
        import session_hook
        return session_hook._health_line()
    except Exception:
        return "health: unavailable"


def _gate_chips():
    """Per-repo gate status from the engine-side registry — a QUIET hash check (no
    stream emits, no health stamping: rendering must have no side effects beyond the
    page itself; commit_hook.verify_gate owns the loud path)."""
    try:
        import install_gate
        with open(install_gate.GATE_INSTALLS, encoding="utf-8") as f:
            reg = json.load(f)
    except Exception:
        reg = {}
    if not reg:
        return '<span class="chip">gate: not installed</span>'
    chips = []
    for root, entry in sorted(reg.items()):
        try:
            with open(install_gate.hook_path(root), "rb") as f:
                ok = hashlib.sha256(f.read()).hexdigest() == (entry or {}).get("shim_sha256")
        except OSError:
            ok = False  # deleted shim reads as tamper, matching commit_hook.verify_gate
        name = _esc(os.path.basename(root.rstrip("/\\")) or root)
        chips.append(f'<span class="chip gate-ok">gate: {name} ✓</span>' if ok
                     else f'<span class="chip open">gate: {name} TAMPER ⚠</span>')
    return " ".join(chips)


def _header(rows):
    n = {s: sum(1 for r in rows if r.get("status") == s)
         for s in ("open", "duplicate", "resolved", "wontfix")}
    counts = (f'<span class="counts"><b>{n["open"]} open</b> · {n["duplicate"]} duplicate · '
              f'{n["resolved"]} resolved · {n["wontfix"]} wontfix</span>')
    return ('<header class="page">\n'
            '  <h1>crosscheck · findings</h1>\n'
            f'  {_gate_chips()}\n'
            f'  {counts}\n'
            f'  <span class="healthline">{_esc(_health_text())}</span>\n'
            '</header>')


def render_index(rows):
    trs = []
    for r in rows:
        fid = _esc(r.get("finding_id", "?"))
        cls = ' class="is-open"' if r.get("status") == "open" else ""
        mech = r.get("mechanism") or ""
        mech = _esc(mech[:60] + ("…" if len(mech) > 60 else ""))
        trs.append(
            f'      <tr{cls}>\n'
            f'        <td><a href="#{fid}">{fid}</a></td>'
            f'<td>{_chip(r.get("status"), r.get("dup_of"))}</td>\n'
            f'        <td>{_esc(r.get("trigger") or "turn")}</td>'
            f'<td>{_esc((r.get("commit") or "")[:7]) or "—"}</td>'
            f'<td>{_esc(r.get("location", ""))}</td>\n'
            f'        <td>{mech}</td><td>{_esc("+".join(r.get("seats") or []))}</td>'
            f'<td>{_esc(r.get("ts", ""))}</td>\n'
            '      </tr>')
    return ('  <section>\n'
            '    <span class="eyebrow">Findings — open first</span>\n'
            '    <div class="tablewrap"><table>\n'
            '      <tr><th>id</th><th>status</th><th>trigger</th><th>commit</th>'
            '<th>location</th><th>mechanism</th><th>seats</th><th>ts</th></tr>\n'
            + "\n".join(trs) +
            '\n    </table></div>\n'
            '  </section>')


def _diff_html(text):
    """Line-classed rendering of the persisted artifact — the exact stored text, never a
    re-diff. Class by prefix: +/- hunks, diff/@@ metadata, and the seats._fit_to_budget
    truncation marker (rendered loud so a budget cut is never mistaken for the change)."""
    spans = []
    for ln in text.splitlines():
        if ln.startswith("diff --git") or ln.startswith("@@"):
            cls = "ln-meta"
        elif ln.startswith("[REVIEW PACKET TRUNCATED") or ln.startswith("⋯"):
            cls = "ln-trunc"
        elif ln.startswith("+"):
            cls = "ln-add"
        elif ln.startswith("-"):
            cls = "ln-del"
        else:
            cls = None
        body = _esc(ln) or " "
        spans.append(f'<span class="{cls}">{body}</span>' if cls else f"<span>{body}</span>")
    return '<pre class="diff">' + "".join(spans) + "</pre>"


def _seat_card(result):
    parsed = result.get("parsed")
    seat = result.get("seat", "?")
    kv = [("model", result.get("model", "?"))]
    if result.get("error"):
        kv.append(("error", result["error"]))
    if parsed is not None:
        kv += [("bug_found", parsed.get("bug_found")),
               ("location", seats.location_str(parsed.get("location"))),
               ("defect", " / ".join(str(x) for x in (parsed.get("defect_type"),
                                                      parsed.get("defect_subject")) if x) or "—"),
               ("confidence", parsed.get("confidence", "—"))]
    dl = "".join(f"<dt>{_esc(k)}</dt><dd>{_esc(v)}</dd>" for k, v in kv)
    if result.get("error"):
        mech = "seat errored — no verdict"
    elif parsed is None:
        mech = "no parseable verdict"
    elif parsed.get("bug_found"):
        mech = parsed.get("mechanism", "")
    else:
        mech = "clean (no bug)"
    stats = ""
    if "in_tokens" in result or "out_tokens" in result:
        cost = result.get("cost_est_usd")
        cost_s = f" · ${cost:.3f}" if isinstance(cost, (int, float)) else ""
        stats = (f'<div class="stats">{_esc(result.get("in_tokens", 0))} in / '
                 f'{_esc(result.get("out_tokens", 0))} out tok{cost_s}</div>')
    raw = result.get("raw")
    raw_html = (f"<details><summary>raw report</summary><pre>{_esc(raw)}</pre></details>"
                if raw else "")
    return ('<div class="seat">\n'
            f'  <h3>{_esc(_seat_family(seat))} seat · {_esc(seat)}</h3>\n'
            f'  <dl>{dl}</dl>\n'
            f'  <p class="mech">{_esc(mech)}</p>\n'
            f'  {stats}{raw_html}\n'
            '</div>')


def _meta_item(k, v_html):
    return f'<span><span class="k">{_esc(k)}</span>{v_html}</span>'


def _resolution_html(row):
    fid = row.get("finding_id", "?")
    status = row.get("status")
    if status == "open":
        repo = row.get("repo_root", "?")
        cmd_resolve = _esc(f"python engine/resolve.py {fid}")
        cmd_wontfix = _esc(f'python engine/resolve.py {fid} wontfix "<reason>"')
        cmd_override = _esc(f'python engine/resolve.py override {repo} "<reason>"')
        return ('<div class="resolve">\n'
                '  <span class="eyebrow">Resolution</span>\n'
                '  <p>No resolution recorded. This page never writes — act through '
                '<code>resolve.py</code> (the sole write path); the page regenerates after '
                'it succeeds. This finding blocks <code>git push</code> in this repo until '
                'resolved, wontfixed, or overridden.</p>\n'
                f'  <div class="cmd">{cmd_resolve}</div>\n'
                f'  <div class="cmd">{cmd_wontfix}</div>\n'
                f'  <div class="cmd">{cmd_override}</div>\n'
                '</div>')
    if status == "duplicate":
        body = f'Duplicate of <code>{_esc(row.get("dup_of", "?"))}</code> — recorded, never silent.'
    else:
        who = _esc(row.get("resolved_by", "?"))
        ts = _esc(row.get("resolved_ts", "?"))
        reason = row.get("resolution_reason")
        body = f"Marked <b>{_esc(status)}</b> by {who} at {ts}."
        if reason:
            body += f" Reason: {_esc(reason)}"
    return ('<div class="resolve">\n'
            '  <span class="eyebrow">Resolution</span>\n'
            f'  <p>{body}</p>\n'
            '</div>')


def render_finding(row, audit, artifact_text):
    fid = _esc(row.get("finding_id", "?"))
    meta = [_meta_item("finding", f'{fid} {_chip(row.get("status"), row.get("dup_of"))}'),
            _meta_item("repo", _esc(row.get("repo_root", row.get("cwd", "?")))),
            _meta_item("trigger", _esc(row.get("trigger") or "turn")),
            _meta_item("commit", _esc((row.get("commit") or "")[:12]) or "—"),
            _meta_item("patch-id", (_esc(row.get("patch_id", "")[:12]) + "…")
                       if row.get("patch_id") else "—"),
            _meta_item("task_type", _esc(row.get("task_type", "?"))),
            _meta_item("reviewed", _esc(row.get("ts", "?")))]
    if row.get("dup_of"):
        meta.append(_meta_item("dup of", _esc(row["dup_of"])))
    seat_names = row.get("seats") or []
    seat_line = " + ".join(f"{_esc(s)} ({_esc(_seat_family(s))})" for s in seat_names)
    esc_note = ""
    if audit and audit.get("singleton_escalated"):
        esc_note = (f' · singleton escalated → +{_esc(audit.get("escalation_seat", "?"))} seat')
    converge = ('<div class="converge">\n'
                '  <span class="badge">CROSS-FAMILY FLAG</span>\n'
                f'  <span style="font-family: var(--mono); font-size:12.5px;">n_convergent = '
                f'{_esc(row.get("n_convergent", "?"))} · seats: {seat_line}{esc_note}</span>\n'
                f'  <span class="rule">{RULE_TEXT}</span>\n'
                '</div>')
    if artifact_text is not None:
        change = _diff_html(artifact_text)
    elif row.get("artifact_path"):
        change = (f'<p style="margin:0; color: var(--dim);">persisted artifact missing: '
                  f'<code>{_esc(row["artifact_path"])}</code></p>')
    else:
        change = ('<p style="margin:0; color: var(--dim);">artifact not persisted by the '
                  'per-turn mode — the stored verdict below is the record.</p>'
                  f'<p style="margin:8px 0 0; font-family: var(--mono); font-size:12.5px;">'
                  f'{_esc(row.get("location", "?"))} — {_esc(row.get("mechanism", ""))}</p>')
    if audit and audit.get("results"):
        cards = "\n".join(_seat_card(r) for r in audit["results"])
        seats_html = f'<div class="seats" style="margin-top:8px;">\n{cards}\n</div>'
    else:
        seats_html = (f'<p style="margin:0; color: var(--dim);">audit record not found for '
                      f'task <code>{_esc(row.get("task_id", "?"))}</code></p>')
    return (f'  <section id="{fid}">\n'
            '    <span class="eyebrow">Finding detail</span>\n'
            '    <div class="card">\n'
            f'      <div class="metagrid">{"".join(meta)}</div>\n'
            f'      {converge}\n'
            '      <div>\n'
            '        <span class="eyebrow">The change — exactly what both reviewers saw '
            '(scrubbed, capped)</span>\n'
            f'        {change}\n'
            '      </div>\n'
            '      <div>\n'
            '        <span class="eyebrow">Seat reports — verbatim, side by side</span>\n'
            f'        {seats_html}\n'
            '      </div>\n'
            f'      {_resolution_html(row)}\n'
            '    </div>\n'
            '  </section>')


def _read_audit(audits_dir, task_id):
    try:
        with open(os.path.join(audits_dir, task_id + ".json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _read_artifact(row, artifacts_dir):
    p = row.get("artifact_path")
    if not p:
        return None
    if not os.path.isabs(p):
        p = os.path.join(artifacts_dir, os.path.basename(p))
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def render(findings_path=None, audits_dir=None, artifacts_dir=None, out_path=None):
    """Build findings.html and write it atomically. All-default args: this exact call
    shape is resolve._rerender()'s contract and run_frontier's."""
    findings_path = findings_path or FINDINGS
    audits_dir = audits_dir or AUDITS_DIR
    artifacts_dir = artifacts_dir or ARTIFACTS
    out_path = out_path or OUT
    rows = _load_rows(findings_path)
    rows.sort(key=lambda r: r.get("ts", ""), reverse=True)  # newest first…
    rows.sort(key=lambda r: _STATUS_ORDER.get(r.get("status"), 9))  # …open group first (stable)
    details = "\n".join(render_finding(r, _read_audit(audits_dir, r.get("task_id", "")),
                                       _read_artifact(r, artifacts_dir)) for r in rows)
    page = ("<title>Crosscheck Findings</title>\n"
            f"<style>{STYLE}</style>\n"
            '<div class="wrap">\n'
            f"  {_header(rows)}\n"
            f"{render_index(rows)}\n"
            f"{details}\n"
            f"  {FOOTER}\n"
            "</div>\n")
    # Unique same-directory temp file (mkstemp), then atomic replace: two concurrent
    # renderers sharing one fixed ".tmp" name could torn-write or unlink each other's
    # half-written page; with per-call names the loser merely overwrites the winner's
    # finished page with its own equally-finished one.
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(out_path) or ".",
                               prefix=os.path.basename(out_path) + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(page)
        os.replace(tmp, out_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return page


if __name__ == "__main__":
    render()
    print(f"rendered {OUT}")
