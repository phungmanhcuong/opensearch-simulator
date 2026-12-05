"""The OpenSearch engine: indexes, mappings, documents, search with BM25 scoring and aggregations, in memory.

Response shapes, error types and scores follow recordings of real OpenSearch 2.19 (tests/fixtures/real).
"""
from __future__ import annotations

import base64
import copy
import datetime
import fnmatch
import json
import math
import os
import re
import struct
import time
from typing import Optional
from urllib.parse import parse_qs, unquote

TOKEN = re.compile(r"\w+(?:(?:[.'’:](?=[^\W\d])|(?<=\d)[.,](?=\d))\w+)*")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?:T\d{2}(?::\d{2}(?::\d{2}(?:\.\d+)?)?)?(?:Z|[+-]\d{2}:?\d{2})?)?")
INTS = {"long": 63, "integer": 31, "short": 15, "byte": 7}
FLOATS = ("float", "double", "half_float", "scaled_float")
SHARDS = {"total": 1, "successful": 1, "skipped": 0, "failed": 0}
WRITE_SHARDS = {"total": 2, "successful": 1, "failed": 0}
FIELDDATA = ("Text fields are not optimised for operations that require per-document field data like aggregations and "
             "sorting, so these operations are disabled by default. Please use a keyword field instead. Alternatively, "
             "set fielddata=true on [{}] in order to load field data by uninverting the inverted index. Note that this "
             "can use significant memory.")
K1, B = 1.2, 0.75


class NotSimulated(NotImplementedError):
    """The API or option is outside what this simulator covers (see docs/limits.md)."""


class Failure(Exception):
    def __init__(self, status: int, kind: str, reason: str, in_search: bool = False, cause: Optional[dict] = None,
                 **extra):
        super().__init__(reason)
        self.status, self.kind, self.reason, self.cause, self.extra = status, kind, reason, cause, extra
        self.shard = in_search          # raised while a shard ran a search: wrapped as "all shards failed"

    def body(self, index: Optional["Index"] = None) -> dict:
        root = {"type": self.kind, "reason": self.reason, **self.extra}
        if self.shard and index is not None:
            inner = {**root, **({"caused_by": self.cause} if self.cause else {})}
            if self.kind == "query_shard_exception":
                root.update(index=index.name, index_uuid=index.uuid)
                inner = {**root, **({"caused_by": self.cause} if self.cause else {})}
            err = {"root_cause": [root], "type": "search_phase_execution_exception", "reason": "all shards failed",
                   "phase": "query", "grouped": True,
                   "failed_shards": [{"shard": 0, "index": index.name, "node": "simulatedNode0000000000", "reason": inner}]}
            if self.kind != "query_shard_exception":
                err["caused_by"] = {**inner, "caused_by": inner}
            return {"error": err, "status": self.status}
        err = {"root_cause": [root], **root}
        if self.cause:
            err["caused_by"] = self.cause
        return {"error": err, "status": self.status}


def bad(reason: str, **kw) -> Failure:
    return Failure(400, "illegal_argument_exception", reason, **kw)


def parsing(reason: str) -> Failure:
    return Failure(400, "parsing_exception", reason, line=1, col=1)


def float32(x: float) -> float:
    return struct.unpack("f", struct.pack("f", x))[0]


CJK = re.compile(r"([\u3040-\u309f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])")
METHODS = {"_search": "GET, POST", "_count": "GET, POST", "_update": "POST", "_delete_by_query": "POST",
           "_update_by_query": "POST", "_mapping": "GET, POST, PUT", "_mget": "GET, POST", "_bulk": "POST, PUT",
           "_refresh": "GET, POST", "_doc": "GET, HEAD, POST, DELETE, PUT", "_create": "POST, PUT",
           "_source": "GET, HEAD"}
TYPES = {"text", "keyword", "long", "integer", "short", "byte", "float", "double", "half_float", "scaled_float", "boolean",
         "date", "object"}


def tokens(text: str) -> list:
    out = []
    for word in TOKEN.findall(text):
        if len(word) > 255:
            continue
        for piece in CJK.split(word):       # the standard tokenizer emits every Han or Hiragana character alone
            if piece:
                out.append(piece.lower())
    return out


def float32_text(x: float) -> float:
    """The value as OpenSearch prints a float: the shortest decimal that gives the same 32-bit float."""
    x = float32(x)
    for digits in range(1, 10):
        short = float(f"{x:.{digits}g}")
        if float32(short) == x:
            return short
    return x


def day_bounds(value) -> Optional[tuple]:
    """(start, end) in milliseconds when a date string names a whole day, month or year: comparisons round to it."""
    if not isinstance(value, str):
        return None
    m = re.fullmatch(r"(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?", value) or re.fullmatch(r"(\d{4})/(\d{2})/(\d{2})", value)
    if not m:
        return None
    y, mo, d = int(m.group(1)), m.group(2), m.group(3)
    start = datetime.datetime(y, int(mo or 1), int(d or 1), tzinfo=datetime.timezone.utc)
    if d:
        end = start + datetime.timedelta(days=1)
    elif mo:
        end = datetime.datetime(y + (int(mo) == 12), int(mo) % 12 + 1, 1, tzinfo=datetime.timezone.utc)
    else:
        end = datetime.datetime(y + 1, 1, 1, tzinfo=datetime.timezone.utc)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000) - 1


def _int4(i: int) -> int:
    bits = i.bit_length()
    if bits < 4:
        return i
    shift = bits - 4
    return ((i >> shift) & 0x07) | ((shift + 1) << 3)


def norm_length(n: int) -> int:
    """The field length as Lucene keeps it: exact below 24 terms, rounded down in steps above (SmallFloat.intToByte4)."""
    if n < 24:
        return n
    code = _int4(n - 24)
    bits, shift = code & 0x07, (code >> 3) - 1
    return 24 + (bits if shift == -1 else (bits | 0x08) << shift)


def parse_date(value) -> int:
    """Milliseconds since the epoch for a strict_date_optional_time string or an epoch_millis number."""
    if isinstance(value, bool):
        raise ValueError
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value)
    if re.fullmatch(r"-?\d+", s) and len(s.lstrip("-")) != 4:
        return int(s)
    slash = re.fullmatch(r"(\d{4})/(\d{2})/(\d{2})(?: (\d{2}):(\d{2}):(\d{2}))?", s)
    if slash:
        y, mo, d, h, mi, sec = slash.groups()
        return int(datetime.datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(sec or 0),
                                     tzinfo=datetime.timezone.utc).timestamp() * 1000)
    if not DATE.fullmatch(s):
        raise ValueError(s)
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})(?:T(\d{2})(?::(\d{2})(?::(\d{2})(\.\d+)?)?)?(Z|[+-]\d{2}:?\d{2})?)?", s)
    y, mo, d, h, mi, sec, frac, zone = m.groups()
    dt = datetime.datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(sec or 0), tzinfo=datetime.timezone.utc)
    ms = int(dt.timestamp() * 1000) + (int(float(frac) * 1000) if frac else 0)
    if zone and zone != "Z":
        sign = 1 if zone[0] == "+" else -1
        hh, mm = int(zone[1:3]), int(zone[-2:])
        ms -= sign * (hh * 60 + mm) * 60000
    return ms


