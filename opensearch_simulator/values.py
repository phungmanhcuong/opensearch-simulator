"""Field values: IP addresses in address order, dates in Java formats and time zones, numbers as Java prints them."""
from __future__ import annotations

import datetime
import functools
import ipaddress
import re
import struct
from typing import Optional

from .errors import NotSimulated

UTC = datetime.timezone.utc
EPOCH = datetime.datetime(1970, 1, 1, tzinfo=UTC)
DEFAULT_FORMAT = "strict_date_optional_time||epoch_millis"
ISO = ("strict_date_optional_time", "date_optional_time", "strict_date_time", "date_time", "strict_date_optional_time_nanos",
       "strict_date_time_no_millis", "date_time_no_millis", "iso8601")
NAMED = {"strict_date": "yyyy-MM-dd", "date": "yyyy-MM-dd", "basic_date": "yyyyMMdd", "strict_year_month_day": "yyyy-MM-dd",
         "year_month_day": "yyyy-MM-dd", "strict_year_month": "yyyy-MM", "year_month": "yyyy-MM", "strict_year": "yyyy",
         "year": "yyyy", "strict_date_hour_minute_second": "yyyy-MM-dd'T'HH:mm:ss",
         "date_hour_minute_second": "yyyy-MM-dd'T'HH:mm:ss", "basic_date_time": "yyyyMMdd'T'HHmmss.SSSX",
         "basic_date_time_no_millis": "yyyyMMdd'T'HHmmssX"}
SHOW_ISO = {"strict_date_time_no_millis": "yyyy-MM-dd'T'HH:mm:ssX", "date_time_no_millis": "yyyy-MM-dd'T'HH:mm:ssX"}
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
LONG_MONTHS = ("January February March April May June July August September October November December").split()
DAYS = "Mon Tue Wed Thu Fri Sat Sun".split()
LONG_DAYS = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()


@functools.total_ordering
class IP(str):
    """An address: the text a node prints, compared as the 16 bytes a node keeps."""

    def __new__(cls, text):
        found = ipaddress.ip_address(str(text))
        if found.version == 6 and found.ipv4_mapped is not None:
            found = found.ipv4_mapped
        out = super().__new__(cls, str(found))
        out.number = int(found) + (0xFFFF << 32 if found.version == 4 else 0)
        return out

    def __reduce__(self):
        return IP, (str(self),)

    def __lt__(self, other):
        return self.number < other.number

    def __gt__(self, other):
        return self.number > other.number

    def __le__(self, other):
        return self.number <= other.number

    def __ge__(self, other):
        return self.number >= other.number

    def __eq__(self, other):
        return str.__eq__(self, other)

    __hash__ = str.__hash__


def network(text: str) -> tuple:
    """(first address, last address) of "10.0.0.0/8"."""
    net = ipaddress.ip_network(text, strict=False)
    return IP(net[0]), IP(net[-1])


def after_ip(address: IP) -> IP:
    number = address.number + 1
    return IP(ipaddress.IPv6Address(number))


def half(x: float) -> float:
    """The value as a half_float keeps it."""
    return struct.unpack("e", struct.pack("e", x))[0]


def java_double(x: float) -> str:
    """Double.toString: 5.0, 1.8446744073709552E19."""
    if x == 0 or 1e-3 <= abs(x) < 1e7:
        text = repr(float(x))
        return text if "e" not in text else format(x, "f")
    digits, _, power = format(x, ".17e").partition("e")
    short = repr(float(x))
    mantissa, _, _ = (short if "e" in short else "%re0" % x).partition("e")
    if "e" not in short:                                   # 12345678.5 -> 1.23456785E7
        plain = short.lstrip("-").replace(".", "").lstrip("0").rstrip("0") or "0"
        mantissa = ("-" if x < 0 else "") + plain[0] + "." + (plain[1:] or "0")
    elif "." not in mantissa:
        mantissa += ".0"
    return f"{mantissa}E{int(power)}"


# ------------------------------------------------------------------------------------------------------- time zones
def shift(zone: Optional[str], ms: float, local: bool = False) -> int:
    """Milliseconds to add to UTC for a zone at a moment (local: the moment is given as the zone's own clock)."""
    if zone in (None, "", "Z", "UTC"):
        return 0
    m = re.fullmatch(r"([+-])(\d{1,2})(?::?(\d{2}))?", str(zone))
    if m:
        return (1 if m.group(1) == "+" else -1) * (int(m.group(2)) * 60 + int(m.group(3) or 0)) * 60000
    import zoneinfo
    try:
        tz = zoneinfo.ZoneInfo(str(zone))
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        raise NotSimulated(f"time zone [{zone}] is not simulated") from None
    at = EPOCH + datetime.timedelta(milliseconds=ms)
    at = at.replace(tzinfo=tz) if local else at.astimezone(tz)
    return int(at.utcoffset().total_seconds() * 1000)


