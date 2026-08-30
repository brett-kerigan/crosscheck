"""Shared test isolation.

Since Task 9 the findings renderer exists, and two production call sites invoke it with
default paths (resolve._rerender after every successful mutation; commit_hook.run_frontier
after a review batch). Tests that exercise those paths would otherwise read the real
engine data files and write the real engine/findings.html mid-suite — so every test gets
the renderer's defaults pointed into its own tmp_path. Tests that assert on the rendered
page re-point these to their seeded fixtures (a test-body monkeypatch overrides this one).
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import findings_view  # noqa: E402


@pytest.fixture(autouse=True)
def _hermetic_findings_view(tmp_path, monkeypatch):
    monkeypatch.setattr(findings_view, "FINDINGS", str(tmp_path / "fv_findings.jsonl"))
    monkeypatch.setattr(findings_view, "AUDITS_DIR", str(tmp_path / "fv_audits"))
    monkeypatch.setattr(findings_view, "ARTIFACTS", str(tmp_path / "fv_artifacts"))
    monkeypatch.setattr(findings_view, "OUT", str(tmp_path / "fv_findings.html"))
