"""OpenSearch scenarios: a list of HTTP requests run against a target; the answers are recorded, masked and compared.

A scenario: {"name", "service": "opensearch", "resources": {"i1": "index"}, "steps": [{"method": "PUT",
"path": "/${i1}/_doc/1?refresh=true", "body": {...}} | {"method": "POST", "path": "/_bulk", "ndjson": [..]}]}.
Index names are placeholders; every path must start with a declared index (or be /_bulk, /_mget, /_search with
declared indexes only in the body), so a scenario cannot touch another index.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
import uuid

PREFIX = "simtest-"
VOLATILE = {"took", "uuid", "creation_date", "provided_name", "index_uuid", "node", "line", "col", "_scroll_id", "pit_id",
            "creation_time", "index.creation_date", "index.uuid"}   # the last two: settings shown with flat_settings
GLOBAL_PATHS = ("/_bulk", "/_mget", "/_msearch", "/_refresh", "/_analyze", "/_aliases", "/_reindex", "/_cluster/health",
                "/", "/_search/scroll", "/_search/point_in_time", "/_search")   # /_search only with a point in time (see run)
OWNED_PATHS = ("_alias", "_index_template", "_component_template", "_cat/indices", "_cat/count", "_cat/aliases")     # /<these>/<a name of the scenario>
HARMLESS = ("nosuch-index-zz", "Bad_Name", "_bad")      # names that must not exist or cannot be created


class NotAllowed(Exception):
    pass


def names_for(scenario: dict, run_id: str) -> dict:
    return {k: f"{PREFIX}{run_id}-{k}" for k in scenario.get("resources", {})}


def _fill(value, names: dict):
    if isinstance(value, str):
        return re.sub(r"\$\{([a-z][a-z0-9]{0,5})\}", lambda m: names[m.group(1)], value)
    if isinstance(value, dict):
        return {_fill(k, names): _fill(v, names) for k, v in value.items()}
    if isinstance(value, list):
        return [_fill(v, names) for v in value]
    return value


def check(path: str, names: dict):
    first = path.split("?")[0].strip("/").split("/")[0]
    if path.split("?")[0] in GLOBAL_PATHS:
        return
    plain = path.split("?")[0].strip("/")
    for owned in OWNED_PATHS:
        if plain.startswith(owned + "/"):
            first = plain[len(owned) + 1:].split("/")[0]
    targets = first.split(",")
    mine = tuple(names.values())
    if not first or any(not (t in HARMLESS or t.startswith(mine)) for t in targets):
        raise NotAllowed(f"path {path!r} does not start with an index of this scenario")


def http_target(base: str):
    def send(method: str, path: str, body):
        data, headers = None, {}
        if body is not None:
            data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            headers["Content-Type"] = "application/x-ndjson" if isinstance(body, str) else "application/json"
        req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                status, raw = r.status, r.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        try:
            return status, json.loads(raw) if raw else None
        except ValueError:
            return status, raw.decode(errors="replace")
    return send


def run(scenario: dict, send, run_id: str = "") -> dict:
    run_id = run_id or uuid.uuid4().hex[:10]
    owned = names_for(scenario, run_id)
    names, kept, steps = dict(owned), {}, []               # names also holds values kept from answers (scroll ids)
    for st in scenario["steps"]:
        path = _fill(st["path"], names)
        check(path, owned)
        if st["path"].split("?")[0] == "/_search" and "pit" not in (st.get("body") or {}):
            raise NotAllowed("/_search without an index needs a point in time")
        if st["path"].split("?")[0] in ("/_aliases", "/_reindex") and isinstance(st.get("body"), dict):
            raw = json.dumps(_fill(st["body"], names))       # these change indexes named in the body: only our own
            for found in re.findall(r'"(?:index|alias)"\s*:\s*"([^"]+)"', raw) + re.findall(r'"(?:indices|aliases)"\s*:\s*\[([^\]]*)\]', raw):
                for one in re.findall(r'[^",\s]+', found):
                    if not (one.startswith(tuple(owned.values())) or one in HARMLESS):
                        raise NotAllowed(f"{st['path']} names {one!r}")
        if "ndjson" in st:
            lines = _fill(st["ndjson"], names)
            for line in lines[::1]:
                for action in ("index", "create", "update", "delete"):
                    if isinstance(line, dict) and set(line) == {action} and "_index" in line[action] \
                            and not str(line[action]["_index"]).startswith(tuple(owned.values())):
                        raise NotAllowed(f"bulk action on {line[action]['_index']!r}")
            body = "".join(json.dumps(x) + "\n" for x in lines)
        else:
            body = _fill(st.get("body"), names) if "body" in st else None
        try:
            status, answer = send(st["method"].upper(), path, body)
        except Exception as e:  # noqa: BLE001  (a simulator that raises is a result: it counts as a difference)
            status, answer = None, {"crash": type(e).__name__, "message": str(e)[:160]}
        for var, key in (st.get("keep") or {}).items():
            got = answer.get(key) if isinstance(answer, dict) else None
            names[var] = kept[var] = got if isinstance(got, str) else "missing-" + var
        steps.append({"method": st["method"].upper(), "path": st["path"], "status": status, "response": answer})
    return {"name": scenario["name"], "service": "opensearch", "names": owned, "kept": kept, "steps": steps}


def cleanup(send, names: dict):
    for n in names.values():
        send("DELETE", "/" + n + "*", None)
        send("DELETE", "/_index_template/" + n, None)
        send("DELETE", "/_component_template/" + n, None)


def mask(record: dict) -> dict:
    names = {v: "${" + k + "}" for k, v in record["names"].items()}
    names.update({v: "${" + k + "}" for k, v in (record.get("kept") or {}).items() if v})

    def text(s: str) -> str:
        for real, ph in names.items():
            s = s.replace(real, ph)
        s = re.sub(r"/[A-Za-z0-9_-]{22}\]", "/<uuid>]", s)
        s = re.sub(r"\[\d+:\d+\]", "[<pos>]", s)
        s = re.sub(r"No search context found for id \[\d+\]", "No search context found for id [<ctx>]", s)
        return re.sub(PREFIX + r"[0-9a-f]{10}-", PREFIX + "<run>-", s)

    def walk(v, key=None):
        if isinstance(v, dict):
            return {text(k): ("<" + k + ">" if k in VOLATILE else walk(x, k)) for k, x in v.items()
                    if k not in ("stack_trace",)}
        if isinstance(v, list):
            return [walk(x, key) for x in v]
        if isinstance(v, str):
            return text(v)
        if isinstance(v, float) and key in ("_score", "max_score", "value", "avg", "sum", "min", "max", "sort"):
            return float(f"{v:.5g}")           # scores are float32 in OpenSearch: compare five significant digits
        return v

    return {"name": record["name"], "service": "opensearch",
            "steps": [{**s, "response": walk(s["response"])} for s in record["steps"]]}


def compare(real: dict, other: dict) -> dict:
    rows = []
    for a, b in zip(real["steps"], other["steps"]):
        same_status = a["status"] == b["status"]
        same_class = (a["status"] or 0) // 100 == (b["status"] or 0) // 100
        ra, rb = a["response"], b["response"]
        if isinstance(ra, dict) and "error" in ra and same_class and a["status"] >= 400:
            ta = ra["error"].get("type") if isinstance(ra["error"], dict) else ra["error"]
            tb = (rb or {}).get("error", {}).get("type") if isinstance((rb or {}).get("error"), dict) else (rb or {}).get("error")
            rows.append({"outcome": same_status and ta == tb, "values": same_status and ta == tb,
                         "message": ra == rb})
        else:
            rows.append({"outcome": same_status, "values": same_status and ra == rb, "message": same_status and ra == rb})
    return {"name": real["name"], "steps": rows, "agrees": all(r["values"] for r in rows) and len(real["steps"]) == len(other["steps"])}
