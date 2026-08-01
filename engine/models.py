"""Model registry + policy. Seats ask for (family, tier) — never hardcode an ID at a call site.

Prices are per million tokens, ESTIMATES from provider precedent where the live price page hasn't
been checked (flagged `price_est`). The ledger always records raw token counts, so cost can be
recomputed when real prices are confirmed.
"""

REGISTRY = {
    ("google", "max"):      {"id": "gemini-3.1-pro-preview", "in_per_m": 2.00,  "out_per_m": 12.00,  "price_est": True},
    ("google", "standard"): {"id": "gemini-2.5-pro",         "in_per_m": 1.25,  "out_per_m": 10.00,  "price_est": False},
    ("google", "cheap"):    {"id": "gemini-2.5-flash",       "in_per_m": 0.30,  "out_per_m": 2.50,   "price_est": False},
    # Pro tier is intentionally NOT used for verification grids: a single early run cost ~25x a
    # standard-tier run for no measured accuracy gain. Kept in the registry for the record,
    # flagged retired so the router never selects it.
    ("openai", "max"):      {"id": "gpt-5.5-pro",            "in_per_m": 15.00, "out_per_m": 185.00, "price_est": False, "retired": True},
    ("openai", "standard"): {"id": "gpt-5.5",                "in_per_m": 1.25,  "out_per_m": 10.00,  "price_est": True},
    ("openai", "cheap"):    {"id": "gpt-5.4-mini",           "in_per_m": 0.25,  "out_per_m": 2.00,   "price_est": True},
}


def pick(family: str, tier: str = "standard") -> dict:
    """Resolve (family, tier) to a concrete model spec. A tier flagged `retired` is refused rather
    than returned: the flag is the only thing standing between a mis-set config and a 12x-priced
    model, so it has to be enforced here and not just documented in the registry above."""
    spec = REGISTRY[(family, tier)]
    if spec.get("retired"):
        raise ValueError(
            "({}, {}) resolves to {}, which is retired and must not be selected. "
            "Pick another tier.".format(family, tier, spec["id"])
        )
    return {**spec, "family": family, "tier": tier}


def cost_usd(spec: dict, in_tokens: int, out_tokens: int) -> float:
    return round(in_tokens / 1e6 * spec["in_per_m"] + out_tokens / 1e6 * spec["out_per_m"], 6)
