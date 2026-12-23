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
`date`, `ip`, objects, `nested`, `wildcard`, `match_only_text`, `unsigned_long`, `flat_object`, multi-fields, field names with dots. Dynamic mapping as on a real node: strings become
`text` with a `keyword` sub-field, ISO dates become `date`, numbers `long` or `float`.

Mapping parameters: `index`, `doc_values`, `null_value`, `copy_to`, `enabled`, `coerce`, `ignore_above`, `dynamic`
(`true`, `false`, `strict`, also inside objects), `analyzer`, `search_analyzer`, `normalizer`, `format` of dates (named
formats and patterns, `||` between several), `ignore_malformed` (`_ignored` in the hit), `store`, `norms`, `index_options`.

Of the mapping itself: `dynamic_templates` (`match`, `unmatch`, `path_match`, `path_unmatch`, `match_mapping_type`,
`match_pattern`, `{name}`, `{dynamic_type}`), `date_detection`, `numeric_detection`, `_source` (`enabled`, `includes`,
`excludes`), `_routing.required`, `_meta`. A parameter that is not simulated is refused by name.

## Analysis

| | |
|---|---|
| Built-in analyzers | `standard`, `simple`, `whitespace`, `keyword`, `stop`, `english` |
| Custom analyzers | `settings.analysis.analyzer` with a tokenizer (`standard`, `whitespace`, `keyword`, `letter`, `lowercase`) and token filters |
| Token filters | `lowercase`, `uppercase`, `asciifolding`, `trim`, `stop` (English or your own words), `edge_ngram`, `ngram`, `reverse`, `truncate`, `unique`, `length`, `porter_stem`, `stemmer` (English), `synonym` and `synonym_graph` (single words); your own under `settings.analysis.filter` |
| Character filters | `html_strip`, `mapping`, `pattern_replace`; offsets point into the original text |
| Normalizers | `settings.analysis.normalizer` with `lowercase`, `uppercase`, `asciifolding`, `trim`: applied when a keyword is indexed and to `term`, `terms`, `prefix`, `wildcard` and `match` queries on it |
| `_analyze` | `analyzer`, `field`, `normalizer`, or `tokenizer` with `filter`; offsets, positions and token types as a node gives them |

Other language analyzers, `shingle` and synonyms of several words are not simulated.

## Query DSL

`match_all`, `match_none`, `match` (operator, `minimum_should_match` in every form, boost, `fuzziness`, `analyzer`),
`match_phrase` and `match_phrase_prefix` (with `slop`), `match_bool_prefix`, `multi_match` (every type but
`cross_fields`; boosts, field patterns, `tie_breaker`),
`term`, `terms`, `terms_set`, `range` (numbers, keywords, dates with rounding to the unit written and date math such
as `2024-01-15||+1M/d` and `now-7d/d`, `format`, `time_zone`), `exists`, `ids`, `prefix`, `wildcard`, `regexp`, `fuzzy`, `bool` (`must`,
`should`, `filter`, `must_not`, `minimum_should_match`, boost), `constant_score`, `dis_max`, `nested` (with
`score_mode` and `inner_hits`), `query_string` and `simple_query_string` (operators, field prefixes, ranges, phrases,
wildcards, `_exists_`, `^boost`, `~fuzzy`, `~slop`, `/regex/`, `default_operator`, default fields), `boosting`, `script`,
`script_score`, `function_score` (`weight`, `field_value_factor` with
every modifier, `gauss`, `exp` and `linear` decay, functions with filters, `score_mode`, `boost_mode`, `max_boost`, `min_score`). A `term` or `range` on an `ip` field takes addresses and networks (`10.0.0.0/8`). Clauses take a
`_name`, shown in `matched_queries`. Scores are those of a real node, also for prefixes, fuzzy terms, n-grams and phrases.

## Search options

`size`, `from`, `sort` (fields, `order`, `missing`, `unmapped_type`, `mode`, `nested` with a filter, `_score`, `_doc`,
`_script`), `search_after`, `_source`
filtering (body and URL, wildcards), `track_total_hits`, `track_scores`, `min_score`, `post_filter`,
`terminate_after`, `collapse`, `docvalue_fields`, `fields`, `stored_fields`, `script_fields`, `rescore`,
`highlight` (the `unified` highlighter: passages of `fragment_size` by sentence, `number_of_fragments`, `no_match_size`,
`order`, `highlight_query`, `require_field_match`, tags; a phrase is marked as a phrase), `version`,
`seq_no_primary_term`, `scroll`, `pit`. In the URL: `q`, `df`, `default_operator`, `sort`, `size`, `from`,
`_source`, `rest_total_hits_as_int`, `typed_keys`, `filter_path`; an unknown parameter is refused as a node refuses
it.

## Aggregations

Buckets: `terms` (size, order, also by a metric or several keys, `missing`, `include`, `exclude`,
`min_doc_count`), `range`, `ip_range`, `histogram` (`offset`, `extended_bounds`, `hard_bounds`), `date_histogram`
(`calendar_interval`, `fixed_interval`, `format`, `min_doc_count`, `time_zone`, `offset`, `extended_bounds`), `date_range`, `filter`, `filters`, `missing`,
`global`, `nested`, `reverse_nested`, `composite` (terms, histogram and date_histogram sources, `missing_bucket`, `after`). Metrics: `avg`, `sum`, `min`, `max`,
`stats`, `extended_stats`, `value_count`, `cardinality`, `percentiles`, `percentile_ranks`, `weighted_avg`, `top_hits`. Pipelines:
`bucket_sort`, `sum_bucket`, `avg_bucket`, `max_bucket`, `min_bucket`, `cumulative_sum`, `derivative`,
`bucket_script`, `bucket_selector`, with `gap_policy`. All with sub-aggregations, `keyed` and `meta`; more than 65,535 buckets are
`too_many_buckets_exception`, as on a node.

## Scripts

A subset of Painless for `_update`, `_bulk` updates and `_update_by_query`: assignments to `ctx._source` fields,
`+=` and the other compound assignments, `params`, `ctx._source.remove('f')`, list `add` / `remove` / `contains`,
`ctx.op = 'delete'` or `'noop'`, `if` / `else`.

In searches (`script` query, `script_fields`, `script_score`, `_script` sorts, `bucket_script`, `bucket_selector`) one
expression: `doc['f'].value`, `.size()`, `.empty`, `params`, `_score`, arithmetic with Java's rules (whole numbers divide to whole
numbers), comparisons, `&&`, `||`, `!`, `? :`, `Math.*`, string `+`. Anything else raises `NotSimulated`.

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
