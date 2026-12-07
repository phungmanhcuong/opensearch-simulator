"""opensearch-simulator: OpenSearch in memory, with the responses, errors and BM25 scores of a real OpenSearch 2.x
node.

    from opensearch_simulator import Simulator

    with Simulator() as sim:                      # an HTTP server on a free local port
        client = OpenSearch(sim.url)              # opensearch-py, requests, curl: any HTTP client
        client.index(index="books", id="1", body={"title": "Dune"}, refresh=True)
"""
from .engine import Engine, NotSimulated
from .server import Simulator

__version__ = "0.4.0"
__all__ = ["Simulator", "Engine", "NotSimulated"]
