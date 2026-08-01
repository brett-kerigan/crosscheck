"""Regression tests for the convergence matcher + structured fields.

Locks in the false-alarm fix: two reviewers merge into one convergent finding only if they point at
the SAME PLACE *and* describe the SAME PROBLEM. Run: python engine/tests/test_convergence.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import seats  # noqa: E402


def _r(seat, file=None, func=None, line=None, mech="", dtype=None, subj=None, bug=True):
    return {"seat": seat, "model": seat,
            "parsed": {"bug_found": bug, "location": {"file": file, "function": func, "line": line},
                       "mechanism": mech, "defect_type": dtype, "defect_subject": subj}}


def _conv(results, flag_min=2, needs_gemini=True):
    return seats.convergent_findings(results, flag_min, needs_gemini)


SAME1 = "the comparison operator is reversed so it returns the lower score candidate"
SAME2 = "reversed comparison returns the lower scoring candidate instead of the higher one"
DIFF1 = "rows generator is exhausted because the code iterates twice over the same iterator"
DIFF2 = "denominator excludes negative revenue so the returned shares do not sum to one"


def test_parse_location():
    assert seats.parse_location({"file": "Billing.py", "function": "apply_discount", "line": 21}) == \
        {"file": "billing.py", "function": "apply_discount", "line": 21}
    assert seats.parse_location("billing.py: apply_discount() line 21") == \
        {"file": "billing.py", "function": "apply_discount", "line": 21}
    assert seats.parse_location(None) == {"file": None, "function": None, "line": None}
    assert seats._as_int(True) is None and seats._as_int("line 21-23") == 21  # bool rejected; first int


def test_same_locus():
    A = {"file": "billing.py", "function": "apply_discount", "line": 21}
    assert seats._same_locus(A, {"file": "billing.py", "function": "apply_discount", "line": 99}, 5)   # func
    assert seats._same_locus({"file": "x.py", "function": None, "line": 20},
                             {"file": "x.py", "function": None, "line": 23}, 5)                     # line +/-5
    assert not seats._same_locus({"file": "x.py", "function": None, "line": 20},
                                 {"file": "x.py", "function": None, "line": 40}, 5)                 # too far
    assert not seats._same_locus({"file": "x.py", "function": None, "line": None},
                                 {"file": "x.py", "function": None, "line": None}, 5)               # file alone
    assert not seats._same_locus({"file": "a.py", "function": "f", "line": 1},
                                 {"file": "b.py", "function": "f", "line": 1}, 5)                    # files disagree


def test_same_defect():
    assert seats._same_defect(SAME1, SAME2)        # same problem, different words -> merge
    assert not seats._same_defect(DIFF1, DIFF2)    # different problems -> do NOT merge
    assert not seats._same_defect("", SAME2)       # empty cannot corroborate
    assert seats._same_defect_tagged("incorrect_logic", "comparison", "incorrect_logic", "the comparison op")
    assert not seats._same_defect_tagged("incorrect_logic", "rows", "incorrect_logic", "total == 0")
    assert not seats._same_defect_tagged("incorrect_logic", "rows", "contract_violation", "rows")
    assert not seats._same_defect_tagged(None, "rows", "incorrect_logic", "rows")


def test_convergence_same_place_same_problem():
    g = _conv([_r("mini", "billing.py", "apply_discount", 21, SAME1),
               _r("gemini", "billing.py", "apply_discount", 22, SAME2)])
    assert len(g) == 1 and g[0]["n_convergent"] == 2, "same place+problem should converge"


def test_convergence_same_place_different_problem():
    g = _conv([_r("mini", "revenue_report.py", "revenue_share", 35, DIFF1),
               _r("gemini", "revenue_report.py", "revenue_share", 38, DIFF2)])
    assert g == [], "same place but different problems must NOT be stamped 'both agree'"


def test_convergence_different_places():
    g = _conv([_r("mini", "a.py", "f", 10, SAME1), _r("gemini", "b.py", "g", 10, SAME2)])
    assert g == []


def test_non_bug_claim_ignored():
    g = _conv([_r("mini", "x.py", "f", 5, SAME1), _r("gemini", "x.py", "f", 5, SAME2, bug=False)])
    assert g == [], "a non-bug claim cannot be a convergence partner"


def test_cross_family_required_two_same_family_do_not_flag():
    # Regression: in a multi-seat plan (e.g. 3 OpenAI + 2 Google), two SAME-family seats agreeing
    # must NOT raise a flag. Only one of each family converging is a real cross-family flag.
    two_mini = _conv([_r("mini", "x.py", "f", 5, SAME1), _r("mini", "x.py", "f", 6, SAME2)])
    assert two_mini == [], "two OpenAI seats agreeing must not flag (correlated same-family error)"
    two_gem = _conv([_r("gemini", "x.py", "f", 5, SAME1), _r("gemini", "x.py", "f", 6, SAME2)])
    assert two_gem == [], "two Google seats agreeing must not flag (the multi-seat hole)"
    cross = _conv([_r("mini", "x.py", "f", 5, SAME1), _r("gemini", "x.py", "f", 6, SAME2)])
    assert len(cross) == 1, "one of each family converging IS a valid cross-family flag"
    # with flag_needs_gemini False, same-family agreement is allowed again
    relaxed = seats.convergent_findings(
        [_r("mini", "x.py", "f", 5, SAME1), _r("mini", "x.py", "f", 6, SAME2)], 2, False)
    assert len(relaxed) == 1


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("convergence regression OK")