class Index:
    def __init__(self, name: str, mappings: dict):
        self.name = name
        self.uuid = base64.urlsafe_b64encode(os.urandom(16)).decode().rstrip("=")
        self.created = int(time.time() * 1000)
        self.properties: dict = copy.deepcopy((mappings or {}).get("properties") or {})
        self.docs: dict = {}            # id -> {"source", "version", "seq", "order", "fields"}
        self.versions: dict = {}        # id -> last version, also of deleted documents
        self.seq = -1
        self.order = 0

    # -- mapping
    def field(self, path: str) -> Optional[dict]:
        props, spec = self.properties, None
        parts = path.split(".")
        for i, part in enumerate(parts):
            spec = (props or {}).get(part)
            if spec is None:
                return None
            if "properties" in spec:
                props = spec["properties"]
            elif i < len(parts) - 1:
                sub = (spec.get("fields") or {}).get(".".join(parts[i + 1:]))
                return sub
        return spec if spec and "type" in spec else None

    def mapping(self) -> dict:
        def ordered(props):
            return {k: ({**v, "properties": ordered(v["properties"])} if "properties" in v else v)
                    for k, v in sorted(props.items())}
        return {"properties": ordered(self.properties)} if self.properties else {}

    def _dynamic(self, value):
        if isinstance(value, bool):
            return {"type": "boolean"}
        if isinstance(value, int):
            return {"type": "long"}
        if isinstance(value, float):
            return {"type": "float"}
        if isinstance(value, str):
            if DATE.fullmatch(value) or re.fullmatch(r"\d{4}/\d{2}/\d{2}( \d{2}:\d{2}:\d{2})?", value):
                return {"type": "date"} if "-" in value else {"type": "date", "format": "yyyy/MM/dd HH:mm:ss||yyyy/MM/dd||epoch_millis"}
            return {"type": "text", "fields": {"keyword": {"type": "keyword", "ignore_above": 256}}}
        return None

    def analyze(self, doc_id: str, source: dict) -> dict:
        """Check a document against the mapping (adding fields it does not know) and return its indexed values:
        {field path: [values]} with text as token lists."""
        fields: dict = {}

        def put(path: str, spec: dict, value):
            kind = spec.get("type")
            try:
                if kind == "text":
                    fields.setdefault(path, []).append(tokens(str(value)))
                elif kind == "keyword":
                    text = str(value).lower() if isinstance(value, bool) else str(value)
                    if len(text) <= spec.get("ignore_above", 2 ** 31):
                        fields.setdefault(path, []).append(text)
                elif kind in INTS:
                    if isinstance(value, bool):
                        raise ValueError("bool")
                    if isinstance(value, str) and not re.fullmatch(r"[+-]?\d+(\.\d+)?([eE][+-]?\d+)?", value.strip()):
                        raise ValueError(value)
                    number = value if isinstance(value, int) else int(float(value))
                    if not -2 ** INTS[kind] <= number < 2 ** INTS[kind]:
                        raise OverflowError
                    fields.setdefault(path, []).append(number)
                elif kind in FLOATS:
                    if isinstance(value, bool):
                        raise ValueError("bool")
                    number = float(value)
                    if math.isnan(number) or math.isinf(number):
                        raise ValueError(value)
                    fields.setdefault(path, []).append(float32(number) if kind in ("float", "half_float") else number)
                elif kind == "boolean":
                    if value is True or value == "true" and isinstance(value, str):
                        fields.setdefault(path, []).append(True)
                    elif value is False or (isinstance(value, str) and value in ("false", "")):
                        fields.setdefault(path, []).append(False)
                    else:
                        raise ValueError(value)
                elif kind == "date":
                    if isinstance(value, str) and "/" in value and "yyyy/MM/dd" not in spec.get("format", ""):
                        raise ValueError(value)
                    fields.setdefault(path, []).append(parse_date(value))
                else:
                    raise NotSimulated(f"field type {kind!r} is not simulated")
            except (ValueError, OverflowError, TypeError):
                shown = str(value).lower() if isinstance(value, bool) else str(value)
                if kind == "date":
                    cause = {"type": "illegal_argument_exception",
                             "reason": f"failed to parse date field [{shown}] with format "
                                       f"[{spec.get('format', 'strict_date_optional_time||epoch_millis')}]",
                             "caused_by": {"type": "date_time_parse_exception",
                                           "reason": "Failed to parse with all enclosed parsers"}}
                elif kind == "boolean":
                    cause = {"type": "illegal_argument_exception",
                             "reason": f"Failed to parse value [{shown}] as only [true] or [false] are allowed."}
                else:
                    cause = {"type": "number_format_exception" if kind in FLOATS else "illegal_argument_exception",
                             "reason": f'For input string: "{shown}"'}
                raise Failure(400, "mapper_parsing_exception", f"failed to parse field [{path}] of type [{kind}] in "
                              f"document with id '{doc_id}'. Preview of field's value: '{shown}'", cause=cause) from None
            for sub, sub_spec in (spec.get("fields") or {}).items():
                put(f"{path}.{sub}", sub_spec, value)

        def walk(obj: dict, props: dict, prefix: str):
            for key, value in obj.items():
                path = prefix + key
                values = value if isinstance(value, list) else [value]
                values = [v for v in values if v is not None]
                spec = props.get(key)
                for v in values:
                    if isinstance(v, dict):
                        if spec is None:
                            spec = {"properties": {}}
                            props[key] = spec
                        if "properties" not in spec:
                            raise Failure(400, "mapper_parsing_exception", f"object mapping for [{path}] tried to parse "
                                          "field [" + key + "] as object, but found a concrete value")
                        walk(v, spec["properties"], path + ".")
                        continue
                    if spec is None:
                        spec = self._dynamic(v)
                        if spec is None:
                            continue
                        props[key] = spec
                    if "properties" in spec:
                        raise Failure(400, "mapper_parsing_exception", f"object mapping for [{path}] tried to parse field "
                                      f"[{key}] as object, but found a concrete value")
                    put(path, spec, v)

        staged = copy.deepcopy(self.properties)
        walk(source, staged, "")
        self.properties = staged
        return fields


