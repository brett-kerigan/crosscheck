"""Regenerate the case-study figures from the anonymized aggregate numbers.

All values are from the one-week live run on a private Python project ("Project X"),
read from that project's own billing ledger and per-turn records. No domain detail,
file names, or dates are included by design.
Run: python docs/make_charts.py
"""
import os
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "img")
os.makedirs(OUT, exist_ok=True)

INK = "#1a1a2e"; ACCENT = "#c1121f"; GOLD = "#e09f3e"; GREEN = "#2a9d8f"; GREY = "#8d99ae"
plt.rcParams.update({"font.size": 11, "axes.edgecolor": INK, "figure.facecolor": "white",
                     "savefig.facecolor": "white"})

# --- per-day spend (anonymized to Day 1..7) ---
days = [f"Day {i}" for i in range(1, 8)]
cost = [3.39, 6.36, 3.77, 9.83, 2.54, 6.26, 2.05]
calls = [40, 71, 43, 100, 25, 73, 19]

fig, ax = plt.subplots(figsize=(8, 4.2))
bars = ax.bar(days, cost, color=ACCENT, width=0.62, zorder=3)
ax.set_ylabel("Reviewer spend (USD)")
ax.set_title("Daily live spend on Project X  ·  $34.21 total / 371 billed reviewer calls",
             fontsize=12, fontweight="bold", color=INK, loc="left")
for b, c, n in zip(bars, cost, calls):
    ax.text(b.get_x() + b.get_width() / 2, c + 0.12, f"${c:.2f}\n{n} calls",
            ha="center", va="bottom", fontsize=8.5, color=INK)
ax.axhline(10, ls="--", lw=1, color=GREY, zorder=2)
ax.text(len(days) - 0.5, 10.15, "$10/day cap", ha="right", va="bottom", fontsize=8.5, color=GREY)
ax.set_ylim(0, 11); ax.grid(axis="y", ls=":", alpha=0.4, zorder=0)
for s in ("top", "right"): ax.spines[s].set_visible(False)
plt.tight_layout(); plt.savefig(os.path.join(OUT, "spend_by_day.png"), dpi=140); plt.close()

# --- convergence funnel ---
stages = [("prompts captured", 604, GREY),
          ("code turns reviewed", 298, INK),
          ("turns with >=1 reviewer alarm", 226, GOLD),
          ("convergent flags (both families agree)", 15, ACCENT),
          ("real defects (post truncation-fix)", 10, GREEN)]
fig, ax = plt.subplots(figsize=(9.2, 4.4))
maxv = 604; n = len(stages)
for i, (label, val, col) in enumerate(stages):
    yy = n - i
    w = val / maxv * 6.2
    ax.barh(yy, w, height=0.6, color=col, zorder=3, left=0)
    ax.text(w + 0.12, yy, f"{val:>3}  {label}", ha="left", va="center",
            fontsize=10.5, color=INK, fontweight="bold", zorder=4)
ax.set_xlim(0, 10); ax.set_ylim(0.4, n + 0.7); ax.axis("off")
ax.set_title("Cross-family convergence funnel", fontsize=13, fontweight="bold", color=INK, loc="left", pad=18)
ax.text(0, n + 0.42, "347 raw single-model alarms  ->  15 convergent flags",
        fontsize=10.5, color=ACCENT, fontweight="bold")
ax.text(0, 0.55, "75.8% raw alarm rate  ->  5.0% convergent flag rate    "
        "(structure, not a smarter model)", ha="left", va="center", fontsize=9.5, color=GREY, style="italic")
plt.tight_layout(); plt.savefig(os.path.join(OUT, "funnel.png"), dpi=140); plt.close()

# --- findings disposition ---
fig, ax = plt.subplots(figsize=(6.6, 4.0))
cats = ["Real - fixed", "Real - open", "Correlated\nfalse positive"]
vals = [5, 5, 5]; cols = [GREEN, GOLD, GREY]
bars = ax.bar(cats, vals, color=cols, width=0.6, zorder=3)
for b, v in zip(bars, vals):
    ax.text(b.get_x() + b.get_width() / 2, v + 0.08, str(v), ha="center", va="bottom", fontweight="bold")
ax.set_ylabel("Convergent flags"); ax.set_ylim(0, 6)
ax.set_title("15 flags by disposition\n10/15 real (67%)  ·  10/10 after the truncation-packet fix",
             fontsize=11.5, fontweight="bold", color=INK, loc="left")
ax.grid(axis="y", ls=":", alpha=0.4, zorder=0)
for s in ("top", "right"): ax.spines[s].set_visible(False)
plt.tight_layout(); plt.savefig(os.path.join(OUT, "findings.png"), dpi=140); plt.close()

print("wrote:", sorted(os.listdir(OUT)))
