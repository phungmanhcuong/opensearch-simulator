"""Painless expressions for searches and pipeline aggregations: arithmetic, comparisons, Math, params, doc values."""
from __future__ import annotations

import math
import re

from .errors import NotSimulated

TOKEN = re.compile(r"\s*(?:(\d+\.\d*(?:[eE][+-]?\d+)?[fFdD]?|\.\d+|\d+[lLfFdD]?)|('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")|"
                   r"([A-Za-z_]\w*)|(&&|\|\||[<>=!]=|[-+*/%<>!?:().,\[\]]))")
MATH = {"log": math.log, "log10": math.log10, "sqrt": math.sqrt, "abs": abs, "max": max, "min": min, "pow": math.pow,
        "exp": math.exp, "floor": lambda x: float(math.floor(x)), "ceil": lambda x: float(math.ceil(x)),
        "round": lambda x: int(math.floor(x + 0.5))}


class ScriptError(Exception):
    """A node fails here too: "runtime error"."""


class DocValues:
    """doc['field']: its values in order."""

    def __init__(self, name: str, values: list):
        self.name, self.values = name, values


def evaluate(source: str, names: dict, doc=None):
    """The value of one expression. names: params, _score, _value; doc(field) gives a DocValues."""
    text = source.strip().rstrip(";").strip()
    text = re.sub(r"^return\s+", "", text)
    if ";" in text or re.search(r"(?<![=!<>])=(?!=)", text):
        raise NotSimulated("scripts other than one expression are not simulated here")
    tokens, at = [], 0
    while at < len(text):
        m = TOKEN.match(text, at)
        if not m:
            raise NotSimulated(f"script [{source}] is not simulated")
        kind = m.lastindex
        tokens.append((kind, m.group(kind)))
        at = m.end()
    reader = _Reader(tokens, names, doc, source)
    out = reader.ternary()
    if reader.at != len(tokens):
        raise reader.no()
    return out


class _Reader:
    def __init__(self, tokens, names, doc, source):
        self.tokens, self.at, self.names, self.doc, self.source = tokens, 0, names, doc, source

    def no(self) -> NotSimulated:
        return NotSimulated(f"script [{self.source}] is not simulated")

    def take(self, *texts):
        if self.at < len(self.tokens) and self.tokens[self.at][0] == 4 and self.tokens[self.at][1] in texts:
            self.at += 1
            return self.tokens[self.at - 1][1]
        return None

    def need(self, text):
        if not self.take(text):
            raise self.no()

    def ternary(self):
        test = self.either()
        if not self.take("?"):
            return test
        yes = self.ternary()
        self.need(":")
        no = self.ternary()
        return yes if test else no

    def either(self):
        out = self.both()
        while self.take("||"):
            right = self.both()
            out = bool(out or right)
        return out

    def both(self):
        out = self.compare()
        while self.take("&&"):
            right = self.compare()
            out = bool(out and right)
        return out

    def compare(self):
        left = self.add()
        op = self.take("==", "!=", "<=", ">=", "<", ">")
        if not op:
            return left
        right = self.add()
        return {"==": lambda: left == right, "!=": lambda: left != right, "<": lambda: left < right,
                ">": lambda: left > right, "<=": lambda: left <= right, ">=": lambda: left >= right}[op]()

    def add(self):
        out = self.times()
        while True:
            op = self.take("+", "-")
            if not op:
                return out
            right = self.times()
            if op == "+" and (isinstance(out, str) or isinstance(right, str)):
                out = _text(out) + _text(right)
            else:
                out = out + right if op == "+" else out - right

    def times(self):
        out = self.unary()
        while True:
            op = self.take("*", "/", "%")
            if not op:
                return out
            right = self.unary()
            whole = isinstance(out, int) and isinstance(right, int)
            if op == "*":
                out = out * right
            elif whole and right == 0:
                raise ScriptError(self.source)
            elif op == "/":                                 # two whole numbers divide as Java does: towards zero
                out = int(math.copysign(abs(out) // abs(right), out * right)) if whole else _divide(out, right)
            else:
                out = int(math.fmod(out, right)) if whole else math.fmod(out, right)

    def unary(self):
        if self.take("-"):
            return -self.unary()
        if self.take("!"):
            return not self.unary()
        return self.primary()

    def primary(self):
        if self.at >= len(self.tokens):
            raise self.no()
        if self.take("("):
            out = self.ternary()
            self.need(")")
            return self.after(out)
        kind, text = self.tokens[self.at]
        self.at += 1
        if kind == 1:
            return float(text.rstrip("fFdD")) if re.search(r"[.eEfFdD]", text) else int(text.rstrip("lL"))
        if kind == 2:
            return self.after(re.sub(r"\\(.)", r"\1", text[1:-1]))
        if kind != 3:
            raise self.no()
        if text in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[text]
        if text == "Math":
            self.need(".")
            name = self.tokens[self.at][1]
            self.at += 1
            if name in ("PI", "E"):
                return math.pi if name == "PI" else math.e
            if name not in MATH:
                raise self.no()
            return MATH[name](*self.arguments())
        if text == "doc" and self.doc is not None:
            if self.take("["):
                field = self.ternary()
                self.need("]")
                return self.after(self.doc(field))
            raise self.no()
        if text in self.names:
            return self.after(self.names[text])
        raise self.no()

    def arguments(self) -> list:
        self.need("(")
        out = []
        if self.take(")"):
            return out
        while True:
            out.append(self.ternary())
            if self.take(")"):
                return out
            self.need(",")

    def after(self, value):
        while True:
            if self.take("["):
                key = self.ternary()
                self.need("]")
                if not isinstance(value, dict) or key not in value:
                    raise self.no()
                value = value[key]
                continue
            if not self.take("."):
                return value
            name = self.tokens[self.at][1] if self.at < len(self.tokens) else ""
            self.at += 1
            call = self.at < len(self.tokens) and self.tokens[self.at] == (4, "(")
            if isinstance(value, dict) and not call:
                if name not in value:
                    raise self.no()
                value = value[name]
            elif isinstance(value, DocValues) and name == "value" and not call:
                if not value.values:
                    raise ScriptError(self.source)          # the document has no value
                value = value.values[0]
            elif isinstance(value, DocValues) and name in ("size", "isEmpty", "empty") or name == "length" and isinstance(
                    value, (str, DocValues)):
                if call:
                    self.arguments()
                size = len(value.values if isinstance(value, DocValues) else value)
                value = size == 0 if name in ("isEmpty", "empty") else size
            elif isinstance(value, str) and call and name in ("toLowerCase", "toUpperCase", "contains", "startsWith", "equals"):
                args = self.arguments()
                value = {"toLowerCase": value.lower, "toUpperCase": value.upper, "contains": lambda: args[0] in value,
                         "startsWith": lambda: value.startswith(args[0]), "equals": lambda: value == args[0]}[name]()
            else:
                raise self.no()


def _divide(a, b):
    if b == 0:
        return math.nan if a == 0 or a != a else math.copysign(math.inf, a)
    return a / b


def _text(value) -> str:
    return str(value).lower() if isinstance(value, bool) else "null" if value is None else str(value)
