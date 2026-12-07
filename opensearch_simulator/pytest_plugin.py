"""pytest fixtures, registered through the `pytest11` entry point when opensearch-simulator is installed.

    def test_search(opensearch):
        from opensearchpy import OpenSearch
        client = OpenSearch(opensearch.url)

`opensearch`: a Simulator (OpenSearch 3.10) served over HTTP on a free port, stopped after the test (`.url`,
`.request(method, path, body)`). `opensearch_engine`: the engine alone, in process, without HTTP.
"""
import pytest


@pytest.fixture()
def opensearch():
    from .server import Simulator
    with Simulator() as sim:
        yield sim


@pytest.fixture()
def opensearch_engine():
    from .engine import Engine
    return Engine()
