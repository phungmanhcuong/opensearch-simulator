# Contributing

## Setup

```bash
git clone https://github.com/phungmanhcuong/opensearch-simulator
cd opensearch-simulator
python -m venv .venv && . .venv/bin/activate
pip install -e ".[test]" ruff
pytest -q && ruff check .
```

The tests need no server: the answers of real OpenSearch are fixtures in `tests/fixtures/real`.

## Rules

- **Real OpenSearch decides.** A behaviour goes in with a scenario in `tests/fixtures/scenarios` and its recording from
  OpenSearch 2.18, 2.19 and 3.10 in `tests/fixtures/real@<version>`. Do not write an answer from the documentation or from memory.
- **A first run happens once.** A file written after the code is scored before the engine is changed for it; that number
  stays in `docs/data/scores.json` (`first`). A score after a fix is another measurement.
- **Say what is not covered.** New gaps go into `docs/limits.md`; unsupported input raises `NotSimulated`.
- `docs/comparison.md` and the score block of the README are generated: `python tools/gen_docs.py`.
- One commit per change, in the imperative, no generated noise.
- **Tests are stories.** Each test tells what a user can rely on, with mockkit's `story` fixture: a one-line
  docstring, `story.given(...)`, `story.when(...)`, `story.then(...)` and plain asserts. After changing tests,
  write the document again: `pytest --mockkit-stories=docs/stories.md`.
