import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import oslab  # noqa: E402

from opensearch_simulator import Simulator  # noqa: E402

FIX = HERE / "fixtures"
sys.setrecursionlimit(20000)          # a recorded scenario holds JSON nested 1000+ deep


VERSIONS = ("2.18", "2.19", "3.10")


def scenario_files() -> list:
    return sorted(p.name for p in (FIX / "real@3.10").glob("*.json"))


def replay(scenario: dict, version: str = "3.10") -> dict:
    """Run one scenario in a fresh simulator of a version and return its masked recording."""
    return oslab.mask(oslab.run(scenario, Simulator(version=version).request))


def load(kind: str, name: str) -> list:
    return json.loads((FIX / kind / name).read_text())


@pytest.fixture()
def sim():
    with Simulator() as s:
        yield s

# pyproject addopts switch the pytest11 entry point off here (so coverage sees the package imported), so the
# fixtures are loaded below; PLUGIN_INSTALLED tells test_docs whether a plain pytest run gets them
import importlib.metadata as _md  # noqa: E402

PLUGIN_INSTALLED = any(ep.value == "opensearch_simulator.pytest_plugin" for ep in _md.entry_points(group="pytest11"))
pytest_plugins = ["opensearch_simulator.pytest_plugin"]
