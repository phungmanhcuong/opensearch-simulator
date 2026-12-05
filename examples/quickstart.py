import json
import urllib.request

from opensearch_simulator import Simulator


def call(url, method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url + path, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read())


with Simulator() as sim:                            # an HTTP server on a free local port, gone after the block
    call(sim.url, "PUT", "/books", {"mappings": {"properties": {"title": {"type": "text"}, "genre": {"type": "keyword"},
                                                               "year": {"type": "integer"}}}})
    for i, (title, genre, year) in enumerate([("Dune", "scifi", 1965), ("Dune Messiah", "scifi", 1969),
                                              ("Emma", "classic", 1815)], 1):
        call(sim.url, "PUT", f"/books/_doc/{i}?refresh=true", {"title": title, "genre": genre, "year": year})

    found = call(sim.url, "POST", "/books/_search", {
        "query": {"bool": {"must": [{"match": {"title": "dune"}}], "filter": [{"range": {"year": {"gte": 1960}}}]}},
        "aggs": {"by_genre": {"terms": {"field": "genre"}}}})
    for hit in found["hits"]["hits"]:
        print(hit["_id"], round(hit["_score"], 4), hit["_source"]["title"])
    print(found["aggregations"]["by_genre"]["buckets"])
