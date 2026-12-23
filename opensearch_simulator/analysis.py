"""Text analysis: the built-in analyzers, and custom analyzers and normalizers made of a tokenizer and token filters."""
from __future__ import annotations

import html
import re
import unicodedata

from .errors import Failure, NotSimulated, bad
from .stemming import porter

GAP = "\x00"                 # stands in a token list for a position whose token a filter removed (a stop word)
ENGLISH_STOP = frozenset("a an and are as at be but by for if in into is it no not of on or such that the their then there "
                         "these they this to was will with".split())
FOLD = {"ß": "ss", "æ": "ae", "Æ": "AE", "ø": "o", "Ø": "O", "đ": "d", "Đ": "D", "ł": "l", "Ł": "L", "œ": "oe", "Œ": "OE",
        "þ": "th", "Þ": "TH", "ð": "d", "Ð": "D"}
TOKENIZERS = {"standard": r"\w+(?:['’.]\w+)*", "whitespace": r"\S+", "letter": r"[^\W\d_]+", "lowercase": r"[^\W\d_]+"}
BUILT_IN = {"standard": ("standard", ["lowercase"]), "simple": ("lowercase", []), "whitespace": ("whitespace", []),
            "keyword": ("keyword", []), "stop": ("lowercase", ["stop"]),
            "english": ("standard", ["possessive", "lowercase", "stop", "porter_stem"])}
FILTERS = ("lowercase", "uppercase", "asciifolding", "trim", "stop", "edge_ngram", "ngram", "reverse", "truncate", "unique",
           "length", "porter_stem", "stemmer", "synonym", "synonym_graph")
STEMMERS = {"english": "porter_stem", "porter": "porter_stem", "possessive_english": "possessive"}
INLINE = frozenset("a abbr acronym b basefont bdo big cite code dfn em font i img input kbd label q s samp select small span "
                   "strike strong sub sup textarea tt u var".split())
IN_NORMALIZER = ("lowercase", "uppercase", "asciifolding", "trim")
OTHER_FILTERS = ("snowball", "kstem", "shingle", "word_delimiter",
                 "word_delimiter_graph", "phonetic", "elision", "pattern_replace", "keyword_marker", "classic", "apostrophe",
                 "cjk_bigram", "cjk_width", "decimal_digit", "fingerprint", "remove_duplicates", "stemmer_override")


class Tokens(list):
    """The tokens of one value. at: the position of each token, when several stand at one position (n-grams, synonyms)."""

    at = None


def slots(value: list) -> list:
    """The terms at each position; () where a filter removed the token."""
    if getattr(value, "at", None) is None:
        return [() if t == GAP else (t,) for t in value]
    out = [()] * (max(value.at) + 1 if value.at else 0)
    for token, position in zip(value, value.at):
        if token != GAP:
            out[position] += (token,)
    return out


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
    if kind == "stemmer":
        kind = STEMMERS[str(spec.get("language", spec.get("name", "porter"))).lower()]
    if kind == "porter_stem":
        return [(porter(t), *rest) for t, *rest in stream]
    if kind == "possessive":
        return [(re.sub(r"['\u2019\uff07][sS]$", "", t), *rest) for t, *rest in stream]
    if kind in ("synonym", "synonym_graph"):
        out = []
        for row in stream:
            found = spec["rules"].get(row[0])
            if found is None:
                out.append(row)
                continue
            for n, word in enumerate(found):
                out.append(row if word == row[0] else (word, row[1], row[2], "SYNONYM", row[4]))
        return out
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
    if spec["type"] == "stemmer" and str(spec.get("language", spec.get("name", "porter"))).lower() not in STEMMERS:
        raise NotSimulated(f"stemmer [{spec.get('language', spec.get('name'))}] is not simulated")
    known = KNOWN_OPTIONS.get(spec["type"], ()) if isinstance(spec, dict) else ()
    extra = [k for k in spec if k not in known and k != "type"]
    if extra:
        raise NotSimulated(f"option [{extra[0]}] of token filter [{spec['type']}] is not simulated")
    return spec


KNOWN_OPTIONS = {"truncate": ("length",), "length": ("min", "max"), "stop": ("stopwords", "ignore_case"),
                 "edge_ngram": ("min_gram", "max_gram"), "ngram": ("min_gram", "max_gram"), "stemmer": ("language", "name"),
                 "synonym": ("synonyms", "rules", "expand", "lenient"), "synonym_graph": ("synonyms", "rules", "expand", "lenient")}


def with_rules(spec: dict, tokenizer: str, before: list) -> dict:
    """A synonym filter with its rules read: {word: [words]}; the words go through the filters before this one."""
    if spec["type"] not in ("synonym", "synonym_graph"):
        return spec
    if "synonyms" not in spec:
        raise NotSimulated("synonym files are not simulated")
    rules: dict = {}

    def side(text: str) -> list:
        out = []
        for word in text.split(","):
            found = [row[0] for row in run(word.strip(), tokenizer, before)]
            if len(found) != 1:
                raise NotSimulated("synonyms of several words are not simulated")
            out += found
        return out
    for line in spec["synonyms"]:
        if not line.strip() or line.startswith("#"):
            continue
        left, arrow, right = line.partition("=>")
        if arrow:
            for word in side(left):
                rules.setdefault(word, []).extend(w for w in side(right) if w not in rules.get(word, []))
        elif str(spec.get("expand", True)).lower() == "false":
            words = side(left)
            for word in words:
                rules.setdefault(word, []).append(words[0])
        else:
            words = side(left)
            for word in words:
                have = rules.setdefault(word, [word])
                have.extend(w for w in words if w not in have)
    return {**spec, "rules": rules}


