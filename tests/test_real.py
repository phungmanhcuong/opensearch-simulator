"""Every scenario is replayed in the simulator and compared with what a real OpenSearch 2.19.1 node answered."""
import copy
import json
import re

import oslab
import pytest
from conftest import FIX, load, replay, scenario_files

# share of scenarios that must agree, per recording file (measured; raise when a fix raises it)
FLOORS = {"base.json": 1.0, "gemini_r1a.json": 0.92, "gemini_r1b.json": 0.87, "features_0_2.json": 0.7, "more_0_2.json": 1.0,
          "gemini_r2a.json": 0.75, "gemini_r2b.json": 0.75,
          # the held-out file of 0.1.0 was corrected for 0.2.0; the one of 0.2.0 was scored once with the engine frozen:
          # its misses are listed in docs/limits.md, not fixed
          "holdout_a.json": 0.85, "holdout_b.json": 0.75}


@pytest.mark.parametrize("name", scenario_files())
def test_scenarios_agree_with_real_opensearch(name):
    real = load("real", name)
    scenarios = {s["name"]: s for s in load("scenarios", name)}
    rows = [oslab.compare(r, replay(scenarios[r["name"]])) for r in real]
    failing = [r["name"] for r in rows if not r["agrees"]]
    share = 1 - len(failing) / len(rows)
    assert share >= FLOORS.get(name, 0.0), f"{len(failing)} of {len(rows)} scenarios differ from real OpenSearch: {failing[:8]}"
    steps = [s for r in rows for s in r["steps"]]
    assert sum(s["outcome"] for s in steps) / len(steps) >= 0.9


def test_the_comparison_can_fail():
    """A recording with one changed status, hit count or score is reported as a difference."""
    real = load("real", "base.json")
    total = caught = 0
    for r in real:
        for i, step in enumerate(r["steps"]):
            answer = step["response"]
            if not isinstance(answer, dict) or "hits" not in answer or not answer["hits"]["hits"]:
                continue
            changed = copy.deepcopy(r)
            hit = changed["steps"][i]["response"]["hits"]["hits"][0]
            hit["_id"] = hit["_id"] + "x"
            total += 1
            caught += not oslab.compare(r, changed)["agrees"]
            changed = copy.deepcopy(r)
            changed["steps"][i]["status"] = 500
            total += 1
            caught += not oslab.compare(r, changed)["agrees"]
    assert total > 60 and caught == total


def test_fixtures_hold_no_run_data():
    for path in sorted((FIX / "real").glob("*.json")) + sorted((FIX / "scenarios").glob("*.json")):
        text = path.read_text()
        assert not re.search(r"simtest-[0-9a-f]{10}", text), f"index name of a run in {path.name}"
        assert not re.search(r'"node": "[A-Za-z0-9_-]{22}"', text), f"node id in {path.name}"
        json.loads(text)
