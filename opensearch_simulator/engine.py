"""The OpenSearch engine: indexes, mappings, documents, search with BM25 scoring and aggregations, in memory.

Response shapes, error types and scores follow recordings of real OpenSearch 2.19 (tests/fixtures/real).
"""
from __future__ import annotations

import base64
import copy
import datetime
import fnmatch
import functools
import json
import math
import os
import re
import struct
import time
from typing import Optional
from urllib.parse import parse_qs, unquote

from . import expressions
from . import values as fv

TOKEN = re.compile(r"\w+(?:(?:[.'’:](?=[^\W\d])|(?<=\d)[.,](?=\d))\w+)*")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?:T\d{2}(?::\d{2}(?::\d{2}(?:\.\d+)?)?)?(?:Z|[+-]\d{2}:?\d{2})?)?")
INTS = {"long": 63, "integer": 31, "short": 15, "byte": 7}
FLOATS = ("float", "double", "half_float", "scaled_float")
SHARDS = {"total": 1, "successful": 1, "skipped": 0, "failed": 0}


def flatten_settings(source) -> dict:
    """Index settings in any of their forms (top-level keys, an "index" object, nested objects) as dotted keys without
    the "index." prefix."""
    out = {}

    def walk(value, prefix):
        for k, v in value.items():
            key = f"{prefix}{k}"
            if isinstance(v, dict) and key != "analysis":
                walk(v, key + ".")
            else:
                out[key[6:] if key.startswith("index.") else key] = v
    if isinstance(source, dict):
        walk(source, "")
    return out


def check_index_settings(flat: dict):
    """The checks of number_of_shards, number_of_replicas and max_result_window, with the server's messages
    (recorded on 2.18, 2.19 and 3.10)."""
    rules = {"number_of_shards": (1, 1024), "number_of_replicas": (0, None), "max_result_window": (1, 2 ** 31 - 1)}
    for name, (low, high) in rules.items():
        if flat.get(name) is None:
            continue
        value = str(flat[name]).strip()
        if not value.lstrip("-").isdigit() or (name == "max_result_window" and int(value) > high):
            raise bad(f"Failed to parse value [{flat[name]}] for setting [index.{name}]")
        if int(value) < low:
            raise bad(f"Failed to parse value [{flat[name]}] for setting [index.{name}] must be >= {low}")
        if high is not None and name != "max_result_window" and int(value) > high:
            raise bad(f"Failed to parse value [{flat[name]}] for setting [index.{name}] must be <= {high}")
WRITE_SHARDS = {"total": 2, "successful": 1, "failed": 0}
FIELDDATA = ("Text fields are not optimised for operations that require per-document field data like aggregations and "
             "sorting, so these operations are disabled by default. Please use a keyword field instead. Alternatively, "
             "set fielddata=true on [{}] in order to load field data by uninverting the inverted index. Note that this "
             "can use significant memory.")
K1, B = 1.2, 0.75


from . import analysis  # noqa: E402
from .analysis import GAP  # noqa: E402
from .errors import Failure, NotSimulated, bad, parsing  # noqa: E402, F401
from .more import More, ScriptError  # noqa: E402


def float32(x: float) -> float:
    return struct.unpack("f", struct.pack("f", x))[0]


CJK = re.compile(r"([\u3040-\u309f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])")
METHODS = {"_search": "GET, POST", "_count": "GET, POST", "_update": "POST", "_delete_by_query": "POST",
           "_update_by_query": "POST", "_mapping": "GET, POST, PUT", "_mget": "GET, POST", "_bulk": "POST, PUT",
           "_refresh": "GET, POST", "_doc": "GET, HEAD, POST, DELETE, PUT", "_create": "POST, PUT",
           "_source": "GET, HEAD"}
ALIKE = {"wildcard": "keyword", "match_only_text": "text", "unsigned_long": "long", "flat_object": "keyword"}
TYPES = {"text", "keyword", "long", "integer", "short", "byte", "float", "double", "half_float", "scaled_float", "boolean",
         "date", "object", "nested", "ip"}
# mapping parameters with an effect here, and those that change nothing a search shows
PARAMETERS = {"type", "properties", "fields", "index", "doc_values", "null_value", "copy_to", "enabled", "coerce", "ignore_above",
              "dynamic", "analyzer", "search_analyzer", "normalizer", "format", "ignore_malformed", "scaling_factor", "norms",
              "index_options", "store", "skip_list", "_as", "_dv_default", "locale", "print_format", "meta", "boost",
              "eager_global_ordinals", "index_phrases", "index_prefixes", "term_vector", "include_in_parent", "include_in_root",
              "split_queries_on_whitespace", "depth_limit", "position_increment_gap", "search_quote_analyzer", "similarity",
              "fielddata", "ignore_z_value"}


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


def read_date(value, fmt: Optional[str] = None, up: bool = False) -> int:
    """Milliseconds for a value of a date field with this format."""
    if fmt in (None, fv.DEFAULT_FORMAT):
        return parse_date(value)

    def iso(text, up):
        whole = day_bounds(text)
        return whole[1 if up else 0] if whole else parse_date(text)
    return fv.parse(value, fmt, iso, up)