def offset_ms(text) -> int:
    """The offset of a date_histogram: "+6h", "-1d", or milliseconds."""
    if text is None:
        return 0
    if isinstance(text, (int, float)):
        return int(text)
    m = re.fullmatch(r"([+-]?)(\d+)(ms|s|m|h|d)", str(text))
    if not m:
        raise NotSimulated(f"offset [{text}] is not simulated")
    return (-1 if m.group(1) == "-" else 1) * int(m.group(2)) * {"ms": 1, "s": 1000, "m": 60000, "h": 3600000,
                                                                "d": 86400000}[m.group(3)]


# ------------------------------------------------------------------------------------------------------- date formats
@functools.lru_cache(maxsize=256)
def _pieces(pattern: str) -> tuple:
    """A Java pattern as (letters or None, text) pieces."""
    out, at = [], 0
    while at < len(pattern):
        ch = pattern[at]
        if ch == "'":
            end = pattern.find("'", at + 1)
            if end < 0:
                raise NotSimulated(f"date format [{pattern}] is not simulated")
            out.append((None, pattern[at + 1:end] or "'"))
            at = end + 1
        elif ch.isalpha():
            end = at
            while end < len(pattern) and pattern[end] == ch:
                end += 1
            out.append((pattern[at:end], ""))
            at = end
        else:
            out.append((None, ch))
            at += 1
    known = {"yyyy", "uuuu", "yy", "MM", "M", "MMM", "MMMM", "dd", "d", "HH", "H", "hh", "h", "mm", "m", "ss", "s", "S", "SS",
             "SSS", "a", "X", "XX", "XXX", "Z", "ZZ", "xxx", "EEE", "EEEE", "E"}
    for letters, _ in out:
        if letters is not None and letters not in known:
            raise NotSimulated(f"date format [{pattern}] is not simulated")
    return tuple(out)


REGEX = {"yyyy": r"\d{4}", "uuuu": r"\d{4}", "yy": r"\d{2}", "MM": r"\d{2}", "M": r"\d{1,2}", "MMM": "|".join(MONTHS),
         "MMMM": "|".join(LONG_MONTHS), "dd": r"\d{2}", "d": r"\d{1,2}", "HH": r"\d{2}", "H": r"\d{1,2}", "hh": r"\d{2}",
         "h": r"\d{1,2}", "mm": r"\d{2}", "m": r"\d{1,2}", "ss": r"\d{2}", "s": r"\d{1,2}", "S": r"\d", "SS": r"\d{2}",
         "SSS": r"\d{3}", "a": "AM|PM", "EEE": "|".join(DAYS), "E": "|".join(DAYS), "EEEE": "|".join(LONG_DAYS)}
ZONE = r"Z|[+-]\d{2}:?(?:\d{2})?"


def check_format(text: str):
    """NotSimulated for a format this module cannot read."""
    for one in str(text).split("||"):
        if one in ISO or one in NAMED or one in ("epoch_millis", "epoch_second"):
            continue
        if re.fullmatch(r"[a-z]+(_[a-z]+)+", one):
            raise NotSimulated(f"date format [{one}] is not simulated")
        _pieces(one)


