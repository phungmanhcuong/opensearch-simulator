"""The simulator as code uses it: over HTTP with the standard library, in the process, isolation, scope.

Written as stories (mockkit): Given / When / Then."""
import json
import urllib.error
import urllib.request

import pytest
from mockkit.story import feature

from opensearch_simulator import NotSimulated, Simulator

pytestmark = feature("Using it")


def call(sim, method, path, body=None):
    raw = body.encode() if isinstance(body, str) else json.dumps(body).encode() if body is not None else None
    kind = "application/x-ndjson" if isinstance(body, str) else "application/json"
    req = urllib.request.Request(sim.url + path, data=raw, method=method, headers={"Content-Type": kind})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def test_http_round_trip(story, sim):
    """Any HTTP client can create an index, write a document and find it."""
    story.given("a running simulator with a book index holding Dune")
    assert call(sim, "PUT", "/books", {"mappings": {"properties": {"title": {"type": "text"}}}})[0] == 200
    assert call(sim, "PUT", "/books/_doc/1?refresh=true", {"title": "Dune"})[0] == 201
    with story.when("the title is searched in lower case") as search:
        search.value = call(sim, "POST", "/books/_search", {"query": {"match": {"title": "dune"}}})
    with story.then("the book is found"):
        status, found = search.value
        assert status == 200 and [h["_source"] for h in found["hits"]["hits"]] == [{"title": "Dune"}]


def test_a_missing_index_is_a_404(story, sim):
    """A search on an index nobody created fails with the error a real node gives."""
    story.given("a simulator without indexes")
    with story.when("an index is searched") as search:
        search.value = call(sim, "GET", "/nothing/_search")
    with story.then("the answer is 404 index_not_found_exception"):
        status, body = search.value
        assert status == 404 and body["error"]["type"] == "index_not_found_exception"


def test_bulk_over_http_with_ndjson(story, sim):
    """The _bulk API takes newline-delimited JSON, as clients send it."""
    story.given("two log lines as bulk actions")
    lines = [{"index": {"_index": "logs", "_id": "1"}}, {"level": "info"}, {"index": {"_index": "logs", "_id": "2"}},
             {"level": "error"}]
    with story.when("they are sent to /_bulk") as bulk:
        bulk.value = call(sim, "POST", "/_bulk?refresh=true", "".join(json.dumps(x) + "\n" for x in lines))
    with story.then("no item fails and both documents are there"):
        assert bulk.value[1]["errors"] is False
        assert call(sim, "GET", "/logs/_count")[1]["count"] == 2


def test_in_process_requests_need_no_server(story):
    """A test can skip HTTP and ask the simulator in the process."""
    story.given("a simulator that was not started")
    sim = Simulator()
    with story.when("a document is written and read with request()"):
        written = sim.request("PUT", "/a/_doc/1", {"n": 1})
        read = sim.request("GET", "/a/_doc/1")
    with story.then("both work"):
        assert written[0] == 201 and read[1]["_source"] == {"n": 1}
    with story.then("there is no URL, since no server runs"):
        with pytest.raises(RuntimeError):
            sim.url


def test_two_simulators_do_not_share_state(story):
    """Each simulator is a node of its own."""
    story.given("a document in one simulator")
    a, b = Simulator(), Simulator()
    a.request("PUT", "/x/_doc/1", {"n": 1})
    with story.when("it is read from another") as read:
        read.value = b.request("GET", "/x/_doc/1")
    with story.then("it is not found there"):
        assert read.value[0] == 404


def test_outside_the_scope_says_so(story, sim):
    """What is not simulated fails loudly, in the process and over HTTP."""
    story.given("an index with one document")
    sim.request("POST", "/x/_doc/1", {"t": "a"})
    with story.when("a suggester is used in the process") as suggest:
        sim.request("POST", "/x/_search", {"suggest": {"s": {"text": "a", "term": {"field": "t"}}}})
    with story.then("NotSimulated names it"):
        assert suggest.raised(NotSimulated, match="suggest")
    with story.then("an API that is not simulated answers 501 over HTTP"):
        status, body = call(sim, "GET", "/_snapshot")
        assert status == 501 and body["error"]["type"] == "not_simulated"


@pytest.mark.parametrize("body", [
    {"query": {"match": {"t": {"query": "a", "fuzzy_rewrite": "constant_score"}}}},
    {"query": {"multi_match": {"query": "a", "fields": ["t"], "type": "cross_fields"}}},
    {"size": 0, "aggs": {"n": {"stats": {"field": "n", "format": "0.0"}}}},
    {"highlight": {"fields": {"t": {"boundary_chars": "."}}}, "query": {"match": {"t": "a"}}},
], ids=["query option", "multi_match type", "aggregation option", "highlight option"])
def test_an_option_without_effect_is_refused(story, body):
    """An option the simulator does not know is refused, so a test cannot pass on an answer that ignored it."""
    story.given("an index with a text and a number")
    sim = Simulator()
    sim.request("PUT", "/x/_doc/1", {"t": "a", "n": 1})
    with story.when("a search uses an option that is not simulated") as search:
        sim.request("POST", "/x/_search", body)
    with story.then("NotSimulated is raised instead of an answer"):
        assert search.raised(NotSimulated)
