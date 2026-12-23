"""The README must not claim numbers or settings that the repo doesn't back up."""

import json
import re
import sys
from pathlib import Path

from gateway.config import Settings

ROOT = Path(__file__).parent.parent
README = (ROOT / "README.md").read_text()
sys.path.insert(0, str(ROOT / "loadtest"))

import report  # noqa: E402


def test_performance_numbers_match_the_committed_results():
    results = json.loads(report.newest().read_text())
    assert not results["uncommitted_changes"], "measure committed code, so others can repeat it"
    assert report.render(README, results) == README, "run: python loadtest/report.py --write"


def test_documented_settings_exist():
    known = {f"GATEWAY_{name.upper()}" for name in Settings.model_fields}
    for doc in (README, (ROOT / ".env.example").read_text()):
        assert set(re.findall(r"\bGATEWAY_[A-Z_]+[A-Z]\b", doc)) <= known


def test_links_to_files_work():
    for doc in (ROOT / "README.md", *(ROOT / "docs").glob("*.md")):
        for target in re.findall(r"\]\((?!https?:|#)([^)#]+)", doc.read_text()):
            assert (doc.parent / target).exists(), f"{doc.name} links to missing {target}"
