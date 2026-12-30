"""Core iCalendar parsing, recurrence expansion and schedule analysis.

Developer: Zeraig Amine
License: MIT

A deliberate, documented subset of RFC 5545 implemented with the Python
standard library only. See README.md for the exact supported subset and
the known limits. Input calendars are never modified.
"""

from __future__ import annotations

import calendar as _calendar
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

try:  # zoneinfo is stdlib from Python 3.9; tzdata may still be missing.
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

    class ZoneInfoNotFoundError(Exception):
        pass


WEEKDAYS = {"MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5, "SU": 6}
SUPPORTED_FREQS = {"DAILY", "WEEKLY", "MONTHLY", "YEARLY"}
SUPPORTED_RRULE_PARTS = {
    "FREQ", "INTERVAL", "COUNT", "UNTIL", "BYDAY", "BYMONTHDAY",
    "BYMONTH", "BYSETPOS", "WKST",
}
# Hard safety bounds for expansion. A window is always required, and these
# caps stop pathological rules (for example FREQ=DAILY with COUNT=1000000
# starting decades before the window) from running forever.
MAX_CANDIDATES = 20000
MAX_PERIODS = 20000


class ExpansionError(ValueError):
    """Raised when recurrence expansion exceeds a safety bound."""


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------

@dataclass
class Event:
    uid: Optional[str] = None
    summary: str = ""
    location: str = ""
    description: str = ""
    status: str = ""
    dtstart: Optional[datetime] = None
    dtend: Optional[datetime] = None
    duration: Optional[timedelta] = None
    is_all_day: bool = False
    tzid: Optional[str] = None
    rrule: Optional[Dict[str, str]] = None
    rrule_raw: Optional[str] = None
    exdates: List[datetime] = field(default_factory=list)
    rdates: List[datetime] = field(default_factory=list)
    recurrence_id: Optional[datetime] = None
    recurrence_range: Optional[str] = None
    warnings: List[str] = field(default_factory=list)
    line: int = 0

    @property
    def cancelled(self) -> bool:
        return self.status.upper() == "CANCELLED"

    @property
    def nominal_duration(self) -> timedelta:
        """Wall-clock duration of one occurrence."""
        if self.dtstart is not None and self.dtend is not None:
            return _wall(self.dtend) - _wall(self.dtstart)
        if self.duration is not None:
            return self.duration
        if self.is_all_day:
            return timedelta(days=1)
        return timedelta(0)


@dataclass
class Calendar:
    events: List[Event] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    name: str = ""


@dataclass
class Occurrence:
    event: Event
    start: datetime
    end: datetime
    is_all_day: bool = False
    # Original recurrence start before an override moved it, if any.
    original_start: Optional[datetime] = None

    @property
    def summary(self) -> str:
        return self.event.summary

    @property
    def uid(self) -> Optional[str]:
        return self.event.uid


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def _wall(dt: datetime) -> datetime:
    """Naive wall-clock view of a datetime."""
    return dt.replace(tzinfo=None)


def comparable(dt: datetime) -> datetime:
    """Map a datetime onto one naive timeline for comparison.

    Aware datetimes are converted to UTC and made naive. Floating (naive)
    datetimes are taken at face value, i.e. treated as if their wall time
    were on the same timeline. All-day events sit at midnight.
    """
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def unescape_text(value: str) -> str:
    """Undo RFC 5545 TEXT escaping: \\\\, \\n, \\,, \\; (and \\N)."""
    out: List[str] = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            if nxt in ("n", "N"):
                out.append("\n")
            elif nxt in ("\\", ",", ";"):
                out.append(nxt)
            else:
                # Unknown escape: keep the escaped character as-is.
                out.append(nxt)
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def unfold_lines(text: str) -> List[Tuple[int, str]]:
    """Split into (1-based line number, logical line), unfolding folds.

    A line starting with a space or horizontal tab is a continuation of
    the previous line; exactly the first character is removed (RFC 5545
    section 3.1). CRLF, LF and lone CR endings are accepted.
    """
    physical = re.split(r"\r\n|\n|\r", text)
    logical: List[Tuple[int, str]] = []
    for number, raw in enumerate(physical, start=1):
        if raw[:1] in (" ", "\t") and logical:
            first_no, prev = logical[-1]
            logical[-1] = (first_no, prev + raw[1:])
        elif raw == "" and number == len(physical):
            continue  # trailing newline
        else:
            logical.append((number, raw))
    return [(n, line) for n, line in logical if line != ""]


def _split_unquoted(value: str, sep: str) -> List[str]:
    parts, buf, quoted = [], [], False
    for ch in value:
        if ch == '"':
            quoted = not quoted
            buf.append(ch)
        elif ch == sep and not quoted:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return parts


def parse_content_line(line: str) -> Optional[Tuple[str, Dict[str, List[str]], str]]:
    """Parse ``NAME;PARAM=value;PARAM2=a,b:value`` into its three parts."""
    # First colon outside quotes separates name/params from the value.
    quoted = False
    colon = -1
    for i, ch in enumerate(line):
        if ch == '"':
            quoted = not quoted
        elif ch == ":" and not quoted:
            colon = i
            break
    if colon < 0:
        return None
    left, value = line[:colon], line[colon + 1:]
    segments = _split_unquoted(left, ";")
    name = segments[0].strip().upper()
    if not name:
        return None
    params: Dict[str, List[str]] = {}
    for segment in segments[1:]:
        if "=" not in segment:
            continue
        key, raw = segment.split("=", 1)
        values = [v.strip().strip('"') for v in _split_unquoted(raw, ",")]
        params[key.strip().upper()] = values
    return name, params, value


_DATE_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})$")
_DATETIME_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z)?$")


