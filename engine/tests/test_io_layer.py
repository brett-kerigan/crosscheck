"""Model/IO client layer tests with mocked HTTP (no network, no spend).

Covers the layer sibling projects shipped bugs in: request dispatch by family, response parsing,
token extraction, cost recording, the config seat-key -> family mapping, and the cost-honesty
fallback when a provider omits usage. These would have caught the config seat-key break and the
missing-usage $0 row.
"""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import seats  # noqa: E402
import models  # noqa: E402
import routing  # noqa: E402

VERDICT = json.dumps({"bug_found": True,
                      "location": {"file": "a.py", "function": "f", "line": 3},
                      "defect_type": "incorrect_logic", "defect_subject": "x",
                      "mechanism": "m", "confidence": "high"})


def _patch(monkey_post, monkey_env=None):
    """Install fakes for _post/_env/_record_cost; return the list of recorded cost rows."""
    recorded = []
    seats._post = monkey_post
    seats._env = monkey_env or (lambda: {"OPENAI_API_KEY": "x", "GEMINI_API_KEY": "y"})
    seats._record_cost = lambda **k: recorded.append(k)
    return recorded


def _openai_body(text=VERDICT, usage={"input_tokens": 100, "output_tokens": 50}):
    return {"output": [{"type": "message", "content": [{"text": text}]}], "usage": usage}


def _gemini_body(text=VERDICT, usage={"promptTokenCount": 100, "candidatesTokenCount": 40,
                                       "thoughtsTokenCount": 10}):
    return {"candidates": [{"content": {"parts": [{"text": text}]}}], "usageMetadata": usage}


def test_openai_seat_parses_and_costs():
    cfg = routing.load_config()
    rec = _patch(lambda url, body, headers, **k: _openai_body())
    out = seats.run_seat("mini", "packet", "t1", cfg)  # 'mini' must resolve via config seats mapping
    assert out["parsed"]["bug_found"] is True
    assert out["in_tokens"] == 100 and out["out_tokens"] == 50
    spec = models.pick("openai", "standard")
    assert out["cost_est_usd"] == models.cost_usd(spec, 100, 50)
    assert rec and rec[0]["seat"] == "mini" and rec[0]["tokens_est"] is False


def test_gemini_seat_parses_and_sums_thought_tokens():
    cfg = routing.load_config()
    rec = _patch(lambda url, body, headers, **k: _gemini_body())
    out = seats.run_seat("gemini", "packet", "t2", cfg)
    assert out["parsed"]["bug_found"] is True
    assert out["in_tokens"] == 100 and out["out_tokens"] == 50  # candidates(40) + thoughts(10)


def test_gemini_safety_blocked_does_not_crash():
    cfg = routing.load_config()
    _patch(lambda url, body, headers, **k: {"candidates": [{"finishReason": "SAFETY"}]})
    out = seats.run_seat("gemini", "packet", "t3", cfg)  # no content/parts -> empty text, no KeyError
    assert out["parsed"] is None


def test_missing_usage_is_flagged_not_silent_zero():
    cfg = routing.load_config()
    rec = _patch(lambda url, body, headers, **k: _openai_body(usage={}))  # no token counts
    out = seats.run_seat("mini", "some packet text", "t4", cfg)
    assert out["cost_est_usd"] > 0, "non-empty response with no usage must not book $0"
    assert rec[0]["tokens_est"] is True, "estimated tokens must be flagged for honesty"


def test_missing_key_raises_clearly():
    cfg = routing.load_config()
    _patch(lambda *a, **k: _openai_body(), monkey_env=lambda: {})
    try:
        seats.run_seat("mini", "p", "t5", cfg)
        assert False, "should have raised on missing key"
    except RuntimeError as e:
        assert "OPENAI_API_KEY" in str(e)


def test_cost_math():
    # per-million prices; 1M in + 1M out for openai/cheap = 0.25 + 2.00
    assert models.cost_usd(models.pick("openai", "cheap"), 1_000_000, 1_000_000) == 0.25 + 2.00
    assert models.cost_usd(models.pick("openai", "cheap"), 0, 0) == 0.0


def test_retired_tier_is_refused():
    # The registry flags the OpenAI pro tier retired because it costs ~12x standard for no measured
    # gain. The flag has to be enforced, not just documented, or a mis-set config spends silently.
    retired = [k for k, v in models.REGISTRY.items() if v.get("retired")]
    assert retired, "expected at least one retired tier in the registry"
    for family, tier in retired:
        try:
            models.pick(family, tier)
            assert False, "pick() should refuse the retired tier ({}, {})".format(family, tier)
        except ValueError as e:
            assert "retired" in str(e)


def test_default_tier_is_not_retired():
    # pick() defaults to a tier; that default must never be a retired (expensive) one.
    for family in {f for f, _ in models.REGISTRY}:
        assert not models.pick(family).get("retired")


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("io layer OK")
