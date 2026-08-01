"""Regression tests for _fit_to_budget: the truncation-phantom fix.

The review packet must be truncated only at SECTION/line boundaries, never mid-line, so neither
reviewer misreads a budget cut as a syntax error (the documented correlated false-positive).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import seats  # noqa: E402


def _body(out):
    """The retained packet body, with the truncation marker removed. The marker starts with two
    newlines of its own, so splitting on the bracket alone leaves them glued to the body and makes
    any 'ends on a newline' assertion pass for free."""
    return out.split("\n\n[REVIEW PACKET TRUNCATED")[0]


def _sections(n, body_lines=40):
    out = []
    for i in range(n):
        out.append(f"--- CURRENT CONTENT: file{i}.py ---\n")
        for j in range(body_lines):
            out.append(f"line {j} of file {i} with some content xxxxxxxxxxxxxxxxxxxx\n")
    return "".join(out)


def test_under_limit_unchanged():
    s = _sections(1, 5)
    assert seats._fit_to_budget(s, 100000) == s


def test_truncation_appends_note_and_fits():
    s = _sections(20)
    limit = 4000
    out = seats._fit_to_budget(s, limit)
    assert "REVIEW PACKET TRUNCATED" in out
    assert len(out) <= limit, "result (including note) must not exceed the limit"


def test_truncation_cuts_on_line_boundary():
    s = _sections(20)
    out = seats._fit_to_budget(s, 4000)
    shown = _body(out)
    # every retained line is whole: the shown body ends on a newline (no partial line left dangling)
    assert shown.endswith("\n"), "truncation must land on a line boundary, never mid-line"
    # ...and the body must be a GENUINE PREFIX of the input. endswith("\n") alone is too weak: a
    # mid-line slice with a fabricated newline appended would satisfy it while still handing the
    # reviewer a truncated token, which is the phantom this whole function exists to prevent.
    assert s.startswith(shown), "shown body must be an unmodified prefix of the input"


def test_first_line_longer_than_budget_shows_nothing_partial():
    # Pathological input: one enormous single line (a minified file). There is no whole line that
    # fits, so the packet must show NO body rather than a partial line, and must still say so.
    s = "x" * 20000 + "\n"
    out = seats._fit_to_budget(s, 4000)
    shown = _body(out)
    assert shown == "", "a line that cannot fit whole must not be emitted partially"
    assert "REVIEW PACKET TRUNCATED" in out
    assert s.startswith(shown)


def test_multi_section_keeps_whole_sections():
    s = _sections(20)
    out = seats._fit_to_budget(s, 6000)
    shown = _body(out)
    # no line should be a partial of the section-start marker
    for ln in shown.splitlines():
        if "CURRENT CONTENT" in ln:
            assert ln.startswith("--- CURRENT CONTENT: "), "section header must be intact"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("fit-to-budget OK")