def _by_pattern(text: str, pattern: str, up: bool) -> int:
    rx, names = "", []
    for letters, literal in _pieces(pattern):
        if letters is None:
            rx += re.escape(literal)
        else:
            names.append(letters)
            rx += f"({REGEX.get(letters, ZONE)})"
    m = re.fullmatch(rx, text)
    if not m:
        raise ValueError(text)
    got = dict(zip(names, m.groups()))

    def pick(*keys):
        return next((got[k] for k in keys if k in got), None)
    year, month = pick("yyyy", "uuuu"), pick("MM", "M")
    if year is None:
        year = 2000 + int(got["yy"]) if "yy" in got else 1970
    if month is None and pick("MMM", "MMMM"):
        month = MONTHS.index(pick("MMM", "MMMM")[:3]) + 1
    hour = pick("HH", "H")
    if hour is None and pick("hh", "h"):
        hour = int(pick("hh", "h")) % 12 + (12 if got.get("a") == "PM" else 0)
    month = int(month or (12 if up else 1))
    day = pick("dd", "d")
    if day is None:
        day = 1 if not up else (datetime.date(int(year) + month // 12, month % 12 + 1, 1) - datetime.timedelta(days=1)).day
    minute, second = pick("mm", "m"), pick("ss", "s")
    fraction = pick("SSS", "SS", "S")
    top = (23, 59, 59, 999) if up else (0, 0, 0, 0)
    ms = top[3] if fraction is None else int(fraction.ljust(3, "0"))
    at = datetime.datetime(int(year), month, int(day), int(top[0] if hour is None else hour),
                           int(top[1] if minute is None else minute), int(top[2] if second is None else second), tzinfo=UTC)
    out = (at - EPOCH) // datetime.timedelta(milliseconds=1) + ms
    zone = pick("X", "XX", "XXX", "Z", "ZZ", "xxx")
    return out - (shift(zone, 0) if zone else 0)


def has_zone(text) -> bool:
    return not isinstance(text, str) or bool(re.search(r"T.*(Z|[+-]\d{2}:?\d{2})$", text)) or \
        re.fullmatch(r"-?\d{5,}", text) is not None


def parse(value, fmt: Optional[str], iso, up: bool = False) -> int:
    """Milliseconds for a value in one of the formats; iso(text) reads an ISO date."""
    if isinstance(value, bool):
        raise ValueError(value)
    text = str(value)
    for one in (fmt or DEFAULT_FORMAT).split("||"):
        try:
            if one in ("epoch_millis", "epoch_second"):
                if re.fullmatch(r"-?\d+", text):
                    return int(text) * (1000 if one == "epoch_second" else 1)
            elif one in ISO:
                return iso(text, up)
            else:
                return _by_pattern(text, NAMED.get(one, one), up)
        except ValueError:
            continue
    raise ValueError(text)


def show(ms: float, fmt: Optional[str] = None, zone: Optional[str] = None) -> str:
    """A date as a node prints it: in the first of the formats."""
    one = (fmt or DEFAULT_FORMAT).split("||")[0]
    if one == "epoch_millis":
        return str(int(ms))
    if one == "epoch_second":
        return str(int(ms // 1000)) if int(ms) % 1000 == 0 else f"{int(ms // 1000)}.{int(ms) % 1000:03d}".rstrip("0")
    moved = shift(zone, ms)
    at = EPOCH + datetime.timedelta(milliseconds=int(ms) + moved)
    pattern = SHOW_ISO.get(one) or ("yyyy-MM-dd'T'HH:mm:ss.SSSXXX" if one in ISO else NAMED.get(one, one))
    minutes = abs(moved) // 60000
    zoned = "Z" if not moved else f"{'+' if moved > 0 else '-'}{minutes // 60:02d}:{minutes % 60:02d}"
    ms_text, out = f"{int(ms) % 1000:03d}", ""
    for letters, literal in _pieces(pattern):
        if letters is None:
            out += literal
            continue
        out += {"yyyy": f"{at.year:04d}", "uuuu": f"{at.year:04d}", "yy": f"{at.year % 100:02d}", "MM": f"{at.month:02d}",
                "M": str(at.month), "MMM": MONTHS[at.month - 1], "MMMM": LONG_MONTHS[at.month - 1], "dd": f"{at.day:02d}",
                "d": str(at.day), "HH": f"{at.hour:02d}", "H": str(at.hour), "hh": f"{(at.hour + 11) % 12 + 1:02d}",
                "h": str((at.hour + 11) % 12 + 1), "mm": f"{at.minute:02d}", "m": str(at.minute), "ss": f"{at.second:02d}",
                "s": str(at.second), "S": ms_text[:1], "SS": ms_text[:2], "SSS": ms_text, "a": "PM" if at.hour > 11 else "AM",
                "EEE": DAYS[at.weekday()], "E": DAYS[at.weekday()], "EEEE": LONG_DAYS[at.weekday()], "XXX": zoned,
                "X": zoned if zoned == "Z" else zoned.replace(":00", "").replace(":", ""), "XX": zoned.replace(":", ""),
                "Z": "+0000" if zoned == "Z" else zoned.replace(":", ""), "ZZ": zoned,
                "xxx": "+00:00" if zoned == "Z" else zoned}[letters]
    return out
