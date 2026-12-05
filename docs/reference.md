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
| Indexes | `PUT /{index}` (mappings), `GET`, `HEAD`, `DELETE /{index}`, `GET` / `PUT /{index}/_mapping` |
| Documents | `PUT` / `POST /{index}/_doc/{id}`, `POST /{index}/_doc`, `_create`, `GET` / `HEAD` / `DELETE /{index}/_doc/{id}`, `GET /{index}/_source/{id}`, `POST /{index}/_update/{id}` (`doc`, `doc_as_upsert`, `upsert`) |
| Many documents | `POST /_bulk`, `POST /{index}/_bulk`, `_mget`, `_delete_by_query`, `_update_by_query` (without a script) |
| Search | `GET` / `POST /{index}/_search`, `/{index}/_count`, `/{index}/_refresh` |

## Mappings

`text` (standard analyzer), `keyword`, `long`, `integer`, `short`, `byte`, `float`, `double`, `half_float`,
`scaled_float`, `boolean`, `date`, objects, multi-fields. Dynamic mapping as on a real node: strings become `text`
with a `keyword` sub-field, ISO dates become `date`, numbers `long` or `float`.

## Query DSL

`match_all`, `match_none`, `match` (operator, `minimum_should_match` in every form, boost), `match_phrase`,
`multi_match` (best fields, boosts), `term`, `terms`, `range` (numbers, dates with rounding to the unit written,
keywords), `exists`, `ids`, `prefix`, `wildcard`, `bool` (`must`, `should`, `filter`, `must_not`,
`minimum_should_match`, boost), `constant_score`.

## Search options

`size`, `from`, `sort` (fields, `order`, `missing`, `_score`, `_doc`), `search_after`, `_source` filtering,
`track_total_hits`, `track_scores`, `min_score`, `post_filter`.

## Aggregations

`terms` (size, order), `avg`, `sum`, `min`, `max`, `stats`, `value_count`, `cardinality`, `range`, `histogram`,
`filter`, `missing`, with sub-aggregations.

## Errors

The status code and the JSON error body of a real node (`error.type`, `error.reason`, `root_cause`, and
`search_phase_execution_exception` around errors a shard raises). What is outside this page raises `NotSimulated`
in the process and answers HTTP 501 over HTTP.
