# Reference

## `Simulator`

| Member | Meaning |
|---|---|
| `Simulator(port=0)` | `port`: the port of the HTTP server; 0 picks a free one |
| `start()` / `stop()` | Start and stop the HTTP server; also `with Simulator():` |
| `url` | `http://127.0.0.1:<port>` while the server runs |
| `request(method, path, body=None)` | Answer one request in the process: `(status, parsed JSON)` |
| `calls` | The requests served so far |

## APIs

| Area | Requests |
|---|---|
| Indexes | `PUT /{index}` (mappings, settings, aliases), `GET`, `HEAD`, `DELETE /{index}`, `GET` / `PUT /{index}/_mapping`, `GET /{index}/_settings`, `_close`, `_open`, `GET /_cat/indices`, `/_cat/count`, `/_cat/aliases` (with `format=json`), `GET /_cluster/health`, `GET /`, `HEAD /` |
| Aliases and templates | `POST /_aliases` (add, remove, remove_index; filters, `is_write_index`), `PUT` / `GET` / `HEAD` / `DELETE /{index}/_alias/{name}`, `GET /_alias/{name}`, `PUT` / `GET` / `DELETE /_index_template/{name}` (patterns, priority; applied when an index is created, also by a first document) |
| Several indexes | comma lists, wildcards, `_all`, aliases of several indexes, `ignore_unavailable`, `allow_no_indices` |
| Documents | `PUT` / `POST /{index}/_doc/{id}`, `POST /{index}/_doc`, `_create`, `GET` / `HEAD` / `DELETE /{index}/_doc/{id}`, `GET` / `HEAD /{index}/_source/{id}`, `POST /{index}/_update/{id}` (`doc`, `doc_as_upsert`, `upsert`, `script`, `scripted_upsert`), `if_seq_no` / `if_primary_term`, `version` with `version_type=external` or `external_gte` |
| Many documents | `POST /_bulk`, `POST /{index}/_bulk`, `_mget`, `_delete_by_query`, `_update_by_query` (also with a script), `POST /_reindex` (query, `op_type`, `conflicts`) |
| Search | `GET` / `POST /{index}/_search`, `/_search`, `_msearch`, `_count`, `_refresh`, `_analyze` |
| Paging over a fixed result | `_search?scroll=1m` with `POST` / `GET` / `DELETE /_search/scroll`; `POST /{index}/_search/point_in_time?keep_alive=1m`, `"pit": {"id": ...}` in `/_search`, `DELETE /_search/point_in_time` |

## Mappings

`text`, `keyword`, `long`, `integer`, `short`, `byte`, `float`, `double`, `half_float`, `scaled_float`, `boolean`,
`date`, objects, `nested`, multi-fields, field names with dots. Dynamic mapping as on a real node: strings become
`text` with a `keyword` sub-field, ISO dates become `date`, numbers `long` or `float`.

Mapping parameters: `index`, `doc_values`, `null_value`, `copy_to`, `enabled`, `coerce`, `ignore_above`, `dynamic`
(`true`, `false`, `strict`, also inside objects), `analyzer`, `search_analyzer`, `normalizer`.

## Analysis

| | |
|---|---|
| Built-in analyzers | `standard`, `simple`, `whitespace`, `keyword`, `stop` |
| Custom analyzers | `settings.analysis.analyzer` with a tokenizer (`standard`, `whitespace`, `keyword`, `letter`, `lowercase`) and token filters |
| Token filters | `lowercase`, `uppercase`, `asciifolding`, `trim`, `stop` (English or your own words), `edge_ngram`, `ngram`, `reverse`, `truncate`, `unique`, `length`; your own under `settings.analysis.filter` |
| Normalizers | `settings.analysis.normalizer` with `lowercase`, `uppercase`, `asciifolding`, `trim`: applied when a keyword is indexed and to `term`, `terms`, `prefix`, `wildcard` and `match` queries on it |
| `_analyze` | `analyzer`, `field`, `normalizer`, or `tokenizer` with `filter`; offsets, positions and token types as a node gives them |