def date_math(value, round_up: bool = False, fmt: Optional[str] = None, zone: Optional[str] = None) -> int:
    """A date with date math: "2024-01-15||+1d/M", "now-7d/d". Rounding goes to the end of the unit for > and <=."""
    text = str(value)
    if not isinstance(value, str) or ("||" not in text and not text.startswith("now")):
        found = read_date(value, fmt, round_up)
        return found - (fv.shift(zone, found, True) if zone and not fv.has_zone(value) else 0)
    moved = 0
    if text.startswith("now"):
        now = int(time.time() * 1000)
        moved = fv.shift(zone, now)
        base, ops = now + moved, text[3:]
    else:
        anchor, ops = text.split("||", 1)
        base = None
        if fmt not in (None, fv.DEFAULT_FORMAT):
            base = read_date(anchor, fmt)
        elif zone and not fv.has_zone(anchor):
            moved = fv.shift(zone, 0)
        base = base if base is not None else parse_date(anchor + "-01" if re.fullmatch(r"\d{4}-\d{2}", anchor) else
                                                        anchor + "-01-01" if re.fullmatch(r"\d{4}", anchor) else anchor)
    dt = datetime.datetime.fromtimestamp(base / 1000, tz=datetime.timezone.utc)
    for sign, amount, unit, rounding in re.findall(r"([+-])(\d+)([yMwdhHms])|/([yMwdhHms])", ops):
        if rounding:
            floor = {"y": dt.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0),
                     "M": dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0),
                     "w": (dt - datetime.timedelta(days=dt.weekday())).replace(hour=0, minute=0, second=0, microsecond=0),
                     "d": dt.replace(hour=0, minute=0, second=0, microsecond=0),
                     "h": dt.replace(minute=0, second=0, microsecond=0), "H": dt.replace(minute=0, second=0, microsecond=0),
                     "m": dt.replace(second=0, microsecond=0), "s": dt.replace(microsecond=0)}[rounding]
            if round_up:
                if rounding in ("y", "M"):
                    months = floor.year * 12 + floor.month - 1 + (12 if rounding == "y" else 1)
                    floor = floor.replace(year=months // 12, month=months % 12 + 1)
                else:
                    floor += {"w": datetime.timedelta(weeks=1), "d": datetime.timedelta(days=1), "h": datetime.timedelta(hours=1),
                              "H": datetime.timedelta(hours=1), "m": datetime.timedelta(minutes=1), "s": datetime.timedelta(seconds=1)}[rounding]
                floor -= datetime.timedelta(milliseconds=1)
            dt = floor
            continue
        n = int(amount) * (1 if sign == "+" else -1)
        if unit in ("y", "M"):
            months = dt.year * 12 + dt.month - 1 + n * (12 if unit == "y" else 1)
            year, month = months // 12, months % 12 + 1
            last = [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1]
            dt = dt.replace(year=year, month=month, day=min(dt.day, last))
        else:
            dt += {"w": datetime.timedelta(weeks=n), "d": datetime.timedelta(days=n), "h": datetime.timedelta(hours=n),
                   "H": datetime.timedelta(hours=n), "m": datetime.timedelta(minutes=n), "s": datetime.timedelta(seconds=n)}[unit]
    return int(dt.timestamp() * 1000) - moved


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


def java_order(names: list) -> list:
    """The order in which a Java HashMap gives its string keys back."""
    size = 16
    while len(names) > size * 3 // 4:
        size *= 2

    def place(name: str) -> int:
        code = 0
        for unit in struct.unpack(f"<{len(name.encode('utf-16-le')) // 2}H", name.encode("utf-16-le")):
            code = (code * 31 + unit) & 0xFFFFFFFF
        return (code ^ (code >> 16)) & (size - 1)
    return sorted(names, key=place)


def spread(props: dict) -> dict:
    """Mapping properties with dotted names turned into objects, as the node keeps them: "a.b" -> a: {properties: {b}}."""
    out: dict = {}
    for key, spec in (props or {}).items():
        spec = dict(spec) if isinstance(spec, dict) else spec
        if isinstance(spec, dict) and isinstance(spec.get("properties"), dict):
            spec["properties"] = spread(spec["properties"])
        if "." not in key:
            if key in out and "properties" in out[key] and isinstance(spec, dict):
                out[key] = {**out[key], **spec, "properties": {**out[key]["properties"], **(spec.get("properties") or {})}}
            else:
                out[key] = spec
            continue
        parts, holder = key.split("."), out
        for part in parts[:-1]:
            holder = holder.setdefault(part, {"properties": {}}).setdefault("properties", {})
        holder[parts[-1]] = spec
    return out


def mapping_failure(why: str, inner: str = "mapper_parsing_exception") -> Failure:
    f = Failure(400, "mapper_parsing_exception", f"Failed to parse mapping [_doc]: {why}")
    f.body = lambda index=None: {"error": {
        "root_cause": [{"type": "mapper_parsing_exception", "reason": why}], "type": "mapper_parsing_exception",
        "reason": f"Failed to parse mapping [_doc]: {why}", "caused_by": {"type": inner, "reason": why}}, "status": 400}
    return f


class Index:
    def __init__(self, name: str, mappings: dict):
        self.name = name
        self.uuid = base64.urlsafe_b64encode(os.urandom(16)).decode().rstrip("=")
        self.created = int(time.time() * 1000)
        self.properties: dict = spread(copy.deepcopy((mappings or {}).get("properties") or {}))
        self.dynamic = (mappings or {}).get("dynamic", True)      # true, false or "strict"
        self.dynamic_given = "dynamic" in (mappings or {})        # a dynamic written in the mapping is shown
        self._normalise(self.properties)
        self.docs: dict = {}            # id -> {"source", "version", "seq", "order", "fields"}
        self.versions: dict = {}        # id -> last version, also of deleted documents
        self.seq = -1
        self.order = 0
        self.settings: dict = {}        # index settings set by the caller, as text
        self.head = {k: copy.deepcopy(v) for k, v in (mappings or {}).items() if k in (
            "_meta", "_source", "_routing", "date_detection", "numeric_detection", "dynamic_templates")}
        self.analysis: dict = {}        # settings.analysis: {"analyzer": {...}, "filter": {...}, "normalizer": {...}}
        self.closed = False

    # -- mapping
    def field(self, path: str) -> Optional[dict]:
        props, spec = self.properties, None
        parts = path.split(".")
        for i, part in enumerate(parts):
            spec = (props or {}).get(part)
            if spec is None:
                return None
            if spec.get("_as") == "flat_object" and i < len(parts) - 1:
                return {"type": "keyword"}                    # a path inside a flat_object field: a keyword
            if "properties" in spec:
                props = spec["properties"]
            elif i < len(parts) - 1:
                sub = (spec.get("fields") or {}).get(".".join(parts[i + 1:]))
                return sub
        return spec if spec and "type" in spec else None

    def field_spec(self, path: str) -> Optional[dict]:
        """The mapping of a path, also when it is an object or a nested field."""
        return self._find(self.properties, path)

    @staticmethod
    def _normalise(props: dict):
        """The mapping as the node keeps it: copy_to is a list, an object's dynamic setting is text."""
        for spec in props.values():
            if isinstance(spec.get("copy_to"), str):
                spec["copy_to"] = [spec["copy_to"]]
            if "dynamic" in spec:
                spec["dynamic"] = str(spec["dynamic"]).lower()
            Index._normalise(spec.get("properties") or {})

    def paths(self, props: Optional[dict] = None, prefix: str = "") -> list:
        """Every field path of the mapping that holds values."""
        out = []
        for key, spec in (self.properties if props is None else props).items():
            if "properties" in spec:
                out += self.paths(spec["properties"], prefix + key + ".")
            elif "type" in spec:
                out.append(prefix + key)
                out += [f"{prefix}{key}.{sub}" for sub in spec.get("fields") or {}]
        return out

    def terms(self, spec: dict, text: str, search: bool = False, analyzer: Optional[str] = None) -> list:
        """The tokens of a text for a field: by the standard analyzer, or by the one the mapping names."""
        name = analyzer or (search and spec.get("search_analyzer")) or spec.get("analyzer") or "standard"
        if name == "standard" and "standard" not in (self.analysis.get("analyzer") or {}):
            return tokens(text)
        return analysis.terms(text, name, self.analysis)

    def mapping(self) -> dict:
        def ordered(props):
            out = {}
            for k, v in sorted(props.items()):
                v = {x: y for x, y in v.items() if not (x in ("index", "doc_values", "enabled") and y is True
                                                        and v.get("_as") != "wildcard")}
                if "_as" in v:
                    v = {"type": v["_as"], **{x: y for x, y in v.items() if x not in ("type", "_as", "_dv_default")}}
                    if v["type"] == "wildcard" and getattr(self, "major", (3, 10)) < (2, 19):
                        v.pop("doc_values", None)              # 2.18 shows no doc_values for a wildcard field
                    elif v["type"] == "wildcard" and v.get("doc_values") is True:
                        v["doc_values"] = True
                if "properties" in v:
                    v = {**{x: y for x, y in v.items() if x != "properties" and not (x == "type" and y == "object")},
                         "properties": ordered(v["properties"])}
                out[k] = v
            return out
        head = {} if (self.dynamic is True or str(self.dynamic).lower() == "true") and not getattr(
            self, "dynamic_given", False) else {"dynamic": str(self.dynamic).lower()}
        head.update(copy.deepcopy(self.head))
        for item in head.get("dynamic_templates") or []:
            for rule in item.values():
                if rule.get("match_mapping_type") == "*":
                    rule.pop("match_mapping_type")            # the default is not shown
        return {**head, **({"properties": ordered(self.properties)} if self.properties else {})}

    def _dynamic(self, value, path: str = ""):
        found = self._dynamic_kind(value)
        kind = {"float": "double", "text": "string"}.get((found or {}).get("type"), (found or {}).get("type"))
        if isinstance(value, dict):
            kind = "object"
        for item in self.head.get("dynamic_templates") or []:
            (name, rule), = item.items()
            if kind is None or not self._follows(rule, kind, path):
                continue

            def fill(x):
                if isinstance(x, dict):
                    return {fill(k): fill(v) for k, v in x.items()}
                if isinstance(x, list):
                    return [fill(v) for v in x]
                return x.replace("{name}", path.split(".")[-1]).replace("{dynamic_type}", (found or {}).get("type", "object")) \
                    if isinstance(x, str) else x
            spec = fill(copy.deepcopy(rule.get("mapping") or {}))
            if "type" not in spec:
                spec["type"] = (found or {}).get("type", "object")
            Engine._check_types({path: spec}, getattr(self, "major", (3, 10)))
            self._normalise({path: spec})
            if spec["type"] == "object":
                spec.pop("type")
                spec.setdefault("properties", {})
            return spec
        return found

    @staticmethod
    def _follows(rule: dict, kind: str, path: str) -> bool:
        wanted = rule.get("match_mapping_type")
        if wanted not in (None, "*", kind):
            return False
        name = path.split(".")[-1]

        def like(pattern, text):
            if rule.get("match_pattern") == "regex":
                return re.fullmatch(str(pattern), text) is not None
            return re.fullmatch(".*".join(re.escape(p) for p in str(pattern).split("*")), text, re.S) is not None
        for key, text, yes in (("match", name, True), ("unmatch", name, False), ("path_match", path, True),
                               ("path_unmatch", path, False)):
            if key in rule and like(rule[key], text) is not yes:
                return False
        return True

    def _dynamic_kind(self, value):
        if isinstance(value, bool):
            return {"type": "boolean"}
        if isinstance(value, int):
            return {"type": "long"}
        if isinstance(value, float):
            return {"type": "float"}
        if isinstance(value, str):
            if str(self.head.get("date_detection", True)).lower() != "false" and (
                    DATE.fullmatch(value) or re.fullmatch(r"\d{4}/\d{2}/\d{2}( \d{2}:\d{2}:\d{2})?", value)):
                return {"type": "date"} if "-" in value else {
                    "type": "date", "format": "yyyy/MM/dd HH:mm:ss||yyyy/MM/dd||epoch_millis", "print_format": "yyyy/MM/dd HH:mm:ss"}
            if str(self.head.get("numeric_detection", False)).lower() == "true":
                if re.fullmatch(r"[+-]?\d+", value):
                    return {"type": "long"}
                if re.fullmatch(r"[+-]?(\d+\.\d*|\.\d+)([eE][+-]?\d+)?", value):
                    return {"type": "float"}
            return {"type": "text", "fields": {"keyword": {"type": "keyword", "ignore_above": 256}}}
        return None

    def analyze(self, doc_id: str, source: dict) -> dict:
        """Check a document against the mapping (adding fields it does not know) and return its indexed values:
        {field path: [values]} with text as token lists."""
        fields: dict = {}
        sink = {"f": fields}                                  # where values go: the document, or one nested object
        nested: dict = {}
        ignored: set = set()

        def put(path: str, spec: dict, value):
            kind = spec.get("type")
            try:
                if kind == "text":
                    sink["f"].setdefault(path, []).append(self.terms(spec, str(value)))
                elif kind == "keyword":
                    text = str(value).lower() if isinstance(value, bool) else str(value)
                    if spec.get("normalizer"):
                        text = analysis.normalize(text, spec["normalizer"], self.analysis)
                    if len(text.encode("utf-16-le", "surrogatepass")) // 2 <= spec.get("ignore_above", 2 ** 31):  # Java's length
                        sink["f"].setdefault(path, []).append(text)
                elif kind in INTS:
                    if isinstance(value, bool):
                        raise ValueError("bool")
                    if spec.get("coerce", self.settings.get("mapping.coerce") != "false") is False and (isinstance(value, str) or (isinstance(value, float) and value != int(value))):
                        why = "Integer value passed as String" if isinstance(value, str) else \
                            f"{value} cannot be converted to {kind.capitalize()} without data loss"
                        raise Failure(400, "mapper_parsing_exception", f"failed to parse field [{path}] of type [{kind}] in "
                                      f"document with id '{doc_id}'. Preview of field's value: '{value}'",
                                      cause={"type": "illegal_argument_exception", "reason": why})
                    if isinstance(value, str) and not re.fullmatch(r"[+-]?\d+(\.\d+)?([eE][+-]?\d+)?", value.strip()):
                        raise ValueError(value)
                    number = value if isinstance(value, int) else int(float(value))
                    if spec.get("_as") == "unsigned_long":
                        if not 0 <= number < 2 ** 64:
                            raise Failure(400, "mapper_parsing_exception", f"failed to parse field [{path}] of type "
                                          f"[unsigned_long] in document with id '{doc_id}'. Preview of field's value: "
                                          f"'{value}'", cause={"type": "illegal_argument_exception",
                                                               "reason": f"Value [{value}] is out of range for an unsigned long"})
                    elif not -2 ** INTS[kind] <= number < 2 ** INTS[kind]:
                        raise OverflowError
                    sink["f"].setdefault(path, []).append(number)
                elif kind in FLOATS:
                    if isinstance(value, bool):
                        raise ValueError("bool")
                    number = float(value)
                    if math.isnan(number) or math.isinf(number):
                        raise ValueError(value)
                    if kind == "scaled_float":              # kept as a whole number of 1 / scaling_factor
                        scale = float(spec.get("scaling_factor", 1))
                        number = math.floor(number * scale + 0.5) / scale
                    sink["f"].setdefault(path, []).append(float32(number) if kind == "float" else fv.half(number)
                                                          if kind == "half_float" else number)
                elif kind == "boolean":
                    if value is True or value == "true" and isinstance(value, str):
                        sink["f"].setdefault(path, []).append(True)
                    elif value is False or (isinstance(value, str) and value in ("false", "")):
                        sink["f"].setdefault(path, []).append(False)
                    else:
                        raise ValueError(value)
                elif kind == "date":
                    if isinstance(value, str) and "/" in value and not spec.get("format"):
                        raise ValueError(value)
                    sink["f"].setdefault(path, []).append(read_date(value, spec.get("format")))
                elif kind == "ip":
                    if not isinstance(value, str):
                        raise ValueError(value)
                    sink["f"].setdefault(path, []).append(fv.IP(value))
                else:
                    raise NotSimulated(f"field type {kind!r} is not simulated")
            except Failure:
                if str(spec.get("ignore_malformed", False)).lower() == "true":
                    ignored.add(path)
                    return
                raise
            except (ValueError, OverflowError, TypeError, struct.error):
                if str(spec.get("ignore_malformed", self.settings.get("mapping.ignore_malformed", False))).lower() == "true":
                    if kind != "boolean":                     # a boolean is passed over without a trace (recorded)
                        ignored.add(path)
                    return
                shown = str(value).lower() if isinstance(value, bool) else str(value)
                if kind == "date":
                    cause = {"type": "illegal_argument_exception",
                             "reason": f"failed to parse date field [{shown}] with format "
                                       f"[{spec.get('format', 'strict_date_optional_time||epoch_millis')}]",
                             "caused_by": {"type": "date_time_parse_exception",
                                           "reason": "Failed to parse with all enclosed parsers"}}
                elif kind == "ip":
                    cause = {"type": "illegal_argument_exception", "reason": f"'{shown}' is not an IP string literal."}
                elif kind == "boolean":
                    cause = {"type": "illegal_argument_exception",
                             "reason": f"Failed to parse value [{shown}] as only [true] or [false] are allowed."}
                elif kind in ("byte", "short") and re.fullmatch(r"-?\d+", shown.strip()) and \
                        not -2 ** INTS[kind] <= int(shown) < 2 ** INTS[kind]:
                    cause = {"type": "illegal_argument_exception",          # a whole number outside a byte or short
                             "reason": f"Value [{shown}] is out of range for a {kind}"}
                else:
                    cause = {"type": "number_format_exception" if kind in FLOATS or kind in ("integer", "short", "byte")
                             else "illegal_argument_exception",
                             "reason": f'For input string: "{shown}"'}
                raise Failure(400, "mapper_parsing_exception", f"failed to parse field [{path}] of type [{kind}] in "
                              f"document with id '{doc_id}'. Preview of field's value: '{shown}'", cause=cause) from None
            for sub, sub_spec in (spec.get("fields") or {}).items():
                put(f"{path}.{sub}", sub_spec, value)
            for target in spec.get("copy_to") or []:
                found = self._find(staged, target)
                if found is not None and "type" in found:
                    put(target, {k: v for k, v in found.items() if k != "copy_to"}, value)

        def expand(obj: dict) -> dict:
            """{"a.b": 1} is the object {"a": {"b": 1}} when it is indexed."""
            out: dict = {}
            for key, value in obj.items():
                value = [expand(v) if isinstance(v, dict) else v for v in value] if isinstance(value, list) else \
                    expand(value) if isinstance(value, dict) else value
                parts, at = key.split("."), out
                for part in parts[:-1]:
                    at = at.setdefault(part, {})
                    if not isinstance(at, dict):
                        raise Failure(400, "mapper_parsing_exception", f"object mapping for [{part}] tried to parse "
                                      f"field [{part}] as object, but found a concrete value")
                if isinstance(at.get(parts[-1]), dict) and isinstance(value, dict):
                    at[parts[-1]].update(value)
                else:
                    at[parts[-1]] = value
            return out

        def walk(obj: dict, props: dict, prefix: str, dynamic):
            for key, value in obj.items():
                path = prefix + key
                spec = props.get(key)
                if spec is not None and spec.get("enabled") is False:
                    continue                                  # kept in _source, not looked at
                values = value if isinstance(value, list) else [value]
                if spec is not None and "null_value" in spec:
                    values = [spec["null_value"] if v is None else v for v in values]
                if spec is None and str(dynamic).lower() == "strict":      # also for null
                    raise Failure(400, "strict_dynamic_mapping_exception", "mapping set to strict, dynamic introduction "
                                  f"of [{key}] within [{prefix.rstrip('.') or '_doc'}] is not allowed")
                values = [v for v in values if v is not None]
                for v in values:
                    if spec is None and str(dynamic).lower() == "false":
                        break
                    if spec is not None and spec.get("_as") == "flat_object":
                        def leaves(o, at):                    # every leaf value: under the field and its own path
                            if isinstance(o, dict):
                                for k2, x in o.items():
                                    yield from leaves(x, f"{at}.{k2}")
                            elif isinstance(o, list):
                                for x in o:
                                    yield from leaves(x, at)
                            elif o is not None:
                                yield at, o
                        for at, leaf in leaves(v, path):
                            put(path, {"type": "keyword"}, leaf)
                            if at != path:
                                put(at, {"type": "keyword"}, leaf)
                        continue
                    if isinstance(v, dict) and spec is not None and spec.get("type") == "nested":
                        outer, sink["f"] = sink["f"], {}        # each object of a nested field is indexed on its own
                        walk(v, spec.setdefault("properties", {}), path + ".", spec.get("dynamic", dynamic))
                        nested.setdefault(path, []).append(sink["f"])
                        sink["f"] = outer
                        continue
                    if isinstance(v, dict) and spec is None:
                        spec = props[key] = self._dynamic(v, path) or {"properties": {}}
                        if spec.get("type") == "nested":
                            outer, sink["f"] = sink["f"], {}
                            walk(v, spec.setdefault("properties", {}), path + ".", spec.get("dynamic", dynamic))
                            nested.setdefault(path, []).append(sink["f"])
                            sink["f"] = outer
                            continue
                    if isinstance(v, dict):
                        if "properties" not in spec and spec.get("type") == "object":
                            spec["properties"] = {}           # an object mapped without sub-fields takes them dynamically
                        if "properties" not in spec:
                            shown = "{" + ", ".join(f"{a}={b}" for a, b in v.items()) + "}"
                            raise Failure(400, "mapper_parsing_exception", f"failed to parse field [{path}] of type "
                                          f"[{spec.get('type')}] in document with id '{doc_id}'. Preview of field's value: '{shown}'",
                                          cause={"type": "illegal_state_exception", "reason": "Can't get text on a START_OBJECT at 1:1"})
                        walk(v, spec["properties"], path + ".", spec.get("dynamic", dynamic))
                        continue
                    if spec is None:
                        spec = self._dynamic(v, path)
                        if spec is None:
                            continue
                        props[key] = spec
                        fresh.add(id(spec))
                    elif id(spec) in fresh and self._dynamic(v, path) is not None and \
                            self._dynamic(v, path)["type"] != spec.get("type"):
                        raise Failure(400, "illegal_argument_exception", f"mapper [{path}] cannot be changed from type "
                                      f"[{spec.get('type')}] to [{self._dynamic(v, path)['type']}]")
                    if "properties" in spec:
                        raise Failure(400, "mapper_parsing_exception", f"object mapping for [{path}] tried to parse field "
                                      f"[{key}] as object, but found a concrete value")
                    put(path, spec, v)

        staged = copy.deepcopy(self.properties)
        fresh: set = set()                                    # fields this document added to the mapping
        walk(expand(source), staged, "", self.dynamic)
        self.properties = staged
        self.last_nested, self.last_ignored = nested, sorted(ignored)
        return fields

    @staticmethod
    def _find(props: dict, path: str) -> Optional[dict]:
        spec = None
        for part in path.split("."):
            spec = (props or {}).get(part)
            if spec is None:
                return None
            props = spec.get("properties")
        return spec


# the options each query takes here; any other raises NotSimulated instead of being passed over
FIELD_OPTIONS = {
    "match": {"query", "operator", "minimum_should_match", "boost", "fuzziness", "prefix_length", "max_expansions",
              "fuzzy_transpositions", "analyzer", "lenient", "zero_terms_query", "auto_generate_synonyms_phrase_query"},
    "match_phrase": {"query", "slop", "boost", "analyzer", "zero_terms_query"},
    "match_phrase_prefix": {"query", "slop", "boost", "analyzer", "max_expansions"},
    "match_bool_prefix": {"query", "operator", "minimum_should_match", "boost", "analyzer"},
    "term": {"value", "boost", "case_insensitive"},
    "prefix": {"value", "prefix", "boost", "case_insensitive"}, "wildcard": {"value", "wildcard", "boost", "case_insensitive"},
    "regexp": {"value", "boost", "case_insensitive", "max_determinized_states"},
    "fuzzy": {"value", "fuzziness", "prefix_length", "max_expansions", "transpositions", "boost"}}
AGG_OPTIONS = {
    "terms": {"field", "size", "order", "missing", "include", "exclude", "min_doc_count", "shard_size", "collect_mode",
              "execution_hint", "value_type"},
    "range": {"field", "ranges", "keyed", "missing"}, "ip_range": {"field", "ranges", "keyed"},
    "histogram": {"field", "interval", "offset", "extended_bounds", "hard_bounds", "min_doc_count", "keyed", "order", "missing"},
    "date_histogram": {"field", "calendar_interval", "fixed_interval", "interval", "offset", "time_zone", "format", "keyed",
                       "min_doc_count", "extended_bounds", "hard_bounds", "order", "missing"},
    "date_range": {"field", "ranges", "format", "keyed", "missing", "time_zone"},
    "avg": {"field", "missing"}, "sum": {"field", "missing"}, "min": {"field", "missing"}, "max": {"field", "missing"},
    "stats": {"field", "missing"}, "extended_stats": {"field", "missing", "sigma"}, "value_count": {"field", "missing"},
    "cardinality": {"field", "missing", "precision_threshold", "execution_hint"}, "missing": {"field", "missing"},
    "percentiles": {"field", "missing", "percents", "keyed", "tdigest"},
    "percentile_ranks": {"field", "missing", "values", "keyed", "tdigest"},
    "filters": {"filters", "other_bucket", "other_bucket_key"}, "nested": {"path"}, "composite": {"sources", "size", "after"},
    "top_hits": {"size", "from", "sort", "_source", "highlight", "docvalue_fields", "fields", "version", "seq_no_primary_term",
                 "stored_fields", "script_fields", "track_scores"},
    "bucket_sort": {"sort", "from", "size", "gap_policy"}, "cumulative_sum": {"buckets_path"},
    "derivative": {"buckets_path", "gap_policy"}, "bucket_script": {"buckets_path", "script", "gap_policy"},
    "bucket_selector": {"buckets_path", "script", "gap_policy"}, "sum_bucket": {"buckets_path", "gap_policy"},
    "avg_bucket": {"buckets_path", "gap_policy"}, "max_bucket": {"buckets_path", "gap_policy"},
    "min_bucket": {"buckets_path", "gap_policy"}, "weighted_avg": {"value", "weight"}, "reverse_nested": set(), "global": set()}
QUERY_OPTIONS = {
    "multi_match": {"query", "fields", "type", "operator", "minimum_should_match", "tie_breaker", "boost", "fuzziness",
                    "prefix_length", "max_expansions", "fuzzy_transpositions", "analyzer", "lenient", "zero_terms_query", "slop",
                    "auto_generate_synonyms_phrase_query"},
    "query_string": {"query", "fields", "default_field", "default_operator", "boost", "minimum_should_match", "lenient",
                     "phrase_slop", "tie_breaker", "allow_leading_wildcard"},
    "simple_query_string": {"query", "fields", "default_operator", "boost", "minimum_should_match", "lenient"},
    "nested": {"path", "query", "score_mode", "ignore_unmapped", "inner_hits", "boost"},
    "dis_max": {"queries", "tie_breaker", "boost"}, "ids": {"values", "boost"}, "exists": {"field", "boost"},
    "constant_score": {"filter", "boost"}, "boosting": {"positive", "negative", "negative_boost", "boost"},
    "script": {"script", "boost"}, "script_score": {"query", "script", "min_score", "boost"},
    "function_score": {"query", "functions", "weight", "field_value_factor", "script_score", "gauss", "exp", "linear", "boost",
                       "score_mode", "boost_mode", "max_boost", "min_score", "random_score"}}
RELEASES = {"2.18": ("2.18.0", "9.12.0"), "2.19": ("2.19.8", "9.12.3"), "3.10": ("3.10.1", "10.6.0")}   # recorded
CREATED = {"2.18": "136397827", "2.19": "136408627", "3.10": "137317927"}        # index.version.created, recorded
# 405 "allowed:" lists: each version names a set of methods in its own order (recorded)
ALLOWED = {
    "2.18": {"GET POST": "GET, POST", "DELETE GET HEAD PUT": "DELETE, GET, HEAD, PUT", "POST PUT": "PUT, POST",
             "GET POST PUT": "GET, PUT, POST", "GET HEAD": "GET, HEAD", "GET PUT": "GET, PUT"},
    "2.19": {"GET POST": "POST, GET", "DELETE GET HEAD PUT": "HEAD, DELETE, PUT, GET", "POST PUT": "POST, PUT",
             "GET POST PUT": "POST, PUT, GET", "GET HEAD": "HEAD, GET", "GET PUT": "PUT, GET"},
    "3.10": {"GET POST": "POST, GET", "DELETE GET HEAD PUT": "PUT, HEAD, GET, DELETE", "POST PUT": "PUT, POST",
             "GET POST PUT": "PUT, POST, GET", "GET HEAD": "HEAD, GET", "GET PUT": "PUT, GET"}}
# APIs right after an index name whose wrong methods are refused before anything else is looked at
INDEX_APIS = {"_search": "GET, POST", "_count": "GET, POST", "_msearch": "GET, POST", "_refresh": "GET, POST",
              "_settings": "GET, PUT", "_mapping": "GET, POST, PUT", "_close": "POST", "_open": "POST",
              "_delete_by_query": "POST", "_update_by_query": "POST", "_mget": "GET, POST", "_doc": "POST"}


def sloppy_freq(tokens: list, words: list, slop: int) -> float:
    """Lucene's SloppyPhraseMatcher for terms that do not repeat: the sum of 1 / (1 + match length) over its matches."""
    terms = [(n, w) for n, w in enumerate(words) if w != GAP]
    lists = []
    for offset, w in terms:
        found = [p - offset for p, tok in enumerate(tokens) if tok == w]
        if not found:
            return 0.0
        lists.append(found)
    if len({w for _, w in terms}) != len(terms):          # repeated terms: count the exact matches only
        return float(sum(1 for p in range(len(tokens) - len(words) + 1)
                         if all(w == GAP or tokens[p + n] == w for n, w in enumerate(words))))
    at = [0] * len(lists)
    end = max(lst[0] for lst in lists)
    freq = 0.0

    def position(k):
        return lists[k][at[k]]
    while True:
        k = min(range(len(lists)), key=lambda j: (position(j), j))
        others = [position(j) for j in range(len(lists)) if j != k]
        nxt = min(others) if others else float("inf")
        length = end - position(k)
        done = False
        while True:
            if at[k] + 1 >= len(lists[k]):
                done = True
                break
            at[k] += 1
            end = max(end, position(k))
            if position(k) > nxt:
                break
            length = min(length, end - position(k))
        if length <= slop:
            freq += 1.0 / (1 + length)
        if done:
            return freq


class Engine(More):
    def __init__(self, version: str = "3.10"):
        self.version = version
        self.major = tuple(int(x) for x in version.split("."))
        self._kp = K1 + 1 if self.major < (3, 0) else 1.0   # Lucene 10's BM25 has no (k1 + 1) factor
        self.indexes: dict = {}
        self.aliases: dict = {}         # alias -> {index name: {"filter": ..., "is_write_index": ...}}
        self.templates: dict = {}       # name -> index template body
        self.components: dict = {}      # name -> component template body (composed_of)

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
            if isinstance(body, str) and not (parts and parts[-1] in ("_bulk", "_msearch")):
                try:
                    body = json.loads(body) if body.strip() else None
                except ValueError:
                    raise Failure(400, "json_parse_exception", "Unexpected character in the request body") from None
            if parts and not parts[0].startswith("_"):
                index = self.indexes.get(parts[0])
                if index is None and len(parts) > 1 and parts[1] in ("_search", "_count"):
                    try:                                      # an alias, a pattern or a list: the first of its indexes
                        index = next((ix for ix, _ in self._resolve(parts[0], params)), None)
                    except Failure:
                        index = None
            if params.get("refresh") not in (None, "", "true", "false", "wait_for"):
                raise bad(f"Unknown value for refresh: [{params['refresh']}].")
            status, answer = self._route(method, parts, params, body, trailing)
            if params.get("filter_path") and isinstance(answer, dict):
                answer = self._filter_path(answer, params["filter_path"].split(","))
        except Failure as f:
            status, answer = f.status, f.body(index)
        if method == "HEAD":
            answer = None
        return status, answer

    @staticmethod
    def _filter_path(answer: dict, patterns: list) -> dict:
        def cut(value, path):
            if not isinstance(value, dict):
                return value if any(fnmatch.fnmatchcase(path, p) or fnmatch.fnmatchcase(path, p + ".*") for p in patterns) else None
            out = {}
            for k, v in value.items():
                sub = f"{path}.{k}" if path else k
                n = len(sub.split("."))
                if any(fnmatch.fnmatchcase(sub, ".".join(p.split(".")[:n])) for p in patterns):
                    kept = v if any(fnmatch.fnmatchcase(sub, p) for p in patterns) else cut(v, sub)
                    if kept is not None and kept != {}:
                        out[k] = kept
            return out
        return cut(answer, "")

    def _missing(self, name: str, kind: str = "index_or_alias") -> Failure:
        return Failure(404, "index_not_found_exception", f"no such index [{name}]", **{
            "index": name, "resource.id": name, "resource.type": kind, "index_uuid": "_na_"})

    def _need(self, name: str) -> Index:
        """The one index a name stands for: an index, or an alias of exactly one index."""
        if name in self.indexes:
            return self.indexes[name]
        members = self.aliases.get(name)
        if members:
            if len(members) > 1:
                raise bad(f"alias [{name}] has more than one index associated with it [{', '.join(sorted(members, reverse=self.major < (3, 0)))}], "
                          "can't execute a single index op")
            return self.indexes[next(iter(members))]
        raise self._missing(name)

    def _write_index(self, name: str) -> str:
        """Where a document written to this name goes."""
        members = self.aliases.get(name)
        if not members or name in self.indexes:
            return name
        chosen = [i for i, opt in members.items() if opt.get("is_write_index")]
        if len(members) == 1 and not chosen and next(iter(members.values())).get("is_write_index") is not False:
            return next(iter(members))                # one index: the write index unless it was turned off
        if len(chosen) != 1:
            raise bad(f"no write index is defined for alias [{name}]. The write index may be explicitly disabled using "
                      "is_write_index=false or the alias points to multiple indices without one being designated as a write index")
        return chosen[0]

    def _resolve(self, expression: str, params: dict, closed_ok: bool = False) -> list:
        """[(Index, filter or None)] for index names, aliases, wildcards and comma lists."""
        found: dict = {}                                      # name -> filters; None once it is named without one
        lenient = params.get("ignore_unavailable") in ("true", "")

        def add(name, flt=None):
            if name not in found:
                found[name] = None if flt is None else [flt]
            elif found[name] is not None:
                found[name] = None if flt is None else found[name] + [flt]

        for part in expression.split(","):
            if part in ("_all", "*") or "*" in part:
                pattern, before = "*" if part == "_all" else part, len(found)
                wide = set(str(params.get("expand_wildcards", "open")).split(",")) & {"all", "closed"}
                for name in sorted(self.indexes):
                    if fnmatch.fnmatchcase(name, pattern) and self.indexes[name].closed and wide and not closed_ok:
                        ix_ = self.indexes[name]
                        raise Failure(400, "index_closed_exception", "closed", index=ix_.name, index_uuid=ix_.uuid)
                    if fnmatch.fnmatchcase(name, pattern) and (closed_ok or not self.indexes[name].closed):
                        add(name)
                for alias, members in self.aliases.items():
                    if fnmatch.fnmatchcase(alias, pattern):
                        for name, opt in members.items():
                            add(name, opt.get("filter"))
                if len(found) == before and params.get("allow_no_indices") == "false":
                    raise self._missing(part)
            elif part in self.indexes:
                add(part)
            elif part in self.aliases:
                for name, opt in self.aliases[part].items():
                    add(name, opt.get("filter"))
            elif not lenient:
                raise self._missing(part)
        out = [(self.indexes[n], None if f is None else f[0] if len(f) == 1 else {"bool": {"should": f}})
               for n, f in found.items()]
        for ix, _ in out:
            if ix.closed and not closed_ok:
                raise Failure(400, "index_closed_exception", "closed", index=ix.name, index_uuid=ix.uuid)
        return out

    @staticmethod
    def _usable(ix: Index, write: bool = False) -> Index:
        if ix.closed:
            raise Failure(400, "index_closed_exception", "closed", index=ix.name, index_uuid=ix.uuid)
        if write:
            for key, code, text in (("blocks.read_only", 5, "index read-only (api)"), ("blocks.write", 8, "index write (api)"),
                                    ("blocks.read_only_allow_delete", 12, "index read-only / allow delete (api)")):
                if ix.settings.get(key) == "true":
                    raise Failure(403, "cluster_block_exception", f"index [{ix.name}] blocked by: [FORBIDDEN/{code}/{text}];")
        return ix

    @staticmethod
    def _validate_doc(api: str, method: str, doc_id, params: dict, body):
        """What the node refuses about a document request before it looks at any index."""
        problems = []
        if api == "_update" and not (isinstance(body, dict) and ("script" in body or "doc" in body)):
            problems.append("script or doc is missing")
        if params.get("if_seq_no") is not None and params.get("if_primary_term") is None:
            problems.append("ifSeqNo is set, but primary term is [0]")
        if doc_id is not None and len(str(doc_id).encode()) > 512 and method in ("PUT", "POST"):
            problems.append(f"id [{doc_id}] is too long, must be no longer than 512 bytes but was: {len(str(doc_id).encode())}")
        if params.get("version") is not None and re.fullmatch(r"-\d+", params["version"]) and \
                not params.get("version_type", "internal").startswith("external"):
            problems.append(f"illegal version value [{params['version']}] for version type [INTERNAL]")
        elif params.get("version") is not None and (api == "_update" or not params.get(
                "version_type", "internal").startswith("external")):
            problems.append("internal versioning can not be used for optimistic concurrency control. Please use "
                            "`if_seq_no` and `if_primary_term` instead")
        if problems:
            raise Failure(400, "action_request_validation_exception", "Validation Failed: " + "".join(
                f"{n}: {text};" for n, text in enumerate(problems, 1)))

    def _target(self, expression: str, params: dict) -> tuple:
        """(Index to search, extra filter): one index as it is; several as one index of all their documents."""
        found = self._resolve(expression, params)
        if len(found) == 1:
            return found[0]
        merged = Index("", {})
        merged.members = [ix for ix, _ in found]
        merged.parts = sum(getattr(ix, "shards", 1) for ix, _ in found)     # each index's own shard count
        for ix, flt in found:
            self._merge_mapping(merged, ix.properties, lenient=True)
            allowed = None if flt is None else set(self._query(ix, flt))
            for doc_id, doc in ix.docs.items():
                if allowed is None or doc_id in allowed:
                    merged.docs[f"{ix.name}\x00{doc_id}"] = {**doc, "_index": ix.name, "_id": doc_id}
        return merged, None

    KNOWN_QUERIES = {"boosting", "script", "script_score", "match_all", "match_none", "ids", "exists", "term", "terms", "match", "match_phrase", "multi_match",
                     "prefix", "wildcard", "range", "constant_score", "bool", "query_string", "simple_query_string", "dis_max",
                     "match_phrase_prefix", "match_bool_prefix", "fuzzy", "regexp", "nested", "terms_set", "function_score"}

    def _validate_query(self, q):
        """What the node refuses while it reads the request, before it looks at any index."""
        if not isinstance(q, dict) or len(q) != 1:
            return
        (name, spec), = q.items()
        if name == "template" and self.major >= (2, 19) and isinstance(spec, dict):
            return self._validate_query(spec)            # 2.19+: a template query is its inner query here
        if name not in self.KNOWN_QUERIES:
            if name in ("more_like_this", "geo_distance", "geo_bounding_box",
                        "has_child", "has_parent", "percolate", "knn", "neural", "span_term", "span_near",
                        "intervals", "combined_fields", "rank_feature", "distance_feature", "wrapper", "hybrid", "geo_shape"):
                raise NotSimulated(f"query [{name}] is not simulated")
            raise Failure(400, "parsing_exception", f"unknown query [{name}]", line=1, col=1,
                          cause={"type": "named_object_not_found_exception", "reason": f"[1:1] unknown field [{name}]"})
        if name == "term" and isinstance(spec, dict):
            if not spec:
                raise bad("field name is null or empty")
            value = next(iter(spec.values()))
            if isinstance(value, dict):
                extra = set(value) - {"value", "boost", "case_insensitive", "_name"}
                if extra:
                    raise parsing(f"[term] query does not support [{sorted(extra)[0]}]")
        if name == "bool" and isinstance(spec, dict):
            for key in ("must", "should", "filter", "must_not"):
                v = spec.get(key) or []
                for c in (v if isinstance(v, list) else [v]):
                    self._validate_query(c)
        elif name in ("constant_score",) and isinstance(spec, dict):
            self._validate_query(spec.get("filter"))
        elif name == "dis_max" and isinstance(spec, dict):
            for c in spec.get("queries") or []:
                self._validate_query(c)
        elif name in ("nested", "function_score") and isinstance(spec, dict):
            self._validate_query(spec.get("query"))

    SEARCH_PARAMS = frozenset((
        "q", "df", "analyzer", "analyze_wildcard", "default_operator", "lenient", "explain", "_source", "_source_includes",
        "_source_excludes", "stored_fields", "docvalue_fields", "from", "size", "sort", "timeout", "terminate_after",
        "track_scores", "track_total_hits", "version", "seq_no_primary_term", "request_cache", "routing", "preference",
        "search_type", "scroll", "allow_no_indices", "expand_wildcards", "ignore_unavailable", "ignore_throttled",
        "allow_partial_search_results", "batched_reduce_size", "ccs_minimize_roundtrips", "max_concurrent_shard_requests",
        "pre_filter_shard_size", "rest_total_hits_as_int", "typed_keys", "stats", "suggest_field", "suggest_mode",
        "suggest_size", "suggest_text", "phase_took", "search_pipeline", "cancel_after_time_interval",
        "include_named_queries_score", "verbose_pipeline", "filter_path", "pretty", "human", "error_trace", "format",
        "source", "source_content_type"))
    BOOLEAN_PARAMS = ("allow_no_indices", "ignore_unavailable", "track_scores", "explain", "version", "seq_no_primary_term",
                      "rest_total_hits_as_int", "typed_keys", "request_cache", "allow_partial_search_results", "lenient",
                      "analyze_wildcard", "ignore_throttled")
    AGG_TYPES = {"percentiles": "tdigest_percentiles", "percentile_ranks": "tdigest_percentile_ranks", "terms": "sterms"}

    def _typed(self, ix: Index, aggs: dict, result: dict) -> dict:
        """Aggregation names with their type in front, as typed_keys=true gives them."""
        out = {}
        for name, spec in aggs.items():
            if name not in result:
                continue
            kind = next(k for k in spec if k not in ("aggs", "aggregations", "meta"))
            shown = self.AGG_TYPES.get(kind, kind)
            if kind == "terms":
                field = (ix.field(spec[kind].get("field", "")) or {}).get("type")
                shown = "lterms" if field in INTS or field in ("date", "boolean") else "dterms" if field in FLOATS else "sterms"
            value, sub = result[name], spec.get("aggs", spec.get("aggregations"))
            if sub and isinstance(value, dict):
                buckets = value.get("buckets")
                if isinstance(buckets, list):
                    value = {**value, "buckets": [self._typed(ix, sub, b) | {k: v for k, v in b.items() if k not in sub} for b in buckets]}
                elif isinstance(buckets, dict):
                    value = {**value, "buckets": {key: self._typed(ix, sub, b) | {k: v for k, v in b.items() if k not in sub}
                                                  for key, b in buckets.items()}}
                else:
                    value = {**{k: v for k, v in value.items() if k not in sub}, **self._typed(ix, sub, value)}
            out[f"{shown}#{name}"] = value
        return out

    def _run_search(self, expression: str, body: dict, params: dict) -> dict:
        for key in params:
            if key not in self.SEARCH_PARAMS:
                raise bad(f"request [/{expression + '/' if expression != '_all' else ''}_search] contains unrecognized "
                          f"parameter: [{key}]")
        for key in self.BOOLEAN_PARAMS:
            if params.get(key) not in (None, "", "true", "false"):
                raise bad(f"Could not convert [{key}] to boolean", cause={
                    "type": "illegal_argument_exception",
                    "reason": f"Failed to parse value [{params[key]}] as only [true] or [false] are allowed."})
        self._validate_query(body.get("query"))
        for key in ("size", "from"):
            given = params.get(key, body.get(key))
            if given is not None and re.fullmatch(r"-\d+", str(given)):
                raise bad(f"[size] parameter cannot be negative, found [{given}]" if key == "size" else
                          f"[from] parameter cannot be negative but was [{given}]")
        ix, flt = self._target(expression, params)
        if params.get("q") is not None:
            body = {**body, "query": {"query_string": {
                "query": params["q"], **({"default_field": params["df"]} if params.get("df") else {}),
                **({"default_operator": params["default_operator"]} if params.get("default_operator") else {})}}}
        for flag in ("version", "seq_no_primary_term"):
            if params.get(flag) == "true" and flag not in body:
                body = {**body, flag: True}
        if params.get("sort") and "sort" not in body:
            body = {**body, "sort": [{s.split(":")[0]: (s.split(":")[1] if ":" in s else "asc")} for s in params["sort"].split(",")]}
        if flt is not None:
            body = {**body, "query": {"bool": {"must": [body.get("query") or {"match_all": {}}], "filter": [flt]}}}
        for key in ("terminate_after", "track_total_hits", "track_scores", "docvalue_fields", "stored_fields", "timeout"):
            if params.get(key) is not None and key not in body:
                given = params[key]
                body = {**body, key: given.split(",") if key in ("docvalue_fields", "stored_fields") and given != "_none_" else
                        True if given in ("true", "") else False if given == "false" else int(given) if given.isdigit() else given}
        if params.get("explain") == "true":
            raise NotSimulated("explain is not simulated")
        refused = self._refused(ix, body)
        out = self._search(ix, body, params)
        parts = getattr(ix, "parts", getattr(ix, "shards", 1))
        lost = sum(getattr(member, "shards", 1) for member, _ in refused)
        out["_shards"] = {"total": parts, "successful": parts - lost, "skipped": 0, "failed": lost}
        if refused:
            out["_shards"]["failures"] = [{"shard": 0, "index": member.name, "node": "simulatedNode0000000000", "reason": {
                "type": "query_shard_exception", "reason": f"No mapping found for [{field}] in order to sort on",
                "index": member.name, "index_uuid": member.uuid}} for member, field in refused]
        if parts == 0 and "max_score" in out["hits"]:
            out["hits"]["max_score"] = 0.0
        if params.get("rest_total_hits_as_int") == "true" and isinstance(out["hits"].get("total"), dict):
            out["hits"]["total"] = out["hits"]["total"]["value"]
        if params.get("typed_keys") == "true" and "aggregations" in out:
            out["aggregations"] = self._typed(ix, body.get("aggs", body.get("aggregations")) or {}, out["aggregations"])
        return out

    @staticmethod
    def _refused(ix: Index, body: dict) -> list:
        """The indexes of a search over several that do not know a sort field: their shards fail, the others answer."""
        members, out = getattr(ix, "members", None) or [], []
        sort = body.get("sort")
        for s in ([sort] if isinstance(sort, (str, dict)) else sort or []):
            field, opt = (s, {}) if isinstance(s, str) else next(iter(s.items()))
            if field in ("_score", "_doc", "_id", "_script") or isinstance(opt, dict) and opt.get("unmapped_type"):
                continue
            out += [(member, field) for member in members if member.field(field) is None and all(member is not m for m, _ in out)]
        if len(out) == len(members):
            return []                                     # no index knows it: the search fails as a whole
        for member, _ in out:
            for key in [k for k, d in ix.docs.items() if d.get("_index") == member.name]:
                del ix.docs[key]
        return out

    # ------------------------------------------------------------------------------------------- aliases, templates
    def _alias_view(self, names: list, wanted: Optional[str] = None) -> dict:
        out = {}
        for name in names:
            mine = {a: {k: v for k, v in members[name].items() if v is not None}
                    for a, members in self.aliases.items() if name in members and (wanted is None or fnmatch.fnmatchcase(a, wanted))}
            if mine or wanted is None:
                out[name] = {"aliases": mine}
        return out

    def _alias_actions(self, body: dict) -> tuple:
        staged = copy.deepcopy(self.aliases)
        drop = []
        for action in (body or {}).get("actions") or []:
            (verb, spec), = action.items()
            names = spec.get("indices") or [spec.get("index")]
            aliases = spec.get("aliases") or [spec.get("alias")]
            for name in names:
                if name not in self.indexes:
                    raise self._missing(name)
                if verb == "remove_index":
                    drop.append(name)
                    continue
                for alias in aliases:
                    if verb == "add":
                        if alias in self.indexes:
                            raise Failure(400, "invalid_alias_name_exception", f"Invalid alias name [{alias}]: an index or data "
                                          "stream exists with the same name as the alias", index=name)
                        staged.setdefault(alias, {})[name] = {"filter": spec.get("filter"), "is_write_index": spec.get("is_write_index"),
                                                              "is_hidden": spec.get("is_hidden")}
                    elif verb == "remove":
                        if name not in staged.get(alias, {}):
                            f = Failure(404, "aliases_not_found_exception", f"aliases [{alias}] missing")
                            f.extra = {"resource.type": "aliases", "resource.id": alias}
                            raise f
                        del staged[alias][name]
                    else:
                        raise bad(f"[alias_action] unknown field [{verb}]")
        for alias, members in staged.items():
            writers = [n for n, opt in members.items() if opt.get("is_write_index")]
            if len(writers) > 1:
                raise Failure(500, "illegal_state_exception", f"alias [{alias}] has more than one write index "
                              f"[{','.join(sorted(writers))}]")
        self.aliases = {a: m for a, m in staged.items() if m}
        for name in drop:
            self._drop_index(name)
        return 200, {"acknowledged": True}

    def _drop_index(self, name: str):
        del self.indexes[name]
        for members in self.aliases.values():
            members.pop(name, None)
        self.aliases = {a: m for a, m in self.aliases.items() if m}

    def _template_for(self, name: str) -> dict:
        """What index templates give a new index: mappings, settings, aliases."""
        best = None
        for tpl in self.templates.values():
            if any(fnmatch.fnmatchcase(name, p) for p in tpl.get("index_patterns") or []):
                if best is None or tpl.get("priority", 0) > best.get("priority", 0):
                    best = tpl
        merged: dict = {}
        for part in [self.components.get(c, {}).get("template") or {} for c in (best or {}).get("composed_of") or []] \
                + [(best or {}).get("template") or {}]:      # component templates in order, then the template's own
            for key, value in copy.deepcopy(part).items():
                if key == "mappings" and isinstance(value, dict):
                    m = merged.setdefault("mappings", {})

                    def deep(into: dict, add: dict):              # object fields merge their sub-properties
                        for f, spec in add.items():
                            if isinstance(spec, dict) and isinstance(into.get(f), dict) and "properties" in spec \
                                    and "properties" in into[f]:
                                deep(into[f]["properties"], spec["properties"])
                            else:
                                into[f] = spec
                    deep(m.setdefault("properties", {}), value.get("properties") or {})
                    m.update({k: v for k, v in value.items() if k != "properties"})
                elif key == "settings" and isinstance(value, dict):
                    idx = merged.setdefault("settings", {}).setdefault("index", {})
                    idx.update(value.get("index", value))
                elif key == "aliases":
                    merged.setdefault("aliases", {}).update(value)
                else:
                    merged[key] = value
        return merged

    @staticmethod
    def _check_composition(name: str, tpl: dict, components: dict, changed: Optional[str] = None):
        """An index template and its component templates must give one mapping: an object is not also a field."""
        parts = [components.get(c, {}).get("template") or {} for c in tpl.get("composed_of") or []] + [tpl.get("template") or {}]

        def clash(a: dict, b: dict) -> Optional[str]:
            for key in a.keys() & b.keys():
                was, now = "properties" in a[key], "properties" in b[key]
                if was != now:
                    kinds = ("an object", "a non object") if was else ("a non object", "an object")
                    return f"can't merge {kinds[0]} mapping [{key}] with {kinds[1]} mapping"
                found = was and clash(a[key]["properties"], b[key]["properties"])
                if found:
                    return found
            return None
        merged: dict = {}
        for part in parts:
            props = (part.get("mappings") or {}).get("properties") or {}
            why = clash(merged, props)
            if why and changed is None:
                raise bad(f"composable template [{name}] template after composition with component templates "
                          f"[{', '.join(tpl.get('composed_of') or [])}] is invalid", cause={
                              "type": "illegal_argument_exception", "reason": f"invalid composite mappings for [{name}]",
                              "caused_by": {"type": "illegal_argument_exception", "reason": why}})
            if why:
                raise bad(f"updating component template [{changed}] results in invalid composable template [{name}] after "
                          "templates are merged", cause={
                              "type": "illegal_argument_exception", "reason": f"invalid composite mappings for [{name}]",
                              "caused_by": {"type": "illegal_argument_exception", "reason": why}})
            merged.update(copy.deepcopy(props))

    def _global(self, method, parts, params, body) -> Optional[tuple]:
        """Requests that do not start with an index name."""
        head = parts[0]
        if head == "_aliases" and method == "POST":
            return self._alias_actions(body or {})
        if head in ("_alias", "_aliases") and method in ("GET", "HEAD"):
            wanted = parts[1] if len(parts) > 1 else None
            view = self._alias_view(sorted(self.indexes), wanted)
            if wanted is not None and not view:
                f = Failure(404, "", "")
                f.body = lambda index=None: {"error": f"alias [{wanted}] missing", "status": 404}
                raise f
            return 200, view
        if head == "_component_template":                     # recorded on 2.18, 2.19, 3.10 (features_0_4.json)
            name = parts[1] if len(parts) > 1 else None
            if method in ("PUT", "POST") and name:
                tpl = copy.deepcopy(body or {})
                extra = [k for k in tpl if k not in ("template", "version", "_meta", "allow_auto_create")]
                if extra:                                  # (recorded)
                    raise Failure(400, "x_content_parse_exception", f"[1:2] [component_template] unknown field [{extra[0]}]")
                if "template" not in tpl:
                    raise bad("Required [template]")
                check_index_settings(flatten_settings((tpl.get("template") or {}).get("settings")))
                self._check_version_settings((tpl.get("template") or {}).get("settings"))
                try:
                    self._check_version_mapping(((tpl.get("template") or {}).get("mappings") or {}).get("properties") or {})
                except Failure as f:
                    raise Failure(400, f.kind, f"Failed to parse mapping [_doc]: {f.reason}",
                                  cause={"type": f.kind, "reason": f.reason}) from None
                settings = (tpl.get("template") or {}).get("settings")
                if isinstance(settings, dict):
                    def text(v):
                        if isinstance(v, dict):
                            return {k: text(x) for k, x in v.items()}
                        if isinstance(v, list):
                            return [text(x) for x in v]
                        return str(v).lower() if isinstance(v, bool) else str(v)
                    flat = {k.replace("index.", "", 1): v for k, v in settings.items() if k != "index"}
                    flat.update(settings.get("index") or {})
                    tpl["template"]["settings"] = {"index": text(flat)}
                for user, spec in self.templates.items():
                    if name in (spec.get("composed_of") or []):
                        self._check_composition(user, spec, {**self.components, name: tpl}, name)
                self.components[name] = tpl
                return 200, {"acknowledged": True}
            if method in ("GET", "HEAD"):
                found = [n for n in self.components if name is None or fnmatch.fnmatchcase(n, name)]
                if name is not None and not found and "*" in name:
                    return 404, {"component_templates": []}    # a pattern that matches nothing (recorded)
                if name is not None and not found:
                    raise Failure(404, "resource_not_found_exception", f"component template matching [{name}] not found")
                return 200, {"component_templates": [{"name": n, "component_template": self.components[n]} for n in found]}
            if method == "DELETE" and name:
                if name not in self.components:
                    raise Failure(404, "index_template_missing_exception", f"index_template [{name}] missing")
                users = sorted(t for t, spec in self.templates.items() if name in (spec.get("composed_of") or []))
                if users:
                    raise bad(f"component templates [{name}] cannot be removed as they are still in use by index "
                              f"templates [{', '.join(users)}]")
                del self.components[name]
                return 200, {"acknowledged": True}
        if head == "_index_template":
            name = parts[1] if len(parts) > 1 else None
            if method in ("PUT", "POST") and name:
                tpl = copy.deepcopy(body or {})
                missing = [c for c in tpl.get("composed_of") or [] if c not in self.components]
                if missing:
                    raise Failure(400, "invalid_index_template_exception", f"index_template [{name}] invalid, cause [index "
                                  f"template [{name}] specifies component templates [{', '.join(missing)}] that do not exist]")
                settings = (tpl.get("template") or {}).get("settings")
                if settings is not None:
                    flat = settings.get("index", {k.replace("index.", "", 1): v for k, v in settings.items()})
                    tpl["template"]["settings"] = {"index": {k: str(v) for k, v in flat.items()}}
                if "template" in tpl:                         # shown only for a template with a template part
                    tpl.setdefault("composed_of", [])
                    try:
                        props = copy.deepcopy(((tpl.get("template") or {}).get("mappings") or {}).get("properties") or {})
                        self._check_types(props, self.major)
                        self._check_version_mapping(props)
                    except Failure:
                        raise bad(f"composable template [{name}] template after composition is invalid") from None
                mine = tpl.get("index_patterns") or []
                mine = [mine] if isinstance(mine, str) else mine

                def overlap(a: str, b: str) -> bool:
                    return fnmatch.fnmatchcase(a.replace("*", "x"), b) or fnmatch.fnmatchcase(b.replace("*", "x"), a)
                clash = {other: spec.get("index_patterns") for other, spec in self.templates.items()
                         if other != name and int(spec.get("priority", 0)) == int(tpl.get("priority", 0))
                         and any(overlap(a, b) for a in mine for b in ([spec.get("index_patterns")] if isinstance(
                             spec.get("index_patterns"), str) else spec.get("index_patterns") or []))}
                if clash:
                    raise bad(f"index template [{name}] has index patterns [{', '.join(mine)}] matching patterns from existing "
                              f"templates [{','.join(clash)}] with patterns ("
                              + ", ".join(f"{k} => [{', '.join(v if isinstance(v, list) else [v])}]" for k, v in clash.items())
                              + f") that have the same priority [{int(tpl.get('priority', 0))}], multiple index templates may "
                              "not match during index creation, please use a different priority")
                self._check_composition(name, tpl, self.components)
                self.templates[name] = tpl
                return 200, {"acknowledged": True}
            if method in ("GET", "HEAD"):
                found = [n for n in self.templates if name is None or fnmatch.fnmatchcase(n, name)]
                if name is not None and not found:
                    raise Failure(404, "resource_not_found_exception", f"index template matching [{name}] not found")
                return 200, {"index_templates": [{"name": n, "index_template": self.templates[n]} for n in found]}
            if method == "DELETE" and name:
                if name not in self.templates:
                    raise Failure(404, "index_template_missing_exception", f"index_template [{name}] missing")
                del self.templates[name]
                return 200, {"acknowledged": True}
        if head == "_msearch" and method in ("GET", "POST"):
            return self._msearch(None, body, params)
        if head == "_search" and parts[1:2] == ["scroll"]:
            return self._scroll(method, parts, params, body or {})
        if head == "_search" and parts[1:2] == ["point_in_time"]:
            return self._pit_delete(method, parts, body or {})
        if head == "_search" and len(parts) == 1 and method in ("GET", "POST"):
            if (body or {}).get("pit") is not None:
                return 200, self._pit_search(body, params)
            if params.get("scroll") is not None:
                return 200, self._scroll_start("_all", body or {}, params)
            return 200, self._run_search("_all", body or {}, params)
        if head == "_count" and method in ("GET", "POST"):
            return self._count("_all", body or {}, params)
        if head == "_reindex" and method == "POST":
            return self._reindex(body or {}, params)
        if head == "_analyze" and method in ("GET", "POST"):
            return 200, self._analyze(None, body or {})
        if head == "_cluster" and parts[1:2] == ["health"]:
            n = len(self.indexes)
            return 200, {"cluster_name": "simulator", "status": "yellow" if n else "green", "timed_out": False, "number_of_nodes": 1,
                         "number_of_data_nodes": 1, "discovered_master": True, "discovered_cluster_manager": True,
                         "active_primary_shards": n, "active_shards": n, "relocating_shards": 0, "initializing_shards": 0,
                         "unassigned_shards": n, "delayed_unassigned_shards": 0, "number_of_pending_tasks": 0,
                         "number_of_in_flight_fetch": 0, "task_max_waiting_in_queue_millis": 0,
                         "active_shards_percent_as_number": 50.0 if n else 100.0}
        if head == "_cat" and parts[1:2] == ["aliases"] and "limit" in params and self.major < (3, 0):
            raise bad(f"request [/{'/'.join(parts)}] contains unrecognized parameter: [limit]")
        if head == "_cat" and len(parts) > 1 and parts[1] in ("indices", "count", "aliases"):
            return 200, self._cat(parts[1], parts[2] if len(parts) > 2 else "*", params)
        if head == "_settings" and method == "GET":
            return 200, {n: {"settings": {"index": self._settings(ix)}} for n, ix in sorted(self.indexes.items())}
        if head == "_mapping" and method == "GET":
            return 200, {n: {"mappings": ix.mapping()} for n, ix in sorted(self.indexes.items())}
        return None

    # defaults that differ between versions, shown by include_defaults (2.x, 3.x)
    DEFAULTS = {False: {"query.max_nested_depth": "2147483647", "mapping.depth.limit": "20"},
                True: {"query.max_nested_depth": "20", "mapping.depth.limit": "20", "derived_source.enabled": "false"}}

    def _settings(self, ix: Index) -> dict:
        return {"replication": {"type": "DOCUMENT"}, "number_of_shards": str(getattr(ix, "shards", 1)), "provided_name": ix.name,
                "creation_date": str(ix.created), "number_of_replicas": str(getattr(ix, "replicas", 1)), "uuid": ix.uuid,
                "version": {"created": CREATED[self.version]}, **self._nest(ix.settings),
                **({"analysis": self._texts(ix.analysis)} if ix.analysis else {})}

    @staticmethod
    def _nest(flat: dict) -> dict:
        out: dict = {}
        for key, value in flat.items():
            if not isinstance(key, str) or "." not in key:
                out[key] = value
                continue
            *parts, last = key.split(".")
            at = out
            for part in parts:
                nxt = at.get(part)
                if not isinstance(nxt, dict):
                    nxt = at[part] = {}
                at = nxt
            at[last] = value
        return out

    @staticmethod
    def _texts(value):
        """Settings as the node shows them: every number and boolean as text."""
        if isinstance(value, dict):
            return {k: Engine._texts(v) for k, v in value.items()}
        if isinstance(value, list):
            return [Engine._texts(v) for v in value]
        return str(value).lower() if isinstance(value, bool) else str(value)

    def _cat(self, what: str, expression: str, params: dict) -> list:
        if params.get("format") != "json":
            raise NotSimulated("_cat answers are simulated with format=json only")
        if what == "count":
            rows = [{"epoch": str(int(time.time())), "timestamp": time.strftime("%H:%M:%S", time.gmtime()),
                     "count": str(sum(len(ix.docs) for ix, _ in self._resolve(expression, params)))}]
        elif what == "aliases":
            rows = [{"alias": a, "index": n, "filter": "*" if opt.get("filter") else "-", "routing.index": "-",
                     "routing.search": "-", "is_write_index": str(opt.get("is_write_index")).lower() if opt.get("is_write_index") is not None else "-"}
                    for a, members in sorted(self.aliases.items()) for n, opt in sorted(members.items())
                    if fnmatch.fnmatchcase(a, expression)]
        else:
            rows = [{"health": "yellow", "status": "close" if ix.closed else "open", "index": ix.name, "uuid": ix.uuid, "pri": str(getattr(ix, "shards", 1)),
                     "rep": str(getattr(ix, "replicas", 1)), "docs.count": str(len(ix.docs)), "docs.deleted": "0", "store.size": "1kb", "pri.store.size": "1kb"}
                    for ix in sorted((self.indexes[n] for n in self.indexes if any(
                        fnmatch.fnmatchcase(n, p) or n in self.aliases.get(p, {}) for p in expression.split(","))), key=lambda i: i.name)]
        if params.get("s"):
            key = params["s"].split(":")[0]
            rows.sort(key=lambda r: r.get(key, ""), reverse=params["s"].endswith(":desc"))
        if params.get("h"):
            rows = [{k: r[k] for k in params["h"].split(",") if k in r} for r in rows]
        if what == "aliases" and params.get("limit") is not None:
            rows = rows[:int(params["limit"])]                # 3.x: _cat/aliases pages its rows
        return rows

    def _count(self, expression: str, body: dict, params: dict) -> tuple:
        for key in body:
            if key != "query":
                raise parsing(f"request does not support [{key}]")
        query = body.get("query")
        if params.get("q") is not None:
            query = {"query_string": {"query": params["q"], **({"default_field": params["df"]} if params.get("df") else {}),
                                      **({"default_operator": params["default_operator"]} if params.get("default_operator") else {})}}
        ix, flt = self._target(expression, params)
        if flt is not None:
            query = {"bool": {"must": [query or {"match_all": {}}], "filter": [flt]}}
        parts = getattr(ix, "parts", getattr(ix, "shards", 1))
        count = len(self._matching(ix, query))
        early = {"terminated_early": count > int(params["terminate_after"])} if params.get("terminate_after") else {}
        return 200, {**early, "count": count, "_shards": {"total": parts, "successful": parts, "skipped": 0, "failed": 0}}

    def _msearch(self, default: Optional[str], body, params: dict) -> tuple:
        if isinstance(body, str):
            lines = [json.loads(line) for line in body.splitlines() if line.strip()]
        else:
            lines = list(body or [])
        responses = []
        for head, search in zip(lines[::2], lines[1::2]):
            target = head.get("index") or default or "_all"
            target = ",".join(target) if isinstance(target, list) else target
            if isinstance(search, dict) and isinstance(search.get("pit"), dict):
                responses.append(self._msearch_pit(head, search))
                continue
            self._validate_query((search or {}).get("query"))
            try:
                lenient = {k: str(head[k]).lower() for k in ("ignore_unavailable", "allow_no_indices") if k in head}
                responses.append({**self._run_search(target, search or {}, lenient), "status": 200})
            except Failure as f:
                if f.kind == "parsing_exception":
                    raise                                   # a body that cannot be parsed fails the whole request
                # a shard-level search error names its shard, as in _search; other errors stay as they are
                index = self.indexes[target] if getattr(f, "shard", False) and target in self.indexes else None
                responses.append({"error": f.body(index)["error"], "status": f.status})
        return 200, {"took": 1, "responses": responses}

    def _msearch_pit(self, head: dict, search: dict) -> dict:
        """An msearch item with a point in time: a malformed one fails the whole request, as recorded."""
        pit = search["pit"]
        for key in pit:
            if key not in ("id", "keep_alive"):
                raise Failure(400, "x_content_parse_exception", f"[1:1] [pit] unknown field [{key}]")
        if pit.get("keep_alive") is not None and not re.fullmatch(r"\d+(nanos|micros|ms|s|m|h|d)", str(pit["keep_alive"])):
            raise Failure(400, "x_content_parse_exception", "[1:1] [pit] failed to parse field [keep_alive]")
        if not pit.get("id"):
            raise bad("point int time id is not provided")
        if not self._is_token(pit["id"], "pit"):
            if self._pit_version(pit["id"]):
                raise self._pit_version(pit["id"])
            raise bad(f"invalid id: [{pit['id']}]")
        if head.get("index"):
            raise Failure(400, "action_request_validation_exception", "Validation Failed: 1: [indices] cannot be used "
                                                                      "with point in time;")
        try:
            return {**self._pit_search(search, {}), "status": 200}
        except Failure as f:
            return {"error": f.body(None)["error"], "status": f.status}

    def _reindex(self, body: dict, params: dict) -> tuple:
        source, dest = body.get("source") or {}, body.get("dest") or {}
        src = source.get("index")
        ix, flt = self._target(",".join(src) if isinstance(src, list) else src, {})
        query = source.get("query")
        if flt is not None:
            query = {"bool": {"must": [query or {"match_all": {}}], "filter": [flt]}}
        create = dest.get("op_type") == "create"
        out = {"took": 1, "timed_out": False, "total": 0, "updated": 0, "created": 0, "deleted": 0, "batches": 0,
               "version_conflicts": 0, "noops": 0, "retries": {"bulk": 0, "search": 0}, "throttled_millis": 0,
               "requests_per_second": -1.0, "throttled_until_millis": 0, "failures": []}
        search = {"query": query, "size": 10000, "_source": False}
        if source.get("sort") is not None:
            search["sort"] = source["sort"]
        else:
            search["sort"] = ["_doc"]
        self._search(ix, search, {})
        keys = list(self._last_page)
        limit = body.get("max_docs", body.get("size"))
        if not keys:                                          # nothing to copy: the target is not created (recorded)
            return 200, out
        target = self._auto(self._write_index(dest["index"]))
        external = str(dest.get("version_type", "internal")).startswith("external")
        for key in keys[:limit]:
            doc = ix.docs[key]
            doc_id = doc.get("_id", key)
            out["total"] += 1
            if external and doc_id in target.versions and doc["version"] <= target.versions[doc_id]:
                out["version_conflicts"] += 1
                if body.get("conflicts") != "proceed":
                    out["failures"].append({"index": target.name, "id": doc_id, "cause": {
                        "type": "version_conflict_engine_exception", "reason": f"[{doc_id}]: version conflict, current version "
                        f"[{target.versions[doc_id]}] is higher or equal to the one provided [{doc['version']}]",
                        "index": target.name, "shard": "0", "index_uuid": target.uuid}, "status": 409})
                continue
            if create and doc_id in target.docs:
                out["version_conflicts"] += 1
                if body.get("conflicts") != "proceed":
                    out["failures"].append({"index": target.name, "id": doc_id, "cause": {
                        "type": "version_conflict_engine_exception", "reason": f"[{doc_id}]: version conflict, document already "
                        f"exists (current version [{target.docs[doc_id]['version']}])", "index": target.name, "shard": "0",
                        "index_uuid": target.uuid}, "status": 409})
                continue
            copied = copy.deepcopy(doc["source"])
            if source.get("_source") is not None:
                copied = self._source(copied, self._source_spec(source["_source"], {})) or {}
            result = self._store(target, doc_id, copied)["result"]
            if external:
                target.versions[doc_id] = target.docs[doc_id]["version"] = doc["version"]
            out[result] += 1
        out["batches"] = 1 if out["total"] else 0
        return (409 if out["failures"] else 200), out

    def _analyze(self, ix: Optional[Index], body: dict) -> dict:
        text = body.get("text")
        texts = text if isinstance(text, list) else [text]
        defs = ix.analysis if ix is not None else {}
        name, normalizer = body.get("analyzer"), body.get("normalizer")
        if name is None and normalizer is None and body.get("tokenizer") is None and body.get("field") and ix is not None:
            spec = ix.field(body["field"]) or {}
            if spec.get("type") == "keyword":
                name, normalizer = ("keyword", None) if not spec.get("normalizer") else (None, spec["normalizer"])
            else:
                name = spec.get("analyzer", "standard")
        if normalizer is not None:
            tokenizer, filters = "keyword", None
        elif name is None and body.get("tokenizer") is not None:
            tokenizer = body["tokenizer"]
            filters = []
            for f in analysis._listed(body.get("filter")):
                filters.append(analysis.with_rules(analysis.check_filter(f, defs, ""), tokenizer, list(filters)))
            chars = [analysis.char_filter(c, defs) for c in analysis._listed(body.get("char_filter"))]
            filters = ([{"type": "chars", "filters": chars}] if chars else []) + filters
        else:
            tokenizer, filters = analysis.chain(name or "standard", defs)
        out, base, shift = [], 0, 0
        for one in texts:
            one = str(one)
            if normalizer is not None:
                found = [(analysis.normalize(one, normalizer, defs), 0, len(one), "word", 0)]
            else:
                found = analysis.run(one, tokenizer, filters)
            last = -1
            for token, start, end, kind, position in found:
                out.append({"token": token, "start_offset": shift + start, "end_offset": shift + end, "type": kind,
                            "position": base + position})
                last = max(last, position)
            base += last + 1 + 100                            # position_increment_gap between the values of an array
            shift += len(one) + 1
        return {"tokens": out}

    def _route(self, method, parts, params, body, trailing) -> tuple:
        if len(parts) >= 2 and not parts[0].startswith("_") and not parts[1].startswith("_") or (
                len(parts) == 3 and parts[1] == "_mapping"):
            f = Failure(400, "", "")                    # a type name in the path: removed in 2.0, no route
            uri = "/" + "/".join(parts) + ("/" if trailing else "")
            f.body = lambda index=None: {"error": f"no handler found for uri [{uri}] and method [{method}]"}
            raise f
        legacy = [k for k in ("include_type_name", "update_all_types") if k in params]
        if len(parts) == 2 and parts[1] in ("_mapping", "_settings") and legacy:
            raise bad(f"request [/{'/'.join(parts)}] contains unrecognized parameter: [{legacy[0]}]")
        if parts and parts[-1] == "_bulk" and "batch_size" in params and self.major >= (3, 0):
            raise bad(f"request [/{'/'.join(parts)}] contains unrecognized parameter: [batch_size]")
        if parts == ["_bulk"] and method not in ("POST", "PUT"):
            raise self._method(method, parts, "POST, PUT")
        if len(parts) == 2 and not parts[0].startswith("_") and parts[1] in INDEX_APIS and \
                method not in INDEX_APIS[parts[1]].split(", ") and method != "HEAD" or (
                len(parts) == 2 and parts[1] == "_doc" and method != "POST"):
            raise self._method(method, parts, INDEX_APIS[parts[1]], trailing)
        if not parts:
            number, lucene = RELEASES[self.version]
            return 200, {"name": "opensearch-simulator", "cluster_name": "simulator", "version": {
                "distribution": "opensearch", "number": number, "lucene_version": lucene},
                "tagline": "The OpenSearch Project: https://opensearch.org/"}
        if parts[0] == "_bulk":
            return self._bulk(None, params, body)
        if parts[0] == "_mget":
            return self._mget(None, body or {}, params)
        if parts[0] == "_refresh":
            every = list(self.indexes.values())
            return 200, {"_shards": {"total": sum(getattr(i, "shards", 1) * (1 + getattr(i, "replicas", 1)) for i in every),
                                     "successful": sum(getattr(i, "shards", 1) for i in every), "failed": 0}}
        if parts[0].startswith("_"):
            done = self._global(method, parts, params, body)
            if done is not None:
                return done
            if method == "PUT" and len(parts) == 1:
                raise Failure(400, "invalid_index_name_exception", f"Invalid index name [{parts[0]}], must not start with "
                              "'_', '-', or '+'", index=parts[0], index_uuid="_na_")
            raise NotSimulated(f"{method} /{'/'.join(parts)} is not simulated")
        name = parts[0]
        if len(parts) == 1:
            if method == "PUT":
                return self._create_index(name, body or {})
            if method in ("GET", "HEAD"):
                found = [ix for ix, _ in self._resolve(name, params, closed_ok=True)]
                if not found and "*" not in name:
                    raise self._missing(name)
                return 200, {ix.name: {"aliases": self._alias_view([ix.name])[ix.name]["aliases"], "mappings": ix.mapping(),
                                       "settings": {"index": self._settings(ix)}} for ix in found}
            if method == "DELETE":
                for part in name.split(","):
                    if part in self.aliases and part not in self.indexes:
                        raise bad(f"The provided expression [{part}] matches an alias, specify the corresponding concrete "
                                  "indices instead.")
                    matched = [n for n in self.indexes if fnmatch.fnmatchcase(n, part)] if "*" in part or part == "_all" else [part]
                    if "*" not in part and part != "_all" and part not in self.indexes:
                        raise self._missing(part)
                    for n in matched:
                        self._drop_index(n)
                return 200, {"acknowledged": True}
            raise self._method(method, parts, "GET, HEAD, DELETE, PUT")
        api = parts[1]
        if api in ("_alias", "_aliases"):
            alias = parts[2] if len(parts) > 2 else None
            targets = [ix.name for ix, _ in self._resolve(name, params)]
            if method in ("GET", "HEAD"):
                view = self._alias_view(targets, alias)
                if alias is not None and not view:
                    f = Failure(404, "", "")
                    f.body = lambda index=None: {"error": f"alias [{alias}] missing", "status": 404}
                    raise f
                return 200, view
            if method in ("PUT", "POST") and alias:
                if alias in self.indexes:
                    raise Failure(400, "invalid_alias_name_exception", f"Invalid alias name [{alias}], an index exists with "
                                  "the same name as the alias", index=alias)
                return self._alias_actions({"actions": [{"add": {"index": n, "alias": alias, **(body or {})}} for n in targets]})
            if method == "DELETE" and alias:
                return self._alias_actions({"actions": [{"remove": {"index": n, "alias": alias}} for n in targets]})
        if api == "_msearch" and method in ("GET", "POST"):
            return self._msearch(name, body, params)
        if api == "_analyze" and method in ("GET", "POST"):
            return 200, self._analyze(self._need(name), body or {})
        if api == "_settings" and ("," in name or "*" in name or name == "_all"):
            found = self._resolve(name, params, closed_ok=True)
            answers = [self._route(method, [ix.name, *parts[1:]], params, copy.deepcopy(body), trailing) for ix, _ in found]
            return (200, {k: v for _, a in answers for k, v in a.items()}) if method == "GET" else (200, {"acknowledged": True})
        if api == "_settings":
            ix = self._need(name)
            if method == "GET":
                def spread(prefix, value, into):
                    if isinstance(value, dict):
                        for k, v in value.items():
                            spread(f"{prefix}.{k}" if prefix else k, v, into)
                    else:
                        into[prefix] = value
                    return into
                flat = spread("", self._settings(ix), {})
                defaults = dict(self.DEFAULTS[self.major >= (3, 0)]) if params.get("include_defaults") == "true" else {}
                if len(parts) > 2:
                    wanted = [w.replace("index.", "", 1) for w in parts[2].split(",")]
                    flat = {k: v for k, v in flat.items() if any(fnmatch.fnmatchcase(k, w) for w in wanted)}
                    defaults = {k: v for k, v in defaults.items() if any(fnmatch.fnmatchcase(k, w) for w in wanted)}
                defaults = {k: v for k, v in defaults.items() if k not in flat}

                def shown(items):
                    if params.get("flat_settings") == "true":
                        return {"index." + k: v for k, v in sorted(items.items())}
                    return {"index": self._nest(items)} if items else {}
                out = {"settings": shown(flat)}
                if params.get("include_defaults") == "true":
                    out["defaults"] = shown(defaults)
                return 200, {ix.name: out}
            if method == "PUT":
                given = (body or {}).get("index", (body or {}).get("settings", body or {}))
                given = {k.replace("index.", "", 1): v for k, v in (given.get("index", given) if isinstance(given, dict) else {}).items()}
                known = ("number_of_replicas", "refresh_interval", "max_result_window", "max_inner_result_window",
                         "mapping.", "blocks.", "analysis.", "query.", "routing.", "max_", "highlight.", "search.",
                         "default_pipeline", "final_pipeline", "number_of_shards", "codec", "derived_source.",
                         "version.", "uuid", "creation_date", "provided_name", "hidden", "auto_expand_replicas",
                         "translog.", "merge.", "sort.", "store.", "unassigned.", "priority", "knn", "plugins.",
                         "replication.", "requests.", "gc_deletes", "shard.", "write.", "similarity.", "verified_before_close")
                unknown = [k for k in given if not k.startswith(known)]
                if unknown:
                    raise Failure(400, "settings_exception" if self.major >= (3, 0) else "illegal_argument_exception",
                                  f"unknown setting [index.{unknown[0]}] please check that any required plugins are "
                                  "installed, or check the breaking changes documentation for removed settings")
                private = [k for k in given if k in ("version.created", "uuid", "creation_date", "provided_name")]
                if private:
                    raise Failure(400, "settings_exception" if self.major >= (3, 0) else "illegal_argument_exception",
                                  f"can not update private setting [index.{private[0]}]; this setting is managed by OpenSearch")
                if "derived_source.enabled" in given and self.major < (3, 0):
                    hint = "did you mean [index.remote_store.enabled]?" if self.major < (2, 19) else \
                        "did you mean any of [index.knn.derived_source.enabled, index.remote_store.enabled]?"
                    raise bad(f"unknown setting [index.derived_source.enabled] {hint}")
                if given.get("max_result_window") is not None and not str(given["max_result_window"]).lstrip("-").isdigit():
                    raise bad(f"Failed to parse value [{given['max_result_window']}] for setting [index.max_result_window]")
                if given.get("max_result_window") is not None and int(given["max_result_window"]) < 1:
                    raise bad(f"Failed to parse value [{given['max_result_window']}] for setting "
                              "[index.max_result_window] must be >= 1")
                if given.get("query.max_nested_depth") is not None and int(given["query.max_nested_depth"]) < 1:
                    raise bad(f"Failed to parse value [{given['query.max_nested_depth']}] for setting "
                              "[index.query.max_nested_depth] must be >= 1")
                if "number_of_shards" in given and ix.closed:   # closed: final; open: non dynamic, below (recorded)
                    raise Failure(400, "settings_exception" if self.major >= (3, 0) else "illegal_argument_exception",
                                  f"final {ix.name} setting [index.number_of_shards], not updateable")
                check_index_settings(given)
                fixed = [k for k in given if k in ("number_of_shards", "codec", "routing_partition_size",
                                                   "derived_source.enabled")]
                if fixed and not ix.closed:
                    raise bad(f"Can't update non dynamic settings [[{', '.join('index.' + k for k in fixed)}]] for open indices "
                              f"[[{ix.name}/{ix.uuid}]]")
                for k, v in given.items():
                    if k == "number_of_replicas":
                        ix.replicas = 1 if v is None else int(v)
                        continue
                    if v is None:
                        ix.settings.pop(k, None)
                    else:
                        ix.settings[k] = str(v).lower() if isinstance(v, bool) else str(v)
                return 200, {"acknowledged": True}
        if api in ("_close", "_open") and method == "POST":
            ix = self._need(name)
            if api == "_close" and ix.closed:                # already closed: nothing to acknowledge for it
                return 200, {"acknowledged": True, "shards_acknowledged": False, "indices": {}}
            if api == "_close":
                ix.settings["verified_before_close"] = "true"
            else:
                ix.settings.pop("verified_before_close", None)
            ix.closed = api == "_close"
            return 200, ({"acknowledged": True, "shards_acknowledged": True, "indices": {ix.name: {"closed": True}}}
                         if ix.closed else {"acknowledged": True, "shards_acknowledged": True})
        if api == "_stats":
            found = [ix for ix, _ in self._resolve(name, params)]
            one = lambda n: {"docs": {"count": n, "deleted": 0}}       # noqa: E731
            total = sum(len(ix.docs) for ix in found)
            return 200, {"_shards": {"total": 2 * len(found), "successful": len(found), "failed": 0},
                         "_all": {"primaries": one(total), "total": one(total)},
                         "indices": {ix.name: {"uuid": ix.uuid, "primaries": one(len(ix.docs)), "total": one(len(ix.docs))} for ix in found}}
        if api in ("_doc", "_create", "_update"):
            self._validate_doc(api, method, parts[2] if len(parts) > 2 else None, params, body)
        if api in ("_doc", "_create", "_update", "_bulk") and name not in self.indexes and name in self.aliases \
                and method in ("PUT", "POST", "DELETE"):
            name = self._write_index(name)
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
            if (getattr(self._need(name), "source_spec", None) or {}).get("enabled") is False:
                raise Failure(404, "resource_not_found_exception", f"Source not found [{name}]/[{parts[2]}]")
            return 200, got.get("_source", {})
        if api == "_update" and len(parts) == 3 and method == "POST":
            upsert = isinstance(body, dict) and ("upsert" in body or body.get("doc_as_upsert"))
            return self._update(self._auto(name) if upsert else self._need(name), parts[2], body or {}, params)
        if api == "_mapping" and len(parts) == 2 and method in ("PUT", "POST") and name in self.aliases \
                and name not in self.indexes:
            self._check_types((body or {}).get("properties") or {}, self.major)
            for member in sorted(self.aliases[name]):
                self._merge_mapping(self.indexes[member], copy.deepcopy((body or {}).get("properties") or {}))
            return 200, {"acknowledged": True}
        if api == "_mapping" and len(parts) == 2:
            ix = self._need(name)
            if method == "GET":
                return 200, {name: {"mappings": ix.mapping()}}
            if method in ("PUT", "POST"):
                self._check_types((body or {}).get("properties") or {}, self.major)
                self._check_version_mapping((body or {}).get("properties") or {})
                self._check_head(body or {})
                self._merge_mapping(ix, (body or {}).get("properties") or {})
                for key in ("_meta", "date_detection", "numeric_detection", "dynamic_templates"):
                    if key in (body or {}):
                        ix.head[key] = copy.deepcopy(body[key])
                if "dynamic" in (body or {}):
                    ix.dynamic, ix.dynamic_given = body["dynamic"], True
                return 200, {"acknowledged": True}
        if api == "_bulk":
            return self._bulk(name, params, body)
        if api == "_mget":
            return self._mget(name, body or {}, params)
        if api == "_refresh":
            ix = self._usable(self._need(name)) or self._need(name)
            shards = getattr(ix, "shards", 1)
            return 200, {"_shards": {"total": shards * (1 + getattr(ix, "replicas", 1)), "successful": shards, "failed": 0}}
        if api == "_search" and parts[2:3] == ["point_in_time"] and method == "POST":
            return 200, self._pit_open(name, params)
        if api == "_search" and len(parts) == 2 and method in ("GET", "POST"):
            if (body or {}).get("pit") is not None and "id" not in (body["pit"] or {}):
                raise bad("point int time id is not provided")
            if (body or {}).get("pit") is not None:
                raise Failure(400, "action_request_validation_exception", "Validation Failed: 1: [indices] cannot be used "
                                                                          "with point in time;")
            if params.get("scroll") is not None:
                return 200, self._scroll_start(name, body or {}, params)
            return 200, self._run_search(name, body or {}, params)
        if api == "_count" and method in ("GET", "POST"):
            return self._count(name, body or {}, params)
        if api in ("_delete_by_query", "_update_by_query") and params.get("conflicts", "abort") not in ("abort", "proceed"):
            raise bad(f'conflicts may only be "proceed" or "abort" but was [{params["conflicts"]}]')
        if api == "_delete_by_query" and method == "POST":
            if "query" not in (body or {}):
                raise Failure(400, "action_request_validation_exception", "Validation Failed: 1: query is missing;")
            total = 0
            for ix, flt in self._resolve(name, params):
                self._usable(ix, write=True)
                query = body["query"] if flt is None else {"bool": {"must": [body["query"]], "filter": [flt]}}
                hit = self._limited(ix, query, body, params)
                for doc_id, _ in hit:
                    self._delete(ix, doc_id, {})
                total += len(hit)
            return 200, self._by_query(total, deleted=total)
        if api == "_update_by_query" and method == "POST":
            script = (body or {}).get("script")
            if script is not None:
                self._script_parts(script)                    # another script language is refused before anything changes
            targets = self._resolve(name, params)
            updated = deleted = noops = total = 0
            for ix, flt in targets:
                self._usable(ix, write=True)
                query = (body or {}).get("query")
                if flt is not None:
                    query = {"bool": {"must": [query or {"match_all": {}}], "filter": [flt]}}
                hit = self._limited(ix, query, body or {}, params)
                total += len(hit)
                for doc_id, _ in hit:
                    source, op = ix.docs[doc_id]["source"], "index"
                    if script is not None:
                        try:
                            source, op = self._run_script(script, source)
                        except ScriptError as e:
                            raise Failure(400, "script_exception", e.kind) from None
                    if op == "delete":
                        self._delete(ix, doc_id, {})
                        deleted += 1
                    elif op in ("none", "noop"):
                        noops += 1
                    else:
                        self._store(ix, doc_id, source)
                        updated += 1
            out = self._by_query(total, deleted=deleted, updated=updated)
            out["noops"] = noops
            return 200, out
        if api in METHODS and method not in METHODS[api].split(", "):
            raise self._method(method, parts, METHODS[api])
        raise NotSimulated(f"{method} /{'/'.join(parts)} is not simulated")

    def _method(self, method, parts, allowed, trailing=False) -> Failure:
        key = " ".join(sorted(m.strip() for m in allowed.split(",")))
        allowed = ALLOWED[self.version].get(key, allowed)
        f = Failure(405, "", "")
        uri = "/" + "/".join(parts) + ("/" if trailing else "")
        f.body = lambda index=None: {"error": f"Incorrect HTTP method for uri [{uri}] and method [{method}], allowed: "
                                              f"[{allowed}]", "status": 405}
        return f

    def _limited(self, ix, query, body: dict, params: dict) -> list:
        """The documents a by-query call works on: in the order of its sort, at most max_docs of them."""
        hit = self._matching(ix, query)
        if body.get("sort"):
            self._search(ix, {"query": query or {"match_all": {}}, "sort": body["sort"], "size": 10000,
                              "_source": False}, {})
            order = list(self._last_page)
            rank = {k: n for n, k in enumerate(order)}
            hit = sorted(hit, key=lambda h: rank.get(h[0], len(rank)))
        limit = params.get("max_docs", body.get("max_docs"))
        return hit[:int(limit)] if limit is not None else hit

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
        if name in self.aliases:
            raise Failure(400, "invalid_index_name_exception", f"Invalid index name [{name}], already exists as alias",
                          index=name, index_uuid="_na_")
        template = self._template_for(name)
        mappings = copy.deepcopy(template.get("mappings") or {})
        given = body.get("mappings") or {}
        known = {"properties", "dynamic", "_source", "_routing", "_meta", "dynamic_templates", "date_detection",
                 "numeric_detection", "dynamic_date_formats", "enabled", "_field_names", "_all", "derived"}
        if len(given) == 1 and next(iter(given)) not in known and isinstance(next(iter(given.values())), dict):
            raise bad("The mapping definition cannot be nested under a type")
        def deep(into: dict, add: dict):                 # an object field from the template keeps its other properties
            for f, spec in add.items():
                if isinstance(spec, dict) and isinstance(into.get(f), dict) and "properties" in spec and "properties" in into[f]:
                    deep(into[f]["properties"], spec["properties"])
                else:
                    into[f] = spec
        deep(mappings.setdefault("properties", {}), copy.deepcopy(given.get("properties") or {}))
        for key, value in given.items():
            if key != "properties":
                mappings[key] = value
        self._check_types(mappings.get("properties") or {}, self.major)
        self._check_version_mapping(mappings.get("properties") or {})
        for source in (body.get("settings") or {},):
            flat = source.get("index", source) if isinstance(source, dict) else {}
            private = [k for k in (flat if isinstance(flat, dict) else {}) if k.replace("index.", "", 1) in
                       ("version.created", "uuid", "creation_date", "provided_name")]
            if private:
                raise Failure(400, "validation_exception", "Validation Failed: " + "".join(
                    f"{n}: private index setting [index.{k.replace('index.', '', 1)}] can not be set explicitly;"
                    for n, k in enumerate(private, 1)))
        for source in (template.get("settings") or {}, body.get("settings") or {}):
            self._check_version_settings(source)
        defs = {}
        for source in (template.get("settings") or {}, body.get("settings") or {}):
            flat = source.get("index", source) if isinstance(source, dict) else {}
            for section, items in (flat.get("analysis") or source.get("analysis") or {}).items():
                defs.setdefault(section, {}).update(copy.deepcopy(items))
        analysis.check_settings(defs)
        analysis.check_mapping(mappings.get("properties") or {}, defs)
        ix = Index(name, mappings)
        ix.major = self.major
        self._check_head(mappings)
        ix.source_spec = mappings.get("_source") if isinstance(mappings.get("_source"), dict) else None
        ix.analysis = defs
        check_index_settings({**flatten_settings(template.get("settings")), **flatten_settings(body.get("settings"))})
        self.indexes[name] = ix
        for source in (template.get("settings") or {}, body.get("settings") or {}):
            flat = {k: v for k, v in flatten_settings(source).items() if k != "analysis" and not k.startswith("analysis.")}
            if isinstance(flat, dict) and flat.get("number_of_shards", flat.get("index.number_of_shards")) is not None:
                ix.shards = int(flat.get("number_of_shards", flat.get("index.number_of_shards")))   # shown; one is searched
            if isinstance(flat, dict) and flat.get("number_of_replicas", flat.get("index.number_of_replicas")) is not None:
                ix.replicas = int(flat.get("number_of_replicas", flat.get("index.number_of_replicas")))
            ix.settings.update({k.replace("index.", "", 1): str(v).lower() if isinstance(v, bool) else str(v) for k, v in flat.items()
                                if k.replace("index.", "", 1) not in ("number_of_shards", "number_of_replicas", "analysis")})
        for alias, opt in {**(template.get("aliases") or {}), **(body.get("aliases") or {})}.items():
            self.aliases.setdefault(alias, {})[name] = {"filter": (opt or {}).get("filter"),
                                                        "is_write_index": (opt or {}).get("is_write_index")}
        return 200, {"acknowledged": True, "shards_acknowledged": True, "index": name}

    @staticmethod
    def _check_head(mappings: dict):
        for key in ("dynamic_date_formats", "_field_names", "derived", "enabled"):
            if key in mappings:
                raise NotSimulated(f"mapping option [{key}] is not simulated")
        for item in mappings.get("dynamic_templates") or []:
            for rule in item.values():
                extra = set(rule) - {"match", "unmatch", "path_match", "path_unmatch", "match_mapping_type", "match_pattern", "mapping"}
                if extra:
                    raise NotSimulated(f"dynamic template option [{sorted(extra)[0]}] is not simulated")

    def _check_version_settings(self, settings):
        flat = settings.get("index", settings) if isinstance(settings, dict) else {}
        for key in flat if isinstance(flat, dict) else {}:
            if key.replace("index.", "", 1) == "derived_source.enabled" and self.major < (3, 0):
                hint = "did you mean [index.remote_store.enabled]?" if self.major < (2, 19) else \
                    "did you mean any of [index.knn.derived_source.enabled, index.remote_store.enabled]?"
                raise bad(f"unknown setting [index.derived_source.enabled] {hint}")

    def _check_version_mapping(self, props: dict):
        """skip_list (3.2+, numbers and dates only): before, an unknown parameter."""
        for name in sorted(props):
            spec = props[name]
            kind = spec.get("type", "object" if "properties" in spec else None)
            if "skip_list" in spec and (self.major < (3, 2) or kind not in INTS and kind not in FLOATS and kind != "date"):
                raise mapping_failure(f"unknown parameter [skip_list] on mapper [{name}] of type [{kind}]")
            self._check_version_mapping(spec.get("properties") or {})

    @staticmethod
    def _check_types(props: dict, major: tuple = (3, 10)):
        for name, spec in props.items():
            kind = spec.get("type", "object" if "properties" in spec else None)
            if kind in ALIKE:                                 # kept as the type it behaves like; shown as asked
                spec["_as"], spec["type"] = kind, ALIKE[kind]
                if kind == "wildcard" and "doc_values" not in spec:
                    spec["doc_values"] = major >= (3, 4)  # wildcard's default doc_values: true from 3.4
                kind = spec["type"]
            if kind not in TYPES:
                if kind in ("geo_point", "geo_shape", "binary", "completion", "integer_range", "alias",
                            "join", "knn_vector", "flat_object", "unsigned_long", "date_nanos", "token_count",
                            "search_as_you_type", "wildcard", "constant_keyword", "match_only_text", "percolator",
                            "rank_feature", "rank_features", "date_range", "long_range", "float_range", "double_range",
                            "ip_range", "version", "semantic", "star_tree", "derived"):
                    raise NotSimulated(f"field type [{kind}] is not simulated")
                raise Failure(400, "mapper_parsing_exception", f"No handler for type [{kind}] declared on field [{name}]")
            unknown = [k for k in spec if k not in PARAMETERS]
            if unknown and kind not in ("object", "nested"):
                raise NotSimulated(f"mapping parameter [{unknown[0]}] is not simulated")
            if str(spec.get("fielddata", False)).lower() == "true" or spec.get("similarity", "BM25") != "BM25":
                raise NotSimulated("fielddata and other similarities than BM25 are not simulated")
            if spec.get("boost") in (1, 1.0):
                spec.pop("boost")                         # the default is not shown
            elif "boost" in spec:
                raise NotSimulated("mapping parameter [boost] is not simulated")
            if kind == "date" and spec.get("format"):
                fv.check_format(spec["format"])
            if "coerce" in spec and kind not in INTS and kind not in FLOATS:
                raise mapping_failure(f"unknown parameter [coerce] on mapper [{name}] of type [{kind}]")
            Engine._check_types(spec.get("properties") or {}, major)
            Engine._check_types(spec.get("fields") or {}, major)

    @staticmethod
    def _merge_mapping(ix: Index, new: dict, props: Optional[dict] = None, prefix: str = "", lenient: bool = False):
        """Add to a mapping. Nothing changes when any part is refused; lenient is for the merged view of several indexes."""
        top = props is None
        work = copy.deepcopy(ix.properties) if top else props

        def shown(v):
            return "null" if v is None else str(v).lower() if isinstance(v, bool) else str(v)

        for key, spec in spread(new).items():
            old = work.get(key)
            if old is None:
                work[key] = copy.deepcopy(spec)
                Index._normalise({key: work[key]})
                continue
            was, now = old.get("type", "object"), spec.get("type", "object")
            if lenient:
                if "properties" in spec and "properties" in old:
                    Engine._merge_mapping(ix, spec["properties"], old["properties"], prefix + key + ".", True)
                continue
            if {was, now} == {"object", "nested"}:
                raise bad("cannot change object mapping from non-nested to nested" if now == "nested" else
                          "cannot change object mapping from nested to non-nested")
            if was != now:
                raise bad(f"mapper [{prefix}{key}] cannot be changed from type [{was}] to [{now}]")
            if was in ("object", "nested"):
                if "enabled" in spec and spec["enabled"] != old.get("enabled", True):
                    raise Failure(500, "mapper_exception", "the [enabled] parameter can't be updated for the object mapping "
                                  f"[{prefix}{key}]")
                if spec.get("properties"):
                    Engine._merge_mapping(ix, spec["properties"], old.setdefault("properties", {}), prefix + key + ".")
                if "dynamic" in spec:
                    old["dynamic"] = str(spec["dynamic"]).lower()
                continue
            for param, default in (("index", True), ("doc_values", True), ("null_value", None), ("normalizer", None),
                                   ("analyzer", "default" if was == "text" else None), ("format", None)):
                if param in spec and spec[param] != old.get(param, default) and not (
                        param == "analyzer" and spec[param] == old.get(param, "standard")):
                    raise bad(f"Mapper for [{prefix}{key}] conflicts with existing mapper:\n\tCannot update parameter "
                              f"[{param}] from [{shown(old.get(param, default))}] to [{shown(spec[param])}]")
            for param in ("ignore_above", "copy_to", "coerce", "ignore_malformed", "search_analyzer"):
                if param in spec:
                    old[param] = copy.deepcopy(spec[param])
            if spec.get("fields"):
                for name, sub in spec["fields"].items():
                    old.setdefault("fields", {}).setdefault(name, copy.deepcopy(sub))
            Index._normalise({key: old})
        if top:
            ix.properties = work

    # ------------------------------------------------------------------------------------------- documents
    def _auto(self, name: str) -> Index:
        if name not in self.indexes:
            self._create_index(name, {})
        return self.indexes[name]

    def _check_depth(self, ix: Index, source):
        def nesting(v) -> int:                      # without recursion: a document may be nested 1000+ deep
            deepest, todo = 0, [(v, 1)]
            while todo:
                x, d = todo.pop()
                if isinstance(x, (dict, list)):
                    deepest = max(deepest, d)
                    todo.extend((y, d + 1) for y in (x.values() if isinstance(x, dict) else x))
            return deepest
        if self.major >= (2, 19) and nesting(source) > 1000:
            raise Failure(400, "mapper_parsing_exception", "failed to parse", cause={
                "type": "stream_constraints_exception", "reason": f"Document nesting depth ({nesting(source)}) exceeds "
                "the maximum allowed (1000, from `StreamReadConstraints.getMaxNestingDepth()`)"})
        limit = int(ix.settings.get("mapping.depth.limit", 20))

        def keys(v, props) -> int:
            if not isinstance(v, dict):
                return 0
            deepest = 0
            for k, x in v.items():
                spec = (props or {}).get(k) or {}
                if spec.get("enabled") is False:
                    continue
                inner = [y for y in (x if isinstance(x, list) else [x]) if isinstance(y, dict)]
                deepest = max([deepest, 1] + [1 + keys(y, spec.get("properties")) for y in inner])
            return deepest
        if keys(source, ix.properties) > limit:
            why = (f"The depth of the field has exceeded the allowed limit of [{limit}]. This limit can be set by changing "
                   "the [index.mapping.depth.limit] index level setting.")
            raise Failure(400, "mapper_parsing_exception", "failed to parse", cause={"type": "parse_exception", "reason": why})

    def _store(self, ix: Index, doc_id: str, source: dict) -> dict:
        self._check_depth(ix, source)
        fields = ix.analyze(doc_id, source)
        kept = getattr(ix, "source_spec", None) or {}
        if kept.get("includes") or kept.get("excludes"):
            source = self._source(source, {k: v for k, v in kept.items() if k in ("includes", "excludes")}) or {}
        old = ix.docs.get(doc_id)
        ix.seq += 1
        version = ix.versions.get(doc_id, 0) + 1
        ix.versions[doc_id] = version
        ix.order += 1
        ix.docs.pop(doc_id, None)
        ix.docs[doc_id] = {"source": source, "version": version, "seq": ix.seq, "order": ix.order, "fields": fields,
                           "nested": getattr(ix, "last_nested", {}), "ignored": getattr(ix, "last_ignored", [])}
        return {"_index": ix.name, "_id": doc_id, "_version": version, "result": "updated" if old else "created",
                "_shards": {**WRITE_SHARDS, "total": 1 + getattr(ix, "replicas", 1)}, "_seq_no": ix.seq, "_primary_term": 1}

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
        ix = self._usable(self._auto(name), write=True)
        self._need_routing(ix, doc_id, params)
        if doc_id is None:
            doc_id = base64.urlsafe_b64encode(os.urandom(15)).decode()
        limit = ix.settings.get("mapping.total_fields.limit")
        kept = copy.deepcopy(ix.properties) if limit is not None else None
        self._check_depth(ix, body)
        ix.analyze(doc_id, body)                              # a body that cannot be indexed is refused first
        if limit is not None and self._field_count(ix.properties) > int(limit):
            ix.properties = kept
            raise bad(f"Limit of total fields [{limit}] has been exceeded")
        current = ix.docs.get(doc_id)
        if create and current is not None:
            raise Failure(409, "version_conflict_engine_exception", f"[{doc_id}]: version conflict, document already "
                          f"exists (current version [{ix.docs[doc_id]['version']}])", index=name, shard="0", index_uuid=ix.uuid)
        if params.get("if_seq_no") is not None:
            have = current["seq"] if current else -2
            if have != int(params["if_seq_no"]) or int(params.get("if_primary_term", 1)) != 1:
                raise Failure(409, "version_conflict_engine_exception", f"[{doc_id}]: version conflict, required seqNo "
                              f"[{params['if_seq_no']}], primary term [{params.get('if_primary_term', 1)}]. " + (
                                  f"current document has seqNo [{have}] and primary term [1]" if current else
                                  "but no document was found"), index=name, shard="0", index_uuid=ix.uuid)
        forced = None
        if params.get("version") is not None and params.get("version_type", "internal").startswith("external"):
            forced, have = int(params["version"]), ix.versions.get(doc_id, 0)
            gte = params["version_type"] == "external_gte"
            if doc_id in ix.versions and (forced < have if gte else forced <= have):   # a deleted document keeps its version
                raise Failure(409, "version_conflict_engine_exception", f"[{doc_id}]: version conflict, current version "
                              f"[{have}] is higher " + ("than" if gte else "or equal to") + f" the one provided [{forced}]",
                              index=name, shard="0", index_uuid=ix.uuid)
        out = self._store(ix, doc_id, body)
        if params.get("routing"):
            ix.docs[doc_id]["routing"] = params["routing"]
        if forced is not None:
            ix.versions[doc_id] = ix.docs[doc_id]["version"] = out["_version"] = forced
        return (201 if out["result"] == "created" else 200), self._refreshed(out, params)

    @staticmethod
    def _need_routing(ix: Index, doc_id, params: dict):
        if str((ix.head.get("_routing") or {}).get("required", False)).lower() == "true" and not params.get("routing"):
            raise Failure(400, "routing_missing_exception", f"routing is required for [{ix.name}]/[{doc_id}]",
                          index=ix.name, index_uuid=ix.uuid)

    def _stored(self, ix: Index, doc: dict, names) -> dict:
        """The values of fields mapped with store: true."""
        out = {}
        for name in names:
            spec = ix.field(name) or {}
            if str(spec.get("store", False)).lower() == "true":
                found = self._raw(doc["source"], name)
                if found:
                    out[name] = found
        return out

    @staticmethod
    def _raw(source, path: str) -> list:
        """The values a document was sent with at a path."""
        if isinstance(source, list):
            return [v for x in source for v in Engine._raw(x, path)]
        if path == "":
            return [] if source is None or isinstance(source, dict) else [source]
        if not isinstance(source, dict):
            return []
        out = []
        for key, value in source.items():
            if key == path:
                out += Engine._raw(value, "")
            elif path.startswith(key + "."):
                out += Engine._raw(value, path[len(key) + 1:])
        return out

    @staticmethod
    def _field_count(props: dict) -> int:
        return sum(1 + Engine._field_count(spec.get("properties") or {}) + len(spec.get("fields") or {})
                   for spec in props.values())

    def _get(self, ix: Index, doc_id: str, params: dict) -> tuple:
        self._usable(ix)
        both = set(params.get("_source_includes", "").split(",")) & set(params.get("_source_excludes", "").split(",")) - {""}
        if both and self.major >= (3, 0):
            raise bad(f"The same entry [{sorted(both)[0]}] cannot be both included and excluded in _source.")
        self._need_routing(ix, doc_id, params)
        doc = ix.docs.get(doc_id)
        if doc is None:
            return 404, {"_index": ix.name, "_id": doc_id, "found": False}
        out = {"_index": ix.name, "_id": doc_id, "_version": doc["version"], "_seq_no": doc["seq"], "_primary_term": 1,
               "found": True}
        if doc.get("routing"):
            out["_routing"] = doc["routing"]
        if doc.get("ignored"):
            out["_ignored"] = doc["ignored"]
        source = self._source(doc["source"], self._source_spec(None, params))
        if params.get("stored_fields"):
            found = self._stored(ix, doc, params["stored_fields"].split(","))
            if found:
                out["fields"] = found
            if not any(k.startswith("_source") for k in params):
                source = None
        if source is not None:
            out["_source"] = source
        return 200, out

    def _delete(self, ix: Index, doc_id: str, params: dict) -> tuple:
        self._usable(ix, write=True)
        self._need_routing(ix, doc_id, params)
        current = ix.docs.get(doc_id)
        if params.get("if_seq_no") is not None:
            have = current["seq"] if current else -2
            if have != int(params["if_seq_no"]) or int(params.get("if_primary_term", 1)) != 1:
                raise Failure(409, "version_conflict_engine_exception", f"[{doc_id}]: version conflict, required seqNo "
                              f"[{params['if_seq_no']}], primary term [{params.get('if_primary_term', 1)}]. " + (
                                  f"current document has seqNo [{have}] and primary term [1]" if current else
                                  "but no document was found"), index=ix.name, shard="0", index_uuid=ix.uuid)
        forced = None
        if params.get("version") is not None and params.get("version_type", "internal").startswith("external"):
            forced, have = int(params["version"]), ix.versions.get(doc_id, 0)
            gte = params["version_type"] == "external_gte"
            if doc_id in ix.versions and (forced < have if gte else forced <= have):
                raise Failure(409, "version_conflict_engine_exception", f"[{doc_id}]: version conflict, current version "
                              f"[{have}] is higher " + ("than" if gte else "or equal to") + f" the one provided [{forced}]",
                              index=ix.name, shard="0", index_uuid=ix.uuid)
        found = ix.docs.pop(doc_id, None)
        ix.seq += 1
        version = forced if forced is not None else ix.versions.get(doc_id, 0) + 1
        ix.versions[doc_id] = version
        out = {"_index": ix.name, "_id": doc_id, "_version": version, "result": "deleted" if found else "not_found",
               "_shards": {**WRITE_SHARDS, "total": 1 + getattr(ix, "replicas", 1)}, "_seq_no": ix.seq, "_primary_term": 1}
        return (200 if found else 404), self._refreshed(out, params)

    def _update(self, ix: Index, doc_id: str, body: dict, params: dict) -> tuple:
        asked = params.get("_source", body.get("_source"))
        asked = any(k.startswith("_source") for k in params) or asked not in (None, "false", False)
        status, out = self._update_plain(ix, doc_id, body, params)
        doc = ix.docs.get(doc_id)
        if asked and doc is not None and out.get("result") != "deleted":
            spec = self._source_spec(body.get("_source"), params)
            source = self._source(doc["source"], spec)
            out["get"] = {"_seq_no": doc["seq"], "_primary_term": 1, "found": True, **({"_source": source} if source is not None else {})}
        return status, out

    def _update_plain(self, ix: Index, doc_id: str, body: dict, params: dict) -> tuple:
        self._usable(ix, write=True)
        self._need_routing(ix, doc_id, params)
        doc = ix.docs.get(doc_id)
        if params.get("if_seq_no") is not None and doc is not None and (
                doc["seq"] != int(params["if_seq_no"]) or int(params.get("if_primary_term", 1)) != 1):
            raise Failure(409, "version_conflict_engine_exception", f"[{doc_id}]: version conflict, required seqNo "
                          f"[{params['if_seq_no']}], primary term [{params.get('if_primary_term', 1)}]. current document "
                          f"has seqNo [{doc['seq']}] and primary term [1]", index=ix.name, shard="0", index_uuid=ix.uuid)
        if doc is not None and (getattr(ix, "source_spec", None) or {}).get("enabled") is False:
            raise Failure(400, "document_source_missing_exception", f"[{doc_id}]: document source missing",
                          index=ix.name, shard="0", index_uuid=ix.uuid)
        if "script" in body:
            created = doc is None
            if created and "upsert" not in body:
                raise Failure(404, "document_missing_exception", f"[{doc_id}]: document missing", index=ix.name, shard="0",
                              index_uuid=ix.uuid)
            if created and not body.get("scripted_upsert"):
                return 201, self._refreshed(self._store(ix, doc_id, body["upsert"]), params)
            try:
                source, op = self._run_script(body["script"], body["upsert"] if created else doc["source"])
            except ScriptError as e:
                raise Failure(400, "illegal_argument_exception", "failed to execute script",
                              cause={"type": "script_exception", "reason": e.kind}) from None
            if op in ("none", "noop") and created:
                return 200, {"_index": ix.name, "_id": doc_id, "_version": -1, "result": "noop",
                             "_shards": {"total": 0, "successful": 0, "failed": 0}, "get": {"found": False}}
            if op in ("none", "noop") and not created:
                return 200, {"_index": ix.name, "_id": doc_id, "_version": doc["version"], "result": "noop",
                             "_shards": {"total": 0, "successful": 0, "failed": 0}, "_seq_no": doc["seq"], "_primary_term": 1}
            if op == "delete" and not created:
                return self._delete(ix, doc_id, params)
            return (201 if created else 200), self._refreshed(self._store(ix, doc_id, source), params)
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
        if merged == doc["source"] and body.get("detect_noop", True) is not False:
            return 200, {"_index": ix.name, "_id": doc_id, "_version": doc["version"], "result": "noop",
                         "_shards": {"total": 0, "successful": 0, "failed": 0}, "_seq_no": doc["seq"], "_primary_term": 1}
        return 200, self._refreshed(self._store(ix, doc_id, merged), params)

    def _mget(self, name, body: dict, params: Optional[dict] = None) -> tuple:
        params = {k: v for k, v in (params or {}).items() if k in ("_source", "_source_includes", "_source_excludes")}
        rows = []
        specs = body.get("docs") or [{"_id": i} for i in body.get("ids") or []]
        for spec in specs:
            target = spec.get("_index") or name
            if target not in self.indexes:
                err = Failure(404, "index_not_found_exception", f"no such index [{target}]", **{
                    "index": target, "resource.id": target, "resource.type": "index_expression", "index_uuid": "_na_"})
                rows.append({"_index": target, "_id": str(spec["_id"]), "error": err.body()["error"]})
                continue
            try:
                got = self._get(self.indexes[target], str(spec["_id"]), params)[1]
                if got["found"] and spec.get("version") not in (None, got["_version"]):
                    raise Failure(409, "version_conflict_engine_exception", f"[{spec['_id']}]: version conflict, current version "
                                  f"[{got['_version']}] is different than the one provided [{spec['version']}]",
                                  **{"index": target, "shard": "0", "index_uuid": "_na_"})
            except Failure as f:
                rows.append({"_index": target, "_id": str(spec["_id"]), "error": f.body()["error"]})
                continue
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
        at = 0
        while at < len(lines):                                # the action lines are read before anything is done
            found = next(iter(lines[at]), None) if isinstance(lines[at], dict) else None
            if found not in ("index", "create", "update", "delete"):
                raise bad(f"Malformed action/metadata line [{at + 1}], expected one of [create, delete, index, update] "
                          f"but found [{found}]" if found else
                          f"Malformed action/metadata line [{at + 1}], expected FIELD_NAME but found [END_OBJECT]")
            at += 1 if found == "delete" else 2
        long_ids = [str(line[next(iter(line))].get("_id")) for line in lines
                    if isinstance(line, dict) and len(line) == 1 and next(iter(line)) in ("index", "create", "update", "delete")
                    and isinstance(line[next(iter(line))], dict) and line[next(iter(line))].get("_id") is not None
                    and len(str(line[next(iter(line))]["_id"]).encode()) > 512]
        if long_ids:
            raise Failure(400, "action_request_validation_exception", "Validation Failed: " + "".join(
                f"{n}: id [{d}] is too long, must be no longer than 512 bytes but was: {len(d.encode())};"
                for n, d in enumerate(long_ids, 1)))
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
                    own = {**params, **{k: str(meta[k]) for k in ("if_seq_no", "if_primary_term", "version", "routing",
                                                                         "version_type") if meta.get(k) is not None}}
                    status, out = self._index_doc(self._write_index(index), doc_id, source, own,
                                                  create=action == "create")
                elif action == "update":
                    source = lines[i]
                    i += 1
                    own = {**params, **({"routing": str(meta["routing"])} if meta.get("routing") is not None else {})}
                    status, out = self._update(self._need(index), doc_id, source, own)
                elif action == "delete":
                    own = {**params, **({"routing": str(meta["routing"])} if meta.get("routing") is not None else {})}
                    status, out = self._delete(self._need(index), doc_id, own)
                else:
                    raise bad(f"Malformed action/metadata line [{i}], expected one of [create, delete, index, update] "
                              f"but found [{action}]")
                if out.get("result") == "noop":              # in a bulk also an update that changes nothing names its shard
                    out = self._refreshed({**out, "_shards": {"total": 1 + getattr(self._need(index), "replicas", 1), "successful": 1,
                                                              "failed": 0}}, params)
                items.append({action: {**out, "status": status}})
            except Failure as f:
                errors = True
                err = f.body()["error"]
                err.pop("root_cause", None)
                items.append({action: {"_index": index, "_id": doc_id, "status": f.status, "error": err}})
        return 200, {"took": 1, "errors": errors, "items": items}

    # ------------------------------------------------------------------------------------------- queries
    def _measure(self, ix: Index, field: str) -> tuple:
        """(documents with the field, average field length, {document: its length}) over the live documents, as BM25 sees
        them: tokens that share a position count once in a document's length, and all of them in the average."""
        spec = ix.field(field) or {}
        plain = spec.get("_as") == "match_only_text"
        once = plain or spec.get("index_options") == "docs"
        normed = spec.get("type") == "text" and not plain and str(spec.get("norms", True)).lower() != "false"
        total, lengths = 0, {}
        for doc_id, d in ix.docs.items():
            found = d["fields"].get(field)
            if not found:
                continue
            words = [t for v in found for t in v if t != GAP] if isinstance(found[0], list) else found
            if not words:
                continue
            total += len(set(words)) if once else len(words)
            lengths[doc_id] = 1 if not normed else len(set(words)) if once else \
                sum(1 for v in found for place in analysis.slots(v) if place)
        return len(lengths), (total / len(lengths) if lengths else 0.0), lengths

    def _term_score(self, ix: Index, field: str, term, text: bool, boost: float = 1.0, df: Optional[int] = None) -> dict:
        """{doc id: BM25 score} for one term of a text field (a token, or a tuple of tokens at one position) or of a
        keyword / boolean field (whole value)."""
        any_of = term if isinstance(term, tuple) else (term,)
        hits, each = {}, dict.fromkeys(any_of, 0)
        for doc_id, d in ix.docs.items():
            found = d["fields"].get(field) or []
            freq = 0
            for one in any_of:
                n = sum(v.count(one) for v in found) if text else sum(1 for v in found if v == one and type(v) is type(one))
                each[one] += n > 0
                freq += n
            if freq:
                hits[doc_id] = freq
        if not hits:
            return {}
        spec = ix.field(field) or {}
        if spec.get("_as") == "match_only_text" and self.major >= (2, 19):
            return {doc_id: float32(boost) for doc_id in hits}
        once = spec.get("_as") == "match_only_text" or spec.get("index_options") == "docs"
        count, avg, lengths = self._measure(ix, field)
        n = max(each.values()) if df is None else df
        idf = math.log(1 + (count - n + 0.5) / (n + 0.5))
        out = {}
        for doc_id, freq in hits.items():
            freq = 1 if once else freq
            norm = K1 * (1 - B + B * norm_length(lengths[doc_id]) / avg) if avg else K1
            out[doc_id] = float32(boost * idf * self._kp * freq / (freq + norm))
        return out

    def _phrase_score(self, ix: Index, field: str, groups: list, freqs: dict, boost: float) -> dict:
        """BM25 of a phrase: the idf of every term adds up."""
        spec = ix.field(field) or {}
        if spec.get("_as") == "match_only_text":
            return {i: float32(boost) for i in freqs}
        count, avg, lengths = self._measure(ix, field)
        idf = 0.0
        for term in (t for g in groups for t in g):
            n = sum(1 for d in ix.docs.values() if any(term in v for v in d["fields"].get(field) or []))
            idf += math.log(1 + (count - n + 0.5) / (n + 0.5))
        return {i: float32(boost * idf * self._kp * f / (f + K1 * (1 - B + B * norm_length(lengths[i]) / avg)))
                for i, f in freqs.items()}

    def _fuzzy(self, ix: Index, field: str, term: str, options: dict, boost: float) -> dict:
        """The indexed terms near a term: each scores with the largest document frequency of them, less by its distance."""
        from .more import edit_distance, fuzziness
        limit = fuzziness(options.get("fuzziness"), term)
        swap = options.get("fuzzy_transpositions", options.get("transpositions", True)) is not False
        text = (ix.field(field) or {}).get("type") == "text"
        seen = {t for d in ix.docs.values() for v in d["fields"].get(field) or [] for t in (v if isinstance(v, list) else [v])
                if isinstance(t, str) and t != GAP}
        near = []
        for word in seen:
            far = edit_distance(term, word, limit, swap, int(options.get("prefix_length", 0)))
            if far <= limit:
                near.append((-(1.0 - far / min(len(term), len(word))) if far else -1.0, word))
        near = sorted(near)[:int(options.get("max_expansions", 50))]
        if not near:
            return {}
        df = max(sum(1 for d in ix.docs.values() if any(w in v if isinstance(v, list) else w == v
                                                       for v in d["fields"].get(field) or [])) for _, w in near)
        out: dict = {}
        for less, word in near:
            for i, score in self._term_score(ix, field, word, text, boost * -less, df).items():
                out[i] = float32(out.get(i, 0.0) + score)
        return {i: out[i] for i in ix.docs if i in out}

    @staticmethod
    def _normalized(ix: Index, name: str, spec: dict) -> dict:
        """The query with its value put through the normalizer of a keyword field, as the node does before it looks."""
        out = {}
        for field, value in spec.items():
            mapped = ix.field(field) if isinstance(field, str) else None
            norm = (mapped or {}).get("normalizer") if (mapped or {}).get("type") == "keyword" else None
            if norm and field != "boost":
                def fix(v):
                    return analysis.normalize(v, norm, ix.analysis) if isinstance(v, str) else v
                if isinstance(value, dict):
                    key = "value" if "value" in value else name
                    value = {**value, **({key: fix(value[key])} if key in value else {})}
                elif isinstance(value, list):
                    value = [fix(v) for v in value]
                else:
                    value = fix(value)
            out[field] = value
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
        """{doc id: score} for a query clause; a clause with _name is remembered for matched_queries."""
        if isinstance(q, dict) and len(q) == 1 and isinstance(next(iter(q.values())), dict):
            (name, spec), = q.items()
            label = spec.get("_name")
            if isinstance(label, str):
                plain = {name: {k: v for k, v in spec.items() if k != "_name"}}
            else:
                inner = next((k for k, v in spec.items() if isinstance(v, dict) and isinstance(v.get("_name"), str)), None) \
                    if name in FIELD_OPTIONS or name == "range" else None
                label = spec[inner]["_name"] if inner is not None else None
                plain = {name: {**spec, inner: {k: v for k, v in spec[inner].items() if k != "_name"}}} if inner is not None else q
            if label is not None:
                if hasattr(ix, "owner"):
                    raise NotSimulated("_name inside a nested query is not simulated")
                found = self._query_plain(ix, plain)
                self.__dict__.setdefault("_named", {})[label] = set(found)
                return found
        return self._query_plain(ix, q)

    @staticmethod
    def _check_options(name: str, spec):
        """An option this simulator does not know would change the answer unseen: refuse it."""
        if name in FIELD_OPTIONS and isinstance(spec, dict) and len(spec) == 1:
            value = next(iter(spec.values()))
            known, given = FIELD_OPTIONS[name], value if isinstance(value, dict) else {}
        elif name in QUERY_OPTIONS and isinstance(spec, dict):
            known, given = QUERY_OPTIONS[name], spec
        else:
            return
        extra = [k for k in given if k not in known]
        if extra:
            raise NotSimulated(f"option [{extra[0]}] of query [{name}] is not simulated")

    def _query_plain(self, ix: Index, q) -> dict:
        if q is None or q == {}:
            return {i: 1.0 for i in ix.docs}
        if not isinstance(q, dict) or len(q) != 1:
            raise parsing("[_na] query malformed, must start with start_object" if not isinstance(q, dict)
                          else f"[{next(iter(q))}] malformed query, expected [END_OBJECT] but found [FIELD_NAME]")
        (name, spec), = q.items()
        self._check_options(name, spec)
        if name in ("term", "terms", "prefix", "wildcard", "fuzzy", "regexp", "match", "match_phrase", "range",
                    "match_phrase_prefix", "match_bool_prefix") and isinstance(spec, dict):
            for field in spec:
                mapped = ix.field(field) if isinstance(field, str) and field != "boost" else None
                old = self.major < (2, 19) and mapped is not None and mapped.get("type") == "keyword" and \
                    name in ("term", "terms", "match", "match_phrase")     # 2.18: no doc-values fallback for these
                if mapped is not None and mapped.get("index") is False and mapped.get("doc_values") is False and \
                        mapped.get("type") == "date":
                    return {}                           # a date neither indexed nor in doc values: no hits (recorded)
                if mapped is not None and mapped.get("index") is False and (
                        mapped.get("doc_values") is False or mapped.get("type") == "text" or old):
                    why = f"Cannot search on field [{field}] since it is " + (
                        "not indexed." if mapped.get("type") == "text" or old else
                        "both not indexed, and does not have doc_values enabled.")
                    raise Failure(400, "query_shard_exception", "failed to create query: " + why, in_search=True,
                                  cause={"type": "illegal_argument_exception", "reason": why})
        if name in ("term", "terms", "prefix", "wildcard", "fuzzy", "regexp") and isinstance(spec, dict) and ix.analysis:
            spec = self._normalized(ix, name, spec)
        if name == "template" and self.major >= (2, 19) and isinstance(spec, dict):
            return self._query(ix, spec)
        if name == "match_all":
            return {i: float32(spec.get("boost", 1.0)) for i in ix.docs}
        if name == "match_none":
            return {}
        if name == "ids":
            wanted = {str(v) for v in spec.get("values") or []}
            return {i: float32(spec.get("boost", 1.0)) for i, d in ix.docs.items() if d.get("_id", i) in wanted}
        if name == "exists":
            field = spec["field"]
            mapped = ix.field(field)
            if mapped is not None and mapped.get("index") is False and (
                    mapped.get("doc_values") is False or mapped.get("type") == "text"):
                return {}
            return {i: float32(spec.get("boost", 1.0)) for i, d in ix.docs.items()
                    if any(k == field or k.startswith(field + ".") for k, v in d["fields"].items() if v)}
        if name == "term":
            field, value = self._one_field(name, spec)
            boost = 1.0
            if isinstance(value, dict):
                fold = value.get("case_insensitive")
                boost, value = value.get("boost", 1.0), value.get("value")
                if fold and (ix.field(field) or {}).get("type") in ("text", "keyword"):
                    return {i: float32(boost) for i, d in ix.docs.items() for v in d["fields"].get(field) or []
                            if any(str(t).lower() == str(value).lower() for t in (v if isinstance(v, list) else [v]))}
            return self._term(ix, field, value, boost)
        if name == "terms":
            fields = {k: v for k, v in spec.items() if k != "boost"}
            (field, values), = fields.items()
            if isinstance(values, dict):                  # terms lookup: the values of a field of another document
                allowed = ("index", "id", "path", "routing", "store") + (("query",) if self.major >= (3, 2) else ())
                for key in values:
                    if key not in allowed:
                        raise Failure(400, "x_content_parse_exception", f"[1:1] [terms_lookup] unknown field [{key}]")
                if "query" in values and "id" in values:
                    raise Failure(400, "x_content_parse_exception", "[1:1] [terms_lookup] failed to parse field [query]")
                other = self.indexes.get(str(values.get("index")))
                docs = []
                if other is not None and "query" in values:
                    hits = self._query(other, values["query"])
                    docs = [d for k, d in other.docs.items() if k in hits]
                elif other is not None:
                    docs = [d for k, d in other.docs.items() if d.get("_id", k) == str(values.get("id"))]
                found = []
                for doc in docs:
                    at = [doc["source"]]
                    for part in str(values.get("path", "")).split("."):
                        nxt = []
                        for x in at:
                            for y in (x if isinstance(x, list) else [x]):
                                if isinstance(y, dict) and part in y:
                                    nxt.append(y[part])
                        at = nxt
                    for x in at:
                        found += [y for y in (x if isinstance(x, list) else [x]) if y is not None]
                values = found
            out = {}
            for v in values:
                out.update({i: float32(spec.get("boost", 1.0)) for i in self._term(ix, field, v, 1.0)})
            return {i: out[i] for i in ix.docs if i in out}
        if name in ("match", "match_phrase"):
            field, value = self._one_field(name, spec)
            options = value if isinstance(value, dict) else {"query": value}
            return self._lenient(ix, field, options, phrase=name == "match_phrase")
        if name == "multi_match":
            best: dict = {}
            listed = []
            kind = spec.get("type", "best_fields")
            if kind not in ("best_fields", "most_fields", "phrase", "phrase_prefix", "bool_prefix"):
                raise NotSimulated(f"multi_match type [{kind}] is not simulated")
            given = spec.get("fields")
            given = [given] if isinstance(given, str) else given
            for field in given or self._default_fields(ix, {}):
                name_, _, b = field.partition("^")
                if "*" in name_:                               # a pattern stands for the fields it matches
                    listed += [(f, float(b) if b else 1.0) for f in ix.paths() if fnmatch.fnmatchcase(f, name_)
                               and (ix.field(f) or {}).get("type") == "text"]
                else:
                    listed.append((name_, float(b) if b else 1.0))
            tie = float(spec.get("tie_breaker", 1.0 if kind in ("most_fields", "bool_prefix") else 0.0))
            got: dict = {}
            options = {k: spec[k] for k in ("query", "operator", "minimum_should_match", "fuzziness", "prefix_length",
                                            "max_expansions", "fuzzy_transpositions", "analyzer", "lenient", "zero_terms_query",
                                            "slop") if k in spec}
            if not given:
                options["lenient"] = True
            for field, boost in listed:
                if kind in ("phrase_prefix", "bool_prefix"):
                    if (ix.field(field) or {}).get("type") != "text":
                        raise NotSimulated(f"multi_match type [{kind}] on a field that is not text is not simulated")
                    allowed = FIELD_OPTIONS["match_" + kind]
                    part = self._query(ix, {f"match_{kind}": {field: {k: v for k, v in options.items() if k in allowed}}})
                else:
                    part = self._lenient(ix, field, options, phrase=kind == "phrase")
                for i, s in part.items():
                    got.setdefault(i, []).append(float32(s * boost))
            for i, scores in got.items():                       # the best field, plus tie_breaker times the others
                best[i] = float32((max(scores) + tie * (sum(scores) - max(scores))) * spec.get("boost", 1.0)) \
                    if tie or spec.get("boost") is not None else max(scores)
            return best
        if name in ("prefix", "wildcard"):
            field, value = self._one_field(name, spec)
            boost = 1.0
            if isinstance(value, dict):
                boost, value = value.get("boost", 1.0), value.get("value", value.get(name))
            flags = re.S | (re.I if isinstance(spec.get(field), dict) and spec[field].get("case_insensitive") else 0)
            if name == "prefix":
                rx = re.compile(re.escape(str(value)) + ".*", flags)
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
                rx = re.compile("".join(parts), flags)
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
        more = self._query_more(ix, name, spec)
        if more is not None:
            return more
        raise Failure(400, "parsing_exception", f"unknown query [{name}]", line=1, col=1,
                      cause={"type": "named_object_not_found_exception", "reason": f"[1:1] unknown field [{name}]"})

    def _lenient(self, ix: Index, field: str, options: dict, phrase: bool) -> dict:
        """match and match_phrase; lenient: a value of the wrong type matches nothing."""
        try:
            return self._match(ix, field, options, phrase)
        except Failure:
            if str(options.get("lenient", False)).lower() == "true":
                return {}
            raise

    @classmethod
    def _has_nested(cls, props: dict) -> bool:
        return any(s.get("type") == "nested" or cls._has_nested(s.get("properties") or {}) for s in props.values())

    def _term(self, ix: Index, field: str, value, boost: float) -> dict:
        spec = ix.field(field)
        if spec is None:
            return {}
        kind = spec["type"]
        if kind == "text":
            return self._term_score(ix, field, str(value).lower() if isinstance(value, bool) else str(value), True, boost)
        if kind == "keyword" and spec.get("index") is False:  # found through its doc values: every match scores the same
            return {i: float32(boost) for i in self._term_score(ix, field, str(value), False, boost)}
        if kind == "keyword" and self.major >= (3, 0):       # 3.x: a term on a keyword scores its boost
            return {i: float32(boost) for i in self._term_score(
                ix, field, str(value).lower() if isinstance(value, bool) else str(value), False, boost)}
        if kind == "keyword":
            return self._term_score(ix, field, str(value).lower() if isinstance(value, bool) else str(value), False, boost)
        if kind == "boolean":
            return self._term_score(ix, field, value in (True, "true"), False, boost)
        if kind == "scaled_float" and not isinstance(value, bool):
            try:                                              # rounded to 1 / scaling_factor, as the values are
                scale = float(spec.get("scaling_factor", 1))
                value = math.floor(float(value) * scale + 0.5) / scale
            except (TypeError, ValueError):
                pass
        if kind == "ip" and "/" in str(value):
            try:
                low, high = fv.network(str(value))
            except ValueError:
                raise Failure(400, "query_shard_exception", f"failed to create query: '{value}' is not an IP string literal.",
                              in_search=True, cause={"type": "illegal_argument_exception",
                                                     "reason": f"'{value}' is not an IP string literal."}) from None
            return {i: float32(boost) for i, d in ix.docs.items()
                    if any(low <= v <= high for v in d["fields"].get(field) or [])}
        if kind == "date" and spec.get("format"):
            return {i: float32(boost) for i in self._range(ix, field, {"gte": value, "lte": value})}
        return {i: float32(boost) for i in self._range(ix, field, {"gte": value, "lte": value})}

    def _match(self, ix: Index, field: str, options: dict, phrase: bool) -> dict:
        spec = ix.field(field)
        if spec is None:
            return {}
        query = options.get("query")
        if spec["type"] != "text":
            if spec.get("normalizer") and isinstance(query, str):
                query = analysis.normalize(query, spec["normalizer"], ix.analysis)
            return self._term(ix, field, query, options.get("boost", 1.0))
        boost = float(options.get("boost", 1.0))
        words = ix.terms(spec, str(query), True, options.get("analyzer"))
        groups = analysis.slots(words)
        while groups and not groups[-1]:
            groups.pop()
        while groups and not groups[0]:
            groups.pop(0)
        if not phrase:
            groups = [g for g in groups if g]
        if not groups:
            if str(options.get("zero_terms_query", "none")).lower() == "all":
                return {i: float32(boost) for i in ix.docs}
            return {}
        if phrase and len(groups) == 1:
            return self._term_score(ix, field, groups[0], True, boost)
        if phrase:
            if spec.get("index_options") in ("docs", "freqs") or spec.get("_as") == "match_only_text" and any(len(g) > 1 for g in groups):
                raise NotSimulated("a phrase on a field without positions is not simulated")
            freqs = {}
            slop = int(options.get("slop", 0) or 0)
            for i, d in ix.docs.items():
                freq = 0
                for v in d["fields"].get(field) or []:
                    if slop:
                        if getattr(v, "at", None) or any(len(g) > 1 for g in groups):
                            raise NotSimulated("slop with several tokens at one position is not simulated")
                        freq += sloppy_freq(v, [g[0] if g else GAP for g in groups], slop)
                        continue
                    freq += self._phrase_count(v, groups)
                if freq:
                    freqs[i] = freq
            return self._phrase_score(ix, field, groups, freqs, boost) if freqs else {}
        if options.get("fuzziness") is not None:
            per = [self._fuzzy(ix, field, g[0], options, boost) for g in groups]
        else:
            per = [self._term_score(ix, field, g, True, boost) for g in groups]
        need = self._minimum(options.get("minimum_should_match"), len(per), 1)
        if str(options.get("operator", "or")).lower() == "and":
            if len(per) > 1 and self._minimum(options.get("minimum_should_match"), 0, 0) > 0:
                return {}                                     # every word is required, so none is left to count (recorded)
            need = len(per)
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
    def _phrase_count(value: list, groups: list, last=None) -> int:
        """How often the groups of terms follow each other in a value; last: a test for the term after them."""
        places = analysis.slots(value)
        size = len(groups) + (last is not None)
        return sum(1 for p in range(len(places) - size + 1)
                   if all(not g or any(t in places[p + n] for t in g) for n, g in enumerate(groups))
                   and (last is None or any(last(t) for t in places[p + size - 1])))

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
        fmt, zone = bounds.get("format", spec.get("format")), bounds.get("time_zone")
        if kind == "date" and fmt:
            fv.check_format(fmt)
        plain = fmt in (None, fv.DEFAULT_FORMAT) and not zone
        shape = fmt or fv.DEFAULT_FORMAT

        def cast(v, up=False):
            try:
                if kind == "date":
                    return date_math(v, up, fmt, zone)
                if kind == "ip":
                    return fv.IP(v)
                if kind in INTS or kind in FLOATS:
                    if isinstance(v, bool):
                        raise ValueError
                    if spec.get("_as") == "unsigned_long" and re.fullmatch(r"\d+", str(v)):
                        return int(v)
                    v = float(v)
                    if kind == "scaled_float":
                        scale = float(spec.get("scaling_factor", 1))
                        near = math.floor(v * scale + 0.5) / scale
                        return near if abs(near - v) * scale < 1e-6 or up is None else v
                    return float32(v) if kind == "float" else fv.half(v) if kind == "half_float" else v
                return str(v)
            except (ValueError, TypeError, OverflowError, struct.error):
                shown = str(v)
                if kind == "ip":
                    why = f"'{shown}' is not an IP string literal."
                    raise Failure(400, "query_shard_exception", f"failed to create query: {why}", in_search=True,
                                  cause={"type": "illegal_argument_exception", "reason": why}) from None
                if kind == "date":
                    raise Failure(400, "parse_exception", f"failed to parse date field [{shown}] with format "
                                  f"[{shape}]: [failed to parse date field "
                                  f"[{shown}] with format [{shape}]]", in_search=True) from None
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
            if span is not None and not plain:
                cast(value)
                if zone and any(one in fv.ISO for one in shape.split("||")):
                    at = span[1] if key in ("gt", "lte") else span[0]
                    return at - fv.shift(zone, at, True)
                span = None
            if span is None:
                return cast(value, key in ("gt", "lte"))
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
        if empty:
            need = 0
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
    def _sort_value(self, ix: Index, doc: dict, field: str, order: str, missing=None, mode=None):
        spec = ix.field(field)
        if spec is None:
            raise Failure(400, "query_shard_exception", f"No mapping found for [{field}] in order to sort on", in_search=True)
        kind = spec["type"]
        if kind == "text":
            raise bad(FIELDDATA.format(field), in_search=True)
        if spec.get("doc_values") is False:
            raise bad(f"Can't load fielddata on [{field}] because fielddata is unsupported on fields of type "
                      f"[{spec.get('_as', kind)}]. "
                      "Use doc values instead.", in_search=True)
        values = [v for v in doc["fields"].get(field) or []]
        if not values:
            last = missing in (None, "_last")
            high = (order == "asc") == last
            if missing not in (None, "_last", "_first"):
                return float(missing) if kind in FLOATS else missing
            if kind in ("keyword", "ip"):
                return None
            if kind == "boolean":
                return 2147483647 if high else -2147483648
            if kind in FLOATS:
                return "Infinity" if high else "-Infinity"
            top = 2 ** (63 if kind in ("long", "date") else 31)
            return top - 1 if high else -top
        if mode in ("avg", "sum", "median") and kind in ("keyword", "ip"):
            raise Failure(400, "query_shard_exception", "we only support AVG, MEDIAN and SUM on number based fields",
                          in_search=True, cause={"type": "illegal_argument_exception",
                                                 "reason": "we only support AVG, MEDIAN and SUM on number based fields"})
        if mode in ("avg", "sum", "median") and kind not in ("keyword", "boolean"):
            nums = sorted(float(x) for x in values)
            if mode == "sum":
                v = sum(nums)
            elif mode == "avg":
                v = sum(nums) / len(nums)
            else:
                mid = len(nums) // 2
                v = nums[mid] if len(nums) % 2 else (nums[mid - 1] + nums[mid]) / 2
            if kind not in FLOATS:      # a whole-number field gives a whole number, halves rounded up (recorded)
                v = int(math.floor(v + 0.5))
        elif mode in ("min", "max"):
            v = min(values) if mode == "min" else max(values)
        else:
            v = min(values) if order == "asc" else max(values)
        if kind == "boolean":
            return 1 if v else 0
        if kind in FLOATS:
            return float(v)
        return v

    @staticmethod
    def _key(value, order: str, missing=None):
        """A sort key that puts values in `order`; None (a missing keyword) goes last, or first when asked."""
        if value is None:
            return (-1, 0) if missing == "_first" else (1, 0)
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
                 "post_filter", "terminate_after", "highlight", "collapse", "docvalue_fields", "fields", "rescore",
                 "script_fields"}
        for key in body:
            if key not in known:
                if key in ("suggest", "knn", "slice", "ext",
                           "indices_boost", "profile", "runtime_mappings", "derived"):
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
        window = int(getattr(ix, "settings", {}).get("max_result_window", 10000))
        if start + size > window:
            raise bad(f"Result window is too large, from + size must be less than or equal to: [{window}] but was "
                      f"[{start + size}]. See the scroll api for a more efficient way to request large data sets. This "
                      "limit can be set by changing the [index.max_result_window] index level setting.", in_search=True)
        if body.get("explain") not in (None, False):
            raise NotSimulated("explain is not simulated")
        outer, self._inner = getattr(self, "_inner", None), {}     # a search inside a search (inner hits) keeps its own
        outer_named, self._named = getattr(self, "_named", None), {}
        try:
            matched = self._matching(ix, body.get("query"))
            if body.get("post_filter") is not None:
                self._query(ix, body["post_filter"])
        finally:
            inner_hits, self._inner = self._inner, outer if outer is not None else {}
            named, self._named = self._named, outer_named if outer_named is not None else {}
        reached = False
        if body.get("terminate_after"):
            reached = len(matched) > int(body["terminate_after"])
            every = len(matched)
            matched = matched[:int(body["terminate_after"])]
        if body.get("post_filter") is not None:
            keep = self._query(ix, body["post_filter"])
            listed = [(i, s) for i, s in matched if i in keep]
        else:
            listed = matched
        if body.get("min_score") is not None:            # aggregations also see only hits above min_score
            listed = [(i, s) for i, s in listed if s >= body["min_score"]]
            matched = [(i, s) for i, s in matched if s >= body["min_score"]]
        sort = body.get("sort")
        sort = [sort] if isinstance(sort, (str, dict)) else sort
        specs, unmapped, as_float, unmapped_kind, nested_sort = [], set(), set(), {}, {}
        for s in sort or []:
            if isinstance(s, str):
                specs.append((s, "desc" if s == "_score" else "asc", None, None))
            else:
                (field, opt), = s.items()
                opt = {"order": opt} if isinstance(opt, str) else opt
                if field == "_script":
                    script, params_ = self._script_parts(opt.get("script") or {})
                    if opt.get("type") != "number" or set(opt) - {"type", "script", "order"}:
                        raise NotSimulated("script sorts other than of type number are not simulated")
                    specs.append((("script", script, json.dumps(params_)), opt.get("order", "asc"), None, None))
                    continue
                if opt.get("mode") is not None and str(opt["mode"]).lower() not in ("min", "max", "sum", "avg", "median"):
                    raise Failure(400, "x_content_parse_exception", "[1:1] [field_sort] failed to parse field [mode]", cause={
                        "type": "illegal_argument_exception", "reason": f"Unknown SortMode [{opt['mode']}]"})
                extra = set(opt) - {"order", "missing", "mode", "nested", "unmapped_type"}
                if extra:
                    raise NotSimulated(f"sort option [{sorted(extra)[0]}] is not simulated")
                specs.append((field, opt.get("order", "desc" if field == "_score" else "asc"), opt.get("missing"),
                              opt.get("mode")))
                if isinstance(opt.get("nested"), dict) and opt["nested"].get("path"):
                    nested_sort[field] = opt["nested"]          # only the nested objects the filter keeps count
                if opt.get("unmapped_type") in FLOATS:
                    as_float.add(field)          # unmapped_type double: the field sorts as a double in every index
                if opt.get("unmapped_type") and ix.field(field) is None:
                    unmapped.add(field)
                    unmapped_kind[field] = opt["unmapped_type"]
        plain = not specs or (len(specs) == 1 and specs[0][:2] == ("_score", "desc"))
        rows = []
        for i, score in listed:
            doc = ix.docs[i]
            values = []
            for field, order, missing, mode in specs:
                if isinstance(field, tuple):
                    values.append(float(self._evaluate(ix, i, field[1], json.loads(field[2]), score)))
                elif field == "_score":
                    values.append(float32_text(score))
                elif field == "_doc":
                    values.append(list(ix.docs).index(i))
                elif field == "_id":
                    values.append(doc.get("_id", i))
                elif field in unmapped and unmapped_kind.get(field) in ("keyword", "text"):
                    values.append(None)                 # an unmapped keyword sorts as missing: null
                elif field in unmapped:
                    values.append(2 ** 63 - 1 if order == "asc" else -2 ** 63)
                else:
                    seen = doc
                    if field in nested_sort:
                        view, _ = self._nested_view(ix, nested_sort[field]["path"], [i])
                        keep = self._query(view, nested_sort[field]["filter"]) if nested_sort[field].get("filter") \
                            else view.docs
                        seen = {**doc, "fields": {field: [v for k, d in view.docs.items() if k in keep
                                                          for v in d["fields"].get(field) or []]}}
                    value = self._sort_value(ix, seen, field, order, missing, mode)
                    if field in as_float and isinstance(value, int) and abs(value) >= 2 ** 31 - 1:
                        value = "Infinity" if value > 0 else "-Infinity"
                    values.append(value)
            rows.append((i, score, values))
        if self.major >= (3, 0) and len(specs) == 1 and specs[0][2] is None and specs[0][0] not in ("_score", "_doc", "_id") \
                and body.get("query") == {"match_all": {}} \
                and not isinstance(specs[0][0], tuple) \
                and (ix.field(specs[0][0]) or {}).get("type") not in (None, "keyword", "boolean", "text", "ip"):
            first = specs[0][0]       # 3.x, match_all sorted on one numeric field: documents without a value are skipped
            rows = [r for r in rows if ix.docs[r[0]]["fields"].get(first)]
        if body.get("rescore") is not None and not plain:
            raise NotSimulated("rescore together with sort is not simulated")
        if plain:
            rows.sort(key=lambda r: -r[1])
            rows = self._rescore(ix, rows, body.get("rescore"))
        else:
            rows.sort(key=lambda r: tuple(self._key(v, o, m) for v, (_, o, m, _) in zip(r[2], specs)))
        if body.get("search_after") is not None and body.get("collapse"):
            why = "cannot use `collapse` in conjunction with `search_after`" if self.major < (3, 0) else (
                "collapse field and sort field must be the same when use `collapse` in conjunction with `search_after`"
                if [s[0] for s in specs] != [body["collapse"].get("field")] else None)
            if why:
                raise Failure(500, "search_exception", why, in_search=True)
        if body.get("search_after") is not None:
            if not specs:
                raise bad("Sort must contain at least one field.", in_search=True)
            if start:
                raise Failure(500, "illegal_argument_exception", "`from` parameter must be set to 0 when `search_after` "
                                                                 "is used.", in_search=True)
            if len(body["search_after"]) != len(specs):
                raise bad(f"search_after has {len(body['search_after'])} value(s) but sort has {len(specs)}.", in_search=True)
        if body.get("search_after") is not None and not plain:
            after = tuple(self._key(float(v) if isinstance(v, int) and isinstance(r, float) else
                                    fv.IP(v) if isinstance(r, fv.IP) and v is not None else v, o, m)
                          for v, (_, o, m, _), r in zip(body["search_after"], specs, rows[0][2] if rows else []))
            rows = [r for r in rows if tuple(self._key(v, o, m) for v, (_, o, m, _) in zip(r[2], specs)) > after]
        collapse = (body.get("collapse") or {}).get("field")
        if collapse:
            seen, kept = set(), []
            for n, r in enumerate(rows):                      # the first document of each value, in sort order
                found = ix.docs[r[0]]["fields"].get(collapse) or [None]
                if len(found) > 1:
                    why = {"type": "illegal_state_exception",
                           "reason": f"failed to collapse {list(ix.docs).index(r[0])}, the collapse field must be single valued"}
                    fail = Failure(500, why["type"], why["reason"])
                    fail.body = lambda index=None: {"error": {
                        "root_cause": [why], "type": "search_phase_execution_exception", "reason": "all shards failed",
                        "phase": "query", "grouped": True, "failed_shards": [{
                            "shard": 0, "index": ix.name, "node": "simulatedNode0000000000", "reason": why}],
                        "caused_by": why}, "status": 500}
                    raise fail
                if found[0] not in seen:
                    seen.add(found[0])
                    kept.append(r)
            rows = kept
        page = rows[start:start + size]
        self._last_page = [r[0] for r in page]
        for wanted_field in body.get("docvalue_fields") or []:
            wanted_field = wanted_field if isinstance(wanted_field, str) else wanted_field.get("field")
            mapped = ix.field(wanted_field) if "*" not in str(wanted_field) else None
            if mapped is not None and mapped.get("type") == "text":
                raise bad(FIELDDATA.format(wanted_field), in_search=True)
            if mapped is not None and mapped.get("doc_values") is False:
                raise bad(f"Can't load fielddata on [{wanted_field}] because fielddata is unsupported on fields of type "
                          f"[{mapped.get('_as', mapped['type'])}]. Use doc values instead.", in_search=True)
        scored = plain or body.get("track_scores") or any(f == "_score" for f, _, _, _ in specs)
        keep_max = plain or body.get("track_scores") or (
            self.major >= (3, 0) and specs and specs[0][:2] == ("_score", "desc"))
        hits = []
        for i, score, values in page:
            hit = {"_index": ix.docs[i].get("_index", ix.name), "_id": ix.docs[i].get("_id", i), "_score": score if scored else None}
            doc = ix.docs[i]
            if body.get("version"):
                hit = {"_index": hit["_index"], "_id": hit["_id"], "_version": doc["version"], "_score": hit["_score"]}
            if body.get("seq_no_primary_term"):
                items = list(hit.items())
                at = [k for k, _ in items].index("_score")
                hit = dict(items[:at] + [("_seq_no", doc["seq"]), ("_primary_term", 1)] + items[at:])
            if doc.get("routing"):
                hit["_routing"] = doc["routing"]
            if doc.get("ignored"):
                hit["_ignored"] = doc["ignored"]
            stored = body.get("stored_fields")
            bare = stored == "_none_"
            stored = [stored] if isinstance(stored, str) else stored
            without = not bare and stored is not None and "_source" not in stored and body.get("_source") is None
            source = None if bare or without or (getattr(ix, "source_spec", None) or {}).get("enabled") is False else \
                self._source(doc["source"], self._source_spec(body.get("_source"), params))
            if bare:
                hit.pop("_id", None)
            if source is not None:
                hit["_source"] = source
            asked = (body.get("docvalue_fields") or []) + (body.get("fields") or [])
            wanted = [f if isinstance(f, str) else f.get("field") for f in asked]
            by_fields = {f if isinstance(f, str) else f.get("field") for f in body.get("fields") or []}
            # a field also asked for under "fields" is shown as the fields API shows it (recorded)
            formats = {f: ix.field(f)["format"] for f in wanted if (ix.field(f) or {}).get("format")}
            formats.update({f["field"]: f["format"] for f in (body.get("fields") or []) if isinstance(f, dict) and f.get("format")})
            formats.update({f["field"]: f["format"] for f in body.get("docvalue_fields") or []
                            if isinstance(f, dict) and f.get("format") and f["field"] not in by_fields})
            from_values = {f if isinstance(f, str) else f.get("field") for f in body.get("docvalue_fields") or []} - by_fields
            if collapse:
                wanted.append(collapse)
            shown = {}
            for pattern in wanted:
                for field in ([f for f in ix.paths() if fnmatch.fnmatchcase(f, pattern)] if "*" in str(pattern) else [pattern]):
                    values_ = doc["fields"].get(field)
                    spec_ = ix.field(field) or {}
                    if values_ and spec_.get("type") != "text":
                        if pattern in from_values:            # doc values are kept sorted; equal keywords once
                            values_ = sorted(set(values_)) if spec_.get("type") == "keyword" else sorted(values_)
                        as_date = (lambda v: fv.show(v, formats.get(pattern)))
                        shown[field] = [as_date(v) if spec_.get("type") == "date" else v for v in values_]
                    elif values_ and pattern in by_fields:
                        parent = next((".".join(field.split(".")[:n]) for n in range(1, field.count(".") + 1)
                                       if "fields" in (ix.field_spec(".".join(field.split(".")[:n])) or {})), field)
                        raw = self._raw(doc["source"], parent)
                        if raw:
                            shown[field] = raw
            if stored and not bare:
                shown = {**self._stored(ix, doc, [f for f in stored if f != "_source"]), **shown}
            for name_, spec_ in (body.get("script_fields") or {}).items():
                script, params_ = self._script_parts(spec_.get("script") or {})
                got = self._evaluate(ix, i, script, params_, score)
                shown[name_] = got if isinstance(got, list) else [got]
            if body.get("script_fields") and body.get("_source") is None:
                hit.pop("_source", None)
            if shown:
                hit["fields"] = shown
            if body.get("highlight"):
                marked = self._highlight(ix, doc, body["highlight"], body.get("query"))
                if marked:
                    hit["highlight"] = marked
            matched_names = java_order([label for label, ids_ in named.items() if i in ids_])
            if matched_names:
                hit["matched_queries"] = matched_names
            if not plain:
                hit["sort"] = values
            if i in inner_hits:
                hit["inner_hits"] = inner_hits[i]
            hits.append(hit)
        inner = {}
        track = body.get("track_total_hits", True)
        if track is not False:
            capped = isinstance(track, int) and not isinstance(track, bool) and len(listed) > track
            inner["total"] = {"value": track if capped else len(listed), "relation": "gte" if capped else "eq"}
        inner["max_score"] = (max((r[1] for r in rows), default=None) if keep_max and size and rows else None)
        inner["hits"] = hits
        out = {"took": 1, "timed_out": False, "_shards": dict(SHARDS), "hits": inner}
        if body.get("terminate_after"):
            if size == 0 and "total" in inner and inner["total"]["relation"] == "eq":
                inner["total"]["value"] = every               # size 0: hits.total counts every match
            out = {"took": 1, "timed_out": False, "terminated_early": reached, "_shards": dict(SHARDS), "hits": inner}
        elif self.major >= (3, 0) and aggs and size == 0 and body.get("query") != {"match_none": {}} and \
                body.get("min_score") is None and \
                not ('"terms"' in json.dumps(body.get("query")) and '"path"' in json.dumps(body.get("query"))) and \
                body.get("post_filter") is None and \
                not (self._has_nested(ix.properties) and body.get("query") in (None, {"match_all": {}})):
            # 3.x: aggregations alone stop the hit collection, unless match_all is wrapped to skip nested documents
            out = {"took": 1, "timed_out": False, "terminated_early": True, "_shards": dict(SHARDS), "hits": inner}
        if self.major >= (3, 0) and isinstance(body.get("query"), dict) and list(body["query"]) == ["exists"] and \
                "total" in inner:
            field = (body["query"]["exists"] or {}).get("field")
            if (ix.field(field) or {}).get("type") == "text" and inner["total"]["relation"] == "eq":
                # 3.x counts only documents with a token of the field
                inner["total"]["value"] = sum(1 for i, _ in listed if any(
                    len(v) - v.count(GAP) for v in ix.docs[i]["fields"].get(field) or []))
        if aggs:
            out["aggregations"] = self._aggs(ix, aggs, [i for i, _ in matched])
        return out

    def _rescore(self, ix: Index, rows: list, given) -> list:
        """rescore: the best window_size documents get a second score."""
        for one in (given if isinstance(given, list) else [given] if given else []):
            if set(one) - {"window_size", "query"} or set(one.get("query") or {}) - {
                    "rescore_query", "query_weight", "rescore_query_weight", "score_mode"}:
                raise NotSimulated("rescore with these options is not simulated")
            window, opt = int(one.get("window_size", 10)), one["query"]
            second = self._query(ix, opt["rescore_query"])
            first_w, second_w = float(opt.get("query_weight", 1.0)), float(opt.get("rescore_query_weight", 1.0))
            join = {"total": lambda a, b: a + b, "multiply": lambda a, b: a * b, "avg": lambda a, b: (a + b) / 2,
                    "max": max, "min": min}[str(opt.get("score_mode", "total")).lower()]
            top = [(i, float32(join(s * first_w, second[i] * second_w) if i in second else s * first_w), v)
                   for i, s, v in rows[:window]]
            # the hits outside the window keep their place in the order, by their score times query_weight
            rows = sorted(top + [(i, float32(s * first_w), v) for i, s, v in rows[window:]], key=lambda r: -r[1])
        return rows

    def _evaluate(self, ix: Index, doc_id: str, script: str, params: dict, score: float = 1.0):
        """The value of a script for one document."""
        doc = ix.docs[doc_id]

        def values_of(field):
            spec = ix.field(field)
            if spec is None:
                raise bad(f"No field found for [{field}] in mapping", in_search=True)
            if spec["type"] in ("text", "date", "ip"):
                raise NotSimulated(f"doc values of type [{spec['type']}] in a script are not simulated")
            return expressions.DocValues(field, sorted(doc["fields"].get(field) or []))
        try:
            return expressions.evaluate(script, {"params": params, "_score": score}, values_of)
        except expressions.ScriptError:
            raise Failure(400, "script_exception", "runtime error", in_search=True, script=script, lang="painless") from None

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

        def whole(path: str, patterns: list) -> bool:
            return any(fnmatch.fnmatchcase(path, p) for p in patterns)

        def partly(path: str, patterns: list) -> bool:        # the path leads to something a pattern names
            n = len(path.split("."))
            return any(len(p.split(".")) > n and fnmatch.fnmatchcase(path, ".".join(p.split(".")[:n])) for p in patterns)

        def cut(value, path: str, inside: bool):
            """value under path; inside: an include pattern already took the whole of it."""
            if isinstance(value, list):
                out = []
                for item in value:
                    if isinstance(item, (dict, list)):
                        kept = cut(item, path, inside)
                        if kept is not None:
                            out.append(kept)
                    elif inside:
                        out.append(item)
                return out if (out or inside) else None
            if not isinstance(value, dict):
                return value if inside else None
            out = {}
            for key, item in value.items():
                sub = f"{path}.{key}" if path else key
                if whole(sub, excludes):
                    continue
                taken = inside or not includes or whole(sub, includes)
                if isinstance(item, (dict, list)) and (taken or partly(sub, includes)):
                    kept = cut(item, sub, taken)
                    if kept is not None and (kept != {} or taken):
                        out[key] = kept
                elif taken:
                    out[key] = item
            return out if (out or inside or not includes) else None

        return cut(source, "", False) or {}

    @staticmethod
    def _source_spec(spec, params: dict):
        """The _source of a body together with _source, _source_includes and _source_excludes of the URL."""
        if "_source_includes" in params or "_source_excludes" in params:
            return {"includes": [x for x in params.get("_source_includes", "").split(",") if x],
                    "excludes": [x for x in params.get("_source_excludes", "").split(",") if x]}
        return spec if spec is not None else params.get("_source")

    # ------------------------------------------------------------------------------------------- aggregations
    METRICS = ("avg", "sum", "min", "max", "value_count", "cardinality", "stats")
    BUCKETS = ("terms", "range", "histogram", "filter", "missing")

    @staticmethod
    def _with_missing(ix, ids: list, opt: dict, pairs: list) -> list:
        """`missing`: a document without a value of the field counts as having that value."""
        if opt.get("missing") is None:
            return pairs
        have = {i for i, _ in pairs}
        spec = ix.field(opt.get("field", "")) or {}
        value = opt["missing"]
        if spec.get("type") not in (None, "keyword", "text", "boolean") and not isinstance(value, bool):
            try:
                value = float(value)
            except (TypeError, ValueError):
                pass
        return pairs + [(i, value) for i in ids if i not in have]

    def _check_aggs(self, aggs):
        for name, spec in (aggs or {}).items():
            kinds = [k for k in spec if k not in ("aggs", "aggregations", "meta")]
            if len(kinds) != 1:
                raise parsing(f"Missing definition for aggregation [{name}]" if not kinds else
                              f"Found two aggregation type definitions in [{name}]: [{kinds[0]}] and [{kinds[1]}]")
            kind = kinds[0]
            known = AGG_OPTIONS.get(kind)
            extra = [k for k in (spec[kind] if known and isinstance(spec[kind], dict) else {}) if k not in known]
            if extra:
                raise NotSimulated(f"option [{extra[0]}] of aggregation [{kind}] is not simulated")
            if kind in ("histogram", "date_histogram"):
                self._check_bounds(kind, spec[kind])
            if self._check_agg_more(name, kind, spec[kind]):
                self._check_aggs(spec.get("aggs", spec.get("aggregations")))
                continue
            if kind not in self.METRICS + self.BUCKETS:
                if kind in ("date_histogram", "date_range", "composite", "nested", "filters", "global",
                            "top_hits", "percentiles", "extended_stats", "significant_terms",
                            "sampler", "geo_distance", "geohash_grid", "scripted_metric", "bucket_sort", "avg_bucket",
                            "sum_bucket", "max_bucket", "min_bucket", "multi_terms", "serial_diff", "moving_fn", "moving_avg",
                            "rare_terms", "median_absolute_deviation", "matrix_stats", "auto_date_histogram", "percentiles_bucket",
                            "adjacency_matrix", "stats_bucket", "extended_stats_bucket", "top_metrics", "geo_bounds",
                            "geo_centroid", "significant_text", "diversified_sampler", "variable_width_histogram", "children",
                            "parent", "boxplot", "geotile_grid", "geohex_grid", "inference"):
                    raise NotSimulated(f"aggregation [{kind}] is not simulated")
                raise Failure(400, "parsing_exception", f"Unknown aggregation type [{kind}]", line=1, col=1,
                              cause={"type": "named_object_not_found_exception",
                                     "reason": f"[1:1] unknown field [{kind}]"})
            if kind == "histogram":                        # (recorded on 2.18, 2.19, 3.10)
                given = spec[kind].get("interval")
                if given is None:
                    raise Failure(400, "illegal_argument_exception", "interval must be positive, got: 0.0", in_search=True)
                try:
                    positive = float(given) > 0
                except (TypeError, ValueError):
                    positive = False
                if not positive:
                    raise Failure(400, "x_content_parse_exception", "[1:1] [histogram] failed to parse field [interval]")
            if kind not in ("filter",) and not (spec[kind] or {}).get("field"):
                raise bad("Required one of fields [field, script], but none were specified. ")
            if kind == "cardinality" and "execution_hint" in (spec[kind] or {}) and self.major < (2, 19):
                raise Failure(400, "x_content_parse_exception", "[1:1] [cardinality] unknown field [execution_hint]")
            self._check_aggs(spec.get("aggs", spec.get("aggregations")))

    def _check_bounds(self, kind: str, opt: dict):
        """extended_bounds and hard_bounds: the smaller one first."""
        for key in ("extended_bounds", "hard_bounds"):
            given = opt.get(key) or {}
            if given.get("min") is None or given.get("max") is None:
                continue
            if kind == "histogram" and float(given["max"]) < float(given["min"]):
                why = "Failed to build [double_bounds] after last required field arrived"
                raise Failure(400, "x_content_parse_exception", f"[1:1] [histogram] failed to parse field [{key}]", cause={
                    "type": "x_content_parse_exception", "reason": "[1:1] [double_bounds] failed to parse field [max]",
                    "caused_by": {"type": "x_content_parse_exception", "reason": why}})

    @staticmethod
    def _too_many(count: int):
        limit = 65535
        if count <= limit:
            return
        f = Failure(503, "search_phase_execution_exception", "")
        f.body = lambda index=None: {"error": {
            "root_cause": [], "type": "search_phase_execution_exception", "reason": "", "phase": "fetch", "grouped": True,
            "failed_shards": [], "caused_by": {
                "type": "too_many_buckets_exception", "reason": f"Trying to create too many buckets. Must be less than or equal "
                f"to: [{limit}] but was [{limit + 1}]. This limit can be set by changing the [search.max_buckets] cluster level "
                "setting.", "max_buckets": limit}}, "status": 503}
        raise f

    @staticmethod
    def _ordered(keys: list, order, count, metric) -> list:
        """Bucket keys in the order asked for: _key, _count or a metric of the buckets, one or several of them."""
        items = [pair for o in (order if isinstance(order, list) else [order]) for pair in o.items()]
        for by, way in reversed(items):
            down = str(way).lower() == "desc"
            if by in ("_key", "_term"):
                keys = sorted(keys, reverse=down)
            elif by == "_count":
                keys = sorted(keys, key=count, reverse=down)
            else:
                found = {k: metric(k, by) for k in keys}
                with_value = sorted([k for k in keys if found[k] is not None], key=lambda k: found[k], reverse=down)
                keys = with_value + [k for k in keys if found[k] is None]
        return keys

    def _values(self, ix: Index, ids: list, field: str) -> list:
        spec = ix.field(field)
        if spec is None:
            return []
        if spec["type"] == "text":
            raise bad(FIELDDATA.format(field), in_search=True)
        if spec.get("doc_values") is False:
            raise bad(f"Can't load fielddata on [{field}] because fielddata is unsupported on fields of type "
                      f"[{spec.get('_as', spec['type'])}]. "
                      "Use doc values instead.", in_search=True)
        out = []
        for i in ids:
            for v in ix.docs[i]["fields"].get(field) or []:
                out.append((i, v))
        return out

    def _aggs(self, ix: Index, aggs: dict, ids: list) -> dict:
        out = self._aggs_plain(ix, aggs, ids)
        for name, spec in aggs.items():
            if name in out and isinstance(spec.get("meta"), dict):
                out[name] = {"meta": spec["meta"], **out[name]}
        return out

    def _aggs_plain(self, ix: Index, aggs: dict, ids: list) -> dict:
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
            if kind in ("bucket_sort", "sum_bucket", "avg_bucket", "max_bucket", "min_bucket", "cumulative_sum", "derivative",
                        "bucket_script", "bucket_selector"):
                continue                                      # computed from their siblings below
            more = self._agg_more(ix, name, kind, opt, sub, ids, bucket)
            if more is not None:
                out[name] = more
                continue
            pairs = self._values(ix, ids, opt["field"])
            if kind != "terms":
                pairs = self._with_missing(ix, ids, opt, pairs)
            field_spec = ix.field(opt["field"]) or {}
            if field_spec.get("type") in ("keyword", "ip"):   # these keep each distinct value of a document once
                pairs = list(dict.fromkeys(pairs))
            if kind in ("avg", "sum", "min", "max", "stats", "histogram", "range") and field_spec.get("type") in ("keyword", "ip"):
                raise bad(f"Field [{opt['field']}] of type [{field_spec.get('_as', field_spec['type'])}] is not supported for "
                          f"aggregation [{kind}]", in_search=True)
            if kind == "range" and not opt.get("ranges"):
                raise bad(f"No [ranges] specified for the [{name}] aggregation", in_search=True)
            numbers = [float(v) for _, v in pairs if not isinstance(v, str)]
            if kind == "value_count":
                out[name] = {"value": len(pairs)}
            elif kind == "cardinality":
                hint = opt.get("execution_hint")
                if hint is not None and hint not in ("direct", "ordinals"):
                    raise Failure(400, "illegal_argument_exception", f"Unknown execution_hint: [{hint}], expected any of "
                                                                     "[direct, ordinals]", in_search=True)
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
                    out[name]["value_as_string"] = fv.show(value, field_spec.get("format"))
                elif value is not None and field_spec.get("_as") == "unsigned_long":
                    out[name]["value_as_string"] = fv.java_double(value)
            elif kind == "stats":
                out[name] = {"count": len(numbers), "min": min(numbers) if numbers else None,
                             "max": max(numbers) if numbers else None,
                             "avg": sum(numbers) / len(numbers) if numbers else None, "sum": float(sum(numbers))}
                if field_spec.get("_as") == "unsigned_long" and numbers:   # its values are also given "as string"
                    out[name].update({f"{k}_as_string": out[name][k] for k in ("min", "max", "avg", "sum")})
            elif kind == "terms":
                groups: dict = {}
                for i, v in pairs:
                    groups.setdefault(v, [])
                    if i not in groups[v]:
                        groups[v].append(i)
                if opt.get("missing") is not None:
                    have = {i for i, _ in pairs}
                    absent = [i for i in ids if i not in have]
                    if absent:
                        groups.setdefault(opt["missing"], []).extend(absent)
                least = int(opt.get("min_doc_count", 1))
                if least == 0:                                 # also the terms of documents outside the search
                    for _, v in self._values(ix, list(ix.docs), opt["field"]):
                        groups.setdefault(v, [])
                for side in ("include", "exclude"):
                    rule = opt.get(side)
                    if rule is None:
                        continue
                    if isinstance(rule, str):
                        if field_spec.get("type") != "keyword":
                            raise Failure(500, "aggregation_execution_exception", f"Aggregation [{name}] cannot support regular "
                                          "expression style include/exclude settings as they can only be applied to string fields. "
                                          "Use an array of values for include/exclude clauses", in_search=True)
                        rx = re.compile(re.sub(r"(?<!\\)[\^$]", lambda found: "\\" + found.group(), rule), re.S)
                        match = lambda k, rx=rx: rx.fullmatch(str(k)) is not None                    # noqa: E731
                    elif isinstance(rule, list):
                        wanted = {str(x) if field_spec.get("type") in ("keyword", "ip") else float(x) for x in rule}
                        match = lambda k, wanted=wanted: (                                           # noqa: E731
                            str(k) if field_spec.get("type") in ("keyword", "ip") else float(k)) in wanted
                    else:
                        raise NotSimulated("terms partitions are not simulated")
                    groups = {k: v for k, v in groups.items() if match(k) is (side == "include")}
                order = opt.get("order") or {"_count": "desc"}

                def metric(k, by):
                    head = re.split(r"[.>\[]", by)[0]
                    if not sub or head not in sub or "[" in by:
                        raise NotSimulated(f"terms order by [{by}] is not simulated")
                    got = self._aggs(ix, {head: sub[head]}, groups[k])
                    if ">" not in by and "." not in by and "value" not in got[head]:
                        return got[head].get("doc_count")
                    return self._at(got, by)
                keys = self._ordered(sorted(groups), order, lambda k: len(groups[k]), metric)
                keys = [k for k in keys if len(groups[k]) >= least]
                size = opt.get("size", 10)
                rows = []
                for k in keys[:size]:
                    head = {"key": (1 if k else 0) if isinstance(k, bool) else k}
                    if isinstance(k, bool):
                        head["key_as_string"] = "true" if k else "false"
                    elif field_spec.get("type") == "date":
                        head["key_as_string"] = fv.show(k, field_spec.get("format"))
                    rows.append(bucket(groups[k], **head))
                out[name] = {"doc_count_error_upper_bound": 0,
                             "sum_other_doc_count": sum(len(groups[k]) for k in keys[size:]),
                             "buckets": self._parents(rows, sub)}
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
                out[name] = {"buckets": self._keyed(rows, opt, "key", False)}
            elif kind == "histogram":
                step, shift = float(opt["interval"]), float(opt.get("offset") or 0)
                if not step > 0:                   # documented: the interval must be positive (a loop otherwise)
                    raise Failure(400, "illegal_argument_exception", f"interval must be positive, got: {step}", in_search=True)
                place = lambda v: math.floor((float(v) - shift) / step)            # noqa: E731  the number of the bucket
                groups = {}
                hard = opt.get("hard_bounds") or {}
                for i, v in pairs:
                    key = place(v)
                    if hard.get("min") is not None and key < place(hard["min"]) or \
                            hard.get("max") is not None and key > place(hard["max"]):
                        continue
                    groups.setdefault(key, [])
                    if i not in groups[key]:
                        groups[key].append(i)
                rows = []
                bounds = opt.get("extended_bounds") or {}
                ends = [place(bounds[k]) for k in ("min", "max") if bounds.get(k) is not None]
                if groups or ends:
                    key, top = min(list(groups) + ends), max(list(groups) + ends)
                    if opt.get("min_doc_count", 0) == 0:
                        self._too_many(top - key + 1)
                    wanted = range(key, top + 1) if opt.get("min_doc_count", 0) == 0 else sorted(groups)
                    for n in wanted:
                        at = n * step + shift
                        shown = {"key_as_string": fv.java_double(at)} if field_spec.get("_as") == "unsigned_long" else {}
                        rows.append(bucket(groups.get(n, []), **shown, key=at))
                rows = [r for r in rows if r["doc_count"] >= opt.get("min_doc_count", 0)]
                rows = self._parents(rows, sub)
                out[name] = {"buckets": self._keyed(self._order_rows(rows, opt.get("order")), opt, "key", True)}
            elif kind == "missing":
                have = {i for i, _ in pairs}
                out[name] = bucket([i for i in ids if i not in have])
        self._pipeline(out, aggs)
        return out


@functools.total_ordering
class _Reverse:
    """Wraps a string so that sorting ascending gives descending order."""

    def __init__(self, value: str):
        self.value = value

    def __lt__(self, other):
        return self.value > other.value

    def __eq__(self, other):
        return self.value == other.value
