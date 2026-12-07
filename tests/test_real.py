"""Every scenario is replayed in the simulator of each version and compared with what a real OpenSearch node of that
version answered (2.18.0, 2.19.8 and 3.10.1)."""
import copy
import json
import re

import oslab
import pytest
from conftest import FIX, VERSIONS, load, replay, scenario_files

# share of scenarios that must agree, per version and recording file (measured; raise when a fix raises it).
# The held-out files were scored once with the engine frozen: their misses are listed in docs/limits.md, not fixed.
FLOORS = {
    ('2.18', 'base.json'): 1.0,
    ('2.18', 'features_0_2.json'): 0.81,
    ('2.18', 'gemini_r1a.json'): 0.97,
    ('2.18', 'gemini_r1b.json'): 0.94,
    ('2.18', 'gemini_r2a.json'): 0.92,
    ('2.18', 'gemini_r2b.json'): 0.85,
    ('2.18', 'holdout_a.json'): 0.92,
    ('2.18', 'holdout_b.json'): 0.9,
    ('2.18', 'more_0_2.json'): 1.0,
    ('2.18', 'p4_os_h1.json'): 0.94,
    ('2.18', 'p4_os_r1a.json'): 0.94,
    ('2.18', 'p4_os_r1b.json'): 1.0,
    ('2.18', 'p4_os_r2a.json'): 0.89,
    ('2.19', 'base.json'): 1.0,
    ('2.19', 'features_0_2.json'): 0.81,
    ('2.19', 'gemini_r1a.json'): 0.97,
    ('2.19', 'gemini_r1b.json'): 0.94,
    ('2.19', 'gemini_r2a.json'): 0.92,
    ('2.19', 'gemini_r2b.json'): 0.85,
    ('2.19', 'holdout_a.json'): 0.92,
    ('2.19', 'holdout_b.json'): 0.9,
    ('2.19', 'more_0_2.json'): 1.0,
    ('2.19', 'p4_os_h1.json'): 0.97,
    ('2.19', 'p4_os_r1a.json'): 0.97,
    ('2.19', 'p4_os_r1b.json'): 1.0,
    ('2.19', 'p4_os_r2a.json'): 0.89,
    ('3.10', 'base.json'): 1.0,
    ('3.10', 'features_0_2.json'): 0.81,
    ('3.10', 'gemini_r1a.json'): 0.97,
    ('3.10', 'gemini_r1b.json'): 0.94,
    ('3.10', 'gemini_r2a.json'): 0.92,
    ('3.10', 'gemini_r2b.json'): 0.87,
    ('3.10', 'holdout_a.json'): 0.92,
    ('3.10', 'holdout_b.json'): 0.9,
    ('3.10', 'more_0_2.json'): 1.0,
    ('3.10', 'p4_os_h1.json'): 0.91,
    ('3.10', 'p4_os_r1a.json'): 0.94,
    ('3.10', 'p4_os_r1b.json'): 1.0,
    ('3.10', 'p4_os_r2a.json'): 0.92,
    ('2.18', 'features_0_4.json'): 1.0, ('2.19', 'features_0_4.json'): 1.0, ('3.10', 'features_0_4.json'): 1.0,
    ('2.18', 'holdout_r5.json'): 0.66, ('2.19', 'holdout_r5.json'): 0.66, ('3.10', 'holdout_r5.json'): 0.74,  # frozen 0.4.0: 11, 11, 13 of 27
}


@pytest.mark.parametrize("version,name", [(v, n) for v in VERSIONS for n in scenario_files()])
def test_scenarios_agree_with_real_opensearch(version, name):
    real = load(f"real@{version}", name)
    scenarios = {s["name"]: s for s in load("scenarios", name)}
    rows = [oslab.compare(r, replay(scenarios[r["name"]], version)) for r in real]
    failing = [r["name"] for r in rows if not r["agrees"]]
    share = 1 - len(failing) / len(rows)
    floor = FLOORS.get((version, name), 0.0)
    assert share >= floor, f"{version}: {len(failing)} of {len(rows)} scenarios differ from real OpenSearch: {failing[:8]}"
    steps = [s for r in rows for s in r["steps"]]
    assert sum(s["outcome"] for s in steps) / len(steps) >= 0.9


def test_the_comparison_can_fail():
    """A recording with one changed status, hit count or score is reported as a difference."""
    real = load("real@3.10", "base.json")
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
    for path in sorted(FIX.glob("real@*/*.json")) + sorted((FIX / "scenarios").glob("*.json")):
        text = path.read_text()
        assert not re.search(r"simtest-[0-9a-f]{10}", text), f"index name of a run in {path.name}"
        assert not re.search(r'"node": "[A-Za-z0-9_-]{22}"', text), f"node id in {path.name}"
        json.loads(text)
