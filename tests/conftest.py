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


def scenario_files() -> list:
    return sorted(p.name for p in (FIX / "real").glob("*.json"))


def replay(scenario: dict) -> dict:
    """Run one scenario in a fresh simulator and return its masked recording."""
    return oslab.mask(oslab.run(scenario, Simulator().request))


def load(kind: str, name: str) -> list:
    return json.loads((FIX / kind / name).read_text())


@pytest.fixture()
def sim():
    with Simulator() as s:
        yield s