def parse_ics_datetime(
    value: str,
    params: Dict[str, List[str]],
    warnings: List[str],
    context: str,
) -> Optional[Tuple[datetime, bool, Optional[str]]]:
    """Parse a DATE or DATE-TIME value.

    Returns (datetime, is_all_day, tzid) or None after appending a
    warning. All-day dates become midnight naive datetimes. An unknown
    TZID produces a warning and the value is kept as floating time so
    that the rest of the calendar still works.
    """
    value = value.strip()
    value_type = (params.get("VALUE") or [""])[0].upper()
    tzid = (params.get("TZID") or [None])[0]

    m = _DATE_RE.match(value)
    if m and value_type in ("", "DATE"):
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            warnings.append(f"{context}: invalid DATE value {value!r}")
            return None
        return datetime(d.year, d.month, d.day), True, None

    m = _DATETIME_RE.match(value)
    if not m:
        warnings.append(f"{context}: invalid DATE-TIME value {value!r}")
        return None
    try:
        dt = datetime(*(int(m.group(i)) for i in range(1, 7)))
    except ValueError:
        warnings.append(f"{context}: invalid DATE-TIME value {value!r}")
        return None
    if m.group(7) == "Z":
        if tzid:
            warnings.append(
                f"{context}: TZID={tzid} ignored on a UTC (Z) value")
        return dt.replace(tzinfo=timezone.utc), False, None
    if tzid:
        zone = _load_zone(tzid)
        if zone is None:
            warnings.append(
                f"{context}: unknown TZID {tzid!r}; treated as floating time")
            return dt, False, tzid
        return dt.replace(tzinfo=zone), False, tzid
    return dt, False, None


def _load_zone(tzid: str):
    if ZoneInfo is None:
        return None
    try:
        return ZoneInfo(tzid)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return None


_DURATION_RE = re.compile(
    r"^([+-])?P(?:(\d+)W|(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?)$"
)


def parse_duration(value: str) -> Optional[timedelta]:
    """Parse an RFC 5545 DURATION such as P1DT2H30M, PT45M or P2W."""
    m = _DURATION_RE.match(value.strip().upper())
    if not m or not any(m.groups()[1:]):
        return None
    sign = -1 if m.group(1) == "-" else 1
    weeks, days, hours, minutes, seconds = (
        int(g) if g else 0 for g in m.groups()[1:])
    return sign * timedelta(weeks=weeks, days=days, hours=hours,
                            minutes=minutes, seconds=seconds)


def parse_rrule(value: str) -> Dict[str, str]:
    parts: Dict[str, str] = {}
    for segment in value.strip().split(";"):
        if "=" in segment:
            key, raw = segment.split("=", 1)
            parts[key.strip().upper()] = raw.strip()
    return parts


# --------------------------------------------------------------------------
# Calendar parsing
# --------------------------------------------------------------------------

