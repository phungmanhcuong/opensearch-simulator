# How it works

## Scoring

A `text` field is analysed like the standard analyzer: lower-cased words split at Unicode word boundaries, each Han
or Hiragana character alone. For every term the engine counts, over the live documents of the index, the documents
that have the field and those that have the term, and the average field length. The score of a term in a document is

```text
idf = ln(1 + (docCount - docFreq + 0.5) / (docFreq + 0.5))
score = boost * idf * 2.2 * freq / (freq + 1.2 * (0.25 + 0.75 * length / averageLength))
```

with the field length rounded the way Lucene stores it (exact below 24 terms, in steps above), and computed in
32-bit floats. `keyword` and `boolean` fields have no stored length: a term scores as if the field held one value.
A `bool` query adds the scores of its `must` and matching `should` clauses; `filter` and `must_not` do not score.

## From real OpenSearch to tests

1. A **scenario** is data: a list of HTTP requests (`tests/fixtures/scenarios`).
2. It is run once on **real OpenSearch 2.18.0, 2.19.8 and 3.10.1 nodes** and the answers are recorded (`tests/fixtures/real@<version>`), with
   index names replaced by placeholders and timings, node ids and index ids removed.
3. `tests/test_real.py` sends every scenario to a fresh simulator and compares status, body and scores.

Scenario files named `gemini_*` and `holdout_*` were written by Google Gemini, asked for cases an emulator is likely
to get wrong. Each was scored once before the engine was changed for it; that first run is kept in the
[comparison](comparison.md).

## The code

| File | What it holds |
|---|---|
| `opensearch_simulator/engine.py` | Indexes, mappings, documents, routing of requests, the core queries, BM25, sorting, the basic aggregations |
| `opensearch_simulator/more.py` | `query_string`, prefix and fuzzy queries, `nested`, `function_score`, the other aggregations, highlighting, scroll and point in time, scripted updates |
| `opensearch_simulator/analysis.py`, `stemming.py` | Analyzers, token and character filters, the English stemmer |
| `opensearch_simulator/highlighting.py` | The unified highlighter: sentences, passages, their scores |
| `opensearch_simulator/expressions.py` | Scripts in searches: one Painless expression, evaluated without `eval` |
| `opensearch_simulator/values.py` | Addresses, networks, date formats, time zones, numbers as Java prints them |
| `opensearch_simulator/analysis.py` | Tokenizers, token filters, custom analyzers and normalizers |
| `opensearch_simulator/errors.py` | `NotSimulated`, and the error bodies of a node |
| `opensearch_simulator/server.py` | The local HTTP server |

A custom analyzer runs its tokenizer and filters in order; a position that a stop filter empties is kept as a gap, so
phrase queries see the same distances as on a node. A scroll or a point in time keeps the result, or a copy of the
index, from the moment it was opened.
