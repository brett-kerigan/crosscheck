"""Crosscheck — task_type derivation + routing table. The ONLY policy module.

task_type is derived from observables (prompt tag, diff paths), never from vibes, and is
stored on the task record and passed to every downstream consumer.
"""
import json
import os
import re

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")

_TAG = re.compile(r"\[tt:([a-z0-9-]+)\]", re.I)


def load_config() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def derive_task_type(prompt: str, changed_paths: list, cwd: str, config: dict) -> str:
    derived = _derive_from_observables(changed_paths, cwd, config)
    m = _TAG.search(prompt or "")
    if m:
        # Escalate-only: an in-band tag may raise the audit level, never
        # lower it below what the observables demand — "[tt:discussion] now edit auth.py" still
        # audits as code-diff. In-band de-escalation was an audit-suppression channel.
        tagged = m.group(1).lower()
        # Only honor a KNOWN task_type, and only to escalate. An unknown tag (typo, junk) is ignored
        # so garbage never propagates into the stored task_type / findings / cost rows.
        if tagged in ROUTING and _rank(tagged) >= _rank(derived):
            return tagged
    return derived


def _rank(task_type: str) -> int:
    plan = ROUTING.get(task_type, ROUTING["code-diff"])
    return plan["mini"] + plan["gemini"]


def _derive_from_observables(changed_paths: list, cwd: str, config: dict) -> str:
    if not changed_paths:
        return "discussion"
    repo_cfg = _repo_config(cwd, config)
    watch = [p.lower() for p in repo_cfg.get("watched_paths", [])]
    results = [p.lower() for p in repo_cfg.get("results_paths", [])]
    lowered = [p.lower().replace("\\", "/") for p in changed_paths]
    if watch and any(any(w in p for w in watch) for p in lowered):
        return "watched-path"
    if results and any(any(w in p for w in results) for p in lowered):
        return "results-finalization"
    config_ext = (".json", ".toml", ".yaml", ".yml", ".ini", ".env", ".cfg")
    doc_ext = (".md", ".rst", ".txt")
    code_ext = (".py", ".js", ".ts", ".sql", ".ps1", ".sh", ".bat")
    if all(p.endswith(doc_ext) for p in lowered):
        return "findings-communication"
    if all(p.endswith(config_ext) for p in lowered):
        return "config-change"
    if any(p.endswith(code_ext) for p in lowered):
        return "code-diff"
    return "code-diff"


def _matched_repo(cwd: str, config: dict):
    """The configured repos.<name> whose name is a PATH SEGMENT of cwd (longest wins), else None.
    Matching on a full path segment (not a raw substring) is what stops a repo named 'app' from
    capturing '.../appendix/...' and silently applying the wrong repo's shadow flag and cap."""
    segs = set((cwd or "").lower().replace("\\", "/").split("/"))
    best = None
    for name in config.get("repos", {}):
        if name.lower() in segs and (best is None or len(name) > len(best)):
            best = name
    return best


def _repo_config(cwd: str, config: dict) -> dict:
    name = _matched_repo(cwd, config)
    return config["repos"][name] if name else {}


def repo_name(cwd: str, config: dict) -> str:
    """Stable label for a repo — the configured repos.<name> matching cwd, else the cwd basename.
    Used to tag cost rows and scope the daily cap to one repo's own spend."""
    name = _matched_repo(cwd, config)
    if name:
        return name
    cwd_norm = (cwd or "").lower().replace("\\", "/")
    return cwd_norm.rstrip("/").rsplit("/", 1)[-1] if cwd_norm else "?"


def cap_for(cwd: str, config: dict) -> float:
    """Daily LIVE-spend cap for this repo: a per-repo repos.<name>.cap_usd override, else the global
    daily_cap_usd. Enforced against this repo's OWN spend (todays_spend by repo), so every live repo
    has an independent daily budget — one churny repo can't starve another's reviews."""
    return float(_repo_config(cwd, config).get("cap_usd", config.get("daily_cap_usd", 3.0)))


# task_type -> seat plan. Seats reference config.json models; gemini rows run only when
# config gemini_enabled is true. "mini" = the OpenAI seat slot (gpt-5.5); "gemini"
# = the Google seat slot (gemini-2.5-pro). Always-on tiers are CROSS-FAMILY (1 OpenAI + 1 Google),
# flag_needs_gemini=True so a flag requires cross-family agreement (by design: reviewer seats must
# be cross-family — same-family pairs share blind spots and their errors correlate).
ROUTING = {
    "code-diff":               {"mini": 1, "gemini": 1, "flag_min": 2, "flag_needs_gemini": True},
    "config-change":           {"mini": 1, "gemini": 1, "flag_min": 2, "flag_needs_gemini": True},
    "findings-communication":  {"mini": 1, "gemini": 1, "flag_min": 2, "flag_needs_gemini": True},
    "watched-path":            {"mini": 3, "gemini": 2, "flag_min": 2, "flag_needs_gemini": True},
    "results-finalization":    {"mini": 3, "gemini": 2, "flag_min": 2, "flag_needs_gemini": True},
    "code-review":             {"mini": 3, "gemini": 2, "flag_min": 2, "flag_needs_gemini": True},
    "discussion":              {"mini": 0, "gemini": 0, "flag_min": 0, "flag_needs_gemini": False},
}


def is_shadow(cwd: str, config: dict) -> bool:
    """Effective shadow setting for a repo. A per-repo override (repos.<name>.shadow) wins over the
    global `shadow` flag — so one repo can go LIVE while every other stays shadow (and vice-versa).
    This is what stops a single global flip from lighting up paid auditing everywhere at once."""
    rc = _repo_config(cwd, config)
    if "shadow" in rc:
        return bool(rc["shadow"])
    return bool(config.get("shadow", False))


def plan_for(task_type: str, config: dict) -> dict:
    plan = dict(ROUTING.get(task_type, ROUTING["code-diff"]))
    if not config.get("gemini_enabled", False):
        plan["gemini"] = 0
        plan["flag_needs_gemini"] = False
    return plan
