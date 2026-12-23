# OpenSearch versions

`Simulator(version=...)` picks the OpenSearch version the simulator behaves like:
- `"2.18"`;
- `"2.19"`;
- `"3.10"`, the default and the newest.

Any other version is refused with `ValueError`. A patch number is ignored: `"2.19.8"` is `"2.19"`.

```python
from opensearch_simulator import Simulator

old = Simulator(version="2.18")
new = Simulator(version="3.10")
```

Every rule below was recorded on real nodes:
- the versions were OpenSearch 2.18.0, 2.19.8 and 3.10.1;
- each was the official Docker image, a single node with the security plugin disabled;
- the same scenario files ran on all three nodes;
- a request is listed only when the nodes answered it differently.

The recordings are in `tests/fixtures/real@2.18`, `real@2.19` and `real@3.10`.

## What changes in 2.19

| Area | 2.18 | 2.19 and 3.10 |
|---|---|---|
| `term` and other term-level queries on a `keyword` field with `"index": false` that has doc values | 400 `Cannot search on field [f] since it is not indexed.` | found through the doc values |
| `index.version.created` | `136397827` | `136408627` (2.19), `137317927` (3.10) |
| 405 `allowed:` method lists | `[GET, POST]`, `[DELETE, GET, HEAD, PUT]`, ... | `[POST, GET]`, `[HEAD, DELETE, PUT, GET]`, ... (3.10 has its own order) |

## What changes in 3.x

| Area | 2.18 and 2.19 | 3.10 |
|---|---|---|
| BM25 `_score` | Lucene 9: `idf × (k1 + 1) × tf / (tf + norm)` | Lucene 10: no `(k1 + 1)` factor, so every text score is 1/2.2 of the 2.x value |
| `term` / `terms` on a `keyword` field | BM25 score | the query's boost (1.0) |
| Size-0 search with aggregations | no `terminated_early` | `"terminated_early": true`, except with `match_none`, a `post_filter`, or a nested mapping searched with `match_all` |
| `match_all` sorted on one numeric field without `missing` | documents without a value come last with a sentinel sort value | documents without a value are left out of the hits (not of `hits.total`) |
| `exists` on a `text` field | `hits.total` counts every match | `hits.total` counts only documents with at least one token; the hit list still has them all |
| A sort whose first key is `_score` | `max_score: null` | `max_score` is filled |
| `percentiles` of a small set | interpolated between values | the value at position `floor(q × n)`, no interpolation (t-digest 3.3) |
| `percentile_ranks` | t-digest 3.2 interpolation | each value sits at the middle of its own slot: `(k + 0.5) / n` |
| An alias of several indexes in a single-document call | the indexes listed in reverse order | the indexes listed in name order |
| A point-in-time id that is not one | 400 `invalid id` | 500 `unsupported_version_exception` naming the version read from the id |
| Root `GET /` | `version.number` 2.18.0 / 2.19.8, `lucene_version` 9.12.x | 3.10.1, `lucene_version` 10.6.0 |

## How close each version is

Each file was scored once on every version before the fixes it led to; that first run is kept in the lab
(`first_runs/opensearch.json`). The files written before 0.3.0 had their first run on the versions at cedf077.

| File | 2.18 first / now | 2.19 first / now | 3.10 first / now |
|---|---|---|---|
| base (11) | 10 / 11 | 10 / 11 | 4 / 11 |
| features_0_2 (11) | 6 / 11 | 7 / 11 | 3 / 11 |
| gemini_r1a (40) | 39 / 40 | 39 / 40 | 12 / 40 |
| gemini_r1b (39) | 34 / 39 | 34 / 39 | 22 / 39 |
| gemini_r2a (39) | 31 / 39 | 32 / 39 | 30 / 39 |
| gemini_r2b (40) | 33 / 38 | 33 / 38 | 22 / 39 |
| holdout_a (40) | 36 / 40 | 37 / 40 | 19 / 40 |
| holdout_b (40) | 33 / 38 | 34 / 38 | 21 / 38 |
| more_0_2 (4) | 3 / 4 | 3 / 4 | 0 / 4 |
| p4_os_r1a (39) | 21 / 38 | 22 / 38 | 21 / 37 |
| p4_os_r1b (36) | 10 / 36 | 10 / 36 | 11 / 36 |
| p4_os_r2a (38) | 16 / 36 | 16 / 36 | 16 / 35 |
| p4_os_h1 (37) | 26 / 36 | 27 / 36 | 25 / 35 |
| holdout_r5 (27) | 11 / 26 | 11 / 26 | 13 / 26 |
| limits_0_5 (44) | 14 / 37 | 15 / 37 | 13 / 37 |
| everyday_0_5 (42) | 6 / 34 | 6 / 34 | 6 / 34 |
| second_0_5 (24) | 15 / 24 | 15 / 24 | 15 / 24 |

What still differs is listed in [limits](limits.md).