Stemmers, synonyms, language analyzers and character filters are not simulated.

## Query DSL

`match_all`, `match_none`, `match` (operator, `minimum_should_match` in every form, boost, `fuzziness`, `analyzer`),
`match_phrase`, `match_phrase_prefix`, `match_bool_prefix`, `multi_match` (best fields, boosts, field patterns),
`term`, `terms`, `terms_set`, `range` (numbers, keywords, dates with rounding to the unit written and date math such
as `2024-01-15||+1M/d` and `now-7d/d`), `exists`, `ids`, `prefix`, `wildcard`, `regexp`, `fuzzy`, `bool` (`must`,
`should`, `filter`, `must_not`, `minimum_should_match`, boost), `constant_score`, `dis_max`, `nested` (with
`score_mode` and `inner_hits`), `query_string` and `simple_query_string` (operators, field prefixes, ranges, phrases,
wildcards, `_exists_`, `default_operator`, default fields), `function_score` (`weight`, `field_value_factor` with
every modifier, functions with filters, `score_mode`, `boost_mode`, `max_boost`, `min_score`).

## Search options

`size`, `from`, `sort` (fields, `order`, `missing`, `unmapped_type`, `_score`, `_doc`), `search_after`, `_source`
filtering (body and URL, wildcards), `track_total_hits`, `track_scores`, `min_score`, `post_filter`,
`terminate_after`, `collapse`, `docvalue_fields`, `fields`, `highlight` (`pre_tags`, `post_tags`, fields), `version`,
`seq_no_primary_term`, `scroll`, `pit`. In the URL: `q`, `df`, `default_operator`, `sort`, `size`, `from`,
`_source`, `rest_total_hits_as_int`, `typed_keys`, `filter_path`; an unknown parameter is refused as a node refuses
it.

## Aggregations

Buckets: `terms` (size, order, also by a metric, `missing`), `range`, `histogram`, `date_histogram`
(`calendar_interval`, `fixed_interval`, `format`, `min_doc_count`), `date_range`, `filter`, `filters`, `missing`,
`global`, `nested`, `reverse_nested`, `composite` (terms sources, `after`). Metrics: `avg`, `sum`, `min`, `max`,
`stats`, `extended_stats`, `value_count`, `cardinality`, `percentiles`, `percentile_ranks`, `top_hits`. Pipelines:
`bucket_sort`, `sum_bucket`, `avg_bucket`, `max_bucket`, `min_bucket`. All with sub-aggregations.

## Scripts

A subset of Painless for `_update`, `_bulk` updates and `_update_by_query`: assignments to `ctx._source` fields,
`+=` and the other compound assignments, `params`, `ctx._source.remove('f')`, list `add` / `remove` / `contains`,
`ctx.op = 'delete'` or `'noop'`, `if` / `else`. Scripts in searches (`script` query, `script_fields`, `script_score`,
script sorts) are not simulated.

## Errors

The status code and the JSON error body of a real node (`error.type`, `error.reason`, `root_cause`, and
`search_phase_execution_exception` around errors a shard raises). What is outside this page raises `NotSimulated`
in the process and answers HTTP 501 over HTTP.

## Component templates

`PUT`, `GET`, `DELETE /_component_template/<name>`, and `composed_of` in `/_index_template`: a new index gets the
component templates' mappings, settings and aliases in order, then the index template's own (recorded on 2.18, 2.19,
3.10). A component template in use cannot be deleted; an index template naming a missing one is refused.
`number_of_shards` is kept and shown; searches still run on one shard.

## pytest fixtures

`opensearch` (a `Simulator` served over HTTP, stopped after the test) and `opensearch_engine` (an `Engine`), from the
`pytest11` entry point. More in [recipes](recipes.md) and [errors](errors.md).
