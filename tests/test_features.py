"""What 0.5.0 added, as code meets it: addresses, dates, dynamic templates, highlighting, scripts, pipelines, scores.

Written as stories (mockkit): Given / When / Then. Every expected value was read from a real OpenSearch 3.10.1 node."""
import pytest
from mockkit.story import feature

from opensearch_simulator import Simulator

pytestmark = feature("Fields, scripts, highlighting and scores")


def index(properties=None, docs=(), **body):
    sim = Simulator()
    assert sim.request("PUT", "/i", {**body, "mappings": {**body.get("mappings", {}), "properties": properties or {}}})[0] == 200
    for n, doc in enumerate(docs, 1):
        assert sim.request("PUT", f"/i/_doc/{n}", doc)[0] == 201
    return sim


def search(sim, **body):
    status, answer = sim.request("POST", "/i/_search", body)
    assert status == 200, answer
    return answer


def ids(answer):
    return [h["_id"] for h in answer["hits"]["hits"]]


def test_addresses_are_found_by_network(story):
    """Access logs with an ip field can be searched by network and sorted by address, not by text."""
    story.given("log lines from 10.0.0.200, 10.0.0.7 and 192.168.1.5")
    sim = index({"from": {"type": "ip"}}, [{"from": "10.0.0.200"}, {"from": "10.0.0.7"}, {"from": "192.168.1.5"}])
    with story.when("the network 10.0.0.0/24 is searched, and all lines are sorted by address"):
        inside = search(sim, query={"term": {"from": "10.0.0.0/24"}})
        ordered = search(sim, sort=[{"from": "asc"}])
    with story.then("the two lines of that network are found"):
        assert ids(inside) == ["1", "2"]
    with story.then("10.0.0.7 sorts before 10.0.0.200"):
        assert [h["sort"][0] for h in ordered["hits"]["hits"]] == ["10.0.0.7", "10.0.0.200", "192.168.1.5"]


def test_a_bad_address_is_refused(story):
    """A value that is no address fails when it is written, with the node's words."""
    story.given("an index with an ip field")
    sim = index({"from": {"type": "ip"}})
    with story.when("a document with a host name is written") as write:
        write.value = sim.request("PUT", "/i/_doc/1", {"from": "not-an-ip"})
    with story.then("the answer is 400 and names the value"):
        status, body = write.value
        assert status == 400 and body["error"]["caused_by"]["reason"] == "'not-an-ip' is not an IP string literal."


def test_dates_are_read_in_the_format_of_the_field(story):
    """A field with its own date format takes, compares and shows dates in that format."""
    story.given("a field of format dd/MM/yyyy with two dates")
    sim = index({"d": {"type": "date", "format": "dd/MM/yyyy"}}, [{"d": "15/03/2024"}, {"d": "09/04/2024"}])
    with story.when("dates from April on are searched, and the latest is asked for"):
        found = search(sim, query={"range": {"d": {"gte": "01/04/2024"}}}, aggs={"last": {"max": {"field": "d"}}})
        refused = sim.request("PUT", "/i/_doc/3", {"d": "2024-04-01"})
    with story.then("the April date is found and shown as it was written"):
        assert ids(found) == ["2"] and found["aggregations"]["last"]["value_as_string"] == "09/04/2024"
    with story.then("a date in another format is refused"):
        assert refused[0] == 400


def test_days_follow_the_time_zone(story):
    """Events are counted by the local day, also across the change to daylight saving time."""
    story.given("four events around 10 March 2024, the day New York changed its clocks")
    sim = index({"d": {"type": "date"}}, [{"d": f"2024-03-{t}:00Z"} for t in ("10T04:30", "10T07:30", "11T03:59", "11T04:01")])
    with story.when("they are counted per day in New York") as counted:
        counted.value = search(sim, size=0, aggs={"day": {"date_histogram": {
            "field": "d", "calendar_interval": "day", "time_zone": "America/New_York"}}})
    with story.then("each day starts at local midnight, first at -05:00 and then at -04:00"):
        assert [(b["key_as_string"], b["doc_count"]) for b in counted.value["aggregations"]["day"]["buckets"]] == [
            ("2024-03-09T00:00:00.000-05:00", 1), ("2024-03-10T00:00:00.000-05:00", 2), ("2024-03-11T00:00:00.000-04:00", 1)]


