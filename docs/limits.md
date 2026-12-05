# Limits

## Not simulated

Raises `NotSimulated` (HTTP 501): cluster, node, alias, template, snapshot and index-settings APIs; scroll and point
in time; scripts; highlighting, suggesters, `collapse`, `rescore`, k-NN; field types `nested`, `ip`, `geo_*`,
`binary`, `join`, ranges; aggregations other than those in the [reference](reference.md) (for example
`date_histogram`, `percentiles`, `top_hits`, pipeline aggregations); analyzers other than `standard`, normalizers.

## Simulated with a difference

| Topic | Difference |
|---|---|
| Refresh | A written document is searchable at once. A real node needs a refresh (`?refresh=true`, or about a second) |
| Deleted documents | Scores use the live documents only. A real node counts deleted documents in term statistics until segments merge, so scores after deletes or updates can differ |
| Shards | One shard per index: scores are those of a single-shard index, the default of OpenSearch 2.x |
| Generated ids | Other characters than a real node's |
| Error bodies | `type` and status follow the recordings; `reason` is exact for the recorded cases; line and column numbers are not real |
| Dynamic date detection | A string such as `2024/05/15` is mapped with the format a real node chooses, without its `print_format` entry |
| `took`, `_shards` | Fixed values |
| Security, TLS | none: the server listens on 127.0.0.1 without authentication |

## What "checked against real OpenSearch" covers

The recordings are the scenarios in `tests/fixtures/scenarios`: what is in them is checked; what is not is the
author's reading of OpenSearch. If you find a difference, the most useful report is a scenario that shows it.
