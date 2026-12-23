"""The unified highlighter: which tokens a query marks, and the passages around them."""
from __future__ import annotations

import math
import re

K1, B, PIVOT = 1.2, 0.75, 87.0


def sentences(text: str) -> list:
    """Offsets where a sentence starts, and the end of the text."""
    out = [0]
    for m in re.finditer(r"[.!?]+[\"')\]]*\s+(?=[^a-z\s])|\n+| ", text):
        if m.end() < len(text):
            out.append(m.end())
    return list(dict.fromkeys(out + [len(text)]))


def words(text: str) -> list:
    out = [0]
    for m in re.finditer(r"\w+(?:['’.]\w+)*|\s|[^\w\s]", text):
        out.append(m.end())
    return list(dict.fromkeys(out + [len(text)]))


def _before(marks: list, at: int) -> int:
    return max((m for m in marks if m < at), default=0)


def _after(marks: list, at: int) -> int:
    return min((m for m in marks if m > at), default=marks[-1])


class Window:
    """Passages of whole sentences up to a size; a longer sentence is cut at words around the match."""

    def __init__(self, text: str, size: int):
        self.main, self.inner, self.size = sentences(text), words(text), size
        self.start = self.end = self.low = self.high = -1

    def around(self, at: int) -> tuple:
        if self.start < at < self.end:                      # still in the sentence that was cut: go on from there
            self.low, self.high = self.high, self.end
        else:
            self.start = self.low = _before(self.main, at + 1)
            self.end = self.high = _after(self.main, at)
            while self.high - self.low < self.size:
                more = _after(self.main, self.high)
                if more == self.high or more - self.low > self.size:
                    break
                self.end = self.high = more
        if self.high - self.low > self.size:
            if at + 1 - self.size > self.low:
                self.low = max(self.low, _before(self.inner, at + 1 - self.size))
            left = max(0, self.size - (at + 1 - self.low))
            if at + 1 + left < self.high:
                self.high = _after(self.inner, at + 1 + left)
        return self.low, self.high


def passages(texts: list, marks: list, size: int, number: int, pre: str, post: str, by_score: bool) -> list:
    """texts: the field's values; marks: per value [(start, end, term)] in order."""
    if number == 0:
        return [_mark(t, 0, len(t), m, pre, post, False) for t, m in zip(texts, marks) if m]
    total = sum(len(t) + 1 for t in texts) - 1
    counts: dict = {}
    for row in marks:
        for _, _, term in row:
            counts[term] = counts.get(term, 0) + 1
    found, base = [], 0
    for text, row in zip(texts, marks):
        window, current = Window(text, size), None
        for start, end, term in row:
            if current is None or start >= current[1]:
                low, high = window.around(start)
                current = [max(low, current[1] if current else 0), high, []]
                found.append((base, text, current))
            current[2].append((start, end, term))
        base += len(text) + 1

    def score(item) -> float:
        base, _, (low, high, inside) = item
        out, each = 0.0, {}
        for _, _, term in inside:
            each[term] = each.get(term, 0) + 1
        for term, n in each.items():
            weight = (K1 + 1) * math.log(1 + (1 + total / PIVOT + 0.5) / (counts[term] + 0.5))
            out += weight * n / (n + K1 * ((1 - B) + B * ((high - low) / PIVOT)))
        return out * (1 + 1 / math.log(PIVOT + base + low))
    best = sorted(found, key=lambda item: (-score(item), item[0] + item[2][0]))[:number]
    if not by_score:
        best.sort(key=lambda item: item[0] + item[2][0])
    return [_mark(text, low, high, inside, pre, post, True) for _, text, (low, high, inside) in best]


def _mark(text: str, low: int, high: int, inside: list, pre: str, post: str, strip: bool) -> str:
    out, at, spans = "", low, []
    for start, end, _ in sorted(inside):
        if spans and start < spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], end)
        else:
            spans.append([start, end])
    for start, end in spans:
        out += text[at:start] + pre + text[start:end] + post
        at = end
    out += text[at:max(high, at)]
    return out.strip() if strip else out


def beginning(text: str, size: int) -> str:
    """no_match_size: the start of the text, whole sentences or words."""
    window = Window(text, size)
    low, high = window.around(0)
    return text[low:high].strip()
