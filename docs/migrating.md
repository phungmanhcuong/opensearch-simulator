# Migrating from a container or a mock

| Before | opensearch-simulator |
|---|---|
| `docker run opensearchproject/opensearch` in CI, `OpenSearch("http://localhost:9200")` | the `opensearch` fixture or `with Simulator() as sim:`, `OpenSearch(sim.url)` |
| waiting for the cluster to turn green | nothing: the server answers at once |
| `?refresh=true` to see a document | still needed: search sees what a refresh made visible, as on OpenSearch |
| a mocked client returning fixed hits | real BM25 scores, analyzers, aggregations and errors per version (2.18, 2.19, 3.10) |

Keep a container for what is not simulated (k-NN, ingest pipelines, scripts beyond the documented subset, security;
see [limits](limits.md)).
