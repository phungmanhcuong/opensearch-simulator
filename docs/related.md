# Related projects

Read through the GitHub API on 2026-12-05 before version 0.2.0: what each project is, and what this one took from
its issue tracker. Ideas only; no code was copied.

| Project | Licence | What it is | Fit for a Python unit test |
|---|---|---|---|
| [vrcmarcos/elasticmock](https://github.com/vrcmarcos/elasticmock) | MIT | A decorator that replaces the `elasticsearch` Python client with a fake that keeps documents in a dict | No server; a few client methods, matching by simple comparison, no relevance scores |
| [matthewdeanmartin/openmock](https://github.com/matthewdeanmartin/openmock) | MIT | The same idea for `opensearch-py` (a fork of elasticmock) | As above, for the OpenSearch client |
| [elastic/elasticsearch-js-mock](https://github.com/elastic/elasticsearch-js-mock) | Apache-2.0 | For the Node.js client: you register the answer for each request | You write every answer yourself |
| [opensearch-project/opensearch-testcontainers](https://github.com/opensearch-project/opensearch-testcontainers), `testcontainers-python`, `pytest-elasticsearch` | Apache-2.0, LGPL-3.0 | A real node in a container or a local install | Exact behaviour; needs Docker or Java, 10 to 30 seconds per start |

When a real node can run where the tests run, use it. This package is for the case where nothing may be installed or
started: it answers HTTP like a node, so any client works (opensearch-py, `requests`, another language), and it
computes the answers (analysis, BM25 scores, aggregations) instead of replaying canned ones.

## What the issue trackers showed

The two Python mocks replace client methods one by one, so most of their issues are a method, parameter or client
version the mock does not know. Each topic was checked here against real OpenSearch 2.19:

| Issue in elasticmock / openmock | Here in 0.2.0 |
|---|---|
| `helpers.scan` does not work (elasticmock #11) | `_search?scroll=`, `/_search/scroll` and its `DELETE` are recorded: pages, a result that does not see later writes, the errors for `from` and `size: 0`; point in time as well |
| `put_alias` / `get_alias` do not work (elasticmock #39), index alias support (openmock #43) | aliases with filters, write index, several indexes and `/_aliases` actions |
| The search ignores `_source` (elasticmock #53, #40) | `_source` filtering in the body and in the URL, with wildcards, arrays of objects and dotted names |
| `if_seq_no` and `if_primary_term` (elasticmock #41) | compare-and-set and external versions with the node's 409 messages |
| Bulk API not working (elasticmock #73), `_type` in bulk (#65) | `_bulk` with index, create, update and delete lines, item-level errors, and the 400 for a malformed action line |
| `should` clauses missing (elasticmock #58), some query parameters do not work (#61) | `bool` with `minimum_should_match`, and the URL parameters of a search are checked as the node checks them (an unknown one is a 400) |
| The `skipped` key in `_shards` (elasticmock #50) | response envelopes are compared key by key with recordings |
| No `cat` client (elasticmock #59), no cluster methods (#8) | `_cat/indices`, `_cat/count`, `_cat/aliases` with `format=json`; `_cluster/health` |
| Aggregation support (openmock #21) | bucket, metric and pipeline aggregations listed in the [reference](reference.md) |
| Does not work with elasticsearch-dsl (elasticmock #4), with another client version (#79, #36), with another import style (#69) | nothing is patched: the client talks HTTP to the local server, so its version and the way it is imported do not matter |
| Simulate a server failure (elasticmock #28) | not built in; `Engine.request` can be wrapped by the test |

The lesson taken from those trackers: a fake that stands in for the client breaks with every client release and with
every helper that calls a method the fake lacks. This project stands in for the server instead, and takes each answer
from a recording of a real node.

## What Gemini was asked

Gemini 4 Neon was asked which missing features break application code most often. Its list was used as leads and
each item was recorded on a real node before it was written: custom analyzers and normalizers, date math in ranges,
`post_filter`, `date_histogram`, nested queries with `inner_hits`, highlighting, compare-and-set, scroll, point in
time, `query_string`, `match_phrase_prefix`, `top_hits`, `collapse`, fuzziness, `function_score`, `composite`,
`dis_max`, `fields`, percentiles, a subset of Painless for updates and `bucket_sort` were added. `geo_point`, the
completion suggester, `search_as_you_type` and decay functions are still outside ([limits](limits.md)).