def parse_calendar(text: str) -> Calendar:
    """Parse .ics text into a Calendar. Never raises on bad content;
    problems are collected as warnings (see ``check``)."""
    cal = Calendar()
    stack: List[str] = []
    current: Optional[Event] = None

    for number, line in unfold_lines(text):
        parsed = parse_content_line(line)
        if parsed is None:
            cal.warnings.append(f"line {number}: not a content line: {line!r}")
            continue
        name, params, value = parsed
        upper_value = value.strip().upper()

        if name == "BEGIN":
            stack.append(upper_value)
            if upper_value == "VEVENT":
                current = Event(line=number)
            continue
        if name == "END":
            if stack and stack[-1] == upper_value:
                stack.pop()
            else:
                cal.warnings.append(
                    f"line {number}: END:{upper_value} without matching BEGIN")
                if upper_value in stack:
                    while stack and stack[-1] != upper_value:
                        stack.pop()
                    if stack:
                        stack.pop()
            if upper_value == "VEVENT" and current is not None:
                cal.events.append(current)
                current = None
            continue

        if current is not None and stack and stack[-1] == "VEVENT":
            _apply_event_property(current, name, params, value, number)
        elif name in ("X-WR-CALNAME", "NAME") and not stack:
            cal.name = unescape_text(value)
        elif name == "X-WR-CALNAME":
            cal.name = unescape_text(value)

    if current is not None:
        cal.warnings.append("unterminated VEVENT at end of file")
        cal.events.append(current)
    if not any(True for _ in cal.events) and "BEGIN:VCALENDAR" not in text.upper():
        cal.warnings.append("no VCALENDAR component found")
    return cal


def _apply_event_property(event: Event, name: str,
                          params: Dict[str, List[str]], value: str,
                          number: int) -> None:
    ctx = f"line {number} {name}"
    if name == "UID":
        event.uid = unescape_text(value.strip())
    elif name == "SUMMARY":
        event.summary = unescape_text(value)
    elif name == "LOCATION":
        event.location = unescape_text(value)
    elif name == "DESCRIPTION":
        event.description = unescape_text(value)
    elif name == "STATUS":
        event.status = value.strip().upper()
    elif name == "DTSTART":
        parsed = parse_ics_datetime(value, params, event.warnings, ctx)
        if parsed:
            event.dtstart, event.is_all_day, event.tzid = parsed
    elif name == "DTEND":
        parsed = parse_ics_datetime(value, params, event.warnings, ctx)
        if parsed:
            event.dtend = parsed[0]
    elif name == "DURATION":
        duration = parse_duration(value)
        if duration is None:
            event.warnings.append(f"{ctx}: invalid DURATION {value!r}")
        else:
            event.duration = duration
    elif name == "RRULE":
        if event.rrule is not None:
            event.warnings.append(f"{ctx}: multiple RRULE properties; "
                                  "only the first is used")
        else:
            event.rrule = parse_rrule(value)
            event.rrule_raw = value.strip()
    elif name in ("EXDATE", "RDATE"):
        target = event.exdates if name == "EXDATE" else event.rdates
        for item in value.split(","):
            if not item.strip():
                continue
            parsed = parse_ics_datetime(item, params, event.warnings, ctx)
            if parsed:
                target.append(parsed[0])
    elif name == "RECURRENCE-ID":
        parsed = parse_ics_datetime(value, params, event.warnings, ctx)
        if parsed:
            event.recurrence_id = parsed[0]
        event.recurrence_range = (params.get("RANGE") or [None])[0]
    # All other properties (DTSTAMP, SEQUENCE, ORGANIZER, ...) are
    # intentionally ignored; they do not affect scheduling.


# --------------------------------------------------------------------------
# Validation ("check")
# --------------------------------------------------------------------------

def check_calendar(cal: Calendar) -> List[str]:
    """Return validation warnings for a parsed calendar."""
    warnings: List[str] = list(cal.warnings)
    seen: Dict[Tuple[str, Optional[str]], int] = {}

    for index, event in enumerate(cal.events, start=1):
        label = event.uid or event.summary or f"event #{index}"
        warnings.extend(f"[{label}] {w}" for w in event.warnings)

        if not event.uid:
            warnings.append(f"[{label}] missing UID")
        if event.dtstart is None:
            warnings.append(f"[{label}] missing or invalid DTSTART")
        if not event.summary:
            warnings.append(f"[{label}] missing SUMMARY")
        if (event.dtstart is not None and event.dtend is not None
                and comparable(event.dtend) < comparable(event.dtstart)):
            warnings.append(f"[{label}] DTEND is before DTSTART")
        if event.dtend is not None and event.duration is not None:
            warnings.append(
                f"[{label}] both DTEND and DURATION present "
                "(RFC 5545 allows only one)")
        if event.tzid and _load_zone(event.tzid) is None:
            # parse_ics_datetime already warned; avoid a duplicate here.
            pass
        if event.recurrence_range and event.recurrence_range.upper() != "THISANDPRIOR":
            warnings.append(
                f"[{label}] RECURRENCE-ID RANGE={event.recurrence_range} "
                "is not supported; only exact-instance overrides are merged")

        if event.rrule:
            warnings.extend(_check_rrule(event, label))

        if event.uid:
            key = (event.uid,
                   event.recurrence_id.isoformat()
                   if event.recurrence_id else None)
            if key in seen:
                warnings.append(
                    f"[{label}] duplicate UID+RECURRENCE-ID "
                    f"(also event #{seen[key]})")
            else:
                seen[key] = index

    if not cal.events:
        warnings.append("calendar contains no VEVENT components")
    return warnings


