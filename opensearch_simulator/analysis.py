"""Text analysis: the built-in analyzers, and custom analyzers and normalizers made of a tokenizer and token filters."""
from __future__ import annotations

import re
import unicodedata

from .errors import Failure, NotSimulated, bad

GAP = "\x00"                 # stands in a token list for a position whose token a filter removed (a stop word)
ENGLISH_STOP = frozenset("a an and are as at be but by for if in into is it no not of on or such that the their then there "
                         "these they this to was will with".split())
FOLD = {"ß": "ss", "æ": "ae", "Æ": "AE", "ø": "o", "Ø": "O", "đ": "d", "Đ": "D", "ł": "l", "Ł": "L", "œ": "oe", "Œ": "OE",
        "þ": "th", "Þ": "TH", "ð": "d", "Ð": "D"}
TOKENIZERS = {"standard": r"\w+(?:['’.]\w+)*", "whitespace": r"\S+", "letter": r"[^\W\d_]+", "lowercase": r"[^\W\d_]+"}
BUILT_IN = {"standard": ("standard", ["lowercase"]), "simple": ("lowercase", []), "whitespace": ("whitespace", []),
            "keyword": ("keyword", []), "stop": ("lowercase", ["stop"])}
FILTERS = ("lowercase", "uppercase", "asciifolding", "trim", "stop", "edge_ngram", "ngram", "reverse", "truncate", "unique",
           "length")
IN_NORMALIZER = ("lowercase", "uppercase", "asciifolding", "trim")
OTHER_FILTERS = ("stemmer", "snowball", "porter_stem", "kstem", "synonym", "synonym_graph", "shingle", "word_delimiter",
                 "word_delimiter_graph", "phonetic", "elision", "pattern_replace", "keyword_marker", "classic", "apostrophe",
                 "cjk_bigram", "cjk_width", "decimal_digit", "fingerprint", "remove_duplicates", "stemmer_override")


def fold(text: str) -> str:
    out = []
    for ch in text:
        if ch in FOLD:
            out.append(FOLD[ch])
        else:
            out.append("".join(c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.combining(c)) or ch)
    return "".join(out)


def tokenize(name: str, text: str) -> list:
    """[(token, start, end, type, position)]"""
    if name == "keyword":
        return [(text, 0, len(text), "word", 0)]
    if name not in TOKENIZERS:
        if name in ("ngram", "edge_ngram", "pattern", "path_hierarchy", "uax_url_email", "classic", "char_group",
                    "simple_pattern", "simple_pattern_split", "thai"):
            raise NotSimulated(f"tokenizer [{name}] is not simulated")
        raise bad(f"failed to find global tokenizer under [{name}]")
    out = []
    for position, m in enumerate(re.finditer(TOKENIZERS[name], text)):
        word = m.group()
        kind = "word"
        if name == "standard":
            kind = "<NUM>" if re.fullmatch(r"[\d.,]+", word) else "<ALPHANUM>"
        out.append((word.lower() if name == "lowercase" else word, m.start(), m.end(), kind, position))
    return out


def apply_filter(spec: dict, stream: list) -> list:
    kind = spec["type"]
    if kind == "lowercase":
        return [(t.lower(), *rest) for t, *rest in stream]
    if kind == "uppercase":
        return [(t.upper(), *rest) for t, *rest in stream]
    if kind == "asciifolding":
        return [(fold(t), *rest) for t, *rest in stream]
    if kind == "trim":
        return [(t.strip(), *rest) for t, *rest in stream]
    if kind == "reverse":
        return [(t[::-1], *rest) for t, *rest in stream]
    if kind == "truncate":
        return [(t[:int(spec.get("length", 10))], *rest) for t, *rest in stream]
    if kind == "length":
        low, high = int(spec.get("min", 0)), int(spec.get("max", 2 ** 31 - 1))
        return [row for row in stream if low <= len(row[0]) <= high]
    if kind == "unique":
        seen, out = set(), []
        for row in stream:
            if row[0] not in seen:
                seen.add(row[0])
                out.append(row)
        return out
    if kind == "stop":
        words = spec.get("stopwords", "_english_")
        words = ENGLISH_STOP if words == "_english_" else set() if words == "_none_" else \
            set(words if isinstance(words, list) else [words])
        if any(isinstance(w, str) and w.startswith("_") and w.endswith("_") for w in words):
            raise NotSimulated("stop word lists other than _english_ are not simulated")
        fold_case = str(spec.get("ignore_case", "false")).lower() == "true"
        return [row for row in stream if (row[0].lower() if fold_case else row[0]) not in words]
    if kind in ("edge_ngram", "ngram"):
        low = int(spec.get("min_gram", 1))
        high = int(spec.get("max_gram", 2))
        out = []
        for t, *rest in stream:
            if kind == "edge_ngram":
                out += [(t[:n], *rest) for n in range(low, min(high, len(t)) + 1)]
            else:
                out += [(t[a:a + n], *rest) for a in range(len(t)) for n in range(low, high + 1) if a + n <= len(t)]
        return out
    raise NotSimulated(f"token filter [{kind}] is not simulated")