def char_filter(name, defs: dict) -> dict:
    spec = name if isinstance(name, dict) else (defs.get("char_filter") or {}).get(name)
    if spec is None:
        if name == "html_strip":
            return {"type": "html_strip"}
        raise bad(f"failed to find char_filter under [{name}]")
    if spec.get("type") not in ("html_strip", "mapping", "pattern_replace") or "mappings_path" in spec or \
            "escaped_tags" in spec or "flags" in spec:
        raise NotSimulated(f"char filter [{spec.get('type')}] with these options is not simulated")
    return spec


def strip_chars(text: str, chars: list) -> tuple:
    """(text after the character filters, the offset in the original text of each of its characters and of its end)."""
    src = list(range(len(text) + 1))
    for spec in chars:
        kind, out, where, at = spec["type"], "", [], 0
        if kind == "mapping":
            table = dict(tuple(part.strip() for part in line.split("=>", 1)) for line in spec.get("mappings") or [])
            table = {k.encode().decode("unicode_escape") if "\\" in k else k: v for k, v in table.items()}
            rx = re.compile("|".join(re.escape(k) for k in sorted(table, key=len, reverse=True)) or r"(?!)")
            swap = lambda m, table=table: table[m.group()]                                    # noqa: E731
        elif kind == "pattern_replace":
            rx = re.compile(spec.get("pattern", ""))
            new = re.sub(r"\$(\d)", r"\\\1", spec.get("replacement", ""))
            swap = lambda m, new=new: m.expand(new)                                            # noqa: E731
        else:
            rx = re.compile(r"<!--.*?-->|<(script|style)\b.*?</\1\s*>|</?([a-zA-Z][\w:-]*)(?:\s[^<>]*)?/?>|&(?:#\d+|#[xX][\da-fA-F]+|\w+);",
                            re.S)

            def swap(m):
                if m.group().startswith("&"):
                    return html.unescape(m.group())
                return "" if m.group(2) and m.group(2).lower() in INLINE else "\n"
        for m in rx.finditer(text):
            new_text = swap(m)
            out += text[at:m.start()] + new_text
            where += src[at:m.start()] + [src[m.start()]] * len(new_text)
            at = m.end()
        text, src = out + text[at:], where + src[at:]
    return text, src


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
        tokenizer, filters = custom.get("tokenizer", "standard"), []
        if isinstance(tokenizer, dict) or tokenizer in (defs.get("tokenizer") or {}):
            raise NotSimulated("tokenizers defined in the settings are not simulated")
        for f in _listed(custom.get("filter")):
            filters.append(with_rules(check_filter(f, defs, f"Custom Analyzer [{name}]"), tokenizer, list(filters)))
        chars = [char_filter(c, defs) for c in _listed(custom.get("char_filter"))]
        return tokenizer, ([{"type": "chars", "filters": chars}] if chars else []) + filters
    if name in BUILT_IN:
        tokenizer, filters = BUILT_IN[name]
        return tokenizer, [{"type": f} for f in filters]
    if name in ("french", "german", "spanish", "pattern", "fingerprint", "cjk", "icu_analyzer", "kuromoji",
                "smartcn", "nori", "italian", "dutch", "portuguese", "russian", "arabic"):
        raise NotSimulated(f"analyzer [{name}] is not simulated")
    raise bad(f"failed to find analyzer [{name}]")


def _listed(value) -> list:
    return [] if value is None else value if isinstance(value, list) else [value]


def run(text: str, tokenizer: str, filters: list) -> list:
    if filters and filters[0]["type"] == "chars":
        text, src = strip_chars(text, filters[0]["filters"])
        stream = [(t, src[start], src[end], kind, at) for t, start, end, kind, at in tokenize(tokenizer, text)]
        filters = filters[1:]
    else:
        stream = tokenize(tokenizer, text)
    for spec in filters:
        stream = apply_filter(spec, stream)
    return stream


def analyze(text: str, name: str, defs: dict) -> list:
    tokenizer, filters = chain(name, defs)
    return run(text, tokenizer, filters)


def terms(text: str, name: str, defs: dict) -> list:
    """The tokens as the index keeps them: in order, with GAP where a position lost its token."""
    out, where, at, several = Tokens(), [], 0, False
    for token, _, _, _, position in analyze(text, name, defs):
        several = several or position < at
        for gap in range(at, position):
            out.append(GAP)
            where.append(gap)
        out.append(token)
        where.append(position)
        at = max(at, position + 1)
    if several:
        out.at = where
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
        if section not in ("filter", "normalizer", "analyzer", "char_filter"):
            raise NotSimulated(f"analysis section [{section}] is not simulated")


def check_mapping(props: dict, defs: dict):
    for field, spec in props.items():
        for key in ("analyzer", "search_analyzer", "search_quote_analyzer"):
            name = spec.get(key)
            if name is not None and name not in BUILT_IN and name not in (defs.get("analyzer") or {}):
                if name in ("french", "german", "spanish", "italian", "dutch", "portuguese", "russian", "arabic", "cjk"):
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
