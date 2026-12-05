# Getting started

## 1. Install

```bash
pip install "opensearch-simulator @ git+https://github.com/phungmanhcuong/opensearch-simulator"
```

## 2. Use it

```python
from opensearchpy import OpenSearch            # or requests, httpx, curl
from opensearch_simulator import Simulator

with Simulator() as sim:
    client = OpenSearch(sim.url)
    client.indices.create(index="books", body={"mappings": {"properties": {"title": {"type": "text"}}}})
    client.index(index="books", id="1", body={"title": "Dune"}, refresh=True)
    print(client.search(index="books", body={"query": {"match": {"title": "dune"}}})["hits"]["total"])
```

`Simulator(port=0)` picks a free port; pass a number to fix it. The server listens on 127.0.0.1 only and stops at the
end of the block. Each `Simulator()` starts empty.

## 3. Without HTTP

```python
sim = Simulator()
status, body = sim.request("PUT", "/books/_doc/1?refresh=true", {"title": "Dune"})
status, body = sim.request("POST", "/_bulk", [{"index": {"_index": "books", "_id": "2"}}, {"title": "Emma"}])
```

`body` may be a dict, a list of bulk lines, or the raw string a client would send.

## 4. What differs on purpose

A document is searchable as soon as it is written; `refresh` is accepted and not needed. A real node shows a document
to searches only after a refresh, about a second later by default. See [limits](limits.md).

## 5. Inspection

`sim.calls` lists the requests served; `sim.engine.indexes["books"].docs` holds the stored documents.

## Next

- What is covered: [reference](reference.md).
- How close it is to real OpenSearch: [comparison](comparison.md).
- What is not simulated: [limits](limits.md).
