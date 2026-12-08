"""More of OpenSearch for the engine: the query_string family, term-level queries on patterns, nested fields, more
aggregations, highlighting, and a small subset of Painless for scripted updates."""
from __future__ import annotations

import ast
import base64
import copy
import datetime
import fnmatch
import math
import re
import time
from typing import Optional

from .errors import Failure, NotSimulated

WORD = re.compile(r"\w+(?:['’.]\w+)*")


class ScriptError(Exception):
    def __init__(self, kind: str):
        super().__init__(kind)
        self.kind = kind


def edit_distance(a: str, b: str, limit: int, transpositions: bool = True, prefix: int = 0) -> int:
    """Levenshtein distance with transpositions, stopped above limit. The first prefix characters must be equal."""
    if abs(len(a) - len(b)) > limit or a[:prefix] != b[:prefix]:
        return limit + 1
    prev2, prev = None, list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        row = [i]
        for j, cb in enumerate(b, 1):
            cost = min(prev[j] + 1, row[j - 1] + 1, prev[j - 1] + (ca != cb))
            if transpositions and prev2 is not None and i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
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
    tokens = re.findall(r'[\w.*]+:[\[{][^\]}]*[\]}]|"[^"]*"|\(|\)|[\[{][^\]}]*[\]}]|&&|\|\||[^\s()"]+', text)   # [a TO b} mixes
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
            return ("neg" if simple else "not", unary(field))
        if tok.startswith("+") and len(tok) > 1:
            tokens[at] = tok[1:]
            return ("must", unary(field))
        if tok == "(":
            at += 1
            node = expression(field)
            if peek() != ")":
                if simple:                                # simple_query_string never fails: a missing ) is ignored
                    return node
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

    def clauses(field=None):
        """query_string: AND makes both sides required, OR makes them optional, + and - mark one clause; plain words
        that follow each other are one text for the field's analyzer."""
        nonlocal at
        items, pending = [], None
        while peek() is not None and peek() != ")":
            tok = peek()
            if tok in ("AND", "&&", "OR", "||"):
                if not items or pending:
                    raise ValueError(tok)
                pending, at = ("and" if tok in ("AND", "&&") else "or"), at + 1
                continue
            first = tok
            node = unary(field)
            plain = node[0] == "term" and node[2] == first and node[1] == field
            occur = "default"
            if node[0] in ("not", "must"):
                occur, node = node[0], node[1]
            if pending == "and":
                if items[-1][0] != "not":
                    items[-1][0] = "must"
                occur = "must" if occur == "default" else occur
            elif pending == "or":
                if items[-1][0] == "default":
                    items[-1][0] = "should"
                occur = "should" if occur == "default" else occur
            elif plain and items and items[-1][2] and items[-1][0] == "default":
                items[-1][1] = ("text", field, items[-1][1][2] + " " + node[2])
                continue
            items.append([occur, node, plain and pending is None])
            pending = None
        if pending or not items:
            raise ValueError("operator")
        if len(items) == 1 and items[0][0] == "default":
            return items[0][1]
        return ("bool", [(occur, node) for occur, node, _ in items])

    def conjunction(field=None):
        nonlocal at
        parts = [unary(field)]
        while peek() in ("AND", "&&") or (simple and peek() == "+"):
            at += 1
            parts.append(unary(field))
        return parts[0] if len(parts) == 1 else ("and", parts)

    def expression(field=None):
        nonlocal at
        if not simple:
            return clauses(field)
        parts, explicit = [conjunction(field)], False
        while peek() is not None and peek() != ")":
            if peek() in ("OR", "||") or (simple and peek() == "|"):
                at += 1
                explicit = True
            parts.append(conjunction(field))
        return parts[0] if len(parts) == 1 else ("list" if not explicit else "or", parts)

    if simple:
        pieces = text.split("|")                       # spaces around each "|" become exactly one on each side
        for i in range(len(pieces)):
            if i:
                pieces[i] = pieces[i].lstrip()
            if i < len(pieces) - 1:
                pieces[i] = pieces[i].rstrip()
        text = " | ".join(pieces)
        tokens = re.findall(r'"[^"]*"|\(|\)|\||[^\s()"|]+', text)
    elif text.count('"') % 2:
        raise ValueError("quote")
    node = expression()
    if at != len(tokens):
        if simple:
            return node
        raise ValueError("left over")
    return node