def _check_rrule(event: Event, label: str) -> List[str]:
    warnings: List[str] = []
    rrule = event.rrule or {}
    for part in sorted(rrule):
        if part not in SUPPORTED_RRULE_PARTS:
            warnings.append(
                f"[{label}] unsupported RRULE part {part} "
                "(ignored during expansion)")
    freq = rrule.get("FREQ", "").upper()
    if not freq:
        warnings.append(f"[{label}] RRULE without FREQ")
    elif freq not in SUPPORTED_FREQS:
        warnings.append(
            f"[{label}] unsupported RRULE FREQ={freq} "
            "(event expands to its DTSTART only)")
    for numeric in ("INTERVAL", "COUNT"):
        if numeric in rrule:
            try:
                if int(rrule[numeric]) < 1:
                    raise ValueError
            except ValueError:
                warnings.append(
                    f"[{label}] RRULE {numeric}={rrule[numeric]!r} "
                    "is not a positive integer")
    if "COUNT" in rrule and "UNTIL" in rrule:
        warnings.append(
            f"[{label}] RRULE has both COUNT and UNTIL "
            "(RFC 5545 allows only one; both are applied)")
    if "BYDAY" in rrule:
        for token in rrule["BYDAY"].split(","):
            if not re.fullmatch(r"[+-]?\d{0,2}(MO|TU|WE|TH|FR|SA|SU)",
                                token.strip().upper()):
                warnings.append(
                    f"[{label}] invalid BYDAY value {token!r}")
    for part, low, high in (("BYMONTH", 1, 12), ("BYMONTHDAY", -31, 31),
                            ("BYSETPOS", -366, 366)):
        if part in rrule:
            for token in rrule[part].split(","):
                try:
                    number = int(token)
                    if number == 0 or not (low <= number <= high):
                        raise ValueError
                except ValueError:
                    warnings.append(
                        f"[{label}] invalid {part} value {token!r}")
    if "UNTIL" in rrule:
        until = _parse_until(rrule["UNTIL"], event, [])
        if until is None:
            warnings.append(
                f"[{label}] invalid RRULE UNTIL={rrule['UNTIL']!r}")
        elif event.dtstart is not None and not event.is_all_day:
            if _DATE_RE.match(rrule["UNTIL"].strip()):
                warnings.append(
                    f"[{label}] RRULE UNTIL is a DATE but DTSTART is a "
                    "DATE-TIME (RFC 5545 requires matching types)")
    return warnings


# --------------------------------------------------------------------------
# Recurrence expansion
# --------------------------------------------------------------------------

def _parse_until(raw: str, event: Event,
                 warnings: List[str]) -> Optional[datetime]:
    """Parse UNTIL as a comparable (UTC-timeline) datetime, inclusive."""
    raw = raw.strip()
    m = _DATE_RE.match(raw)
    if m:
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
        # A DATE until includes the whole day.
        return datetime(d.year, d.month, d.day) + timedelta(days=1) \
            - timedelta(microseconds=1)
    m = _DATETIME_RE.match(raw)
    if not m:
        return None
    try:
        dt = datetime(*(int(m.group(i)) for i in range(1, 7)))
    except ValueError:
        return None
    if m.group(7) == "Z":
        return dt  # already on the UTC timeline
    if event.dtstart is not None and event.dtstart.tzinfo is not None \
            and event.tzid:
        zone = _load_zone(event.tzid)
        if zone is not None:
            return comparable(dt.replace(tzinfo=zone))
    return dt


def _int_list(raw: Optional[str]) -> List[int]:
    if not raw:
        return []
    out = []
    for token in raw.split(","):
        try:
            out.append(int(token.strip()))
        except ValueError:
            continue
    return out


def _parse_byday(raw: Optional[str]) -> List[Tuple[Optional[int], int]]:
    """BYDAY tokens -> [(ordinal or None, weekday Mon=0..Sun=6)]."""
    out: List[Tuple[Optional[int], int]] = []
    if not raw:
        return out
    for token in raw.split(","):
        m = re.fullmatch(r"([+-]?\d{1,2})?(MO|TU|WE|TH|FR|SA|SU)",
                         token.strip().upper())
        if m:
            ordinal = int(m.group(1)) if m.group(1) else None
            out.append((ordinal, WEEKDAYS[m.group(2)]))
    return out


def _month_days(year: int, month: int) -> int:
    return _calendar.monthrange(year, month)[1]


