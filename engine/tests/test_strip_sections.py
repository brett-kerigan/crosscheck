import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import common  # noqa: E402

DIFF = ("diff --git a/x.py b/x.py\n+code\n"
        "diff --git a/notes.md b/notes.md\n+prose\n"
        "diff --git a/y.py b/y.py\n+more\n")

def test_strips_ignored_sections():
    out = common.strip_ignored_sections(DIFF, {".md"})
    assert "+code" in out and "+more" in out and "+prose" not in out

def test_noop_on_empty_inputs():
    assert common.strip_ignored_sections("", {".md"}) == ""
    assert common.strip_ignored_sections(DIFF, set()) == DIFF

def test_stop_hook_alias_points_at_common():
    import stop_hook
    assert stop_hook._strip_ignored_sections is common.strip_ignored_sections
