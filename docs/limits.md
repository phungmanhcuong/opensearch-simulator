# Limits

Every entry that this page had before 0.5.0 was run again on OpenSearch 2.18, 2.19 and 3.10. 37 of 44 scenarios agree on
all three now and are kept as tests (`limits_0_5.json`); what is left is below.

## Not simulated

These raise `NotSimulated` (HTTP 501), also when only one option of a supported request is outside the scope:

- **APIs**: cluster and node APIs other than `_cluster/health`, snapshots, security, ingest pipelines, data streams,
  `_rollover`, `_clone`, `_forcemerge`, `_explain`, `_termvectors`, `_field_caps`, `_validate`, search templates, legacy
  `/_template`;
- **search options**: `suggest`, `explain`, `profile`, `slice`, `indices_boost`, derived fields; the `fvh` highlighter, and the
  `plain` one on a text longer than a fragment;
- **queries**: k-NN, `more_like_this`, geo, parent / child, span and interval queries, `random_score`, `multi_match` of type
  `cross_fields`;
- **scripts** in searches beyond one expression ([reference](reference.md#scripts));
- **field types**: `geo_*`, `binary`, `join`, `completion`, `search_as_you_type`, the range types, `alias`,
  `constant_keyword`, `date_nanos`, `token_count`, `knn_vector`, `percolator`;
- **analysis**: language analyzers other than `english`, synonyms of several words, `shingle`, and the tokenizers, filters
  and character filters that the reference does not name;
- **aggregations** that the reference does not name (`significant_terms`, `geo_distance`, `scripted_metric`,
  `multi_terms`, `median_absolute_deviation` and others), `hdr` percentiles, `top_hits` inside a `nested` aggregation.

## Simulated with a difference

| Topic | Difference |
|---|---|
| Refresh | A written document is searchable at once, also with `realtime=false`. A real node needs a refresh (`?refresh=true`, or about a second) |
| Deleted documents | Scores use the live documents only. A real node counts deleted documents in term statistics until segments merge, so scores after deletes or updates can differ |
| Shards | All documents of an index are searched and scored as one shard, whatever `number_of_shards` says; the shard counts in the answers follow the setting. `_seq_no` counts per index, on a node per shard |
| Scroll and point in time | The result is fixed when the scroll starts or the point in time opens, as on a node. `keep_alive` is checked and then ignored: nothing expires |
| `percentiles` | As a node gives them for small sets; the last digit can differ (`10.0` for `10.000000000000002`), and large sets are not compressed as a t-digest does |
| `terminate_after` | Stops after that many matching documents in id order; a node stops per segment, so which documents are counted can differ |
| Time zones | Named zones come from Python's `zoneinfo` |
| Generated ids, scroll ids, point-in-time ids | Other characters than a real node's |
| Error bodies | `type` and status follow the recordings; `reason` is exact for the recorded cases; line and column numbers and some `caused_by` texts are not real |
| `simple_query_string` | An unclosed quote, and <code>-word &#124; "phrase"</code> under the default operator, find other documents than on a node |
| `date_range` with open ends, 2.18 and 2.19 | One recorded request (next to `range` and `filters`) fails with 500 `array_index_out_of_bounds_exception` on a node; here it answers as 3.10 does |
| `terms` on a `wildcard` field, 3.10 | A node counts some documents twice; here each one once |
| `index.derived_source.enabled`, 3.x | A node rebuilds `_source` from doc values (typed numbers, sorted arrays); here it is the document as sent |
| Settings | `max_result_window`, `mapping.total_fields.limit`, `mapping.coerce`, `mapping.ignore_malformed`, the `blocks.*` settings and `analysis` have an effect; the others are stored and shown |
| `took` | A fixed value |
| Security, TLS | None: the server listens on 127.0.0.1 without authentication |

## What files written after the code found

These numbers are what to expect on requests that nobody has recorded yet. Each file was scored once on code that had not
seen it. Most of what they found was fixed later, so their scores today say less. On 2.18 / 2.19 / 3.10:

| File | Agreed on the first run | Today |
|---|---|---|
| Held-out file of 0.1.0 (Gemini) | 22 of 40 scenarios | 40 of 40 |
| Held-out file of 0.2.0 (Gemini) | 31 of 40, on 2.19 | 38 of 40 |
| Held-out file of 0.3.0 (Gemini) | 26 / 27 / 25 of 37 | 36 / 36 / 35 |
| Held-out file of 0.4.0 (Gemini) | 11 / 11 / 13 of 27 | 26 / 26 / 26 |
| Second file of 0.5.0 (the features 0.5.0 added) | 15 / 15 / 15 of 24 | 24 / 24 / 24 |

A scenario counts only when every request in it agrees, and most of these files were written to break an emulator.

## What "checked against real OpenSearch" covers

The recordings are the scenarios in `tests/fixtures/scenarios`: what is in them is checked; what is not is the
author's reading of OpenSearch. If you find a difference, the most useful report is a scenario that shows it.
