# Recipes

Every Python block on this page runs in the test suite (`tests/test_docs.py`). They use plain `request()` calls; any
HTTP client (opensearch-py, requests) works against `sim.url` the same way.

## pytest

Installing the package registers two fixtures: `opensearch` (a simulator served over HTTP on a free port, stopped
after the test: `.url`, `.request(...)`) and `opensearch_engine` (in process, no HTTP).

```python
def test_book_is_found(opensearch):
    opensearch.request("PUT", "/books", {"mappings": {"properties": {"title": {"type": "text"}}}})
    opensearch.request("PUT", "/books/_doc/1?refresh=true", {"title": "Dune Messiah"})
    status, body = opensearch.request("POST", "/books/_search", {"query": {"match": {"title": "dune"}}})
    assert status == 200 and body["hits"]["hits"][0]["_id"] == "1"
```

## Component templates and an index template that uses them

```python
from opensearch_simulator import Engine

es = Engine()
es.request("PUT", "/_component_template/timestamps", {"template": {
    "settings": {"number_of_shards": 2}, "mappings": {"properties": {"ts": {"type": "date"}}}}})
es.request("PUT", "/_index_template/logs", {"index_patterns": ["logs-*"], "composed_of": ["timestamps"],
                                            "template": {"mappings": {"properties": {"msg": {"type": "text"}}}}})
es.request("PUT", "/logs-2026.12")
_, mapping = es.request("GET", "/logs-2026.12/_mapping")
assert set(mapping["logs-2026.12"]["mappings"]["properties"]) == {"ts", "msg"}
status, _ = es.request("DELETE", "/_component_template/timestamps")
assert status == 400                                   # still in use by the index template, as on OpenSearch
```

## Bulk indexing and checking the errors of each item

```python
import json

from opensearch_simulator import Engine

es = Engine()
es.request("PUT", "/items", {"mappings": {"properties": {"n": {"type": "integer"}}}})
lines = [{"index": {"_index": "items", "_id": "1"}}, {"n": 1},
         {"index": {"_index": "items", "_id": "2"}}, {"n": "not a number"}]
status, out = es.request("POST", "/_bulk?refresh=true", "\n".join(json.dumps(x) for x in lines) + "\n")
assert status == 200 and out["errors"] is True
assert [i["index"]["status"] for i in out["items"]] == [201, 400]
```

## Aggregations

```python
from opensearch_simulator import Engine

es = Engine()
es.request("PUT", "/sales", {"mappings": {"properties": {"shop": {"type": "keyword"}, "total": {"type": "double"}}}})
for i, (shop, total) in enumerate([("a", 10), ("a", 5), ("b", 7)]):
    es.request("PUT", f"/sales/_doc/{i}?refresh=true", {"shop": shop, "total": total})
_, out = es.request("POST", "/sales/_search", {"size": 0, "aggs": {"by_shop": {
    "terms": {"field": "shop"}, "aggs": {"sum": {"sum": {"field": "total"}}}}}})
assert [(b["key"], b["sum"]["value"]) for b in out["aggregations"]["by_shop"]["buckets"]] == [("a", 15.0), ("b", 7.0)]
```