def _days_from_bymonthday(year: int, month: int,
                          values: Sequence[int]) -> Set[int]:
    total = _month_days(year, month)
    days = set()
    for value in values:
        day = value if value > 0 else total + value + 1
        if 1 <= day <= total:
            days.add(day)
    return days


def _days_from_byday_in_month(year: int, month: int,
                              byday: Sequence[Tuple[Optional[int], int]]
                              ) -> Set[int]:
    total = _month_days(year, month)
    days: Set[int] = set()
    for ordinal, weekday in byday:
        matches = [d for d in range(1, total + 1)
                   if date(year, month, d).weekday() == weekday]
        if ordinal is None:
            days.update(matches)
        elif ordinal > 0 and ordinal <= len(matches):
            days.add(matches[ordinal - 1])
        elif ordinal < 0 and -ordinal <= len(matches):
            days.add(matches[ordinal])
    return days


def _month_candidate_dates(year: int, month: int, event: Event,
                           byday, bymonthday) -> List[date]:
    """Candidate dates inside one month for MONTHLY/YEARLY rules."""
    if byday and bymonthday:
        # BYDAY limits BYMONTHDAY (e.g. BYDAY=FR;BYMONTHDAY=13 is
        # "Friday the 13th", not every Friday plus every 13th).
        days = (_days_from_bymonthday(year, month, bymonthday)
                & _days_from_byday_in_month(year, month, byday))
    elif bymonthday:
        days = _days_from_bymonthday(year, month, bymonthday)
    elif byday:
        days = _days_from_byday_in_month(year, month, byday)
    else:
        start_day = event.dtstart.day  # type: ignore[union-attr]
        days = {start_day} if start_day <= _month_days(year, month) else set()
    return [date(year, month, d) for d in sorted(days)]


def _apply_bysetpos(candidates: List[date],
                    bysetpos: Sequence[int]) -> List[date]:
    if not bysetpos:
        return candidates
    picked = []
    for pos in bysetpos:
        index = pos - 1 if pos > 0 else len(candidates) + pos
        if 0 <= index < len(candidates):
            picked.append(candidates[index])
    return sorted(set(picked))


def _period_candidates(freq: str, period: int, event: Event, rrule,
                       interval: int, byday, bymonthday, bymonth,
                       bysetpos, wkst: int) -> Tuple[List[date], date]:
    """(candidate dates, earliest date of the period) for one period."""
    start = event.dtstart.date()  # type: ignore[union-attr]

    if freq == "DAILY":
        day = start + timedelta(days=period * interval)
        candidates = [day]
        if bymonth and day.month not in bymonth:
            candidates = []
        if bymonthday and day not in _as_dates(
                day.year, day.month, _days_from_bymonthday(
                    day.year, day.month, bymonthday)):
            candidates = []
        plain = {wd for _, wd in byday}
        if plain and day.weekday() not in plain:
            candidates = []
        return _apply_bysetpos(candidates, bysetpos), day

    if freq == "WEEKLY":
        offset = (start.weekday() - wkst) % 7
        first_week = start - timedelta(days=offset)
        week_start = first_week + timedelta(weeks=period * interval)
        weekdays = sorted({wd for _, wd in byday}) or [start.weekday()]
        candidates = []
        for weekday in weekdays:
            day = week_start + timedelta(days=(weekday - wkst) % 7)
            if bymonth and day.month not in bymonth:
                continue
            if bymonthday and day.day not in _days_from_bymonthday(
                    day.year, day.month, bymonthday):
                continue
            candidates.append(day)
        return _apply_bysetpos(sorted(candidates), bysetpos), week_start

    if freq == "MONTHLY":
        total_months = (start.year * 12 + start.month - 1) \
            + period * interval
        year, month = divmod(total_months, 12)
        month += 1
        period_start = date(year, month, 1)
        if bymonth and month not in bymonth:
            return [], period_start
        candidates = _month_candidate_dates(year, month, event,
                                            byday, bymonthday)
        return _apply_bysetpos(candidates, bysetpos), period_start

    # YEARLY
    year = start.year + period * interval
    period_start = date(year, 1, 1)
    has_ordinal = any(ordinal is not None for ordinal, _ in byday)
    if byday and not bymonth and not bymonthday:
        # BYDAY expands over the whole year: plain tokens mean every
        # such weekday, ordinal tokens the n-th such weekday of the year.
        candidates = []
        for ordinal, weekday in byday:
            matches = [date(year, 1, 1) + timedelta(days=i)
                       for i in range(366 if _calendar.isleap(year) else 365)
                       if (date(year, 1, 1) + timedelta(days=i)).weekday()
                       == weekday]
            if ordinal is None:
                candidates.extend(matches)
            elif ordinal > 0 and ordinal <= len(matches):
                candidates.append(matches[ordinal - 1])
            elif ordinal < 0 and -ordinal <= len(matches):
                candidates.append(matches[ordinal])
        return _apply_bysetpos(sorted(set(candidates)), bysetpos), period_start

    if bymonth:
        months = sorted(set(bymonth))
    elif bymonthday or byday:
        months = list(range(1, 13))
    else:
        months = [start.month]
    candidates = []
    for month in months:
        if 1 <= month <= 12:
            candidates.extend(_month_candidate_dates(
                year, month, event, byday, bymonthday))
    _ = has_ordinal  # ordinal BYDAY with BYMONTH is per-month (handled above)
    return _apply_bysetpos(sorted(set(candidates)), bysetpos), period_start


