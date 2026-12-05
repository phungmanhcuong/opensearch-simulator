# What real OpenSearch does

Behaviours found in the recordings that differ from what is commonly assumed.

| Request | Real OpenSearch |
|---|---|
| `match` with a term repeated in the query (`fox fox`) | each occurrence is a clause: the score doubles, and it counts twice for `minimum_should_match` |
| `minimum_should_match: 5` on three terms | no hits; the number is not capped at the number of terms |
| `bool` with only `should` clauses and `minimum_should_match: 0` | still needs one clause to match |
| `term` on a `keyword` field with several values per document | scored as if every document had one value, against the real average: not the same score as on single-valued fields |
| `term` / `match` / `range` on a `date` with `2025-03-15` | the whole day: `lte` and `gt` round up to its end, `gte` and `lt` down to its start |
| Han text in a `text` field | every character is its own term |
| sorting on a field some documents lack | the missing value is `Long.MAX_VALUE` / `MIN_VALUE` for `long` and `date`, the 32-bit bounds for `integer` and `boolean`, at the end in both directions |
| `sort` on a `text` field, `terms` aggregation on one | HTTP 400: field data is disabled |
| `search_after` together with `from` | HTTP 500 |
| `track_total_hits: 2` with more hits | `{"value": 2, "relation": "gte"}` |
| `value_count` on a `keyword` field with a repeated value in one document | the value is counted once per document |
| `range` aggregation with overlapping ranges | buckets ordered by `from`, then `to`, not as written |
| `PUT` of the value `1` into a `boolean` field | HTTP 400: only `true`, `false` and their strings are accepted |
| `_mget` naming a missing index | HTTP 200 with an error object for that document |
| `_update` with `doc_as_upsert` on a missing index | creates the index |
| `DELETE` of a missing document | HTTP 404 with `result: not_found`, and the version still grows |
