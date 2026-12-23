"""Every scenario is replayed in the simulator of each version and compared with what a real OpenSearch node of that
version answered (2.18.0, 2.19.8 and 3.10.1).

Written as stories (mockkit): Given / When / Then."""
import copy
import json
import re

import oslab
import pytest
from conftest import FIX, VERSIONS, load, replay, scenario_files
from mockkit.story import feature

pytestmark = feature("Agreement with real OpenSearch")

# share of scenarios that must agree, per recording file, on 2.18, 2.19 and 3.10 (measured; raise when a fix raises it).
# What each file scored on the code that had not seen it is in docs/limits.md; what still differs is listed there too.
SHARES = {
    "base.json": (1.0, 1.0, 1.0),
    "everyday_0_5.json": (0.8, 0.8, 0.8),
    "features_0_2.json": (1.0, 1.0, 1.0),
    "features_0_4.json": (1.0, 1.0, 1.0),
    "gemini_r1a.json": (1.0, 1.0, 1.0),
    "gemini_r1b.json": (1.0, 1.0, 1.0),
    "gemini_r2a.json": (1.0, 1.0, 1.0),
    "gemini_r2b.json": (0.95, 0.95, 0.97),
    "holdout_a.json": (1.0, 1.0, 1.0),
    "holdout_b.json": (0.95, 0.95, 0.95),
    "holdout_r5.json": (0.96, 0.96, 0.96),
    "limits_0_5.json": (0.84, 0.84, 0.84),
    "more_0_2.json": (1.0, 1.0, 1.0),
    "p4_os_h1.json": (0.97, 0.97, 0.94),
    "p4_os_r1a.json": (0.97, 0.97, 0.94),
    "p4_os_r1b.json": (1.0, 1.0, 1.0),
    "p4_os_r2a.json": (0.94, 0.94, 0.92),
    "second_0_5.json": (1.0, 1.0, 1.0),
}
FLOORS = {(version, name): share for name, shares in SHARES.items() for version, share in zip(VERSIONS, shares)}


@pytest.mark.parametrize("version,name", [(v, n) for v in VERSIONS for n in scenario_files()])
def test_scenarios_agree_with_real_opensearch(story, version, name):
    """The simulator answers the recorded scenarios as a real OpenSearch node did."""
    story.given(f"the scenarios of {name}, as a real OpenSearch {version} node answered them")
    real = load(f"real@{version}", name)
    scenarios = {s["name"]: s for s in load("scenarios", name)}

    with story.when(f"each scenario is replayed on a fresh OpenSearch {version} simulator") as replayed:
        replayed.value = [oslab.compare(r, replay(scenarios[r["name"]], version)) for r in real]

    rows = replayed.value
    failing = [r["name"] for r in rows if not r["agrees"]]
    floor = FLOORS[version, name]
    with story.then(f"at least {floor:.0%} of the scenarios agree with the real node"):
        share = 1 - len(failing) / len(rows)
        assert share >= floor, f"{version}: {len(failing)} of {len(rows)} scenarios differ from real OpenSearch: {failing[:8]}"
    steps = [s for r in rows for s in r["steps"]]
    with story.then("at least 90% of the requests end the same way (status and error type)"):
        assert sum(s["outcome"] for s in steps) / len(steps) >= 0.9


def test_the_comparison_can_fail(story):
    """The comparison is not blind: one changed status or hit is reported as a difference."""
    story.given("the base recordings of a real OpenSearch 3.10 node")
    real = load("real@3.10", "base.json")

    with story.when("each recorded search is changed in turn and compared with the original") as compared:
        total = caught = 0
        for r in real:
            for i, step in enumerate(r["steps"]):
                answer = step["response"]
                if not isinstance(answer, dict) or "hits" not in answer or not answer["hits"]["hits"]:
                    continue
                for change in ("id", "status"):
                    changed = copy.deepcopy(r)
                    if change == "id":
                        changed["steps"][i]["response"]["hits"]["hits"][0]["_id"] += "x"
                    else:
                        changed["steps"][i]["status"] = 500
                    total += 1
                    caught += not oslab.compare(r, changed)["agrees"]
        compared.value = (total, caught)

    with story.then("every change is caught, over more than 60 changes"):
        total, caught = compared.value
        assert total > 60 and caught == total


def test_fixtures_hold_no_run_data(story):
    """A recording can be published: it names no index and no node of the run it came from."""
    story.given("every scenario file and recording")
    paths = sorted(FIX.glob("real@*/*.json")) + sorted((FIX / "scenarios").glob("*.json"))
    with story.when("they are searched for index names of a run and node ids") as searched:
        searched.value = [p.name for p in paths if re.search(
            r'simtest-[0-9a-f]{10}|"node": "[A-Za-z0-9_-]{22}"', p.read_text()) or json.loads(p.read_text()) is None]
    with story.then("none is found, and every file is valid JSON"):
        assert paths and searched.value == []
