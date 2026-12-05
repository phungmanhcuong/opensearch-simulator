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

## Differences the held-out scenarios found

The held-out file was scored once and the engine was not changed afterwards, so these remain (18 of 40 scenarios).
The first group is a defect of this version, not a design choice: these inputs are accepted and ignored where a
`NotSimulated` error would have been right.

| Topic | Real OpenSearch | The simulator |
|---|---|---|
| Mapping parameters `index: false`, `doc_values: false`, `null_value`, `copy_to`, `enabled: false`, `coerce: false`, `dynamic: strict` | each changes indexing, searching, sorting or what is accepted | **ignored without an error** |
| Field names with dots (`"a.b": 1`) | expanded into an object `a` with a field `b` | kept as one field named `a.b` |
| `ignore_above` | counts characters as the node does | counts Python characters; values over the limit can differ for text outside the Basic Multilingual Plane |
| Sub-fields added to an existing field with `PUT _mapping` | searchable for documents indexed afterwards | not picked up |
| `multi_match` with a field pattern (`title_*^2`) | expands the pattern | no field matches |
| `bool` with an empty `should` list and `minimum_should_match` | matches everything | matches nothing |
| `match` with `operator: and` together with `minimum_should_match` | no hits in the recorded cases | returns the documents that hold all terms |
| Sorting on a multi-valued field with `missing: _first` | its own order of documents | another order |
| `_source` filtering inside arrays of objects, `_source_includes` in the URL | applied to each element | not applied |
| Order of checks | a request with an unknown query is refused (400) even when the index does not exist; `_count` refuses `size`; a `_create` of an existing id reports the mapping error of the body first | the missing index or the existing id is reported first; `size` is ignored |

## What "checked against real OpenSearch" covers

The recordings are the scenarios in `tests/fixtures/scenarios`: what is in them is checked; what is not is the
author's reading of OpenSearch. If you find a difference, the most useful report is a scenario that shows it.
