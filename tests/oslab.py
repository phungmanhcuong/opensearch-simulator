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
VOLATILE = {"took", "uuid", "creation_date", "provided_name", "index_uuid", "node", "line", "col"}
GLOBAL_PATHS = ("/_bulk", "/_mget", "/_msearch", "/_refresh", "/_analyze")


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
    targets = first.split(",")
    if not first or any(t not in names.values() for t in targets):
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
    names = names_for(scenario, run_id)
    steps = []
    for st in scenario["steps"]:
        path = _fill(st["path"], names)
        check(path, names)
        if "ndjson" in st:
            lines = _fill(st["ndjson"], names)
            for line in lines[::1]:
                for action in ("index", "create", "update", "delete"):
                    if isinstance(line, dict) and set(line) == {action} and "_index" in line[action] \
                            and line[action]["_index"] not in names.values():
                        raise NotAllowed(f"bulk action on {line[action]['_index']!r}")
            body = "".join(json.dumps(x) + "\n" for x in lines)
        else:
            body = _fill(st.get("body"), names) if "body" in st else None
        try:
            status, answer = send(st["method"].upper(), path, body)
        except Exception as e:  # noqa: BLE001  (a simulator that raises is a result: it counts as a difference)
            status, answer = None, {"crash": type(e).__name__, "message": str(e)[:160]}
        steps.append({"method": st["method"].upper(), "path": st["path"], "status": status, "response": answer})
    return {"name": scenario["name"], "service": "opensearch", "names": names, "steps": steps}


def cleanup(send, names: dict):
    for n in names.values():
        send("DELETE", "/" + n, None)


def mask(record: dict) -> dict:
    names = {v: "${" + k + "}" for k, v in record["names"].items()}

    def text(s: str) -> str:
        for real, ph in names.items():
            s = s.replace(real, ph)
        s = re.sub(r"/[A-Za-z0-9_-]{22}\]", "/<uuid>]", s)
        s = re.sub(r"\[\d+:\d+\]", "[<pos>]", s)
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
