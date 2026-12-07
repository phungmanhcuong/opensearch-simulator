# Limits

## Not simulated

Raises `NotSimulated` (HTTP 501): cluster and node APIs other than `_cluster/health`, snapshots, security, ingest
pipelines, data streams; scripts in searches (`script` query, `script_fields`, `script_score`,
script sorts) and Painless beyond the subset in the [reference](reference.md#scripts); suggesters, `rescore`, k-NN,
`more_like_this`, geo queries, parent / child; decay, random and script functions of `function_score`; field types
`ip`, `geo_*`, `binary`, `join`, `completion`, `search_as_you_type`, the range types; stemmers, synonyms, language
analyzers, character filters and tokenizers other than those in the reference; aggregations other than those in the
reference (for example `significant_terms`, `geo_distance`, `scripted_metric`, `cumulative_sum`).

## Simulated with a difference

| Topic | Difference |
|---|---|
| Refresh | A written document is searchable at once. A real node needs a refresh (`?refresh=true`, or about a second) |
| Deleted documents | Scores use the live documents only. A real node counts deleted documents in term statistics until segments merge, so scores after deletes or updates can differ |
| Shards | One shard per index: scores are those of a single-shard index, the default of OpenSearch 2.x. `_shards.total` of a write is always 2 (one replica), also when the index was created with `number_of_replicas: 0` |
| Scroll and point in time | The result is fixed when the scroll starts or the point in time opens, as on a node. `keep_alive` is checked and then ignored: nothing expires |
| Scores of analyzed text | Exact for the built-in analyzers. With `edge_ngram`, `ngram` or `stop` filters the hits agree with the recordings; field lengths, and so scores, are approximate |
| Scores of `match_phrase_prefix`, `match_bool_prefix`, `fuzzy`, `regexp`, `query_string` | The hits agree with the recordings; give a `sort` when the order matters |
| `percentiles` | Interpolated between the values; a node's t-digest gives the same for small sets and can differ in the last digits |
| `terminate_after` | Stops after that many matching documents in id order; a node stops per segment, so which documents are counted can differ |
| Generated ids, scroll ids, point-in-time ids | Other characters than a real node's |
| Error bodies | `type` and status follow the recordings; `reason` is exact for the recorded cases; line and column numbers and some `caused_by` texts are not real |
| Dynamic date detection | A string such as `2024/05/15` is mapped with the format a real node chooses, without its `print_format` entry |
| Settings | `max_result_window`, `mapping.total_fields.limit`, `mapping.coerce`, the `blocks.*` settings and `analysis` have an effect; the others are stored and shown |
| `took` | A fixed value |
| Security, TLS | none: the server listens on 127.0.0.1 without authentication |

## Differences the held-out scenarios of 0.3.0 found

The held-out file for 0.3.0 has 37 scenarios and 238 requests:
- Gemini wrote it after the engine was frozen at ee04014;
- it was recorded on OpenSearch 2.18.0, 2.19.8 and 3.10.1;
- it was scored once on each version.

| Version | Scenarios that agree | Requests with the same outcome | Same answer |
|---|---|---|---|
| 2.18 | 26 of 37 | 98.3% | 92.4% |
| 2.19 | 27 of 37 | 98.3% | 93.3% |
| 3.10 | 25 of 37 | 98.7% | 91.6% |

What it found:

| What the scenario used | Real OpenSearch | Here (frozen engine) |
|---|---|---|
| `match_phrase_prefix` | BM25 scores | every hit scores 1.0 |
| `terminate_after` with `size: 0` and no aggregations | `hits.total` counts every match | counts up to `terminate_after` |
| `histogram` with `offset` and `extended_bounds`; `date_histogram` with `fixed_interval` and `format` | buckets moved by the offset, empty buckets to the bounds | other buckets |
| `range` aggregation whose `to` is below its `from` | 500 `array_index_out_of_bounds_exception` | buckets |
| Sorting on a nested field with `nested.filter` | only the matching nested objects count | the filter is ignored |
| `"dynamic": true` written in a mapping | `GET _mapping` shows `"dynamic": "true"` | not shown |
| `unsigned_long` in `terms` and `stats` | values as doubles, with `*_as_string` | integers |
| `flat_object` field type | supported | not simulated in 0.3.0; simulated since (searched as keywords) |
| A `nested` query inside a `nested` query (two levels) | matches | no hits |
| An unknown index setting in `PUT _settings` | 400 `unknown setting [...]` | accepted |
| 3.10: `terms` on a `wildcard` field | counts some documents twice (recorded as is) | counts each document once |
| 3.10: `_source` when `index.derived_source.enabled` is on | rebuilt from doc values (typed numbers, sorted arrays) | the document as sent |
| 2.18: `match` on a `match_only_text` field | a BM25-like score | 1.0 |

## Differences the held-out scenarios of 0.2.0 found

The held-out file for 0.2.0 (40 scenarios, 283 requests, written by Gemini after the engine was frozen; each scenario
combines several features) was scored once and the engine was not changed afterwards: 31 of 40 scenarios agree, 99.6%
of the requests have the same outcome and 95.4% the same answer. What it found:

| What the scenario used | Real OpenSearch 2.19 | Here |
|---|---|---|
| A `nested` query inside a `nested` query (two levels) | matches | no hits |
| Sorting a multi-valued field with `mode` (`avg`, `median`, `sum`) | sorts by that value | `mode` is ignored: the smallest or largest value is used |
| `docvalue_fields` and `fields` naming the same date field with different formats | each list formats its own | one format for both |
| `min_score` together with aggregations | the aggregations see only the documents above the score | they see all matching documents |
| A search over two indexes where one has no mapping for the sort field | the shards of that index fail; hits of the other are returned | all documents are returned |
| `simple_query_string` with an unclosed quote, and `-word | "phrase"` under the default operator | lenient in its own way | other hits |
| `query_string` with a mixed range `[10 TO 20}` | supported | 400 |
| `composite` with a `bucket_sort` sub-aggregation | pages in its own order | another page |
| A `byte` value out of range | `caused_by`: "Value [200] is out of range for a byte" | another `caused_by` text |
| `_bulk` into an index created by a template with `number_of_replicas: 0` | `_shards.total` is 1 | 2 |

The held-out file of 0.1.0 found 18 scenarios that differed. It was used to correct the engine for 0.2.0 (37 of its
40 scenarios agree now; that is no longer a held-out number). The two hostile files written for 0.2.0 (79 scenarios)
agreed on 28 scenarios when first scored and on 65 after the corrections; what stayed open from them: scripts in
searches, the exact `caused_by` of some errors, highlighting of phrase queries (every query term is marked, a node
marks the phrase), `terminate_after` totals with `size: 0`, and the last digits of `percentiles`.

## What "checked against real OpenSearch" covers

The recordings are the scenarios in `tests/fixtures/scenarios`: what is in them is checked; what is not is the
author's reading of OpenSearch. If you find a difference, the most useful report is a scenario that shows it.

## Found by the 0.4.0 held-out file and left as they are

A histogram with `extended_bounds.min` above `max` (refused by OpenSearch) and more buckets than `search.max_buckets`
(503 too_many_buckets_exception); updating a component template so that an index template using it no longer merges
(refused by OpenSearch); `GET /a,b/_settings` with a comma list of indexes. Searches still run on one shard whatever
`number_of_shards` says; since 0.4.1 the shard counts in `_shards`, `_cat/indices` and `_refresh` follow the setting.
