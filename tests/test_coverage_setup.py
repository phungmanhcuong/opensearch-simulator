"""The package must be imported after pytest-cov starts, or every module-level line counts as uncovered.

The pytest11 entry point imports the package before pytest-cov starts, so pyproject.toml switches it off for this
repo's own runs. Without that, a change to an import line gets 0 % changed-line coverage in the Sonar job.
"""
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def test_module_level_lines_are_measured(tmp_path):
    pytest.importorskip("pytest_cov", reason="needs pytest-cov: the Sonar job installs it, the plain tests job does not")
    report = tmp_path / "coverage.xml"
    env = {**os.environ, "COVERAGE_FILE": str(tmp_path / ".coverage")}
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--cov=opensearch_simulator",
                          f"--cov-report=xml:{report}", "tests/test_api.py::test_http_round_trip"],
                         cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)
    assert run.returncode == 0, run.stdout[-1500:]
    engine = next(c for c in ET.parse(report).iter("class") if c.get("filename").endswith("engine.py"))
    first = min(engine.iter("line"), key=lambda line: int(line.get("number")))
    assert int(first.get("hits")) > 0, f"engine.py line {first.get('number')} ran before coverage started"
