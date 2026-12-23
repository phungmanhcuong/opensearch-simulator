# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.5.0] - 2026-12-23

### Added
- Fields: `ip` (addresses, networks, `ip_range`), date `format` and `time_zone`, `dynamic_templates`, `ignore_malformed`,
  `store`, `_source` includes and excludes, `_routing.required`, `date_detection`, `numeric_detection`.
- Analysis: the `english` analyzer, English stemmers, synonyms of single words, character filters.
- Search: `rescore`, `script_fields`, `script` and `script_score` queries, `_script` sorts (one Painless expression),
  `boosting`, decay functions, sort `mode` and `nested.filter`, `matched_queries`, `stored_fields`.
- The `unified` highlighter: passages by sentence instead of the whole text, phrases marked as phrases.
- Aggregations: `ip_range`, `weighted_avg`, `cumulative_sum`, `derivative`, `bucket_script`, `bucket_selector`,
  `composite` over dates and numbers, `include` / `exclude`, `hard_bounds`, `keyed`, `gap_policy`.

### Changed
- An option, mapping parameter or setting that is not simulated raises `NotSimulated`. Before, many were ignored and the
  search answered as if they were not there.

### Fixed
- Scores of prefixes, fuzzy terms, n-grams, phrases with several tokens at a position, and fields without norms are those of
  a real node.
- `match` with `operator: and` and `minimum_should_match` finds nothing, as on a node; `ignore_above` counts as Java does
  (an emoji is two); `strict` refuses unknown fields that are `null`; a nested query two levels deep finds its documents;
  `min_score` applies to aggregations; `_mget` checks `version`; `_msearch` heads take `ignore_unavailable`.
- An index without the sort field reports failed shards; too many buckets are a 503; a component template that no longer
  merges is refused.
- `top_hits` inside a `nested` aggregation gave wrong hits: it is refused.
- `/_search/template` was answered like `_search`: it is refused.
- `docs/limits.md` listed gaps that were already closed; every entry was run again on OpenSearch 2.18, 2.19 and 3.10.

## [0.4.1] - 2026-12-07