class Engine:
    def __init__(self):
        self.indexes: dict = {}

    # ------------------------------------------------------------------------------------------- routing
    def request(self, method: str, path: str, body=None) -> tuple:
        method = method.upper()
        raw, _, query = path.partition("?")
        params = {k: v[-1] for k, v in parse_qs(query, keep_blank_values=True).items()}
        parts = [unquote(p) for p in raw.strip("/").split("/") if p != ""]
        trailing = raw.endswith("/") and len(parts) > 1
        if isinstance(body, (bytes, bytearray)):
            body = body.decode()
        index = None
        try:
            if isinstance(body, str) and not (parts and parts[-1] == "_bulk"):
                try:
                    body = json.loads(body) if body.strip() else None
                except ValueError:
                    raise Failure(400, "json_parse_exception", "Unexpected character in the request body") from None
            if parts and not parts[0].startswith("_"):
                index = self.indexes.get(parts[0])
            status, answer = self._route(method, parts, params, body, trailing)
        except Failure as f:
            status, answer = f.status, f.body(index)
        if method == "HEAD":
            answer = None
        return status, answer

    def _need(self, name: str) -> Index:
        if name not in self.indexes:
            raise Failure(404, "index_not_found_exception", f"no such index [{name}]", **{
                "index": name, "resource.id": name, "resource.type": "index_or_alias", "index_uuid": "_na_"})
        return self.indexes[name]

    def _route(self, method, parts, params, body, trailing) -> tuple:
        if not parts:
            return 200, {"name": "opensearch-simulator", "cluster_name": "simulator", "version": {
                "distribution": "opensearch", "number": "2.19.1"}, "tagline": "The OpenSearch Project: https://opensearch.org/"}
        if parts[0] == "_bulk":
            return self._bulk(None, params, body)
        if parts[0] == "_mget":
            return self._mget(None, body or {})
        if parts[0] == "_refresh":
            return 200, {"_shards": {"total": 2 * len(self.indexes), "successful": len(self.indexes), "failed": 0}}
        if parts[0].startswith("_"):
            raise NotSimulated(f"{method} /{'/'.join(parts)} is not simulated")
        name = parts[0]
        if len(parts) == 1:
            if method == "PUT":
                return self._create_index(name, body or {})
            if method in ("GET", "HEAD"):
                ix = self._need(name)
                return 200, {name: {"aliases": {}, "mappings": ix.mapping(), "settings": {"index": {
                    "replication": {"type": "DOCUMENT"}, "number_of_shards": "1", "provided_name": name,
                    "creation_date": str(ix.created), "number_of_replicas": "1", "uuid": ix.uuid,
                    "version": {"created": "136407927"}}}}}
            if method == "DELETE":
                self._need(name)
                del self.indexes[name]
                return 200, {"acknowledged": True}
            raise self._method(method, parts, "GET, HEAD, DELETE, PUT")
        api = parts[1]
        if api == "_doc" and len(parts) == 2:
            if method != "POST" or trailing:
                raise self._method(method, parts, "POST", trailing)
            return self._index_doc(name, None, body, params, create=False)
        if api in ("_doc", "_create") and len(parts) == 3:
            if method in ("PUT", "POST"):
                return self._index_doc(name, parts[2], body, params, create=api == "_create" or params.get("op_type") == "create")
            if api == "_doc" and method in ("GET", "HEAD"):
                return self._get(self._need(name), parts[2], params)
            if api == "_doc" and method == "DELETE":
                return self._delete(self._need(name), parts[2], params)
        if api == "_source" and len(parts) == 3 and method in ("GET", "HEAD"):
            status, got = self._get(self._need(name), parts[2], params)
            if status == 404:
                raise Failure(404, "resource_not_found_exception", f"Document not found [{name}]/[{parts[2]}]")
            return 200, got["_source"]
        if api == "_update" and len(parts) == 3 and method == "POST":
            upsert = isinstance(body, dict) and ("upsert" in body or body.get("doc_as_upsert"))
            return self._update(self._auto(name) if upsert else self._need(name), parts[2], body or {}, params)
        if api == "_mapping" and len(parts) == 2:
            ix = self._need(name)
            if method == "GET":
                return 200, {name: {"mappings": ix.mapping()}}
            if method in ("PUT", "POST"):
                self._check_types((body or {}).get("properties") or {})
                self._merge_mapping(ix, (body or {}).get("properties") or {})
                return 200, {"acknowledged": True}
        if api == "_bulk":
            return self._bulk(name, params, body)
        if api == "_mget":
            return self._mget(name, body or {})
        if api == "_refresh":
            self._need(name)
            return 200, {"_shards": WRITE_SHARDS}
        if api == "_search" and method in ("GET", "POST"):
            return 200, self._search(self._need(name), body or {}, params)
        if api == "_count" and method in ("GET", "POST"):
            ix = self._need(name)
            matched = self._matching(ix, (body or {}).get("query"))
            return 200, {"count": len(matched), "_shards": SHARDS}
        if api == "_delete_by_query" and method == "POST":
            ix = self._need(name)
            if "query" not in (body or {}):
                raise Failure(400, "action_request_validation_exception", "Validation Failed: 1: query is missing;")
            hit = self._matching(ix, body["query"])
            for doc_id, _ in hit:
                self._delete(ix, doc_id, {})
            return 200, self._by_query(len(hit), deleted=len(hit))
        if api == "_update_by_query" and method == "POST":
            ix = self._need(name)
            if (body or {}).get("script"):
                raise NotSimulated("_update_by_query with a script is not simulated")
            hit = self._matching(ix, (body or {}).get("query"))
            for doc_id, _ in hit:
                self._store(ix, doc_id, ix.docs[doc_id]["source"])
            return 200, self._by_query(len(hit), updated=len(hit))
        if api in METHODS and method not in METHODS[api].split(", "):
            raise self._method(method, parts, METHODS[api])
        raise NotSimulated(f"{method} /{'/'.join(parts)} is not simulated")

    @staticmethod
    def _method(method, parts, allowed, trailing=False) -> Failure:
        f = Failure(405, "", "")
        uri = "/" + "/".join(parts) + ("/" if trailing else "")
        f.body = lambda index=None: {"error": f"Incorrect HTTP method for uri [{uri}] and method [{method}], allowed: "
                                              f"[{allowed}]", "status": 405}
        return f

    @staticmethod
    def _by_query(total: int, deleted: int = 0, updated: Optional[int] = None) -> dict:
        out = {"took": 1, "timed_out": False, "total": total}
        if updated is not None:
            out["updated"] = updated
        out.update(deleted=deleted, batches=1 if total else 0, version_conflicts=0, noops=0,
                   retries={"bulk": 0, "search": 0}, throttled_millis=0, requests_per_second=-1.0,
                   throttled_until_millis=0, failures=[])
        return out

    # ------------------------------------------------------------------------------------------- indexes
    def _create_index(self, name: str, body: dict) -> tuple:
        if name in self.indexes:
            ix = self.indexes[name]
            raise Failure(400, "resource_already_exists_exception", f"index [{name}/{ix.uuid}] already exists",
                          index=name, index_uuid=ix.uuid)
        if name != name.lower() or re.search(r'[\s\\/*?"<>|,#:]', name) or name.startswith(("_", "-", "+")):
            raise Failure(400, "invalid_index_name_exception", f"Invalid index name [{name}], must be lowercase"
                          if name != name.lower() else f"Invalid index name [{name}], must not contain the following "
                          "characters [ , \", *, \\, <, |, ,, >, /, ?]", index=name, index_uuid="_na_")
        self._check_types((body.get("mappings") or {}).get("properties") or {})
        self.indexes[name] = Index(name, body.get("mappings") or {})
        return 200, {"acknowledged": True, "shards_acknowledged": True, "index": name}

    @staticmethod
    def _check_types(props: dict):
        for name, spec in props.items():
            kind = spec.get("type", "object" if "properties" in spec else None)
            if kind not in TYPES:
                if kind in ("nested", "ip", "geo_point", "geo_shape", "binary", "completion", "integer_range", "alias",
                            "join", "knn_vector", "flat_object", "unsigned_long", "date_nanos", "token_count",
                            "search_as_you_type", "wildcard", "constant_keyword", "match_only_text", "percolator",
                            "rank_feature", "rank_features", "date_range", "long_range", "float_range", "double_range",
                            "ip_range", "version", "semantic", "star_tree", "derived"):
                    raise NotSimulated(f"field type [{kind}] is not simulated")
                raise Failure(400, "mapper_parsing_exception", f"No handler for type [{kind}] declared on field [{name}]")
            Engine._check_types(spec.get("properties") or {})
            Engine._check_types(spec.get("fields") or {})

    @staticmethod
    def _merge_mapping(ix: Index, new: dict, props: Optional[dict] = None, prefix: str = ""):
        props = ix.properties if props is None else props
        for key, spec in new.items():
            old = props.get(key)
            if old is None:
                props[key] = copy.deepcopy(spec)
            elif "properties" in spec and "properties" in old:
                Engine._merge_mapping(ix, spec["properties"], old["properties"], prefix + key + ".")
            elif old.get("type") != spec.get("type"):
                raise bad(f"mapper [{prefix}{key}] cannot be changed from type [{old.get('type', 'object')}] to "
                          f"[{spec.get('type', 'object')}]")

    # ------------------------------------------------------------------------------------------- documents
    def _auto(self, name: str) -> Index:
        if name not in self.indexes:
            self._create_index(name, {})
        return self.indexes[name]

    def _store(self, ix: Index, doc_id: str, source: dict) -> dict:
        fields = ix.analyze(doc_id, source)
        old = ix.docs.get(doc_id)
        ix.seq += 1
        version = ix.versions.get(doc_id, 0) + 1
        ix.versions[doc_id] = version
        ix.order += 1
        ix.docs.pop(doc_id, None)
        ix.docs[doc_id] = {"source": source, "version": version, "seq": ix.seq, "order": ix.order, "fields": fields}
        return {"_index": ix.name, "_id": doc_id, "_version": version, "result": "updated" if old else "created",
                "_shards": dict(WRITE_SHARDS), "_seq_no": ix.seq, "_primary_term": 1}

    @staticmethod
    def _refreshed(out: dict, params: dict) -> dict:
        if params.get("refresh") in ("true", ""):
            items = list(out.items())
            at = [k for k, _ in items].index("result") + 1
            return dict(items[:at] + [("forced_refresh", True)] + items[at:])
        return out

    def _index_doc(self, name, doc_id, body, params, create: bool) -> tuple:
        if not isinstance(body, dict):
            raise Failure(400, "parse_exception", "request body is required")
        ix = self._auto(name)
        if doc_id is None:
            doc_id = base64.urlsafe_b64encode(os.urandom(15)).decode()
        if create and doc_id in ix.docs:
            raise Failure(409, "version_conflict_engine_exception", f"[{doc_id}]: version conflict, document already "
                          f"exists (current version [{ix.docs[doc_id]['version']}])", index=name, shard="0", index_uuid=ix.uuid)
        out = self._store(ix, doc_id, body)
        return (201 if out["result"] == "created" else 200), self._refreshed(out, params)

    def _get(self, ix: Index, doc_id: str, params: dict) -> tuple:
        doc = ix.docs.get(doc_id)
        if doc is None:
            return 404, {"_index": ix.name, "_id": doc_id, "found": False}
        return 200, {"_index": ix.name, "_id": doc_id, "_version": doc["version"], "_seq_no": doc["seq"],
                     "_primary_term": 1, "found": True, "_source": doc["source"]}

    def _delete(self, ix: Index, doc_id: str, params: dict) -> tuple:
        found = ix.docs.pop(doc_id, None)
        ix.seq += 1
        version = ix.versions.get(doc_id, 0) + 1
        ix.versions[doc_id] = version
        out = {"_index": ix.name, "_id": doc_id, "_version": version, "result": "deleted" if found else "not_found",
               "_shards": dict(WRITE_SHARDS), "_seq_no": ix.seq, "_primary_term": 1}
        return (200 if found else 404), self._refreshed(out, params)

    def _update(self, ix: Index, doc_id: str, body: dict, params: dict) -> tuple:
        if "script" in body:
            raise NotSimulated("_update with a script is not simulated")
        doc = ix.docs.get(doc_id)
        if doc is None:
            if body.get("doc_as_upsert") and "doc" in body or "upsert" in body:
                out = self._store(ix, doc_id, body.get("upsert", body.get("doc")))
                return 201, self._refreshed(out, params)
            raise Failure(404, "document_missing_exception", f"[{doc_id}]: document missing", index=ix.name, shard="0",
                          index_uuid=ix.uuid)
        if "doc" not in body:
            raise Failure(400, "action_request_validation_exception", "Validation Failed: 1: script or doc is missing;")

        def merge(a: dict, b: dict) -> dict:
            out = dict(a)
            for k, v in b.items():
                out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
            return out

        merged = merge(doc["source"], body["doc"])
        if merged == doc["source"]:
            return 200, {"_index": ix.name, "_id": doc_id, "_version": doc["version"], "result": "noop",
                         "_shards": {"total": 0, "successful": 0, "failed": 0}, "_seq_no": doc["seq"], "_primary_term": 1}
        return 200, self._refreshed(self._store(ix, doc_id, merged), params)

    def _mget(self, name, body: dict) -> tuple:
        rows = []
        specs = body.get("docs") or [{"_id": i} for i in body.get("ids") or []]
        for spec in specs:
            target = spec.get("_index") or name
            if target not in self.indexes:
                err = Failure(404, "index_not_found_exception", f"no such index [{target}]", **{
                    "index": target, "resource.id": target, "resource.type": "index_expression", "index_uuid": "_na_"})
                rows.append({"_index": target, "_id": str(spec["_id"]), "error": err.body()["error"]})
                continue
            got = self._get(self.indexes[target], str(spec["_id"]), {})[1]
            if "_source" in got and "_source" in spec:
                source = self._source(got["_source"], spec["_source"])
                if source is None:
                    got.pop("_source")
                else:
                    got["_source"] = source
            rows.append(got)
        return 200, {"docs": rows}

    def _bulk(self, name, params, body) -> tuple:
        if isinstance(body, str):
            lines = [json.loads(line) for line in body.splitlines() if line.strip()]
        else:
            lines = list(body or [])
        items, errors, i = [], False, 0
        while i < len(lines):
            (action, meta), = lines[i].items()
            i += 1
            index = meta.get("_index") or name
            doc_id = meta.get("_id")
            try:
                if action in ("index", "create"):
                    source = lines[i]
                    i += 1
                    status, out = self._index_doc(index, doc_id, source, params, create=action == "create")
                elif action == "update":
                    source = lines[i]
                    i += 1
                    status, out = self._update(self._need(index), doc_id, source, params)
                elif action == "delete":
                    status, out = self._delete(self._need(index), doc_id, params)
                else:
                    raise bad(f"Malformed action/metadata line [{i}], expected one of [create, delete, index, update] "
                              f"but found [{action}]")
                items.append({action: {**out, "status": status}})
            except Failure as f:
                errors = True
                err = f.body()["error"]
                err.pop("root_cause", None)
                items.append({action: {"_index": index, "_id": doc_id, "status": f.status, "error": err}})
        return 200, {"took": 1, "errors": errors, "items": items}

    # ------------------------------------------------------------------------------------------- queries
    def _stats(self, ix: Index, field: str) -> tuple:
        """(documents with the field, average field length) over the live documents."""
        lengths = [sum(len(v) if isinstance(v, list) else 1 for v in d["fields"][field])
                   for d in ix.docs.values() if d["fields"].get(field)]
        lengths = [n for n in lengths if n]
        return len(lengths), (sum(lengths) / len(lengths) if lengths else 0.0)

    def _term_score(self, ix: Index, field: str, term, text: bool, boost: float = 1.0) -> dict:
        """{doc id: BM25 score} for one term of a text field (token) or of a keyword / boolean field (whole value)."""
        hits = {}
        for doc_id, d in ix.docs.items():
            values = d["fields"].get(field) or []
            if text:
                freq = sum(v.count(term) for v in values)
                length = sum(len(v) for v in values)
            else:
                freq, length = sum(1 for v in values if v == term and type(v) is type(term)), 0
            if freq:
                hits[doc_id] = (freq, length)
        if not hits:
            return {}
        count, avg = self._stats(ix, field)
        idf = math.log(1 + (count - len(hits) + 0.5) / (len(hits) + 0.5))
        out = {}
        for doc_id, (freq, length) in hits.items():
            norm = K1 * (1 - B + B * (norm_length(length) if text else 1) / avg) if avg else K1
            out[doc_id] = float32(boost * idf * (K1 + 1) * freq / (freq + norm))
        return out

    def _one_field(self, name: str, spec) -> tuple:
        if not isinstance(spec, dict) or not spec:
            raise parsing(f"[{name}] query malformed, no start_object after query name")
        if len(spec) > 1 and name in ("term", "match", "match_phrase", "prefix", "wildcard", "range"):
            a, b = list(spec)[:2]
            raise parsing(f"[{name}] query doesn't support multiple fields, found [{a}] and [{b}]")
        (field, value), = list(spec.items())[:1]
        return field, value

    def _query(self, ix: Index, q) -> dict:
        """{doc id: score} for a query clause."""
        if q is None or q == {}:
            return {i: 1.0 for i in ix.docs}
        if not isinstance(q, dict) or len(q) != 1:
            raise parsing("[_na] query malformed, must start with start_object" if not isinstance(q, dict)
                          else f"[{list(q)[0]}] malformed query, expected [END_OBJECT] but found [FIELD_NAME]")
        (name, spec), = q.items()
        if name == "match_all":
            return {i: float32(spec.get("boost", 1.0)) for i in ix.docs}
        if name == "match_none":
            return {}
        if name == "ids":
            wanted = {str(v) for v in spec.get("values") or []}
            return {i: float32(spec.get("boost", 1.0)) for i in ix.docs if i in wanted}
        if name == "exists":
            field = spec["field"]
            return {i: 1.0 for i, d in ix.docs.items()
                    if any(k == field or k.startswith(field + ".") for k, v in d["fields"].items() if v)}
        if name == "term":
            field, value = self._one_field(name, spec)
            boost = 1.0
            if isinstance(value, dict):
                boost, value = value.get("boost", 1.0), value.get("value")
            return self._term(ix, field, value, boost)
        if name == "terms":
            fields = {k: v for k, v in spec.items() if k != "boost"}
            (field, values), = fields.items()
            out = {}
            for v in values:
                out.update({i: float32(spec.get("boost", 1.0)) for i in self._term(ix, field, v, 1.0)})
            return {i: out[i] for i in ix.docs if i in out}
        if name in ("match", "match_phrase"):
            field, value = self._one_field(name, spec)
            options = value if isinstance(value, dict) else {"query": value}
            return self._match(ix, field, options, phrase=name == "match_phrase")
        if name == "multi_match":
            best: dict = {}
            for field in spec.get("fields") or []:
                boost = 1.0
                if "^" in field:
                    field, _, b = field.partition("^")
                    boost = float(b)
                for i, s in self._match(ix, field, {"query": spec["query"], "operator": spec.get("operator", "or")},
                                        phrase=spec.get("type") == "phrase").items():
                    best[i] = max(best.get(i, 0.0), float32(s * boost))
            return best
        if name in ("prefix", "wildcard"):
            field, value = self._one_field(name, spec)
            boost = 1.0
            if isinstance(value, dict):
                boost, value = value.get("boost", 1.0), value.get("value", value.get(name))
            if name == "prefix":
                rx = re.compile(re.escape(str(value)) + ".*", re.S)
            else:
                parts, text, k = [], str(value), 0
                while k < len(text):
                    ch = text[k]
                    if ch == "\\" and k + 1 < len(text):
                        parts.append(re.escape(text[k + 1]))
                        k += 1
                    else:
                        parts.append(".*" if ch == "*" else "." if ch == "?" else re.escape(ch))
                    k += 1
                rx = re.compile("".join(parts), re.S)
            out = {}
            for i, d in ix.docs.items():
                for v in d["fields"].get(field) or []:
                    if any(rx.fullmatch(t) for t in (v if isinstance(v, list) else [str(v)])):
                        out[i] = float32(boost)
            return out
        if name == "range":
            field, bounds = self._one_field(name, spec)
            return self._range(ix, field, bounds)
        if name == "constant_score":
            return {i: float32(spec.get("boost", 1.0)) for i in self._query(ix, spec.get("filter"))}
        if name == "bool":
            return self._bool(ix, spec)
        raise Failure(400, "parsing_exception", f"unknown query [{name}]", line=1, col=1,
                      cause={"type": "named_object_not_found_exception", "reason": f"[1:1] unknown field [{name}]"})

    def _term(self, ix: Index, field: str, value, boost: float) -> dict:
        spec = ix.field(field)
        if spec is None:
            return {}
        kind = spec["type"]
        if kind == "text":
            return self._term_score(ix, field, str(value), True, boost)
        if kind == "keyword":
            return self._term_score(ix, field, str(value).lower() if isinstance(value, bool) else str(value), False, boost)
        if kind == "boolean":
            return self._term_score(ix, field, value in (True, "true"), False, boost)
        return {i: float32(boost) for i in self._range(ix, field, {"gte": value, "lte": value})}

    def _match(self, ix: Index, field: str, options: dict, phrase: bool) -> dict:
        spec = ix.field(field)
        if spec is None:
            return {}
        query = options.get("query")
        if spec["type"] != "text":
            return self._term(ix, field, query, options.get("boost", 1.0))
        words = tokens(str(query))
        if not words:
            return {}
        boost = options.get("boost", 1.0)
        if phrase:
            hits = {}
            for i, d in ix.docs.items():
                freq = 0
                for v in d["fields"].get(field) or []:
                    freq += sum(1 for p in range(len(v) - len(words) + 1) if v[p:p + len(words)] == words)
                if freq:
                    hits[i] = (freq, sum(len(v) for v in d["fields"][field]))
            if not hits:
                return {}
            count, avg = self._stats(ix, field)
            idf = 0.0
            for w in words:
                n = sum(1 for d in ix.docs.values() if any(w in v for v in d["fields"].get(field) or []))
                idf += math.log(1 + (count - n + 0.5) / (n + 0.5))
            return {i: float32(boost * idf * (K1 + 1) * f / (f + K1 * (1 - B + B * norm_length(n) / avg)))
                    for i, (f, n) in hits.items()}
        per = [self._term_score(ix, field, w, True, boost) for w in words]
        need = len(per) if str(options.get("operator", "or")).lower() == "and" else \
            self._minimum(options.get("minimum_should_match"), len(per), 1)
        out = {}
        for i in ix.docs:
            found = [p[i] for p in per if i in p]
            if len(found) >= need and found:
                total = 0.0
                for s in found:
                    total = float32(total + s)
                out[i] = total
        return out

    @staticmethod
    def _minimum(value, clauses: int, default: int) -> int:
        """How many optional clauses must match: an integer, a percentage, negatives, or conditions "2<75% 5<-1"."""
        if value is None:
            return default

        def one(text: str) -> int:
            if text.endswith("%"):
                pct = int(text[:-1])
                return int(clauses * pct / 100) if pct >= 0 else clauses - int(clauses * -pct / 100)
            n = int(text)
            return n if n >= 0 else clauses + n

        text = str(value).strip()
        if "<" in text:
            need, best = clauses, -1
            for part in text.split():
                limit, _, spec = part.partition("<")
                if clauses > int(limit) > best:
                    best, need = int(limit), one(spec)
            return max(0, need)
        return max(0, one(text))

    def _range(self, ix: Index, field: str, bounds: dict) -> dict:
        spec = ix.field(field)
        if spec is None:
            return {}
        kind = spec["type"]

        def cast(v):
            try:
                if kind == "date":
                    return parse_date(v)
                if kind in INTS or kind in FLOATS:
                    if isinstance(v, bool):
                        raise ValueError
                    return float(v)
                return str(v)
            except (ValueError, TypeError):
                shown = str(v)
                if kind == "date":
                    raise Failure(400, "parse_exception", f"failed to parse date field [{shown}] with format "
                                  "[strict_date_optional_time||epoch_millis]: [failed to parse date field "
                                  f"[{shown}] with format [strict_date_optional_time||epoch_millis]]", in_search=True) from None
                raise Failure(400, "query_shard_exception", f'failed to create query: For input string: "{shown}"',
                              in_search=True, cause={"type": "number_format_exception",
                                                 "reason": f'For input string: "{shown}"'}) from None

        unknown = set(bounds) - {"gt", "gte", "lt", "lte", "boost", "format", "time_zone", "relation", "from", "to",
                                 "include_lower", "include_upper"}
        if unknown:
            raise parsing(f"[range] query does not support [{sorted(unknown)[0]}]")
        def edge(key):
            value = bounds[key]
            span = day_bounds(value) if kind == "date" else None
            if span is None:
                return cast(value)
            cast(value)
            return span[1] if key in ("gt", "lte") else span[0]       # "> a day" starts after it, "<= a day" includes it

        lo = [(edge(k), k == "gte") for k in ("gt", "gte") if bounds.get(k) is not None]
        hi = [(edge(k), k == "lte") for k in ("lt", "lte") if bounds.get(k) is not None]
        out = {}
        for i, d in ix.docs.items():
            for v in d["fields"].get(field) or []:
                if isinstance(v, list):
                    continue
                if all((v >= b if inc else v > b) for b, inc in lo) and all((v <= b if inc else v < b) for b, inc in hi):
                    out[i] = float32(bounds.get("boost", 1.0))
        return out

    def _bool(self, ix: Index, spec: dict) -> dict:
        def clauses(key):
            v = spec.get(key)
            return [] if v is None else (v if isinstance(v, list) else [v])
        unknown = set(spec) - {"must", "should", "filter", "must_not", "minimum_should_match", "boost", "adjust_pure_negative"}
        if unknown:
            raise parsing(f"query does not support [{sorted(unknown)[0]}]")
        must = [self._query(ix, c) for c in clauses("must")]
        filt = [self._query(ix, c) for c in clauses("filter")]
        should = [self._query(ix, c) for c in clauses("should")]
        nots = [self._query(ix, c) for c in clauses("must_not")]
        need = self._minimum(spec.get("minimum_should_match"), len(should), 0 if (must or filt) else (1 if should else 0))
        if should and not (must or filt):
            need = max(need, 1)             # a query of optional clauses only still has to match one of them
        boost = spec.get("boost", 1.0)
        scoring = bool(must or should)
        empty = not (must or filt or should or nots)
        out = {}
        for i in ix.docs:
            if any(i not in m for m in must) or any(i not in f for f in filt) or any(i in n for n in nots):
                continue
            got = [s[i] for s in should if i in s]
            if len(got) < need:
                continue
            total = 0.0
            for s in [m[i] for m in must] + got:
                total = float32(total + s)
            out[i] = float32((1.0 if empty else total if scoring else 0.0) * boost)
        return out

    def _matching(self, ix: Index, query) -> list:
        scores = self._query(ix, query)
        return [(i, scores[i]) for i in ix.docs if i in scores]

    # ------------------------------------------------------------------------------------------- search
    def _sort_value(self, ix: Index, doc: dict, field: str, order: str, missing=None):
        spec = ix.field(field)
        if spec is None:
            raise Failure(400, "query_shard_exception", f"No mapping found for [{field}] in order to sort on", in_search=True)
        kind = spec["type"]
        if kind == "text":
            raise bad(FIELDDATA.format(field), in_search=True)
        values = [v for v in doc["fields"].get(field) or []]
        if not values:
            last = missing in (None, "_last")
            high = (order == "asc") == last
            if missing not in (None, "_last", "_first"):
                return float(missing) if kind in FLOATS else missing
            if kind == "keyword":
                return None
            if kind == "boolean":
                return 2147483647 if high else -2147483648
            if kind in FLOATS:
                return "Infinity" if high else "-Infinity"
            top = 2 ** (63 if kind in ("long", "date") else 31)
            return top - 1 if high else -top
        v = min(values) if order == "asc" else max(values)
        if kind == "boolean":
            return 1 if v else 0
        if kind in FLOATS:
            return float(v)
        return v

    @staticmethod
    def _key(value, order: str):
        """A sort key that puts values in `order`; None (a missing keyword) and the infinities go last."""
        if value is None:
            return (1, 0)
        if value == "Infinity":
            value = math.inf
        elif value == "-Infinity":
            value = -math.inf
        if isinstance(value, str):
            return (0, _Reverse(value) if order == "desc" else value)
        return (0, -value if order == "desc" else value)

    def _search(self, ix: Index, body: dict, params: dict) -> dict:
        known = {"query", "size", "from", "sort", "_source", "aggs", "aggregations", "track_total_hits", "search_after",
                 "track_scores", "min_score", "timeout", "version", "seq_no_primary_term", "explain", "stored_fields",
                 "post_filter", "terminate_after"}
        for key in body:
            if key not in known:
                if key in ("highlight", "suggest", "collapse", "rescore", "script_fields", "knn", "pit", "slice", "ext",
                           "docvalue_fields", "fields", "indices_boost", "profile", "runtime_mappings"):
                    raise NotSimulated(f"search option [{key}] is not simulated")
                raise Failure(400, "parsing_exception", f"Unknown key for a {self._kind(body[key])} in [{key}].", line=1, col=1)
        size = int(params.get("size", body.get("size", 10)))
        start = int(params.get("from", body.get("from", 0)))
        if size < 0:
            raise bad(f"[size] parameter cannot be negative, found [{size}]")
        if start < 0:
            raise bad(f"[from] parameter cannot be negative but was [{start}]")
        aggs = body.get("aggs", body.get("aggregations"))
        self._check_aggs(aggs)
        if start + size > 10000:
            raise bad("Result window is too large, from + size must be less than or equal to: [10000] but was "
                      f"[{start + size}]. See the scroll api for a more efficient way to request large data sets. This "
                      "limit can be set by changing the [index.max_result_window] index level setting.", in_search=True)
        matched = self._matching(ix, body.get("query"))
        if body.get("post_filter") is not None:
            keep = self._query(ix, body["post_filter"])
            listed = [(i, s) for i, s in matched if i in keep]
        else:
            listed = matched
        if body.get("min_score") is not None:
            listed = [(i, s) for i, s in listed if s >= body["min_score"]]
        sort = body.get("sort")
        sort = [sort] if isinstance(sort, (str, dict)) else sort
        specs = []
        for s in sort or []:
            if isinstance(s, str):
                specs.append((s, "desc" if s == "_score" else "asc", None))
            else:
                (field, opt), = s.items()
                opt = {"order": opt} if isinstance(opt, str) else opt
                specs.append((field, opt.get("order", "desc" if field == "_score" else "asc"), opt.get("missing")))
        plain = not specs or (len(specs) == 1 and specs[0][:2] == ("_score", "desc"))
        rows = []
        for i, score in listed:
            doc = ix.docs[i]
            values = []
            for field, order, missing in specs:
                if field == "_score":
                    values.append(float32_text(score))
                elif field == "_doc":
                    values.append(list(ix.docs).index(i))
                elif field == "_id":
                    values.append(i)
                else:
                    values.append(self._sort_value(ix, doc, field, order, missing))
            rows.append((i, score, values))
        if plain:
            rows.sort(key=lambda r: -r[1])
        else:
            rows.sort(key=lambda r: tuple(self._key(v, o) for v, (_, o, _) in zip(r[2], specs)))
        if body.get("search_after") is not None:
            if start:
                raise Failure(500, "illegal_argument_exception", "`from` parameter must be set to 0 when `search_after` "
                                                                 "is used.", in_search=True)
            if len(body["search_after"]) != len(specs):
                raise bad(f"search_after has {len(body['search_after'])} value(s) but sort has {len(specs)}.", in_search=True)
        if body.get("search_after") is not None and not plain:
            after = tuple(self._key(float(v) if isinstance(v, int) and isinstance(r, float) else v, o)
                          for v, (_, o, _), r in zip(body["search_after"], specs, rows[0][2] if rows else []))
            rows = [r for r in rows if tuple(self._key(v, o) for v, (_, o, _) in zip(r[2], specs)) > after]
        page = rows[start:start + size]
        scored = plain or body.get("track_scores") or any(f == "_score" for f, _, _ in specs)
        keep_max = plain or body.get("track_scores")
        hits = []
        for i, score, values in page:
            hit = {"_index": ix.name, "_id": i, "_score": score if scored else None}
            source = self._source(ix.docs[i]["source"], body.get("_source", params.get("_source")))
            if source is not None:
                hit["_source"] = source
            if not plain:
                hit["sort"] = values
            hits.append(hit)
        inner = {}
        track = body.get("track_total_hits", True)
        if track is not False:
            capped = isinstance(track, int) and not isinstance(track, bool) and len(listed) > track
            inner["total"] = {"value": track if capped else len(listed), "relation": "gte" if capped else "eq"}
        inner["max_score"] = (max((r[1] for r in rows), default=None) if keep_max and size and rows else None)
        inner["hits"] = hits
        out = {"took": 1, "timed_out": False, "_shards": dict(SHARDS), "hits": inner}
        if aggs:
            out["aggregations"] = self._aggs(ix, aggs, [i for i, _ in matched])
        return out

    @staticmethod
    def _kind(value) -> str:
        return "START_OBJECT" if isinstance(value, dict) else "START_ARRAY" if isinstance(value, list) else \
            "VALUE_STRING" if isinstance(value, str) else "VALUE_BOOLEAN" if isinstance(value, bool) else "VALUE_NUMBER"

    @staticmethod
    def _source(source: dict, spec):
        if spec is None or spec is True or spec == "true":
            return source
        if spec is False or spec == "false":
            return None
        if isinstance(spec, str):
            spec = spec.split(",")
        if isinstance(spec, list):
            spec = {"includes": spec}
        includes = spec.get("includes", spec.get("include")) or []
        excludes = spec.get("excludes", spec.get("exclude")) or []
        includes = [includes] if isinstance(includes, str) else includes
        excludes = [excludes] if isinstance(excludes, str) else excludes

        def keep(path: str, leaf: bool) -> bool:
            if any(fnmatch.fnmatchcase(path, e) for e in excludes):
                return False
            if not includes:
                return True
            return any(fnmatch.fnmatchcase(path, p) or (not leaf and p.startswith(path + ".")) or
                       path.startswith(p.rstrip("*").rstrip(".") + ".") for p in includes)

        def cut(obj: dict, prefix: str) -> dict:
            out = {}
            for k, v in obj.items():
                path = prefix + k
                if isinstance(v, dict):
                    if keep(path, False):
                        sub = cut(v, path + ".") if not any(fnmatch.fnmatchcase(path, p) for p in includes) or excludes else v
                        if sub or not includes:
                            out[k] = sub
                elif keep(path, True):
                    out[k] = v
            return out

        return cut(source, "")

    # ------------------------------------------------------------------------------------------- aggregations
    METRICS = ("avg", "sum", "min", "max", "value_count", "cardinality", "stats")
    BUCKETS = ("terms", "range", "histogram", "filter", "missing")

    def _check_aggs(self, aggs):
        for name, spec in (aggs or {}).items():
            kinds = [k for k in spec if k not in ("aggs", "aggregations", "meta")]
            if len(kinds) != 1:
                raise parsing(f"Missing definition for aggregation [{name}]" if not kinds else
                              f"Found two aggregation type definitions in [{name}]: [{kinds[0]}] and [{kinds[1]}]")
            kind = kinds[0]
            if kind not in self.METRICS + self.BUCKETS:
                if kind in ("date_histogram", "date_range", "composite", "nested", "reverse_nested", "filters", "global",
                            "top_hits", "percentiles", "percentile_ranks", "extended_stats", "significant_terms",
                            "sampler", "geo_distance", "geohash_grid", "scripted_metric", "bucket_sort", "avg_bucket",
                            "sum_bucket", "max_bucket", "min_bucket", "cumulative_sum", "derivative", "multi_terms",
                            "rare_terms", "weighted_avg", "median_absolute_deviation", "matrix_stats", "auto_date_histogram",
                            "adjacency_matrix", "ip_range", "bucket_script", "bucket_selector", "stats_bucket", "top_metrics"):
                    raise NotSimulated(f"aggregation [{kind}] is not simulated")
                raise Failure(400, "parsing_exception", f"Unknown aggregation type [{kind}]", line=1, col=1,
                              cause={"type": "named_object_not_found_exception",
                                     "reason": f"[1:1] unknown field [{kind}]"})
            if kind == "histogram" and not float(spec[kind].get("interval") or 0) > 0:
                raise Failure(400, "x_content_parse_exception", "[1:1] [histogram] failed to parse field [interval]")
            if kind not in ("filter",) and not spec[kind].get("field"):
                raise bad("Required one of fields [field, script], but none were specified. ")
            self._check_aggs(spec.get("aggs", spec.get("aggregations")))

    def _values(self, ix: Index, ids: list, field: str) -> list:
        spec = ix.field(field)
        if spec is None:
            return []
        if spec["type"] == "text":
            raise bad(FIELDDATA.format(field), in_search=True)
        out = []
        for i in ids:
            for v in ix.docs[i]["fields"].get(field) or []:
                out.append((i, v))
        return out

    def _aggs(self, ix: Index, aggs: dict, ids: list) -> dict:
        out = {}
        for name, spec in aggs.items():
            sub = spec.get("aggs", spec.get("aggregations"))
            (kind, opt), = [(k, v) for k, v in spec.items() if k not in ("aggs", "aggregations", "meta")]

            def bucket(doc_ids, **head):
                row = {**head, "doc_count": len(doc_ids)}
                if sub:
                    row.update(self._aggs(ix, sub, doc_ids))
                return row

            if kind == "filter":
                keep = self._query(ix, opt)
                out[name] = bucket([i for i in ids if i in keep])
                continue
            pairs = self._values(ix, ids, opt["field"])
            field_spec = ix.field(opt["field"]) or {}
            if field_spec.get("type") == "keyword":           # a keyword keeps each distinct value of a document once
                pairs = list(dict.fromkeys(pairs))
            if kind in ("avg", "sum", "min", "max", "stats", "histogram", "range") and field_spec.get("type") == "keyword":
                raise bad(f"Field [{opt['field']}] of type [keyword] is not supported for aggregation [{kind}]",
                          in_search=True)
            if kind == "range" and not opt.get("ranges"):
                raise bad(f"No [ranges] specified for the [{name}] aggregation", in_search=True)
            numbers = [float(v) if not isinstance(v, bool) else float(v) for _, v in pairs if not isinstance(v, str)]
            if kind == "value_count":
                out[name] = {"value": len(pairs)}
            elif kind == "cardinality":
                out[name] = {"value": len({v for _, v in pairs})}
            elif kind in ("avg", "sum", "min", "max"):
                if kind == "sum":
                    value = float(sum(numbers))
                elif not numbers:
                    value = None
                else:
                    value = {"avg": sum(numbers) / len(numbers), "min": min(numbers), "max": max(numbers)}[kind]
                out[name] = {"value": value}
                if value is not None and field_spec.get("type") == "date":
                    out[name]["value_as_string"] = self._date_text(value)
            elif kind == "stats":
                out[name] = {"count": len(numbers), "min": min(numbers) if numbers else None,
                             "max": max(numbers) if numbers else None,
                             "avg": sum(numbers) / len(numbers) if numbers else None, "sum": float(sum(numbers))}
            elif kind == "terms":
                groups: dict = {}
                for i, v in pairs:
                    groups.setdefault(v, [])
                    if i not in groups[v]:
                        groups[v].append(i)
                order = opt.get("order") or {"_count": "desc"}
                (by, way), = (order[0] if isinstance(order, list) else order).items()
                keys = sorted(groups)
                if by == "_count":
                    keys.sort(key=lambda k: len(groups[k]), reverse=way == "desc")
                elif way == "desc":
                    keys.reverse()
                size = opt.get("size", 10)
                rows = []
                for k in keys[:size]:
                    head = {"key": (1 if k else 0) if isinstance(k, bool) else k}
                    if isinstance(k, bool):
                        head["key_as_string"] = "true" if k else "false"
                    elif field_spec.get("type") == "date":
                        head["key_as_string"] = self._date_text(k)
                    rows.append(bucket(groups[k], **head))
                out[name] = {"doc_count_error_upper_bound": 0,
                             "sum_other_doc_count": sum(len(groups[k]) for k in keys[size:]), "buckets": rows}
            elif kind == "range":
                rows = []
                ordered = sorted(opt.get("ranges") or [], key=lambda r: (-math.inf if r.get("from") is None else r["from"],
                                                                          math.inf if r.get("to") is None else r["to"]))
                for r in ordered:
                    lo, hi = r.get("from"), r.get("to")
                    inside = list(dict.fromkeys(i for i, v in pairs if (lo is None or v >= lo) and (hi is None or v < hi)))
                    head = {"key": r.get("key") or f"{'*' if lo is None else float(lo)}-{'*' if hi is None else float(hi)}"}
                    if lo is not None:
                        head["from"] = float(lo)
                    if hi is not None:
                        head["to"] = float(hi)
                    rows.append(bucket(inside, **head))
                out[name] = {"buckets": rows}
            elif kind == "histogram":
                step = float(opt["interval"])
                groups = {}
                for i, v in pairs:
                    key = math.floor(float(v) / step) * step
                    groups.setdefault(key, [])
                    if i not in groups[key]:
                        groups[key].append(i)
                rows = []
                if groups:
                    key, top = min(groups), max(groups)
                    while key <= top + 1e-9:
                        if groups.get(key) or opt.get("min_doc_count", 0) == 0:
                            rows.append(bucket(groups.get(key, []), key=key))
                        key = round(key + step, 10)
                out[name] = {"buckets": [r for r in rows if r["doc_count"] >= opt.get("min_doc_count", 0)]}
            elif kind == "missing":
                have = {i for i, _ in pairs}
                out[name] = bucket([i for i in ids if i not in have])
        return out

    @staticmethod
    def _date_text(ms: float) -> str:
        dt = datetime.datetime.fromtimestamp(ms / 1000, tz=datetime.timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(ms) % 1000:03d}Z"


class _Reverse:
    """Wraps a string so that sorting ascending gives descending order."""

    def __init__(self, value: str):
        self.value = value

    def __lt__(self, other):
        return self.value > other.value

    def __eq__(self, other):
        return self.value == other.value