def test_dynamic_templates_map_new_fields(story):
    """Fields nobody mapped get the type a dynamic template gives them."""
    story.given("a template that makes every *_id a keyword")
    sim = index(mappings={"dynamic_templates": [{"ids": {"match": "*_id", "mapping": {"type": "keyword"}}}]},
                docs=[{"user_id": "A1", "note": "A1"}])
    with story.when("the new mapping is read and the exact id is searched"):
        mapping = sim.request("GET", "/i/_mapping")[1]["i"]["mappings"]["properties"]
        found = search(sim, query={"term": {"user_id": "A1"}})
    with story.then("user_id is a keyword and is found by its exact value; note became text"):
        assert mapping["user_id"] == {"type": "keyword"} and mapping["note"]["type"] == "text"
        assert ids(found) == ["1"]


def test_malformed_values_can_be_ignored(story):
    """With ignore_malformed one bad value does not lose the document."""
    story.given("a number field that ignores malformed values")
    sim = index({"n": {"type": "integer", "ignore_malformed": True}}, [{"n": "abc"}, {"n": 5}])
    with story.when("all documents are read") as read:
        read.value = search(sim)
    with story.then("both are there, and the first says which field was ignored"):
        assert [h.get("_ignored") for h in read.value["hits"]["hits"]] == [["n"], None]


def test_the_english_analyzer_stems(story):
    """A search for one form of an English word finds the others."""
    story.given("texts about running and stables, in a field with the english analyzer")
    sim = index({"t": {"type": "text", "analyzer": "english"}},
                [{"t": "The runners were running to the horses' stable"}, {"t": "Stability of the stables"}])
    with story.when("'run' and 'horse' are searched, and a text is analyzed"):
        found = search(sim, query={"match": {"t": {"query": "run horse", "operator": "and"}}})
        tokens = sim.request("POST", "/i/_analyze", {"field": "t", "text": "ponies relational generalizations"})[1]["tokens"]
    with story.then("the text about running horses is found, and words are cut as on a node"):
        assert ids(found) == ["1"] and [t["token"] for t in tokens] == ["poni", "relat", "gener"]


def test_highlights_are_passages(story):
    """A long text is highlighted as short passages around the matches, not returned whole."""
    story.given("a text of several sentences with two matches far apart")
    text = "A red fox jumps. " + "Nothing to see in this sentence, it only takes up room here. " * 3 + "The fox sleeps."
    sim = index({"t": {"type": "text"}}, [{"t": text}])
    with story.when("the word is searched with highlighting") as found:
        found.value = search(sim, query={"match": {"t": "fox"}}, highlight={"fields": {"t": {"fragment_size": 20}}})
    with story.then("two passages come back with the word marked"):
        assert found.value["hits"]["hits"][0]["highlight"]["t"] == ["A red <em>fox</em> jumps.", "The <em>fox</em> sleeps."]


def test_a_phrase_is_highlighted_as_a_phrase(story):
    """Only the words that form the phrase are marked, not every occurrence of them."""
    story.given("a text with the phrase 'quick brown' and another 'brown'")
    sim = index({"t": {"type": "text"}}, [{"t": "the quick brown fox and the brown dog"}])
    with story.when("the phrase is searched") as found:
        found.value = search(sim, query={"match_phrase": {"t": "quick brown"}}, highlight={"fields": {"t": {}}})
    with story.then("the second 'brown' is not marked"):
        assert found.value["hits"]["hits"][0]["highlight"]["t"] == ["the <em>quick</em> <em>brown</em> fox and the brown dog"]


def test_scripts_score_filter_and_sort(story):
    """A one-line Painless expression can compute a score, a field, a filter and an order."""
    story.given("two documents with v = 3 and v = 8")
    sim = index({"v": {"type": "long"}}, [{"v": 3}, {"v": 8}])
    with story.when("scripts are used in a score, a computed field, a filter and a sort"):
        scored = search(sim, query={"script_score": {"query": {"match_all": {}}, "script": {
            "source": "doc['v'].value * params.f", "params": {"f": 2}}}})
        halves = search(sim, script_fields={"half": {"script": "doc['v'].value / 2"}})
        above = search(sim, query={"script": {"script": "doc['v'].value > 5"}})
        ordered = search(sim, sort=[{"_script": {"type": "number", "script": "doc['v'].value * -1", "order": "asc"}}])
    with story.then("the scores are 16 and 6"):
        assert [h["_score"] for h in scored["hits"]["hits"]] == [16.0, 6.0]
    with story.then("whole numbers divide as in Java: 3 / 2 is 1"):
        assert [h["fields"]["half"] for h in halves["hits"]["hits"]] == [[1], [4]]
    with story.then("the filter and the order follow the script"):
        assert ids(above) == ["2"] and [h["sort"] for h in ordered["hits"]["hits"]] == [[-8.0], [-3.0]]