def _as_dates(year: int, month: int, days: Iterable[int]) -> Set[date]:
    return {date(year, month, d) for d in days}


def _make_start(event: Event, day: date) -> datetime:
    """Combine a candidate date with DTSTART's time and zone.

    The wall time is preserved, so a weekly 09:00 Europe/Paris meeting
    stays at 09:00 local across a DST change while its UTC offset moves.
    """
    start = event.dtstart  # type: ignore[assignment]
    return datetime(day.year, day.month, day.day,
                    start.hour, start.minute, start.second,
                    tzinfo=start.tzinfo)


def expand_event_starts(event: Event, window_start: datetime,
                        window_end: datetime) -> List[datetime]:
    """All recurrence starts of one event overlapping the window.

    ``window_start``/``window_end`` are comparable-timeline datetimes
    (see :func:`comparable`); the window is [start, end) for starts,
    widened by the event duration so occurrences that began earlier but
    overlap the window are included. EXDATE is applied by the caller
    together with RDATE/overrides; this returns raw RRULE starts.
    """
    if event.dtstart is None:
        return []
    duration = event.nominal_duration
    earliest_start = window_start - max(duration, timedelta(0))

    if not event.rrule:
        return [event.dtstart] \
            if earliest_start <= comparable(event.dtstart) < window_end \
            else []

    rrule = event.rrule
    freq = rrule.get("FREQ", "").upper()
    if freq not in SUPPORTED_FREQS:
        return [event.dtstart] \
            if earliest_start <= comparable(event.dtstart) < window_end \
            else []

    try:
        interval = max(1, int(rrule.get("INTERVAL", "1")))
    except ValueError:
        interval = 1
    count_limit: Optional[int] = None
    if "COUNT" in rrule:
        try:
            count_limit = int(rrule["COUNT"])
        except ValueError:
            count_limit = None
    until = _parse_until(rrule["UNTIL"], event, []) \
        if "UNTIL" in rrule else None
    byday = _parse_byday(rrule.get("BYDAY"))
    bymonthday = _int_list(rrule.get("BYMONTHDAY"))
    bymonth = _int_list(rrule.get("BYMONTH"))
    bysetpos = _int_list(rrule.get("BYSETPOS"))
    wkst = WEEKDAYS.get(rrule.get("WKST", "MO").upper(), 0)

    starts: List[datetime] = []
    generated = 0          # occurrences counted toward COUNT
    examined = 0           # safety counter
    dtstart_cmp = comparable(event.dtstart)

    for period in range(MAX_PERIODS):
        candidates, period_start = _period_candidates(
            freq, period, event, rrule, interval, byday, bymonthday,
            bymonth, bysetpos, wkst)
        # Periods move strictly forward; once a whole period begins at
        # or after the window end (with a day of slack for zones), no
        # later period can contribute.
        if datetime(period_start.year, period_start.month, period_start.day) \
                - timedelta(days=2) >= window_end and period > 0:
            break
        stop = False
        for day in candidates:
            examined += 1
            if examined > MAX_CANDIDATES:
                raise ExpansionError(
                    f"recurrence expansion for {event.summary or event.uid!r} "
                    f"exceeded the safety cap of {MAX_CANDIDATES} candidate "
                    "occurrences; narrow the --from/--to window or check "
                    "the RRULE")
            start = _make_start(event, day)
            start_cmp = comparable(start)
            if start_cmp < dtstart_cmp:
                continue  # before DTSTART: not generated, not counted
            if until is not None and start_cmp > until:
                stop = True
                break
            if count_limit is not None and generated >= count_limit:
                stop = True
                break
            generated += 1
            if earliest_start <= start_cmp < window_end:
                starts.append(start)
            if start_cmp >= window_end and until is None \
                    and count_limit is None:
                # Chronological generation: nothing later can fall in
                # the window, and no COUNT bookkeeping is needed.
                stop = True
                break
        if stop:
            break
        if count_limit is not None and generated >= count_limit:
            break
    else:
        raise ExpansionError(
            f"recurrence expansion for {event.summary or event.uid!r} "
            f"exceeded the safety cap of {MAX_PERIODS} periods; narrow "
            "the --from/--to window or check the RRULE")
    return starts


