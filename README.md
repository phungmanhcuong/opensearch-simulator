<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <img alt="opensearch-simulator" src="docs/assets/logo-light.svg" width="440">
  </picture>
</p>

<p align="center"><em>OpenSearch in memory for tests: the responses, errors and BM25 scores of a real OpenSearch 2.x node, checked against recordings of one.</em></p>

<p align="center">
  <a href="https://github.com/phungmanhcuong/opensearch-simulator/actions/workflows/tests.yml"><img src="https://github.com/phungmanhcuong/opensearch-simulator/actions/workflows/tests.yml/badge.svg" alt="tests"></a>
  <img src="https://img.shields.io/badge/python-3.10%20%7C%203.13%20%7C%203.14-3776AB?logo=python&logoColor=white" alt="Python 3.10 | 3.13 | 3.14">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="License: Apache-2.0"></a>
  <a href="https://github.com/astral-sh/ruff"><img src="https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json" alt="Ruff"></a>
</p>

---

opensearch-simulator answers the OpenSearch REST API from memory: indexes, mappings, documents, bulk, search with
the query DSL, sorting, paging and aggregations. Relevance is not faked: `_score` is computed with the BM25 formula,
statistics and length encoding of Lucene, and matches a real node to five significant digits on the recorded
scenarios. It runs in your process and, when you want a URL, as an HTTP server on a local port, so `opensearch-py`,
`requests` or any other client works unchanged. No Docker, no JVM, no network. What it returns was not written from
the documentation: every response in the test suite was recorded from a real OpenSearch node.

## Highlights

| | |
|---|---|
| 🔌 **Any HTTP client** | `with Simulator() as sim:` gives a `sim.url`; `opensearch-py`, `requests`, `curl` work unchanged |
| 🎯 **Recorded from real OpenSearch** | Scenarios run on OpenSearch 2.19.1, kept as fixtures; the tests replay every one |
| 📐 **Real BM25 scores** | Term statistics, field lengths as Lucene stores them, boosts, `bool` sums: the same `_score` and order |
| 🧩 **Query DSL and aggregations** | `match`, `term`, `range`, `bool`, `multi_match`, sorting, `search_after`, `terms` / metric / `range` / `histogram` aggregations |
| 🚫 **Says what it lacks** | An API, query, aggregation or field type outside its scope raises `NotSimulated` (HTTP 501) with its name; mapping parameters are the exception, see [limits](docs/limits.md) |

## Installation

```bash
pip install "opensearch-simulator @ git+https://github.com/phungmanhcuong/opensearch-simulator"
```

Python 3.10+. No dependencies.

## A 30-second example

<!-- file: examples/quickstart.py -->
```python
import json
import urllib.request

from opensearch_simulator import Simulator


def call(url, method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url + path, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read())


with Simulator() as sim:                            # an HTTP server on a free local port, gone after the block
    call(sim.url, "PUT", "/books", {"mappings": {"properties": {"title": {"type": "text"}, "genre": {"type": "keyword"},
                                                               "year": {"type": "integer"}}}})
    for i, (title, genre, year) in enumerate([("Dune", "scifi", 1965), ("Dune Messiah", "scifi", 1969),
                                              ("Emma", "classic", 1815)], 1):
        call(sim.url, "PUT", f"/books/_doc/{i}?refresh=true", {"title": title, "genre": genre, "year": year})

    found = call(sim.url, "POST", "/books/_search", {
        "query": {"bool": {"must": [{"match": {"title": "dune"}}], "filter": [{"range": {"year": {"gte": 1960}}}]}},
        "aggs": {"by_genre": {"terms": {"field": "genre"}}}})
    for hit in found["hits"]["hits"]:
        print(hit["_id"], round(hit["_score"], 4), hit["_source"]["title"])
    print(found["aggregations"]["by_genre"]["buckets"])
```

<!-- output: examples/quickstart.py -->
```text
1 0.5235 Dune
2 0.3902 Dune Messiah
[{'key': 'scifi', 'doc_count': 2}]
```

In pytest, with the official client:

```python
import pytest
from opensearchpy import OpenSearch
from opensearch_simulator import Simulator

@pytest.fixture()
def search():
    with Simulator() as sim:
        yield OpenSearch(sim.url)
```

Without HTTP, in the process: `status, body = Simulator().request("POST", "/books/_search", {"query": {...}})`.

## How it works

```mermaid
flowchart LR
    C["your code<br/>opensearch-py · requests"] -- HTTP --> S["local server<br/>127.0.0.1"]
    S --> E[("engine<br/>indexes · mappings · documents")]
    E --> Q["query DSL · BM25 · aggregations"]
    Q --> S
    R[("recordings of real OpenSearch<br/>tests/fixtures/real")] -. "tests replay every scenario" .-> E
```

Details: [how it works](docs/how-it-works.md) and [what real OpenSearch does](docs/real-findings.md).

## How close is it to real OpenSearch?

<!-- scores -->
Held-out scenarios (40 scenarios, 261 requests; the engine was frozen before they were written and not changed after):

| | opensearch-simulator |
|---|---|
| Scenarios that agree with real OpenSearch | 22 of 40 |
| Requests with the same outcome (success, or the same error) | 96.2% |
| Requests with the same outcome and the same result | 86.6% |
<!-- /scores -->

> [!NOTE]
> The first-run numbers in the [comparison](docs/comparison.md) are the ones to expect on requests nobody has recorded yet. Not simulated: analyzers other than `standard`, nested and geo types, scripts, highlighting, scroll, aliases, cluster APIs; see [limits](docs/limits.md).

## Documentation

| Guide | What is in it |
|---|---|
| [Getting started](docs/getting-started.md) | Install, first use, what to know before relying on it |
| [Reference](docs/reference.md) | Everything that is covered |
| [How it works](docs/how-it-works.md) | The engine, and how the recordings become tests |
| [Comparison](docs/comparison.md) | Agreement with real OpenSearch, per scenario file, first run and now |
| [Real findings](docs/real-findings.md) | Behaviours of real OpenSearch the recordings showed |
| [Limits](docs/limits.md) | What is not simulated or only approximate |

## Contributing

Issues and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md). Changes are listed in
[CHANGELOG.md](CHANGELOG.md).

## License

[Apache-2.0](LICENSE). Not affiliated with the project or company behind OpenSearch; see [NOTICE](NOTICE).
