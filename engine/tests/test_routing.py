"""Routing repo-matching: match on a path SEGMENT, not a raw substring.

Regression for the bug where a repo named 'app' would capture '.../appendix/...' and silently apply
the wrong repo's shadow flag and cost cap.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import routing  # noqa: E402

CFG = {"repos": {"app": {"shadow": False, "cap_usd": 9.0},
                 "app-api": {"shadow": True},
                 "other": {}},
       "shadow": True, "daily_cap_usd": 3.0}


def test_segment_match_not_substring():
    assert routing.repo_name("C:/code/app/src", CFG) == "app"
    # 'appendix' contains 'app' as a substring but not as a path segment -> no false match
    assert routing.repo_name("C:/code/appendix/src", CFG) not in ("app", "app-api")


def test_longest_segment_wins():
    assert routing.repo_name("C:/code/app-api/src", CFG) == "app-api"


def test_shadow_override_follows_correct_repo():
    # the live repo 'app' (shadow False) must not be triggered by an unrelated 'appendix' path
    assert routing.is_shadow("C:/code/app/x", CFG) is False
    assert routing.is_shadow("C:/code/appendix/x", CFG) is True   # falls back to global shadow=True
    assert routing.is_shadow("C:/code/app-api/x", CFG) is True    # its own override


def test_cap_follows_correct_repo():
    assert routing.cap_for("C:/code/app/x", CFG) == 9.0
    assert routing.cap_for("C:/code/other/x", CFG) == 3.0  # global default


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("routing OK")