def expand_calendar(cal: Calendar, window_start: datetime,
                    window_end: datetime) -> List[Occurrence]:
    """Expand every event into occurrences overlapping the window.

    Cancelled events are excluded. EXDATE removes generated starts,
    RDATE adds extra starts, and an exact RECURRENCE-ID override
    replaces (or, if cancelled, removes) the matching master occurrence.
    """
    masters: Dict[str, Event] = {}
    overrides: Dict[str, List[Event]] = {}
    plain: List[Event] = []
    for event in cal.events:
        if event.recurrence_id is not None and event.uid:
            overrides.setdefault(event.uid, []).append(event)
        elif event.uid and event.rrule:
            masters[event.uid] = event
            plain.append(event)
        else:
            plain.append(event)

    occurrences: List[Occurrence] = []
    handled_override_uids: Set[str] = set()

    for event in plain:
        if event.dtstart is None or event.cancelled:
            continue
        starts = expand_event_starts(event, window_start, window_end)

        exdate_keys = {_start_key(d, event.is_all_day)
                       for d in event.exdates}
        seen_keys: Set[object] = set()
        unique_starts: List[datetime] = []
        for start in starts:
            key = _start_key(start, event.is_all_day)
            if key in exdate_keys or key in seen_keys:
                continue
            seen_keys.add(key)
            unique_starts.append(start)
        for rdate in event.rdates:
            key = _start_key(rdate, event.is_all_day)
            if key in exdate_keys or key in seen_keys:
                continue
            if window_start - max(event.nominal_duration, timedelta(0)) \
                    <= comparable(rdate) < window_end:
                seen_keys.add(key)
                unique_starts.append(rdate)

        event_overrides: Dict[object, Event] = {}
        if event.uid and event.uid in overrides:
            handled_override_uids.add(event.uid)
            for override in overrides[event.uid]:
                if override.recurrence_id is not None:
                    event_overrides[_start_key(override.recurrence_id,
                                               event.is_all_day)] = override

        for start in sorted(unique_starts, key=comparable):
            override = event_overrides.get(
                _start_key(start, event.is_all_day))
            if override is not None:
                if override.cancelled or override.dtstart is None:
                    continue
                occurrences.append(Occurrence(
                    event=override,
                    start=override.dtstart,
                    end=override.dtstart + override.nominal_duration
                    if override.dtend is None else override.dtend,
                    is_all_day=override.is_all_day,
                    original_start=start))
            else:
                occurrences.append(Occurrence(
                    event=event, start=start,
                    end=start + event.nominal_duration,
                    is_all_day=event.is_all_day))

    # Overrides whose master is absent stand alone.
    for uid, group in overrides.items():
        if uid in handled_override_uids:
            continue
        for override in group:
            if override.dtstart is None or override.cancelled:
                continue
            if window_start - max(override.nominal_duration, timedelta(0)) \
                    <= comparable(override.dtstart) < window_end:
                occurrences.append(Occurrence(
                    event=override, start=override.dtstart,
                    end=override.dtstart + override.nominal_duration,
                    is_all_day=override.is_all_day))

    occurrences.sort(key=lambda occ: (comparable(occ.start),
                                      comparable(occ.end),
                                      occ.summary))
    return occurrences


def _start_key(dt: datetime, all_day: bool):
    if all_day:
        return ("date", _wall(dt).date())
    return ("instant", comparable(dt))


# --------------------------------------------------------------------------
# Analysis: conflicts, free slots, stats
# --------------------------------------------------------------------------

def find_conflicts(occurrences: Sequence[Occurrence],
                   include_all_day: bool = False
                   ) -> List[Tuple[Occurrence, Occurrence]]:
    """Overlapping occurrence pairs.

    Back-to-back occurrences (one ends exactly when the next starts)
    are not conflicts. By default all-day occurrences are ignored:
    they are date markers, not timed commitments, and would otherwise
    conflict with everything on that date. Pass include_all_day=True
    to include them. Zero-duration occurrences never conflict.
    """
    pool = [occ for occ in occurrences
            if include_all_day or not occ.is_all_day]
    pool = [occ for occ in pool
            if comparable(occ.end) > comparable(occ.start)]
    pool.sort(key=lambda occ: comparable(occ.start))
    pairs: List[Tuple[Occurrence, Occurrence]] = []
    active: List[Occurrence] = []
    for occ in pool:
        start = comparable(occ.start)
        active = [other for other in active
                  if comparable(other.end) > start]
        for other in active:
            if comparable(other.start) < comparable(occ.end) \
                    and start < comparable(other.end):
                pairs.append((other, occ))
        active.append(occ)
    return pairs