class More:
    """Mixed into the engine."""

    # ------------------------------------------------------------------------------------------ queries
    # ------------------------------------------------------------------------------- scroll and point in time
    @staticmethod
    def _keep_alive(text):
        if not re.fullmatch(r"\d+(nanos|micros|ms|s|m|h|d)", str(text)):
            raise Failure(400, "illegal_argument_exception", f"failed to parse [{text}]", cause={
                "type": "number_format_exception", "reason": f'For input string: "{str(text)[:-1]}"'})

    def _context_missing(self, index_name=None) -> Failure:
        self._contexts = getattr(self, "_contexts", 0) + 1
        why = {"type": "search_context_missing_exception", "reason": f"No search context found for id [{self._contexts}]"}
        f = Failure(404, why["type"], why["reason"])
        if index_name is None:
            shard = {"shard": -1, "index": None, "reason": why}
            body = {"root_cause": [why], "type": "search_phase_execution_exception", "reason": "all shards failed",
                    "phase": "query", "grouped": True, "failed_shards": [shard], "caused_by": why}
        else:
            shard = {"shard": 0, "index": index_name, "node": "simulatedNode0000000000", "reason": why}
            body = {"root_cause": [why], "type": "search_phase_execution_exception", "reason": "all shards failed",
                    "phase": "query", "grouped": True, "failed_shards": [shard]}
        f.body = lambda index=None: {"error": body, "status": 404}
        return f

    def _token(self, kind: str) -> str:
        self._tokens = getattr(self, "_tokens", 0) + 1
        return base64.urlsafe_b64encode(f"simulator:{kind}:{self._tokens:08d}".encode()).decode().rstrip("=")

    @staticmethod
    def _is_token(value, kind: str) -> bool:
        try:
            text = base64.urlsafe_b64decode(str(value) + "=" * (-len(str(value)) % 4)).decode()
        except (ValueError, UnicodeDecodeError):
            return False
        return text.startswith(f"simulator:{kind}:")

    def _scroll_start(self, expression: str, body: dict, params: dict) -> dict:
        """The whole result is taken now, as a scroll reads the index as it was when the search ran."""
        self._keep_alive(params["scroll"])
        problems = []
        if body.get("from") or params.get("from"):
            problems.append("using [from] is not allowed in a scroll context")
        size = int(params.get("size", body.get("size", 10)))
        if size == 0:
            problems.append("[size] cannot be [0] in a scroll context")
        if problems:
            raise Failure(400, "action_request_validation_exception", "Validation Failed: " + "".join(
                f"{n}: {text};" for n, text in enumerate(problems, 1)))
        rest = {k: v for k, v in params.items() if k not in ("scroll", "size")}
        full = self._run_search(expression, {**body, "size": 10000}, rest)
        token = self._token("scroll")
        if not hasattr(self, "scrolls"):
            self.scrolls = {}
        self.scrolls[token] = {"hits": full["hits"]["hits"], "at": size, "size": size, "answer": full}
        first = {k: v for k, v in full.items() if k != "hits"}
        return {"_scroll_id": token, **first, "hits": {**full["hits"], "hits": full["hits"]["hits"][:size]}}

    def _scroll(self, method: str, parts: list, params: dict, body: dict) -> tuple:
        scrolls = self.__dict__.setdefault("scrolls", {})
        given = body.get("scroll_id", params.get("scroll_id", parts[2] if len(parts) > 2 else None))
        if method == "DELETE":
            ids = list(scrolls) if given == "_all" else (given if isinstance(given, list) else [given])
            freed = sum(1 for i in ids if not (scrolls.pop(i, None) or {"done": True}).get("done"))  # a scroll read to its end is gone
            return (200 if freed or given == "_all" else 404), {"succeeded": True, "num_freed": freed}
        if given is None:
            raise Failure(400, "action_request_validation_exception", "Validation Failed: 1: scrollId is missing;")
        if body.get("scroll", params.get("scroll")) is not None:
            self._keep_alive(body.get("scroll", params.get("scroll")))
        if not self._is_token(given, "scroll"):
            raise Failure(400, "illegal_argument_exception", "Cannot parse scroll id")
        renew = body.get("scroll", params.get("scroll")) is not None
        state = scrolls.get(given)
        if state is None:
            raise self._context_missing()
        page = state["hits"][state["at"]:state["at"] + state["size"]]
        state["at"] += state["size"]
        state["done"] = not page
        full = state["answer"]
        out = {**({"_scroll_id": given} if renew else {}), **{k: v for k, v in full.items() if k not in ("hits", "aggregations")}}
        out["hits"] = {**full["hits"], "hits": page}
        return 200, out

    def _pit_open(self, expression: str, params: dict) -> dict:
        if params.get("keep_alive") is None:
            raise Failure(400, "action_request_validation_exception", "Validation Failed: 1: keep alive not specified;")
        self._keep_alive(params["keep_alive"])
        ix, flt = self._target(expression, params)
        token = self._token("pit")
        self.__dict__.setdefault("pits", {})[token] = {"index": copy.deepcopy(ix), "filter": flt, "name": ix.name}
        return {"pit_id": token, "_shards": {"total": 1, "successful": 1, "skipped": 0, "failed": 0},
                "creation_time": int(time.time() * 1000)}

    def _pit_version(self, token):
        """3.x reads the version at the start of a point-in-time id first: a made-up id names a version it refuses."""
        if self.major < (3, 0) or not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]*={0,2}", token):
            return None                               # not base64 at all: an invalid id, as before
        import base64
        try:
            raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        except ValueError:
            return None
        number = shift = 0
        for at, byte in enumerate(raw[:5]):
            number |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                break
        else:
            return None
        if number & 0x08000000:
            return None
        return Failure(500, "unsupported_version_exception", f"Unsupported version [ES {number // 1000000 % 100}."
                                                             f"{number // 10000 % 100}.{number // 100 % 100}]")

    def _pit_search(self, body: dict, params: dict) -> dict:
        pit = body["pit"]
        token = pit.get("id") if isinstance(pit, dict) else None
        if not self._is_token(token, "pit") and self._pit_version(token):
            raise self._pit_version(token)
        if not self._is_token(token, "pit"):
            raise Failure(400, "illegal_argument_exception", f"invalid id: [{token}]")
        state = self.__dict__.setdefault("pits", {}).get(token)
        if state is None:
            raise self._context_missing(self.__dict__.get("pits_closed", {}).get(token))
        if isinstance(pit, dict) and pit.get("keep_alive") is not None:
            self._keep_alive(pit["keep_alive"])
        rest = {k: v for k, v in body.items() if k != "pit"}
        self._validate_query(rest.get("query"))
        if state["filter"] is not None:
            rest["query"] = {"bool": {"must": [rest.get("query") or {"match_all": {}}], "filter": [state["filter"]]}}
        out = self._search(state["index"], rest, params)
        return {"pit_id": token, **out}

    def _pit_delete(self, method: str, parts: list, body: dict) -> tuple:
        pits = self.__dict__.setdefault("pits", {})
        closed = self.__dict__.setdefault("pits_closed", {})
        if method == "GET" and parts[2:3] == ["_all"]:
            return 200, {"pits": [{"pit_id": k, "creation_time": 0, "keep_alive": 60000} for k in pits]}
        if method != "DELETE":
            raise NotSimulated(f"{method} /{'/'.join(parts)} is not simulated")
        ids = list(pits) if parts[2:3] == ["_all"] else body.get("pit_id") or []
        ids = ids if isinstance(ids, list) else [ids]
        for token in ids:
            if not self._is_token(token, "pit") and self._pit_version(token):
                raise self._pit_version(token)
            if not self._is_token(token, "pit"):
                raise Failure(400, "illegal_argument_exception", f"invalid id: [{token}]")
        out = []
        for token in ids:
            state = pits.pop(token, None)
            if state is not None:
                closed[token] = state["name"]
            out.append({"successful": state is not None, "pit_id": token})
        return 200, {"pits": out}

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
        if kind == "bool":
            must, should, nots = [], [], []
            for occur, child in node[1]:
                built = self._qs_node(ix, child, fields, operator)
                if occur == "default":
                    occur = "must" if operator == "and" else "should"
                {"must": must, "should": should, "not": nots}[occur].append(built)
            return {"bool": {"must": must, "should": should, "must_not": nots,
                             "minimum_should_match": 0 if must or not should else 1}}
        if kind == "neg":
            return {"bool": {"must_not": [self._qs_node(ix, node[1], fields, operator)]}}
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
            if ftype not in ("text", "keyword") and not node[1] and kind not in ("term", "text"):
                continue                                      # a default field of another type takes plain terms only
            if kind == "range":
                clauses.append({"range": {f: dict(node[2])}})
            elif kind == "phrase":
                clauses.append({"match_phrase": {f: node[2]}} if ftype == "text" else {"term": {f: node[2]}})
            elif kind == "prefix":
                clauses.append({"prefix": {f: node[2].lower() if ftype == "text" else node[2]}})
            elif kind == "wildcard":
                clauses.append({"wildcard": {f: node[2].lower() if ftype == "text" else node[2]}})
            elif kind == "text":
                if ftype in ("text", "keyword"):
                    clauses.append({"match": {f: {"query": node[2], "operator": operator}}})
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

    def _function_score(self, ix, spec: dict) -> dict:
        """function_score with weight, field_value_factor and filters; decay, random and script functions are refused."""
        from .engine import FIELDDATA, float32, parsing
        single = [k for k in ("weight", "field_value_factor", "random_score", "script_score", "gauss", "exp", "linear")
                  if k in spec]
        if "functions" in spec and single:
            raise parsing("failed to parse [function_score] query. [you can either define [functions] array or a single "
                          f"function, not both. already found [functions] array, now encountering [{single[0]}].]")
        modes = {"score_mode": ("multiply", "sum", "avg", "first", "max", "min"),
                 "boost_mode": ("multiply", "replace", "sum", "avg", "max", "min")}
        for key, allowed in modes.items():
            if str(spec.get(key, "multiply")).lower() not in allowed:
                where = "FunctionScoreQuery.ScoreMode" if key == "score_mode" else "CombineFunction"
                raise Failure(400, "illegal_argument_exception", "No enum constant org.opensearch.common.lucene.search."
                              f"function.{where}.{str(spec[key]).upper()}")
        functions = spec.get("functions")
        if functions is None:
            functions = [{k: spec[k] for k in single}] if single else []
        for f in functions:
            for k in f:
                if k in ("random_score", "script_score", "gauss", "exp", "linear"):
                    raise NotSimulated(f"function_score function [{k}] is not simulated")
            factor = f.get("field_value_factor")
            if factor is not None:
                mapped = ix.field(factor.get("field"))
                if mapped is None and factor.get("missing") is None:
                    why = f"Unable to find a field mapper for field [{factor.get('field')}]. No 'missing' value defined."
                    fail = Failure(400, "exception", why)
                    inner = {"type": "exception", "reason": why}
                    fail.body = lambda index=None, inner=inner, why=why: {"error": {
                        "root_cause": [inner], "type": "search_phase_execution_exception", "reason": "all shards failed",
                        "phase": "query", "grouped": True, "failed_shards": [{
                            "shard": 0, "index": ix.name, "node": "simulatedNode0000000000", "reason": {
                                "type": "query_shard_exception", "reason": "failed to create query: " + why,
                                "index": ix.name, "index_uuid": ix.uuid, "caused_by": inner}}],
                        "caused_by": inner}, "status": 400}
                    raise fail
                if mapped is not None and mapped.get("type") == "text":
                    why = FIELDDATA.format(factor["field"])
                    raise Failure(400, "query_shard_exception", "failed to create query: " + why, in_search=True,
                                  cause={"type": "illegal_argument_exception", "reason": why})
        base = self._query(ix, spec.get("query") or {"match_all": {}})
        filters = [None if f.get("filter") is None else self._query(ix, f["filter"]) for f in functions]
        score_mode = str(spec.get("score_mode", "multiply")).lower()
        boost_mode = str(spec.get("boost_mode", "multiply")).lower()

        def value(f: dict, doc: dict) -> float:
            out = 1.0
            factor = f.get("field_value_factor")
            if factor is not None:
                found = [v for v in doc["fields"].get(factor["field"]) or [] if isinstance(v, (int, float))]
                if found:
                    raw = float(found[0])
                elif factor.get("missing") is not None:
                    raw = float(factor["missing"])
                else:
                    why = {"type": "exception", "reason": f"Missing value for field [{factor['field']}]"}
                    fail = Failure(500, "exception", why["reason"])
                    fail.body = lambda index=None: {"error": {
                        "root_cause": [why], "type": "search_phase_execution_exception", "reason": "all shards failed",
                        "phase": "query", "grouped": True, "failed_shards": [{
                            "shard": 0, "index": ix.name, "node": "simulatedNode0000000000", "reason": why}]}, "status": 500}
                    raise fail
                x = raw * float(factor.get("factor", 1))
                how = str(factor.get("modifier", "none")).lower()
                try:
                    out = {"none": lambda: x, "log": lambda: math.log10(x), "log1p": lambda: math.log10(x + 1),
                           "log2p": lambda: math.log10(x + 2), "ln": lambda: math.log(x), "ln1p": lambda: math.log1p(x),
                           "ln2p": lambda: math.log(x + 2), "square": lambda: x * x, "sqrt": lambda: math.sqrt(x),
                           "reciprocal": lambda: 1.0 / x}[how]()
                except ZeroDivisionError:
                    out = float("inf")
                except ValueError:
                    out = float("-inf") if x == 0 else float("nan")
                except KeyError:
                    raise Failure(400, "illegal_argument_exception", "No enum constant org.opensearch.common.lucene.search."
                                  f"function.FieldValueFactorFunction.Modifier.{how.upper()}") from None
                if out < 0 or math.isnan(out):
                    shown = "-Infinity" if out == float("-inf") else "NaN" if math.isnan(out) else repr(out)
                    hint = f"; consider using {how}1p or {how}2p instead of {how} to avoid negative scores" \
                        if how in ("ln", "log") else ""
                    raise Failure(400, "illegal_argument_exception", "field value function must not produce negative scores, "
                                  f"but got: [{shown}] for field value: [{raw}]{hint}", in_search=True)
                out = min(out, 3.4028234663852886e38)
            return out

        out = {}
        for i, score in base.items():
            doc = ix.docs[i]
            got = [(value(f, doc), float(f.get("weight", 1.0))) for f, allowed in zip(functions, filters)
                   if allowed is None or i in allowed]
            if not got:
                factor = 1.0
            elif score_mode == "first":
                factor = got[0][0] * got[0][1]
            elif score_mode == "avg":
                factor = sum(v * w for v, w in got) / sum(w for _, w in got)
            else:
                each = [v * w for v, w in got]
                factor = {"sum": sum, "max": max, "min": min, "multiply": math.prod}[score_mode](each)
            factor = min(float32(factor) if factor < 3.4e38 else factor, float(spec.get("max_boost", 3.4028234663852886e38)))
            total = {"multiply": score * factor, "replace": factor, "sum": score + factor, "avg": (score + factor) / 2,
                     "max": max(score, factor), "min": min(score, factor)}[boost_mode]
            total = min(total * float(spec.get("boost", 1.0)), 3.4028234663852886e38)
            if spec.get("min_score") is None or total >= spec["min_score"]:
                out[i] = float32(total)
        return out

    def _query_more(self, ix, name: str, spec) -> Optional[dict]:
        from .engine import Failure, bad, float32, parsing
        if name == "function_score":
            return self._function_score(ix, spec)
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
            words = [w for w in ix.terms(ix.field(field) or {}, str(options.get("query", "")), True, options.get("analyzer"))
                     if w != "\x00"]
            kind = (ix.field(field) or {}).get("type")
            if name == "match_phrase_prefix" and kind is not None and kind != "text":
                why = f"Can only use phrase prefix queries on text fields - not on [{field}] which is of type [{kind}]"
                raise Failure(400, "query_shard_exception", "failed to create query: " + why, in_search=True,
                              cause={"type": "illegal_state_exception", "reason": why})
            if not words or kind != "text":
                return {}
            head, last = words[:-1], words[-1]
            slop = int(options.get("slop", 0))
            need = len(words) if str(options.get("operator", "or")).lower() == "and" else \
                self._minimum(options.get("minimum_should_match"), len(words), 1)
            out = {}
            for i, d in ix.docs.items():
                for v in d["fields"].get(field) or []:
                    if name == "match_bool_prefix":
                        found = sum(1 for w in head if w in v) + (1 if any(t.startswith(last) for t in v) else 0)
                        if found >= need:
                            out[i] = 1.0
                        continue
                    for p in range(len(v)):
                        at, moved, ok = p, 0, True
                        for n, w in enumerate(head + [last]):
                            spots = [q for q in range(at, len(v))
                                     if (v[q].startswith(last) if n == len(head) else v[q] == w)]
                            if not spots or (n == 0 and spots[0] != p):
                                ok = False
                                break
                            moved += spots[0] - at
                            at = spots[0] + 1
                        if ok and moved <= slop:
                            out[i] = 1.0
                            break
            if name == "match_bool_prefix" and out:     # a bool of the whole words (BM25) and the prefix (constant)
                boost = float(options.get("boost", 1.0))
                per = [self._term_score(ix, field, w, True, boost) for w in head]
                scored = {}
                for i in out:
                    total = sum(p_[i] for p_ in per if i in p_)
                    if any(tok.startswith(last) for v in ix.docs[i]["fields"].get(field) or [] for tok in v
                           if isinstance(tok, str)):
                        total += boost
                    scored[i] = float32(total)
                return scored
            if name == "match_phrase_prefix" and out and not slop:
                return self._phrase_prefix_scores(ix, field, head, last, list(out), float(options.get("boost", 1.0)))
            return out
        if name == "fuzzy":
            field, value = self._one_field(name, spec)
            options = value if isinstance(value, dict) else {"value": value}
            term = str(options.get("value"))
            limit = fuzziness(options.get("fuzziness"), term)
            out = {}
            for i, d in ix.docs.items():
                for v in d["fields"].get(field) or []:
                    if any(edit_distance(term, t, limit, options.get("transpositions", True) is not False,
                                         int(options.get("prefix_length", 0))) <= limit
                           for t in (v if isinstance(v, list) else [str(v)])):
                        out[i] = float32(options.get("boost", 1.0))
            return out
        if name == "regexp":
            field, value = self._one_field(name, spec)
            options = value if isinstance(value, dict) else {"value": value}
            try:
                lucene = re.sub(r"(?<!\\)[\^$]", lambda found: "\\" + found.group(), str(options.get("value")))
                rx = re.compile(lucene, re.S | (re.I if options.get("case_insensitive") else 0))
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
            limit = int(ix.settings.get("query.max_nested_depth", 20 if self.major >= (3, 0) else 2 ** 31 - 1)) \
                if hasattr(ix, "settings") else 20

            def depth(q) -> int:
                if isinstance(q, dict):
                    return max([(1 if k == "nested" else 0) + depth(v) for k, v in q.items()] or [0])
                if isinstance(q, list):
                    return max([depth(v) for v in q] or [0])
                return 0
            if depth({"nested": spec}) > limit:
                why = (f"The depth of Nested Query is [{depth({'nested': spec})}] has exceeded the allowed maximum of "
                       f"[{limit}]. This maximum can be set by changing the [index.query.max_nested_depth] index level setting.")
                raise Failure(400, "query_shard_exception", "failed to create query: " + why, in_search=True,
                              cause={"type": "illegal_argument_exception", "reason": why})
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
            if spec.get("inner_hits") is not None:
                self._inner_hits(ix, path, spec["inner_hits"], view, owner, scores)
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

    def _inner_hits(self, ix, path: str, opt: dict, view, owner: dict, scores: dict):
        """Keep, for every parent, the nested objects that matched: the search adds them to its hits."""
        from .engine import Index
        per: dict = {}
        for key in scores:
            per.setdefault(owner[key], []).append(key)
        source = opt.get("_source")
        if isinstance(source, (list, str)):
            source = {"includes": source if isinstance(source, list) else [source]}
        if isinstance(source, dict):
            source = {k: [p[len(path) + 1:] if p.startswith(path + ".") else p for p in ([v] if isinstance(v, str) else v)]
                      for k, v in source.items()}
        store = self.__dict__.setdefault("_inner", {})
        for parent, keys in per.items():
            small = Index("", {})
            small.properties, small.analysis = view.properties, getattr(view, "analysis", {})
            small.docs = {k: view.docs[k] for k in keys}
            body = {"size": opt.get("size", 3), "from": opt.get("from", 0)}
            if opt.get("sort") is not None:
                body["sort"] = opt["sort"]
            if source is not None:
                body["_source"] = source
            found = self._search(small, body, {})["hits"]
            by_offset = {view.docs[k]["offset"]: k for k in keys}
            hits = []
            for hit, key in zip(found["hits"], self._last_page):
                row = {"_index": hit["_index"], "_id": hit["_id"], "_nested": {"field": path, "offset": view.docs[key]["offset"]},
                       "_score": scores[key] if opt.get("sort") is None else None}
                row.update({k: v for k, v in hit.items() if k not in ("_index", "_id", "_score")})
                hits.append(row)
            if opt.get("sort") is None:
                order = sorted(by_offset.values(), key=lambda k: (-scores[k], view.docs[k]["offset"]))
                start = opt.get("from", 0)
                page = order[start:start + opt.get("size", 3)]
                hits = [{"_index": view.docs[k]["_index"], "_id": view.docs[k]["_id"],
                         "_nested": {"field": path, "offset": view.docs[k]["offset"]}, "_score": scores[k],
                         **({} if source is False else {"_source": self._source(view.docs[k]["source"], source)})} for k in page]
            store.setdefault(parent, {})[opt.get("name", path)] = {"hits": {
                "total": {"value": len(keys), "relation": "eq"},
                "max_score": max(scores[k] for k in keys) if opt.get("sort") is None else None, "hits": hits}}

    def _phrase_prefix_scores(self, ix, field: str, head: list, last: str, ids: list, boost: float) -> dict:
        """BM25 of a phrase whose last word stands for every indexed term it begins (Lucene's MultiPhraseQuery: the
        document frequencies of those terms add up for that position)."""
        import math as _math

        from .engine import GAP, K1, B, float32, norm_length
        expansions = sorted({tok for d in ix.docs.values() for v in d["fields"].get(field) or [] for tok in v
                             if isinstance(tok, str) and tok != GAP and tok.startswith(last)})[:50]
        count, avg = self._stats(ix, field)

        def df(words):
            return sum(1 for d in ix.docs.values() if any(w in v for v in d["fields"].get(field) or [] for w in words))
        idf = sum(_math.log(1 + (count - df([w]) + 0.5) / (df([w]) + 0.5)) for w in head)
        many = min(sum(df([w]) for w in expansions), count)
        idf += _math.log(1 + (count - many + 0.5) / (many + 0.5))
        out = {}
        for i in ids:
            freq, length = 0, 0
            for v in ix.docs[i]["fields"].get(field) or []:
                length += len(v) - v.count(GAP)
                for p in range(len(v) - len(head)):
                    if all(v[p + n] == w for n, w in enumerate(head)) and v[p + len(head)] in expansions:
                        freq += 1
            if freq:
                out[i] = float32(boost * idf * self._kp * freq / (freq + K1 * (1 - B + B * norm_length(length) / avg)))
        return out

    def _nested_view(self, ix, path: str, ids: list) -> tuple:
        """The objects of a nested field as documents of their own: (index of them, {their key: parent id})."""
        from .engine import Index
        view, owner = Index("", {}), {}
        view.properties = ix.properties
        def count(obj, rest: str) -> int:
            """How many objects a nested path below this object holds."""
            at = [obj]
            for part in rest.split("."):
                nxt = []
                for x in at:
                    v = x.get(part) if isinstance(x, dict) else None
                    nxt += [y for y in (v if isinstance(v, list) else [v]) if isinstance(y, dict)]
                at = nxt
            return len(at)
        for i in ids:
            deeper = {p_: list(v) for p_, v in (ix.docs[i].get("nested") or {}).items() if p_.startswith(path + ".")}
            for n, fields in enumerate((ix.docs[i].get("nested") or {}).get(path) or []):
                key = f"{i}\x00{path}\x00{n}"
                found = ix.docs[i]["source"]
                for part in path.split("."):
                    found = found.get(part) if isinstance(found, dict) else None
                found = found if isinstance(found, list) else [found]
                view.docs[key] = {"source": found[n] if n < len(found) and isinstance(found[n], dict) else {},
                                  "fields": fields, "version": 1, "seq": 0, "order": 0, "_id": ix.docs[i].get("_id", i),
                                  "_index": ix.docs[i].get("_index", ix.name), "offset": n}
                own = {}                                  # the nested objects inside this one, for a nested query in it
                for sub, items in deeper.items():
                    take = count(view.docs[key]["source"], sub[len(path) + 1:])
                    own[sub], deeper[sub] = items[:take], items[take:]
                if own:
                    view.docs[key]["nested"] = own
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
                        "reverse_nested", "percentile_ranks",
                        "sum_bucket", "avg_bucket", "max_bucket", "min_bucket", "composite")

    def _agg_more(self, ix, name: str, kind: str, opt, sub, ids: list, bucket) -> Optional[dict]:
        from .engine import bad
        if kind == "global":
            return bucket(list(ix.docs))
        if kind == "filters":
            given = opt.get("filters") or {}
            queries = list(given.values()) if isinstance(given, dict) else list(given)
            sets = [set(self._query(ix, q)) for q in queries]
            rows = [bucket([i for i in ids if i in found]) for found in sets]
            other = opt.get("other_bucket_key") or ("_other_" if opt.get("other_bucket") else None)
            if other:
                rows.append(bucket([i for i in ids if not any(i in found for found in sets)]))
            if isinstance(given, dict):
                return {"buckets": dict(zip(list(given) + ([other] if other else []), rows))}
            return {"buckets": rows}
        if kind == "top_hits":
            body = {"query": {"ids": {"values": [ix.docs[i].get("_id", i) for i in ids]}}, "size": opt.get("size", 3)}
            for key in ("sort", "_source", "from"):
                if opt.get(key) is not None:
                    body[key] = opt[key]
            return {"hits": self._search(ix, body, {})["hits"]}
        if kind == "nested":
            view, owner = self._nested_view(ix, opt.get("path"), ids)
            view.parent = (ix, owner)
            row = {"doc_count": len(view.docs)}
            if sub:
                row.update(self._aggs(view, sub, list(view.docs)))
            return row
        if kind == "reverse_nested":
            if getattr(ix, "parent", None) is None:
                raise Failure(400, "search_phase_execution_exception", f"Reverse nested aggregation [{name}] can only be used "
                              "inside a [nested] aggregation")
            parent, owner = ix.parent
            back = list(dict.fromkeys(owner[i] for i in ids))
            row = {"doc_count": len(back)}
            if sub:
                row.update(self._aggs(parent, sub, back))
            return row
        if kind == "composite":
            sources = opt.get("sources") or []
            names = [next(iter(s)) for s in sources]
            fields = [next(iter(s.values())).get("terms", {}).get("field") for s in sources]
            if any(f is None for f in fields):
                from .engine import NotSimulated
                raise NotSimulated("composite sources other than terms are not simulated")
            import functools
            options = [next(iter(s.values())).get("terms", {}) for s in sources]
            groups: dict = {}
            for i in ids:
                values = [(ix.docs[i]["fields"].get(f) or [None]) for f in fields]
                if any(v == [None] and not o.get("missing_bucket") for v, o in zip(values, options)):
                    continue
                key = tuple(v[0] for v in values)
                groups.setdefault(key, []).append(i)

            def compare(a, b):                                # a missing value is the smallest one
                for x, y, o in zip(a, b, options):
                    if x == y:
                        continue
                    less = x is None or (y is not None and x < y)
                    way = -1 if less else 1
                    return -way if str(o.get("order", "asc")).lower() == "desc" else way
                return 0
            keys = sorted(groups, key=functools.cmp_to_key(compare))
            after = opt.get("after")
            if after:
                edge = tuple(after.get(n) for n in names)
                keys = [k for k in keys if compare(k, edge) > 0]
            page = keys[:opt.get("size", 10)]
            out = {"buckets": [bucket(groups[k], key=dict(zip(names, k))) for k in page]}
            return {"after_key": dict(zip(names, page[-1])), **out} if page else out
        pairs = self._values(ix, ids, opt["field"]) if opt.get("field") else []
        if kind in ("percentiles", "percentile_ranks", "extended_stats"):
            pairs = self._with_missing(ix, ids, opt, pairs)
        spec = ix.field(opt.get("field", "")) or {}
        numbers = sorted(float(v) for _, v in pairs if not isinstance(v, str))
        if kind == "percentiles":
            values = {}
            for q in opt.get("percents") or [1, 5, 25, 50, 75, 95, 99]:
                if not numbers:
                    values[str(float(q))] = None
                    continue
                if self.major >= (3, 0):             # t-digest 3.3 (3.x): single values are not interpolated
                    values[str(float(q))] = numbers[min(int(math.floor(q / 100 * len(numbers))), len(numbers) - 1)]
                    continue
                at = min(max(q / 100 * len(numbers) - 0.5, 0), len(numbers) - 1)
                low = int(math.floor(at))
                high = min(low + 1, len(numbers) - 1)
                values[str(float(q))] = numbers[low] + (at - low) * (numbers[high] - numbers[low])
            if opt.get("keyed") is False:
                return {"values": [{"key": float(k), "value": v} for k, v in values.items()]}
            return {"values": values}
        if kind == "percentile_ranks":
            def rank(x: float):
                """The share of values below x, as a t-digest of single values interpolates it."""
                n = len(numbers)
                if not n:
                    return None
                if self.major < (3, 0) and n > 1 and x >= (numbers[-2] + numbers[-1]) / 2:
                    return 100.0                      # t-digest 3.2 (AVL tree): past the last midpoint ranks at 100
                if self.major >= (3, 0):          # t-digest 3.3: each value sits at the middle of its own slot
                    if x < numbers[0]:
                        return 0.0
                    if x > numbers[-1]:
                        return 100.0
                    same = [k for k, v in enumerate(numbers) if v == x]
                    if same:
                        return (sum(same) / len(same) + 0.5) / n * 100
                    k = max(k for k, v in enumerate(numbers) if v < x)
                    return (k + 0.5 + (x - numbers[k]) / (numbers[k + 1] - numbers[k])) / n * 100
                if n == 1:
                    return 0.0 if x < numbers[0] else 100.0
                left = right = (numbers[1] - numbers[0]) / 2
                for at in range(n):
                    if at:
                        left = right
                        right = (numbers[at + 1] - numbers[at]) / 2 if at + 1 < n else left
                    low, high = numbers[at] - left, numbers[at] + right
                    if x < high:
                        part = (x - low) / (high - low) if high > low else 0.5
                        return max(0.0, (at + part) / n * 100)
                return 100.0
            values = {str(float(v)): rank(float(v)) for v in opt.get("values") or []}
            if opt.get("keyed") is False:
                return {"values": [{"key": float(k), "value": v} for k, v in values.items()]}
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
            nan = None if n > 1 else "NaN"                    # one value has no sampling variance: the node prints NaN
            sigma = float(opt.get("sigma", 2))
            dev, dev_s = math.sqrt(max(var, 0.0)), (math.sqrt(sampling) if sampling is not None else None)
            return {"count": n, "min": numbers[0], "max": numbers[-1], "avg": avg, "sum": total, "sum_of_squares": squares,
                    "variance": var, "variance_population": var, "variance_sampling": sampling if n > 1 else nan, "std_deviation": dev,
                    "std_deviation_population": dev, "std_deviation_sampling": dev_s if n > 1 else nan,
                    "std_deviation_bounds": {"upper": avg + sigma * dev, "lower": avg - sigma * dev,
                                             "upper_population": avg + sigma * dev, "lower_population": avg - sigma * dev,
                                             "upper_sampling": nan if dev_s is None else avg + sigma * dev_s,
                                             "lower_sampling": nan if dev_s is None else avg - sigma * dev_s}}
        if kind in ("date_histogram", "date_range") and opt.get("field") and spec.get("type") != "date":
            raise bad(f"Field [{opt['field']}] of type [{spec.get('type')}] is not supported for aggregation [{kind}]",
                      in_search=True)
        if kind == "date_range":
            rows = []
            for r in opt.get("ranges") or []:
                from .engine import date_math
                lo = date_math(r["from"]) if r.get("from") is not None else None
                hi = date_math(r["to"]) if r.get("to") is not None else None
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
            if isinstance(order, list):
                order = order[0] if order else {"_key": "asc"}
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
            gaps = opt.get("gap_policy", "skip")
            buckets = [b for b in (out.get(first) or {}).get("buckets") or []
                       if b["doc_count"] or gaps != "skip"]            # gap_policy skip: empty buckets are left out
            for b in buckets:
                v = b["doc_count"] if metric in ("", "_count") else (b.get(metric) or {}).get("value")
                if v is not None:
                    values.append(float(v))
            if kind == "sum_bucket":
                out[name] = {"value": float(sum(values))}
            elif kind == "avg_bucket":
                out[name] = {"value": sum(values) / len(values) if values else None}
            else:
                best = (max if kind == "max_bucket" else min)(values) if values else None
                keys = [str(b.get("key_as_string", b.get("key"))) for b in buckets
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
            if name == "wildcard":                        # the indexed terms the pattern matches
                rx = re.compile("".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in str(text)), re.S)
                seen = {tok for d in ix.docs.values() for v in d["fields"].get(field) or []
                        for tok in (v if isinstance(v, list) else [v]) if isinstance(tok, str)}
                out.setdefault(field, set()).update(tok for tok in seen if rx.fullmatch(tok))
            elif name in ("prefix", "match_phrase_prefix", "match_bool_prefix"):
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
                        tail = rest.lstrip()[4:].lstrip()
                        if re.match(r"if\s*\(", tail):          # else if: the rest of the chain is the other branch
                            other, rest = chain(tail)
                        else:
                            other, rest = braces(tail)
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

        def chain(text: str) -> tuple:
            """(an if statement with all its else branches, what follows it)"""
            m = re.match(r"if\s*\(", text)
            depth, at = 1, m.end()
            while at < len(text) and depth:
                depth += {"(": 1, ")": -1}.get(text[at], 0)
                at += 1
            _, rest = braces(text[at:].lstrip())
            if rest.lstrip().startswith("else"):
                tail = rest.lstrip()[4:].lstrip()
                if re.match(r"if\s*\(", tail):
                    _, rest = chain(tail)
                else:
                    _, rest = braces(tail)
            return text[:len(text) - len(rest)], rest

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
