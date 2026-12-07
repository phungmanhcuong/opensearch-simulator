# FAQ

## Do scores match a real node?

BM25 scores are computed as one real shard computes them, float32 included; tests on recorded scenarios compare them to
the last digit. With several shards a real cluster scores per shard: the simulator searches one shard, whatever
`number_of_shards` says (the setting is shown as given).

## Which versions?

2.18, 2.19 and 3.10 (`Simulator(version=...)`), 3.10 by default ([versions](versions.md)).

## Does opensearch-py work?

Yes, over HTTP: `OpenSearch(sim.url)`. The async client works too, since it is only HTTP.

## k-NN, ip fields, ingest pipelines?

Not simulated ([limits](limits.md)). `ip` fields were recorded on real nodes on 2026-12-07 and are planned.

## Can tests run in parallel?

Each `Simulator()` has its own state and port; pytest-xdist workers are separate processes.
