"""More of OpenSearch for the engine: the query_string family, term-level queries on patterns, nested fields, more
aggregations, highlighting, and a small subset of Painless for scripted updates."""
from __future__ import annotations

import ast
import copy
import datetime
import fnmatch
import math
import re
from typing import Optional

WORD = re.compile(r"\w+(?:['’.]\w+)*")


class ScriptError(Exception):
    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


def edit_distance(a: str, b: str, limit: int) -> int:
    """Levenshtein distance with transpositions, stopped above limit."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev2, prev = None, list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        row = [i]
        for j, cb in enumerate(b, 1):
            cost = min(prev[j] + 1, row[j - 1] + 1, prev[j - 1] + (ca != cb))
            if prev2 is not None and i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                cost = min(cost, prev2[j - 2] + 1)
            row.append(cost)
        prev2, prev = prev, row
    return prev[-1]


def fuzziness(value, term: str) -> int:
    if value is None or str(value).upper().startswith("AUTO"):
        return 0 if len(term) < 3 else 1 if len(term) < 6 else 2
    return int(float(value))


# ---------------------------------------------------------------------------------------------- query_string
def parse_query_string(text: str, simple: bool = False):
    """A tree of ("and" | "or", [nodes]), ("not", node), ("term", field, text), ("phrase", field, text),
    ("prefix", field, text), ("range", field, {bounds}), ("exists", field)."""
    tokens = re.findall(r'[\w.*]+:\[[^\]]*\]|[\w.*]+:\{[^}]*\}|"[^"]*"|\(|\)|\[[^\]]*\]|\{[^}]*\}|&&|\|\||[^\s()"]+', text)
    at = 0

    def peek():
        return tokens[at] if at < len(tokens) else None

    def leaf(tok: str, field: Optional[str]):
        if tok.startswith('"'):
            return ("phrase", field, tok.strip('"'))
        if tok[:1] in "[{" and " TO " in tok:
            lo, hi = tok[1:-1].split(" TO ")
            bounds = {}
            if lo.strip() != "*":
                bounds["gte" if tok[0] == "[" else "gt"] = lo.strip()
            if hi.strip() != "*":
                bounds["lte" if tok[-1] == "]" else "lt"] = hi.strip()
            return ("range", field, bounds)
        m = re.fullmatch(r"(>=|<=|>|<)(.+)", tok)
        if m and field:
            return ("range", field, {{">=": "gte", "<=": "lte", ">": "gt", "<": "lt"}[m.group(1)]: m.group(2)})
        if tok.endswith("*") and len(tok) > 1 and "*" not in tok[:-1] and "?" not in tok:
            return ("prefix", field, tok[:-1])
        if "*" in tok or "?" in tok:
            return ("wildcard", field, tok)
        return ("term", field, tok)

    def unary(field=None):
        nonlocal at
        tok = peek()
        if tok is None:
            raise ValueError("end")
        if tok in ("NOT", "!") and not simple:
            at += 1
            return ("not", unary(field))
        if tok.startswith("-") and len(tok) > 1:
            tokens[at] = tok[1:]
            return ("not", unary(field))
        if tok.startswith("+") and len(tok) > 1:
            tokens[at] = tok[1:]
            return ("must", unary(field))
        if tok == "(":
            at += 1
            node = expression(field)
            if peek() != ")":
                raise ValueError("paren")
            at += 1
            return node
        if tok in (")", "AND", "OR", "&&", "||") and not simple:
            raise ValueError(tok)
        m = re.fullmatch(r"([\w.*]+):(.*)", tok, re.S) if not simple else None
        if m and not tok.startswith('"'):
            at += 1
            name, rest = m.group(1), m.group(2)
            if name == "_exists_":
                return ("exists", rest)
            if rest == "":
                return unary(name)
            tokens.insert(at, rest)
            return unary(name)
        at += 1
        return leaf(tok, field)

    def conjunction(field=None):
        nonlocal at
        parts = [unary(field)]
        while peek() in ("AND", "&&") or (simple and peek() == "+"):
            at += 1
            parts.append(unary(field))
        return parts[0] if len(parts) == 1 else ("and", parts)

    def expression(field=None):
        nonlocal at
        parts, explicit = [conjunction(field)], False
        while peek() is not None and peek() != ")":
            if peek() in ("OR", "||") or (simple and peek() == "|"):
                at += 1
                explicit = True
            parts.append(conjunction(field))
        return parts[0] if len(parts) == 1 else ("list" if not explicit else "or", parts)

    if simple:
        text = re.sub(r"\s*\|\s*", " | ", text)
        tokens = re.findall(r'"[^"]*"|\(|\)|\||[^\s()"|]+', text)
    node = expression()
    if at != len(tokens):
        raise ValueError("left over")
    return node


class More:
    """Mixed into the engine."""

    # ------------------------------------------------------------------------------------------ queries
    def _default_fields(self, ix, spec: dict) -> list:
        listed = spec.get("fields") or ([spec["default_field"]] if spec.get("default_field") else ["*"])
        out = []
        for name in listed:
            name = name.split("^")[0]
            if "*" in name:
                out += [f for f in ix.paths() if fnmatch.fnmatchcase(f, name) and "." not in f[len(f.split(".")[0]):].replace(".", "", 0)
                        or (fnmatch.fnmatchcase(f, name) and (ix.field(f) or {}).get("type") in ("text", "keyword")
                            and not f.endswith(".keyword"))]
            else:
                out.append(name)
        return list(dict.fromkeys(out))

    def _qs_node(self, ix, node, fields: list, operator: str):
        from .engine import Failure
        kind = node[0]
        if kind in ("and", "or", "list"):
            joined = "and" if kind == "and" or (kind == "list" and operator == "and") else "or"
            parts = [self._qs_node(ix, n, fields, operator) for n in node[1]]
            must = [p for n, p in zip(node[1], parts) if n[0] == "must"]
            nots = [p["bool"]["must_not"][0] for n, p in zip(node[1], parts) if n[0] == "not"]
            rest = [p for n, p in zip(node[1], parts) if n[0] not in ("must", "not")]
            if joined == "and":
                return {"bool": {"must": must + rest, "must_not": nots}}
            if must or nots:
                return {"bool": {"must": must, "should": rest, "must_not": nots}} if must else \
                    {"bool": {"should": rest, "must_not": nots, "minimum_should_match": 1 if rest else 0}}
            return {"bool": {"should": rest, "minimum_should_match": 1}}
        if kind == "not":
            return {"bool": {"must_not": [self._qs_node(ix, node[1], fields, operator)]}}
        if kind == "must":
            return self._qs_node(ix, node[1], fields, operator)
        if kind == "exists":
            return {"exists": {"field": node[1]}}
        targets = [node[1]] if node[1] else fields
        clauses = []
        for f in targets:
            spec = ix.field(f)
            if spec is None:
                continue
            ftype = spec.get("type")
            if ftype not in ("text", "keyword") and not node[1] and kind != "term":
                continue                                      # a default field of another type takes plain terms only
            if kind == "range":
                clauses.append({"range": {f: dict(node[2])}})
            elif kind == "phrase":
                clauses.append({"match_phrase": {f: node[2]}} if ftype == "text" else {"term": {f: node[2]}})
            elif kind == "prefix":
                clauses.append({"prefix": {f: node[2].lower() if ftype == "text" else node[2]}})
            elif kind == "wildcard":
                clauses.append({"wildcard": {f: node[2].lower() if ftype == "text" else node[2]}})
            elif ftype in ("text", "keyword"):
                clauses.append({"match": {f: node[2]}})
            elif ftype == "boolean":
                if node[2] in ("true", "false"):
                    clauses.append({"term": {f: node[2] == "true"}})
            else:
                try:
                    if ftype == "date":
                        if not re.match(r"\d{4}(-\d{2}){0,2}", node[2]) and not node[1]:
                            continue
                    else:
                        float(node[2])
                    clauses.append({"term": {f: node[2]}})
                except ValueError:
                    if node[1]:
                        raise Failure(400, "query_shard_exception", f"Failed to parse query [{node[2]}]", in_search=True) from None
        if not clauses:
            return {"match_none": {}}
        return clauses[0] if len(clauses) == 1 else {"dis_max": {"queries": clauses}}

    def _query_more(self, ix, name: str, spec) -> Optional[dict]:
        from .engine import Failure, bad, float32, parsing, tokens
        if name in ("query_string", "simple_query_string"):
            text = spec if isinstance(spec, str) else spec.get("query", "")
            spec = {} if isinstance(spec, str) else spec
            simple = name == "simple_query_string"
            try:
                tree = parse_query_string(str(text), simple)
            except (ValueError, IndexError):
                if simple:
                    return {}
                raise Failure(400, "query_shard_exception", f"Failed to parse query [{text}]", in_search=True) from None
            operator = str(spec.get("default_operator", "or")).lower()
            return self._query(ix, self._qs_node(ix, tree, self._default_fields(ix, spec), operator))
        if name == "dis_max":
            parts = [self._query(ix, q) for q in spec.get("queries") or []]
            tie = float(spec.get("tie_breaker", 0.0))
            out = {}
            for i in ix.docs:
                got = [p[i] for p in parts if i in p]
                if got:
                    out[i] = float32((max(got) + tie * (sum(got) - max(got))) * spec.get("boost", 1.0))
            return out
        if name in ("match_phrase_prefix", "match_bool_prefix"):
            field, value = self._one_field(name, spec)
            options = value if isinstance(value, dict) else {"query": value}
            words = tokens(str(options.get("query", "")))
            if not words or (ix.field(field) or {}).get("type") != "text":
                return {}
            head, last = words[:-1], words[-1]
            out = {}
            for i, d in ix.docs.items():
                for v in d["fields"].get(field) or []:
                    if name == "match_bool_prefix":
                        if any(w in v for w in head) or any(t.startswith(last) for t in v):
                            out[i] = 1.0
                    else:
                        for p in range(len(v) - len(words) + 1):
                            if v[p:p + len(head)] == head and v[p + len(head)].startswith(last):
                                out[i] = 1.0
            return out
        if name == "fuzzy":
            field, value = self._one_field(name, spec)
            options = value if isinstance(value, dict) else {"value": value}
            term = str(options.get("value"))
            limit = fuzziness(options.get("fuzziness"), term)
            out = {}
            for i, d in ix.docs.items():
                for v in d["fields"].get(field) or []:
                    if any(edit_distance(term, t, limit) <= limit for t in (v if isinstance(v, list) else [str(v)])):
                        out[i] = float32(options.get("boost", 1.0))
            return out
        if name == "regexp":
            field, value = self._one_field(name, spec)
            options = value if isinstance(value, dict) else {"value": value}
            try:
                rx = re.compile(str(options.get("value")), re.S | (re.I if options.get("case_insensitive") else 0))
            except re.error:
                raise bad(f"failed to parse regexp [{options.get('value')}]", in_search=True) from None
            out = {}
            for i, d in ix.docs.items():
                for v in d["fields"].get(field) or []:
                    if any(rx.fullmatch(t) for t in (v if isinstance(v, list) else [str(v)])):
                        out[i] = float32(options.get("boost", 1.0))
            return out
        if name == "nested":
            path = spec.get("path")
            top = ix.field_spec(path) if hasattr(ix, "field_spec") else None
            if top is None:
                if spec.get("ignore_unmapped"):
                    return {}
                raise Failure(400, "query_shard_exception", f"failed to create query: [nested] failed to find nested object "
                              f"under path [{path}]", in_search=True, cause={
                                  "type": "illegal_state_exception", "reason": f"[nested] failed to find nested object under path [{path}]"})
            if top.get("type") != "nested":
                raise Failure(400, "query_shard_exception", f"failed to create query: [nested] nested object under path "
                              f"[{path}] is not of nested type", in_search=True, cause={
                                  "type": "illegal_state_exception", "reason": f"[nested] nested object under path [{path}] is not of nested type"})
            view, owner = self._nested_view(ix, path, list(ix.docs))
            scores = self._query(view, spec.get("query"))
            mode, grouped = spec.get("score_mode", "avg"), {}
            for key, s in scores.items():
                grouped.setdefault(owner[key], []).append(s)
            fold = {"avg": lambda x: sum(x) / len(x), "sum": sum, "max": max, "min": min, "none": lambda x: 0.0}[mode]
            return {i: float32(fold(grouped[i])) for i in ix.docs if i in grouped}
        if name == "terms_set":
            (field, options), = spec.items()
            script = (options.get("minimum_should_match_script") or {}).get("source", "")
            if not re.fullmatch(r"\s*\d+\s*", str(script)):
                from .engine import NotSimulated
                raise NotSimulated("terms_set with a script other than a constant number is not simulated")
            need, out = int(script), {}
            per = [self._term(ix, field, v, 1.0) for v in options.get("terms") or []]
            for i in ix.docs:
                got = [p[i] for p in per if i in p]
                if len(got) >= need and got:
                    out[i] = float32(sum(got))
            return out
        if name == "match_all" or name == "wrapper":
            return None
        del parsing
        return None

    def _nested_view(self, ix, path: str, ids: list) -> tuple:
        """The objects of a nested field as documents of their own: (index of them, {their key: parent id})."""
        from .engine import Index
        view, owner = Index("", {}), {}
        view.properties = ix.properties
        for i in ids:
            for n, fields in enumerate((ix.docs[i].get("nested") or {}).get(path) or []):
                key = f"{i}\x00{path}\x00{n}"
                view.docs[key] = {"source": {}, "fields": fields, "version": 1, "seq": 0, "order": 0}
                owner[key] = i
        return view, owner

    # ------------------------------------------------------------------------------------------ aggregations
    CALENDAR = {"minute": "minute", "1m": "minute", "hour": "hour", "1h": "hour", "day": "day", "1d": "day", "week": "week",
                "1w": "week", "month": "month", "1M": "month", "quarter": "quarter", "1q": "quarter", "year": "year", "1y": "year"}

    @staticmethod
    def _floor_date(ms: float, unit: str) -> int:
        dt = datetime.datetime.fromtimestamp(ms / 1000, tz=datetime.timezone.utc)
        if unit == "minute":
            dt = dt.replace(second=0, microsecond=0)
        elif unit == "hour":
            dt = dt.replace(minute=0, second=0, microsecond=0)
        elif unit == "day":
            dt = dt.replace(hour=0, minute=0, second=0, microsecond=0)
        elif unit == "week":
            dt = (dt - datetime.timedelta(days=dt.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        elif unit == "month":
            dt = dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        elif unit == "quarter":
            dt = dt.replace(month=(dt.month - 1) // 3 * 3 + 1, day=1, hour=0, minute=0, second=0, microsecond=0)
        else:
            dt = dt.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        return int(dt.timestamp() * 1000)

    @staticmethod
    def _next_date(ms: int, unit: str) -> int:
        dt = datetime.datetime.fromtimestamp(ms / 1000, tz=datetime.timezone.utc)
        if unit in ("minute", "hour", "day", "week"):
            dt += {"minute": datetime.timedelta(minutes=1), "hour": datetime.timedelta(hours=1), "day": datetime.timedelta(days=1),
                   "week": datetime.timedelta(weeks=1)}[unit]
        else:
            months = {"month": 1, "quarter": 3, "year": 12}[unit]
            total = dt.year * 12 + dt.month - 1 + months
            dt = dt.replace(year=total // 12, month=total % 12 + 1)
        return int(dt.timestamp() * 1000)

    @staticmethod
    def _java_date(ms: float, pattern: Optional[str]) -> str:
        dt = datetime.datetime.fromtimestamp(ms / 1000, tz=datetime.timezone.utc)
        if not pattern or pattern.startswith("strict_date_optional_time"):
            return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(ms) % 1000:03d}Z"
        if pattern == "epoch_millis":
            return str(int(ms))
        out = pattern
        for java, py in (("yyyy", "%Y"), ("uuuu", "%Y"), ("MM", "%m"), ("dd", "%d"), ("HH", "%H"), ("mm", "%M"), ("ss", "%S")):
            out = out.replace(java, py)
        return dt.strftime(out.replace("'T'", "T").replace("'Z'", "Z"))

    def _check_agg_more(self, name: str, kind: str, opt) -> bool:
        """True when the aggregation is one of these and its definition is in order."""
        from .engine import Failure, bad
        if kind == "date_histogram":
            given = [k for k in ("calendar_interval", "fixed_interval", "interval") if opt.get(k) is not None]
            if not given:
                raise bad("Invalid interval specified, must be non-null and non-empty")
            if opt.get("calendar_interval") is not None and opt["calendar_interval"] not in self.CALENDAR:
                raise Failure(400, "x_content_parse_exception", "[1:1] [date_histogram] failed to parse field [calendar_interval]",
                              cause={"type": "illegal_argument_exception", "reason": f"The supplied interval "
                                     f"[{opt['calendar_interval']}] could not be parsed as a calendar interval."})
            return True
        return kind in ("percentiles", "extended_stats", "top_hits", "global", "date_range", "filters", "nested", "bucket_sort",
                        "sum_bucket", "avg_bucket", "max_bucket", "min_bucket", "composite")

    def _agg_more(self, ix, name: str, kind: str, opt, sub, ids: list, bucket) -> Optional[dict]:
        from .engine import bad
        if kind == "global":
            return bucket(list(ix.docs))
        if kind == "filters":
            given = opt.get("filters") or {}
            if isinstance(given, dict):
                return {"buckets": {k: bucket([i for i in ids if i in self._query(ix, q)]) for k, q in given.items()}}
            return {"buckets": [bucket([i for i in ids if i in self._query(ix, q)]) for q in given]}
        if kind == "top_hits":
            body = {"query": {"ids": {"values": [ix.docs[i].get("_id", i) for i in ids]}}, "size": opt.get("size", 3)}
            for key in ("sort", "_source", "from"):
                if opt.get(key) is not None:
                    body[key] = opt[key]
            return {"hits": self._search(ix, body, {})["hits"]}
        if kind == "nested":
            view, _ = self._nested_view(ix, opt.get("path"), ids)
            row = {"doc_count": len(view.docs)}
            if sub:
                row.update(self._aggs(view, sub, list(view.docs)))
            return row
        if kind == "composite":
            sources = opt.get("sources") or []
            names = [next(iter(s)) for s in sources]
            fields = [next(iter(s.values())).get("terms", {}).get("field") for s in sources]
            if any(f is None for f in fields):
                from .engine import NotSimulated
                raise NotSimulated("composite sources other than terms are not simulated")
            groups: dict = {}
            for i in ids:
                values = [(ix.docs[i]["fields"].get(f) or [None]) for f in fields]
                if any(v == [None] for v in values):
                    continue
                key = tuple(v[0] for v in values)
                groups.setdefault(key, []).append(i)
            keys = sorted(groups)
            after = opt.get("after")
            if after:
                keys = [k for k in keys if k > tuple(after[n] for n in names)]
            page = keys[:opt.get("size", 10)]
            out = {"buckets": [bucket(groups[k], key=dict(zip(names, k))) for k in page]}
            return {"after_key": dict(zip(names, page[-1])), **out} if page else out
        pairs = self._values(ix, ids, opt["field"]) if opt.get("field") else []
        spec = ix.field(opt.get("field", "")) or {}
        numbers = sorted(float(v) for _, v in pairs if not isinstance(v, str))
        if kind == "percentiles":
            values = {}
            for q in opt.get("percents") or [1, 5, 25, 50, 75, 95, 99]:
                if not numbers:
                    values[str(float(q))] = None
                    continue
                at = min(max(q / 100 * len(numbers) - 0.5, 0), len(numbers) - 1)
                low = int(math.floor(at))
                high = min(low + 1, len(numbers) - 1)
                values[str(float(q))] = numbers[low] + (at - low) * (numbers[high] - numbers[low])
            return {"values": values}
        if kind == "extended_stats":
            n = len(numbers)
            if not n:
                return {"count": 0, "min": None, "max": None, "avg": None, "sum": 0.0, "sum_of_squares": None, "variance": None,
                        "variance_population": None, "variance_sampling": None, "std_deviation": None,
                        "std_deviation_population": None, "std_deviation_sampling": None,
                        "std_deviation_bounds": {k: None for k in ("upper", "lower", "upper_population", "lower_population",
                                                                   "upper_sampling", "lower_sampling")}}
            total, avg = sum(numbers), sum(numbers) / n
            squares = sum(x * x for x in numbers)
            var = (squares - total * total / n) / n
            sampling = (squares - total * total / n) / (n - 1) if n > 1 else None
            sigma = float(opt.get("sigma", 2))
            dev, dev_s = math.sqrt(max(var, 0.0)), (math.sqrt(sampling) if sampling is not None else None)
            return {"count": n, "min": numbers[0], "max": numbers[-1], "avg": avg, "sum": total, "sum_of_squares": squares,
                    "variance": var, "variance_population": var, "variance_sampling": sampling, "std_deviation": dev,
                    "std_deviation_population": dev, "std_deviation_sampling": dev_s,
                    "std_deviation_bounds": {"upper": avg + sigma * dev, "lower": avg - sigma * dev,
                                             "upper_population": avg + sigma * dev, "lower_population": avg - sigma * dev,
                                             "upper_sampling": None if dev_s is None else avg + sigma * dev_s,
                                             "lower_sampling": None if dev_s is None else avg - sigma * dev_s}}
        if kind in ("date_histogram", "date_range") and opt.get("field") and spec.get("type") != "date":
            raise bad(f"Field [{opt['field']}] of type [{spec.get('type')}] is not supported for aggregation [{kind}]",
                      in_search=True)
        if kind == "date_range":
            from .engine import parse_date
            rows = []
            for r in opt.get("ranges") or []:
                lo = parse_date(r["from"]) if r.get("from") is not None else None
                hi = parse_date(r["to"]) if r.get("to") is not None else None
                inside = list(dict.fromkeys(i for i, v in pairs if (lo is None or v >= lo) and (hi is None or v < hi)))
                head = {"key": r.get("key") or f"{'*' if lo is None else self._java_date(lo, opt.get('format'))}-"
                                               f"{'*' if hi is None else self._java_date(hi, opt.get('format'))}"}
                if lo is not None:
                    head.update({"from": float(lo), "from_as_string": self._java_date(lo, opt.get("format"))})
                if hi is not None:
                    head.update({"to": float(hi), "to_as_string": self._java_date(hi, opt.get("format"))})
                rows.append(bucket(inside, **head))
            return {"buckets": rows}
        if kind == "date_histogram":
            unit = self.CALENDAR.get(opt.get("calendar_interval") or opt.get("interval") or "")
            step = None
            if unit is None:
                m = re.fullmatch(r"(\d+)(ms|s|m|h|d)", str(opt.get("fixed_interval") or opt.get("interval") or ""))
                if not m:
                    raise bad(f"failed to parse setting [date_histogram.fixedInterval] with value "
                              f"[{opt.get('fixed_interval')}] as a time value", in_search=True)
                step = int(m.group(1)) * {"ms": 1, "s": 1000, "m": 60000, "h": 3600000, "d": 86400000}[m.group(2)]
            groups: dict = {}
            for i, v in pairs:
                key = self._floor_date(v, unit) if unit else int(v // step * step)
                groups.setdefault(key, [])
                if i not in groups[key]:
                    groups[key].append(i)
            least = opt.get("min_doc_count", 0)
            keys = sorted(groups)
            if keys and least == 0:
                keys, at = [], min(groups)
                while at <= max(groups):
                    keys.append(at)
                    at = self._next_date(at, unit) if unit else at + step
            order = opt.get("order") or {"_key": "asc"}
            (by, way), = order.items()
            if by == "_count":
                keys.sort(key=lambda k: len(groups.get(k, [])), reverse=way == "desc")
            elif way == "desc":
                keys.reverse()
            rows = [bucket(groups.get(k, []), key_as_string=self._java_date(k, opt.get("format")), key=k) for k in keys
                    if len(groups.get(k, [])) >= least]
            return {"buckets": rows}
        return None

    @staticmethod
    def _pipeline(out: dict, aggs: dict):
        """Aggregations over the buckets of their siblings."""
        for name, spec in aggs.items():
            (kind, opt), = [(k, v) for k, v in spec.items() if k not in ("aggs", "aggregations", "meta")]
            if kind not in ("sum_bucket", "avg_bucket", "max_bucket", "min_bucket"):
                continue
            first, _, metric = str(opt.get("buckets_path", "")).partition(">")
            values = []
            for b in (out.get(first) or {}).get("buckets") or []:
                v = b["doc_count"] if metric in ("", "_count") else (b.get(metric) or {}).get("value")
                if v is not None:
                    values.append(float(v))
            if kind == "sum_bucket":
                out[name] = {"value": float(sum(values))}
            elif kind == "avg_bucket":
                out[name] = {"value": sum(values) / len(values) if values else None}
            else:
                best = (max if kind == "max_bucket" else min)(values) if values else None
                keys = [str(b.get("key")) for b in (out.get(first) or {}).get("buckets") or []
                        if (b["doc_count"] if metric in ("", "_count") else (b.get(metric) or {}).get("value")) == best]
                out[name] = {"value": best, "keys": keys if best is not None else []}

    @staticmethod
    def _bucket_sort(rows: list, sub: dict) -> list:
        """bucket_sort inside a bucket aggregation: order and cut its buckets."""
        for spec in (sub or {}).values():
            opt = spec.get("bucket_sort")
            if opt is None:
                continue
            for item in reversed(opt.get("sort") or []):
                (path, way), = (item if isinstance(item, dict) else {item: "asc"}).items()
                way = way.get("order", "asc") if isinstance(way, dict) else way
                def value(b, path=path):
                    v = b["doc_count"] if path == "_count" else b.get("key") if path == "_key" else (b.get(path) or {}).get("value")
                    return (v is None, v if v is not None else 0)
                rows = sorted(rows, key=value, reverse=way == "desc")
            start = opt.get("from", 0)
            rows = rows[start:start + opt["size"]] if opt.get("size") is not None else rows[start:]
        return rows

    # ------------------------------------------------------------------------------------------ highlight
    def _query_terms(self, ix, q, out: dict):
        """{field: terms} that a query looks for (for highlighting)."""
        from .engine import tokens
        if not isinstance(q, dict) or len(q) != 1:
            return
        (name, spec), = q.items()
        if name == "bool":
            for key in ("must", "should", "filter"):
                v = spec.get(key) or []
                for c in (v if isinstance(v, list) else [v]):
                    self._query_terms(ix, c, out)
        elif name in ("constant_score",):
            self._query_terms(ix, spec.get("filter"), out)
        elif name == "dis_max":
            for c in spec.get("queries") or []:
                self._query_terms(ix, c, out)
        elif name == "nested":
            self._query_terms(ix, spec.get("query"), out)
        elif name in ("match", "match_phrase", "match_phrase_prefix", "match_bool_prefix", "term", "prefix", "wildcard", "fuzzy"):
            (field, value), = list(spec.items())[:1]
            text = value.get("query", value.get("value")) if isinstance(value, dict) else value
            kind = (ix.field(field) or {}).get("type")
            if name in ("prefix", "wildcard", "match_phrase_prefix", "match_bool_prefix"):
                words = tokens(str(text)) if kind == "text" else [str(text)]
                out.setdefault(field, set()).update(words[:-1])
                out.setdefault(field + "\x00prefix", set()).add(words[-1].rstrip("*") if words else "")
            elif kind == "text" and name != "term":
                out.setdefault(field, set()).update(tokens(str(text)))
            else:
                out.setdefault(field, set()).add(str(text).lower() if isinstance(text, bool) else str(text))
        elif name == "terms":
            for field, values in spec.items():
                if isinstance(values, list):
                    out.setdefault(field, set()).update(str(v) for v in values)
        elif name == "multi_match":
            for field in spec.get("fields") or []:
                field = field.split("^")[0]
                for f in ([p for p in ix.paths() if fnmatch.fnmatchcase(p, field)] if "*" in field else [field]):
                    out.setdefault(f, set()).update(tokens(str(spec.get("query", ""))))
        elif name in ("query_string", "simple_query_string"):
            text = spec if isinstance(spec, str) else spec.get("query", "")
            try:
                tree = parse_query_string(str(text), name == "simple_query_string")
            except (ValueError, IndexError):
                return
            fields = self._default_fields(ix, {} if isinstance(spec, str) else spec)
            self._query_terms(ix, self._qs_node(ix, tree, fields, "or"), out)

    def _highlight(self, ix, doc: dict, options: dict, query) -> dict:
        wanted: dict = {}
        self._query_terms(ix, query, wanted)
        out = {}
        for pattern, own in (options.get("fields") or {}).items():
            own = own or {}
            pre = (own.get("pre_tags") or options.get("pre_tags") or ["<em>"])[0]
            post = (own.get("post_tags") or options.get("post_tags") or ["</em>"])[0]
            for field in ([p for p in ix.paths() if fnmatch.fnmatchcase(p, pattern)] if "*" in pattern else [pattern]):
                terms, prefixes = wanted.get(field) or set(), wanted.get(field + "\x00prefix") or set()
                spec = ix.field(field) or {}
                if not (terms or prefixes) or spec.get("type") not in ("text", "keyword"):
                    continue
                value = doc["source"]
                for part in field.split("."):
                    value = value.get(part) if isinstance(value, dict) else None
                fragments = []
                for text in (value if isinstance(value, list) else [value]):
                    if not isinstance(text, str):
                        continue
                    if spec.get("type") == "keyword":
                        if text in terms:
                            fragments.append(pre + text + post)
                        continue
                    pieces, last, hit = [], 0, False
                    for m in WORD.finditer(text):
                        word = m.group().lower()
                        if word in terms or any(p and word.startswith(p) for p in prefixes):
                            pieces += [text[last:m.start()], pre, m.group(), post]
                            last, hit = m.end(), True
                    if hit:
                        fragments.append("".join(pieces) + text[last:])
                if fragments:
                    out[field] = fragments
        return out

    # ------------------------------------------------------------------------------------------ scripts
    @staticmethod
    def _script_parts(script) -> tuple:
        from .engine import bad
        if isinstance(script, str):
            return script, {}
        lang = script.get("lang", "painless")
        if lang != "painless":
            raise bad(f"{lang} engine does not know how to handle context [update]")
        return script.get("source", script.get("inline", "")), script.get("params") or {}

    def _run_script(self, script, source: dict) -> tuple:
        """(new source, operation) of a small subset of Painless: assignments to ctx._source fields, remove(),
        ctx.op, if / else, arithmetic and comparisons over fields, params and constants."""
        text, params = self._script_parts(script)
        ctx = {"_source": copy.deepcopy(source), "op": "index"}

        def py(expr: str) -> str:
            expr = re.sub(r"\bnull\b", "None", expr)
            expr = re.sub(r"\btrue\b", "True", expr)
            expr = re.sub(r"\bfalse\b", "False", expr)
            expr = expr.replace("&&", " and ").replace("||", " or ")
            return re.sub(r"!(?!=)", " not ", expr)

        def value(expr: str):
            try:
                tree = ast.parse(py(expr.strip()), mode="eval")
            except SyntaxError:
                raise ScriptError("compile error") from None
            return walk(tree.body)

        def walk(node):
            if isinstance(node, ast.Constant):
                return node.value
            if isinstance(node, ast.Name):
                if node.id == "ctx":
                    return ctx
                if node.id == "params":
                    return params
                raise ScriptError("compile error")
            if isinstance(node, ast.Attribute):
                base = walk(node.value)
                if not isinstance(base, dict):
                    raise ScriptError("runtime error")
                return base.get(node.attr)
            if isinstance(node, ast.Subscript):
                base, key = walk(node.value), walk(node.slice)
                try:
                    return base[key]
                except (KeyError, IndexError, TypeError):
                    raise ScriptError("runtime error") from None
            if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod)):
                a, b = walk(node.left), walk(node.right)
                try:
                    if isinstance(node.op, ast.Add):
                        return a + b if not (isinstance(a, str) or isinstance(b, str)) else str(a) + str(b)
                    if isinstance(node.op, ast.Sub):
                        return a - b
                    if isinstance(node.op, ast.Mult):
                        return a * b
                    if isinstance(node.op, ast.Mod):
                        return a % b
                    return a // b if isinstance(a, int) and isinstance(b, int) else a / b
                except (TypeError, ZeroDivisionError):
                    raise ScriptError("runtime error") from None
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.Not)):
                v = walk(node.operand)
                return -v if isinstance(node.op, ast.USub) else not v
            if isinstance(node, ast.BoolOp):
                values = [walk(v) for v in node.values]
                return all(values) if isinstance(node.op, ast.And) else any(values)
            if isinstance(node, ast.Compare) and len(node.ops) == 1:
                a, b = walk(node.left), walk(node.comparators[0])
                op = node.ops[0]
                try:
                    return {ast.Eq: a == b, ast.NotEq: a != b}[type(op)] if isinstance(op, (ast.Eq, ast.NotEq)) else \
                        {ast.Gt: lambda: a > b, ast.GtE: lambda: a >= b, ast.Lt: lambda: a < b, ast.LtE: lambda: a <= b}[type(op)]()
                except (TypeError, KeyError):
                    raise ScriptError("runtime error") from None
            raise ScriptError("compile error")

        def assign(target: str, op: str, expr: str):
            parts = target.strip().split(".")
            if parts[0] != "ctx" or len(parts) < 2:
                raise ScriptError("compile error")
            new = value(expr)
            if parts[1] == "op" and len(parts) == 2:
                ctx["op"] = new
                return
            if parts[1] != "_source" or len(parts) < 3:
                raise ScriptError("compile error")
            holder = ctx["_source"]
            for part in parts[2:-1]:
                holder = holder.get(part) if isinstance(holder, dict) else None
                if not isinstance(holder, dict):
                    raise ScriptError("runtime error")
            if op != "=":
                holder[parts[-1]] = value(f"({target.strip()}) {op[:-1]} ({expr})")
            else:
                holder[parts[-1]] = new

        def run(block: str):
            block = block.strip()
            while block:
                m = re.match(r"if\s*\(", block)
                if m:
                    depth, at = 1, m.end()
                    while at < len(block) and depth:
                        depth += {"(": 1, ")": -1}.get(block[at], 0)
                        at += 1
                    cond, rest = block[m.end():at - 1], block[at:].lstrip()
                    then, rest = braces(rest)
                    other = None
                    if rest.lstrip().startswith("else"):
                        other, rest = braces(rest.lstrip()[4:].lstrip())
                    if value(cond):
                        run(then)
                    elif other is not None:
                        run(other)
                    block = rest.strip()
                    continue
                statement, _, block = block.partition(";")
                statement, block = statement.strip(), block.strip()
                if not statement:
                    continue
                m = re.fullmatch(r"ctx\._source((?:\.\w+)*)\.remove\(\s*(['\x22])(\w+)\2\s*\)", statement)
                if m:
                    holder = ctx["_source"]
                    for part in [p for p in m.group(1).split(".") if p]:
                        holder = holder.get(part) if isinstance(holder, dict) else None
                    if isinstance(holder, dict):
                        holder.pop(m.group(3), None)
                    continue
                m = re.fullmatch(r"([\w.]+)\s*(=|\+=|-=|\*=|/=)(?!=)\s*(.*)", statement, re.S)
                if not m or not m.group(3).strip():
                    raise ScriptError("compile error")
                assign(m.group(1), m.group(2), m.group(3))

        def braces(text: str) -> tuple:
            if not text.startswith("{"):
                statement, _, rest = text.partition(";")
                return statement, rest
            depth, at = 0, 0
            for at, ch in enumerate(text):
                depth += {"{": 1, "}": -1}.get(ch, 0)
                if depth == 0:
                    break
            return text[1:at], text[at + 1:]

        run(text)
        return ctx["_source"], ctx["op"]