### Fixed
- From the held-out file Gemini wrote for 0.4.0, recorded on 2.18, 2.19 and 3.10 and scored once on the frozen 0.4.0
  (11, 11 and 13 of 27 scenarios agreed; now 18, 18 and 20): component templates refuse a body without `template`,
  unknown fields and bad settings; a pattern that matches no component template is `404 {"component_templates": []}`;
  deleting a missing one is `index_template_missing_exception`; object fields from templates and the request merge
  their properties; settings in every form (top level, `index` object, nested objects) are read and checked
  (`number_of_shards` 1 to 1024, `number_of_replicas` >= 0, `max_result_window` >= 1, with the server's messages);
  `number_of_shards` of a closed index is final; `number_of_replicas` set later shows in `_cat/indices`; shard counts
  in `_shards` of search, count and refresh and the `pri` column follow `number_of_shards`; histogram intervals:
  missing, zero, negative and non-numeric as recorded (the 0.4.0 message for a zero interval was not the server's).

## [0.4.0] - 2026-12-07

### Added
- Component templates (`/_component_template`, `composed_of`), recorded on 2.18, 2.19 and 3.10 first
  (`features_0_4.json`: first run 0 of 1 per version, now 1 of 1); `number_of_shards` from a template or the request
  is shown as given.
- Fixed after the Gemini review of the diff (checked in the code): a histogram interval of 0 or less is refused (it
  looped); component template settings keep nested values and lowercase booleans; object fields from several
  component templates merge their sub-properties; a bad `number_of_shards` or `max_result_window` is a 400, not a 500.
- pytest fixtures `opensearch` and `opensearch_engine` (`pytest11` entry point).
- Docs: [recipes](docs/recipes.md), [migrating](docs/migrating.md), [errors](docs/errors.md), [FAQ](docs/faq.md); every
  recipe runs in the tests; the stale `flat_object` row in limits corrected.

## [0.3.0] - 2026-12-06

### Added
- `Simulator(version="2.18" | "2.19" | "3.10")`, default 3.10. Every rule comes from recordings of OpenSearch 2.18.0,
  2.19.8 and 3.10.1 ([versions](docs/versions.md)): Lucene 10 BM25 and keyword term scores, `terminated_early`,
  sorting, `exists` totals, `max_score` and t-digest percentiles of 3.x; 405 method orders; created versions;
  `cardinality` `execution_hint`, the `template` query, `skip_list`, terms lookup by query, `derived_source`,
  `max_nested_depth`, JSON nesting limits and wildcard `doc_values`, each from the version that has it.
- Field types `wildcard`, `match_only_text` and `unsigned_long`; sloppy phrases; `multi_match` `tie_breaker`;
  terms lookup; `_msearch` with a point in time; typed paths and removed parameters refused as the node does.

### Fixed
- Found by the 0.3.0 rounds: `missing` on metric aggregations; internal versioning refused; bulk id limit and
  per-item concurrency; `_mget` source filters and closed indexes; by-query `max_docs`, `sort` and `conflicts`;
  closed indexes; alias `is_hidden`; templates checked after composition; a disabled `_source`; mixed dynamic
  arrays; `nested` inside `nested`; unknown index settings; `"dynamic": "true"` shown.


### Fixed
- From the recordings of OpenSearch 2.19.1: sibling bucket pipelines (`sum_bucket`, `avg_bucket`, `max_bucket`,
  `min_bucket`) skip empty buckets by default and name keys by `key_as_string`; aggregations see only hits above
  `min_score`; `query_string` ranges may mix brackets (`[10 TO 20}`); an index takes `number_of_replicas` from its
  settings or template, which write answers show in `_shards.total`. A sort with `unmapped_type` of a float type gives a document without the field `Infinity` or `-Infinity`, as a double. In `_msearch`, a shard-level search error has the same shape as in `_search` (all shards failed, with the failed shard).

## [0.2.1] - 2026-12-05

### Fixed
- Found by the 0.2.0 held-out file, each from its recording of OpenSearch 2.19.1: sort `mode` (`min`, `max`, `sum`,
  `avg`, `median`) on multi-valued fields, whole numbers rounded half up for integer fields; a field named in both
  `fields` and `docvalue_fields` is shown as the fields API shows it; a whole number out of range for a `byte` or
  `short` field gives the "out of range" cause.

## [0.2.0] - 2026-12-05

### Added
- Mapping parameters `index`, `doc_values`, `null_value`, `copy_to`, `enabled`, `coerce`, `ignore_above` and
  `dynamic`, which 0.1.0 accepted and ignored; field names with dots; the `nested` type.
- Custom analyzers, token filters and normalizers; the built-in `simple`, `whitespace`, `keyword` and `stop`
  analyzers on fields; `_analyze`.
- Aliases, index templates, comma lists and wildcards of indexes, `_reindex`, `_msearch`, `_settings`, `_cat`,
  `_cluster/health`, closed indexes.
- Scroll and point in time.
- Queries: `query_string`, `simple_query_string`, `match_phrase_prefix`, `match_bool_prefix`, `fuzzy`, `regexp`,
  `dis_max`, `nested` with `inner_hits`, `terms_set`, `function_score`, fuzziness in `match`, date math in `range`.
- Search options: `highlight`, `collapse`, `docvalue_fields`, `fields`, `terminate_after`, `unmapped_type`, source
  filtering with wildcards, `q` and `sort` in the URL, `typed_keys`, `rest_total_hits_as_int`.
- Aggregations: `date_histogram`, `date_range`, `filters`, `global`, `nested`, `reverse_nested`, `composite`,
  `top_hits`, `percentiles`, `percentile_ranks`, `extended_stats`, `bucket_sort` and the bucket pipelines.
- Scripted updates with a subset of Painless; compare-and-set (`if_seq_no`) and external versions.
- [docs/related.md](docs/related.md): the closest projects and what their issue trackers showed.

### Changed
- The differences the held-out file of 0.1.0 found were corrected (35 of its 40 scenarios agree now, 22 before): the
  order in which a request is checked, `_source` in arrays, field patterns, messages of refused documents.
- An unknown URL parameter of a search is refused with the node's 400.

## [0.1.0] - 2026-12-05

### Added
- The simulator ([reference](docs/reference.md)), with recordings of real OpenSearch as the test suite.
- Scenario files written by Google Gemini, each scored once before the engine was changed for it
  ([comparison](docs/comparison.md)).
- [docs/real-findings.md](docs/real-findings.md) and [docs/limits.md](docs/limits.md).

[0.2.0]: https://github.com/phungmanhcuong/opensearch-simulator/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/phungmanhcuong/opensearch-simulator/releases/tag/v0.1.0