def check_filter(name, defs: dict, owner: str) -> dict:
    """The definition of a filter named in an analyzer: one of the index, a built-in one, or one given in place."""
    if isinstance(name, dict):
        spec = name
    elif name in (defs.get("filter") or {}):
        spec = defs["filter"][name]
    elif name in FILTERS:
        spec = {"type": name}
    elif name in OTHER_FILTERS:
        raise NotSimulated(f"token filter [{name}] is not simulated")
    else:
        raise bad(f"{owner} failed to find filter under name [{name}]" if owner else
                  f"failed to find global filter under [{name}]")
    if spec.get("type") not in FILTERS:
        if spec.get("type") in OTHER_FILTERS:
            raise NotSimulated(f"token filter [{spec.get('type')}] is not simulated")
        raise bad(f"Unknown filter type [{spec.get('type')}] for [{name}]")
    return spec


def chain(name: str, defs: dict) -> tuple:
    """(tokenizer, [filter definitions]) for an analyzer name."""
    custom = (defs.get("analyzer") or {}).get(name)
    if custom is not None:
        kind = custom.get("type", "custom")
        if kind in BUILT_IN:                              # a built-in analyzer with options: "stop" with its own words
            tokenizer, filters = BUILT_IN[kind]
            return tokenizer, [({"type": f, **{k: v for k, v in custom.items() if k != "type"}} if f == "stop" else {"type": f})
                               for f in filters]
        if kind != "custom":
            raise NotSimulated(f"analyzer type [{kind}] is not simulated")
        return custom.get("tokenizer", "standard"), [check_filter(f, defs, f"Custom Analyzer [{name}]")
                                                     for f in _listed(custom.get("filter"))]
    if name in BUILT_IN:
        tokenizer, filters = BUILT_IN[name]
        return tokenizer, [{"type": f} for f in filters]
    if name in ("english", "french", "german", "spanish", "pattern", "fingerprint", "cjk", "icu_analyzer", "kuromoji",
                "smartcn", "nori", "italian", "dutch", "portuguese", "russian", "arabic"):
        raise NotSimulated(f"analyzer [{name}] is not simulated")
    raise bad(f"failed to find analyzer [{name}]")


def _listed(value) -> list:
    return [] if value is None else value if isinstance(value, list) else [value]


def run(text: str, tokenizer: str, filters: list) -> list:
    stream = tokenize(tokenizer, text)
    for spec in filters:
        stream = apply_filter(spec, stream)
    return stream


def analyze(text: str, name: str, defs: dict) -> list:
    tokenizer, filters = chain(name, defs)
    return run(text, tokenizer, filters)


def terms(text: str, name: str, defs: dict) -> list:
    """The tokens as the index keeps them: in order, with GAP where a position lost its token."""
    out, at = [], 0
    for token, _, _, _, position in analyze(text, name, defs):
        out += [GAP] * (position - at)
        out.append(token)
        at = max(at, position + 1)
    return out


def normalize(text: str, name: str, defs: dict) -> str:
    custom = (defs.get("normalizer") or {}).get(name)
    if custom is None:
        if name == "lowercase":
            return text.lower()
        raise bad(f"failed to find normalizer under [{name}]")
    for spec in (check_filter(f, defs, "") for f in _listed(custom.get("filter"))):
        text = apply_filter(spec, [(text,)])[0][0]
    return text


def check_settings(defs: dict):
    """Refuse an analysis section the way the node does when the index is created."""
    for name, spec in (defs.get("filter") or {}).items():
        check_filter(spec, defs, "")
    for name, spec in (defs.get("normalizer") or {}).items():
        for f in _listed(spec.get("filter")):
            found = check_filter(f, defs, f"Custom normalizer [{name}]")
            if found["type"] not in IN_NORMALIZER:
                raise bad(f"Custom normalizer [{name}] may not use filter [{f if isinstance(f, str) else found['type']}]")
    for name in (defs.get("analyzer") or {}):
        tokenizer, _ = chain(name, defs)
        if tokenizer != "keyword":
            tokenize(tokenizer, "")
    for section in defs:
        if section not in ("filter", "normalizer", "analyzer"):
            raise NotSimulated(f"analysis section [{section}] is not simulated")


def check_mapping(props: dict, defs: dict):
    for field, spec in props.items():
        for key in ("analyzer", "search_analyzer", "search_quote_analyzer"):
            name = spec.get(key)
            if name is not None and name not in BUILT_IN and name not in (defs.get("analyzer") or {}):
                chain_known = name in ("english",)
                if chain_known:
                    raise NotSimulated(f"analyzer [{name}] is not simulated")
                why = f"analyzer [{name}] has not been configured in mappings"
                raise Failure(400, "mapper_parsing_exception", f"Failed to parse mapping [_doc]: {why}",
                              cause={"type": "illegal_argument_exception", "reason": why})
        name = spec.get("normalizer")
        if name is not None and name != "lowercase" and name not in (defs.get("normalizer") or {}):
            why = f"normalizer [{name}] not found for field [{field}]"
            f = Failure(400, "mapper_parsing_exception", f"Failed to parse mapping [_doc]: {why}")
            f.body = lambda index=None, why=why: {"error": {
                "root_cause": [{"type": "mapper_parsing_exception", "reason": why}], "type": "mapper_parsing_exception",
                "reason": f"Failed to parse mapping [_doc]: {why}",
                "caused_by": {"type": "mapper_parsing_exception", "reason": why}}, "status": 400}
            raise f
        check_mapping(spec.get("properties") or {}, defs)
        check_mapping(spec.get("fields") or {}, defs)
