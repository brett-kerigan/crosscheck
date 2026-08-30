"""Import smoke test: every engine module and hook entry point must import cleanly.

This is the cheap guard that catches a missing dependency before shipping (a hook that imports a
module not in the repo fails only at runtime, which the logic tests never exercise).
"""
import importlib
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

MODULES = ["common", "models", "routing", "seats", "stream", "encyclopedia",
           "prompt_hook", "stop_hook", "session_hook", "canary", "resolve",
           "review_core", "commit_hook", "push_gate", "install_gate", "findings_view"]


def test_all_modules_import():
    for m in MODULES:
        importlib.import_module(m)


def test_hooks_have_main():
    for m in ("prompt_hook", "stop_hook", "session_hook"):
        assert hasattr(importlib.import_module(m), "main"), f"{m} missing main()"


if __name__ == "__main__":
    test_all_modules_import()
    test_hooks_have_main()
    print("imports OK")
