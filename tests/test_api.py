"""The simulator as code uses it: over HTTP with the standard library, in the process, isolation, scope."""
import json
import urllib.request

import pytest

from opensearch_simulator import NotSimulated, Simulator


def call(sim, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(sim.url + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def test_http_round_trip(sim):
    assert call(sim, "PUT", "/books", {"mappings": {"properties": {"title": {"type": "text"}}}})[0] == 200
    assert call(sim, "PUT", "/books/_doc/1?refresh=true", {"title": "Dune"})[0] == 201
    status, found = call(sim, "POST", "/books/_search", {"query": {"match": {"title": "dune"}}})
    assert status == 200 and found["hits"]["total"]["value"] == 1 and found["hits"]["hits"][0]["_source"] == {"title": "Dune"}
    status, missing = call(sim, "GET", "/nothing/_search")
    assert status == 404 and missing["error"]["type"] == "index_not_found_exception"


def test_bulk_over_http_with_ndjson(sim):
    lines = [{"index": {"_index": "logs", "_id": "1"}}, {"level": "info"}, {"index": {"_index": "logs", "_id": "2"}},
             {"level": "error"}]
    req = urllib.request.Request(sim.url + "/_bulk?refresh=true", method="POST",
                                 data="".join(json.dumps(x) + "\n" for x in lines).encode(),
                                 headers={"Content-Type": "application/x-ndjson"})
    with urllib.request.urlopen(req) as r:
        assert json.loads(r.read())["errors"] is False
    assert call(sim, "GET", "/logs/_count")[1]["count"] == 2


def test_in_process_requests_need_no_server():
    sim = Simulator()
    assert sim.request("PUT", "/a/_doc/1", {"n": 1})[0] == 201
    assert sim.request("GET", "/a/_doc/1")[1]["_source"] == {"n": 1}
    with pytest.raises(RuntimeError):
        sim.url


def test_two_simulators_do_not_share_state():
    a, b = Simulator(), Simulator()
    a.request("PUT", "/x/_doc/1", {"n": 1})
    assert b.request("GET", "/x/_doc/1")[0] == 404


def test_outside_the_scope_says_so(sim):
    with pytest.raises(NotSimulated, match="suggest"):
        sim.request("POST", "/x/_doc/1", {"t": "a"})
        sim.request("POST", "/x/_search", {"suggest": {"s": {"text": "a", "term": {"field": "t"}}}})
    status, body = call(sim, "GET", "/_snapshot")
    assert status == 501 and body["error"]["type"] == "not_simulated"
