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
2. It is run once on a **real OpenSearch 2.19.1 node** and the answers are recorded (`tests/fixtures/real`), with
   index names replaced by placeholders and timings, node ids and index ids removed.
3. `tests/test_real.py` sends every scenario to a fresh simulator and compares status, body and scores.

Scenario files named `gemini_*` and `holdout_*` were written by Google Gemini, asked for cases an emulator is likely
to get wrong. Each was scored once before the engine was changed for it; the held-out file was scored once and the
engine was not changed afterwards.