def test_pipelines_over_months(story):
    """Running totals and changes from month to month are computed over the buckets."""
    story.given("sales of 1, 5 and 2 in three months")
    sim = index({"d": {"type": "date"}, "v": {"type": "long"}},
                [{"d": "2024-01-01", "v": 1}, {"d": "2024-02-01", "v": 5}, {"d": "2024-03-01", "v": 2}])
    with story.when("the total so far and the change are asked per month") as report:
        report.value = search(sim, size=0, aggs={"m": {
            "date_histogram": {"field": "d", "calendar_interval": "month"}, "aggs": {
                "s": {"sum": {"field": "v"}}, "total": {"cumulative_sum": {"buckets_path": "s"}},
                "change": {"derivative": {"buckets_path": "s"}}}}})["aggregations"]["m"]["buckets"]
    with story.then("the totals are 1, 6, 8 and the changes 4 and -3; the first month has no change"):
        assert [b["total"]["value"] for b in report.value] == [1.0, 6.0, 8.0]
        assert [b.get("change", {}).get("value") for b in report.value] == [None, 4.0, -3.0]


def test_fuzzy_matches_score_by_distance(story):
    """A term one letter away scores lower than the exact one, as in Lucene."""
    story.given("texts with 'quick' and 'quack'")
    sim = index({"t": {"type": "text"}}, [{"t": "quick brown fox"}, {"t": "quack brown"}, {"t": "slow fox"}])
    with story.when("'quick' is searched with a fuzzy query") as found:
        found.value = search(sim, query={"fuzzy": {"t": "quick"}})
    with story.then("both are found with the scores of a real node"):
        assert [(h["_id"], pytest.approx(h["_score"], rel=1e-4)) for h in found.value["hits"]["hits"]] == [
            ("1", 0.39917), ("2", 0.3788)]


def test_an_index_that_cannot_sort_does_not_fail_the_search(story):
    """Over two indexes, the one without the sort field reports failed shards and the other still answers."""
    story.given("an index with a field v and one without it")
    sim = index({"v": {"type": "long"}}, [{"v": 2}, {"v": 1}])
    sim.request("PUT", "/other/_doc/1", {"w": 1})
    with story.when("both are searched, sorted by v") as found:
        found.value = sim.request("POST", "/i,other/_search", {"sort": ["v"]})
    with story.then("the hits of the first come back in order"):
        status, body = found.value
        assert status == 200 and ids(body) == ["2", "1"]
    with story.then("one shard of two is reported as failed, with the reason"):
        shards = body["_shards"]
        assert (shards["total"], shards["failed"]) == (2, 1) and "[v]" in shards["failures"][0]["reason"]["reason"]


def test_too_many_buckets_is_an_error(story):
    """A histogram with a tiny interval over a wide range is refused, not computed."""
    story.given("the values 1 and 10,000,000")
    sim = index({"v": {"type": "long"}}, [{"v": 1}, {"v": 10_000_000}])
    with story.when("a histogram with interval 1 is asked for") as asked:
        asked.value = sim.request("POST", "/i/_search", {"size": 0, "aggs": {"h": {"histogram": {"field": "v", "interval": 1}}}})
    with story.then("the answer is 503 too_many_buckets_exception"):
        status, body = asked.value
        assert status == 503 and body["error"]["caused_by"]["type"] == "too_many_buckets_exception"


def test_matched_queries_name_the_clauses(story):
    """Clauses with a _name tell which of them a document matched."""
    story.given("a red and a blue thing of group x")
    sim = index({"a": {"type": "text"}, "g": {"type": "keyword"}}, [{"a": "red", "g": "x"}, {"a": "blue", "g": "x"}])
    with story.when("two named clauses are searched") as found:
        found.value = search(sim, query={"bool": {"should": [{"match": {"a": {"query": "red", "_name": "colour"}}},
                                                             {"term": {"g": {"value": "x", "_name": "group"}}}]}})
    with story.then("each hit lists its clauses"):
        assert [sorted(h["matched_queries"]) for h in found.value["hits"]["hits"]] == [["colour", "group"], ["group"]]