def overlap_minutes(first: Occurrence, second: Occurrence) -> float:
    start = max(comparable(first.start), comparable(second.start))
    end = min(comparable(first.end), comparable(second.end))
    return max(0.0, (end - start).total_seconds() / 60.0)


@dataclass
class FreeSlot:
    day: date
    start: time
    end: time

    @property
    def minutes(self) -> float:
        delta = datetime.combine(self.day, self.end) \
            - datetime.combine(self.day, self.start)
        return delta.total_seconds() / 60.0


def find_free_slots(occurrences: Sequence[Occurrence],
                    first_day: date, last_day: date,
                    min_minutes: float = 60,
                    work_start: time = time(9, 0),
                    work_end: time = time(17, 0),
                    weekdays: Sequence[int] = (0, 1, 2, 3, 4),
                    tz_name: str = "UTC") -> List[FreeSlot]:
    """Free gaps of at least ``min_minutes`` inside working hours.

    Working hours are wall-clock times in ``tz_name``. Aware busy
    occurrences are converted into that zone; floating occurrences are
    read as wall time in that zone. All-day occurrences are ignored.
    ``last_day`` is inclusive.
    """
    zone = _load_zone(tz_name)
    if zone is None:
        if tz_name.upper() in ("UTC", "Z"):
            zone = timezone.utc
        else:
            raise ValueError(f"unknown time zone {tz_name!r}")

    busy_by_day: Dict[date, List[Tuple[datetime, datetime]]] = {}
    for occ in occurrences:
        if occ.is_all_day:
            continue
        start = occ.start.astimezone(zone) if occ.start.tzinfo \
            else occ.start.replace(tzinfo=zone)
        end = occ.end.astimezone(zone) if occ.end.tzinfo \
            else occ.end.replace(tzinfo=zone)
        if _wall(end) <= _wall(start):
            continue
        day = _wall(start).date()
        final_day = _wall(end).date()
        while day <= final_day:
            busy_by_day.setdefault(day, []).append((_wall(start), _wall(end)))
            day += timedelta(days=1)

    slots: List[FreeSlot] = []
    day = first_day
    while day <= last_day:
        if day.weekday() in weekdays:
            window_open = datetime.combine(day, work_start)
            window_close = datetime.combine(day, work_end)
            busy = sorted(
                (max(s, window_open), min(e, window_close))
                for s, e in busy_by_day.get(day, [])
                if min(e, window_close) > max(s, window_open))
            cursor = window_open
            merged: List[Tuple[datetime, datetime]] = []
            for start, end in busy:
                if merged and start <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], end))
                else:
                    merged.append((start, end))
            for start, end in merged:
                if (start - cursor).total_seconds() / 60.0 >= min_minutes:
                    slots.append(FreeSlot(day, cursor.time(), start.time()))
                cursor = max(cursor, end)
            if (window_close - cursor).total_seconds() / 60.0 >= min_minutes:
                slots.append(FreeSlot(day, cursor.time(), window_close.time()))
        day += timedelta(days=1)
    return slots


def compute_stats(cal: Calendar,
                  occurrences: Sequence[Occurrence]) -> dict:
    """Summary statistics for the expanded window."""
    per_summary: Dict[str, dict] = {}
    busy_seconds = 0.0
    all_day = 0
    for occ in occurrences:
        entry = per_summary.setdefault(
            occ.summary or "(no summary)",
            {"summary": occ.summary or "(no summary)",
             "occurrences": 0, "busy_hours": 0.0, "all_day": 0})
        entry["occurrences"] += 1
        if occ.is_all_day:
            all_day += 1
            entry["all_day"] += 1
        else:
            seconds = max(0.0, (comparable(occ.end)
                                - comparable(occ.start)).total_seconds())
            busy_seconds += seconds
            entry["busy_hours"] += seconds / 3600.0
    for entry in per_summary.values():
        entry["busy_hours"] = round(entry["busy_hours"], 2)
    return {
        "calendar_name": cal.name,
        "events": len(cal.events),
        "cancelled_events": sum(1 for e in cal.events if e.cancelled),
        "recurring_events": sum(1 for e in cal.events if e.rrule),
        "occurrences": len(occurrences),
        "all_day_occurrences": all_day,
        "busy_hours": round(busy_seconds / 3600.0, 2),
        "by_summary": sorted(per_summary.values(),
                             key=lambda e: (-e["busy_hours"], e["summary"])),
    }
