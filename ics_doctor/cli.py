"""Command line interface for ics-schedule-doctor-offline.

Developer: Zeraig Amine
License: MIT
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from .core import (
    WEEKDAYS,
    Calendar,
    ExpansionError,
    Occurrence,
    check_calendar,
    comparable,
    compute_stats,
    expand_calendar,
    find_conflicts,
    find_free_slots,
    overlap_minutes,
    parse_calendar,
)

VERSION = "1.0.0"


def parse_window_bound(raw: str, *, is_end: bool) -> datetime:
    """Parse a --from/--to bound onto the comparable (UTC) timeline.

    Accepts YYYY-MM-DD or an ISO datetime such as 2026-01-05T09:00,
    2026-01-05T09:00:00Z or 2026-01-05T09:00+01:00. A date-only
    --from means midnight at the start of that day; a date-only --to
    includes the whole day (it becomes midnight of the next day, and
    the window end is exclusive). A datetime --to is exclusive.
    """
    raw = raw.strip()
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        day = None
    if day is not None and len(raw) == 10:
        bound = datetime(day.year, day.month, day.day)
        return bound + timedelta(days=1) if is_end else bound
    text = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid date/datetime {raw!r}; use YYYY-MM-DD or "
            "YYYY-MM-DDTHH:MM[:SS][Z|+HH:MM]")
    return comparable(dt)


def _window(args) -> Tuple[datetime, datetime]:
    start = parse_window_bound(args.from_date, is_end=False)
    end = parse_window_bound(args.to_date, is_end=True)
    if end <= start:
        raise SystemExit("error: --to must be after --from")
    return start, end


def _load(path: str) -> Calendar:
    try:
        text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        raise SystemExit(f"error: cannot read {path}: {exc.strerror or exc}")
    return parse_calendar(text)


def _emit(rows: List[dict], fieldnames: List[str], args,
          text_lines: List[str]) -> None:
    if getattr(args, "json", False):
        print(json.dumps(rows, indent=2, ensure_ascii=False))
    elif getattr(args, "csv", False):
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=fieldnames,
                                extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
        sys.stdout.write(buffer.getvalue())
    else:
        for line in text_lines:
            print(line)


def _occ_row(occ: Occurrence) -> dict:
    return {
        "start": occ.start.isoformat(),
        "end": occ.end.isoformat(),
        "summary": occ.summary,
        "uid": occ.uid or "",
        "location": occ.event.location,
        "all_day": occ.is_all_day,
    }


def _occ_text(occ: Occurrence) -> str:
    kind = "all-day" if occ.is_all_day else "timed  "
    line = (f"{occ.start.isoformat()} -> {occ.end.isoformat()}  "
            f"[{kind}]  {occ.summary or '(no summary)'}")
    if occ.event.location:
        line += f"  @ {occ.event.location}"
    return line


def _expand(args) -> Tuple[Calendar, List[Occurrence],
                           datetime, datetime]:
    cal = _load(args.file)
    start, end = _window(args)
    try:
        occurrences = expand_calendar(cal, start, end)
    except ExpansionError as exc:
        raise SystemExit(f"error: {exc}")
    return cal, occurrences, start, end


def cmd_expand(args) -> int:
    _, occurrences, _, _ = _expand(args)
    rows = [_occ_row(occ) for occ in occurrences]
    lines = [_occ_text(occ) for occ in occurrences] or \
        ["No occurrences in the window."]
    _emit(rows, ["start", "end", "summary", "uid", "location", "all_day"],
          args, lines)
    return 0


def cmd_conflicts(args) -> int:
    _, occurrences, _, _ = _expand(args)
    pairs = find_conflicts(occurrences,
                           include_all_day=args.include_all_day)
    rows = [{
        "first_summary": first.summary,
        "first_start": first.start.isoformat(),
        "first_end": first.end.isoformat(),
        "second_summary": second.summary,
        "second_start": second.start.isoformat(),
        "second_end": second.end.isoformat(),
        "overlap_minutes": round(overlap_minutes(first, second), 1),
    } for first, second in pairs]
    lines = [
        f"CONFLICT {row['overlap_minutes']:g} min: "
        f"{row['first_summary']} ({row['first_start']} -> {row['first_end']})"
        f"  overlaps  "
        f"{row['second_summary']} ({row['second_start']} -> {row['second_end']})"
        for row in rows
    ] or ["No conflicts in the window."]
    _emit(rows, list(rows[0].keys()) if rows else
          ["first_summary", "first_start", "first_end", "second_summary",
           "second_start", "second_end", "overlap_minutes"], args, lines)
    return 0


def _parse_clock(raw: str) -> time:
    try:
        parts = raw.strip().split(":")
        return time(int(parts[0]), int(parts[1]),
                    int(parts[2]) if len(parts) > 2 else 0)
    except (ValueError, IndexError):
        raise argparse.ArgumentTypeError(
            f"invalid time {raw!r}; use HH:MM")


def _parse_weekdays(raw: str) -> List[int]:
    days = []
    for token in raw.split(","):
        token = token.strip().upper()
        if token not in WEEKDAYS:
            raise argparse.ArgumentTypeError(
                f"invalid weekday {token!r}; use MO,TU,WE,TH,FR,SA,SU")
        days.append(WEEKDAYS[token])
    return days


def cmd_free(args) -> int:
    _, occurrences, start, end = _expand(args)
    if args.work_end <= args.work_start:
        raise SystemExit("error: --work-end must be after --work-start")
    first_day = start.date()
    # Window end is exclusive; the last day with any window time is the
    # day before a midnight end.
    last_day = (end - timedelta(microseconds=1)).date()
    try:
        slots = find_free_slots(
            occurrences, first_day, last_day,
            min_minutes=args.min_minutes,
            work_start=args.work_start, work_end=args.work_end,
            weekdays=args.weekdays, tz_name=args.tz)
    except ValueError as exc:
        raise SystemExit(f"error: {exc}")
    rows = [{
        "date": slot.day.isoformat(),
        "weekday": slot.day.strftime("%a"),
        "start": slot.start.strftime("%H:%M"),
        "end": slot.end.strftime("%H:%M"),
        "minutes": int(slot.minutes) if slot.minutes == int(slot.minutes)
        else round(slot.minutes, 1),
        "tz": args.tz,
    } for slot in slots]
    lines = [
        f"{row['date']} {row['weekday']}  {row['start']} -> {row['end']}  "
        f"({row['minutes']} min free, {row['tz']})" for row in rows
    ] or ["No free slots of that length in the window."]
    _emit(rows, ["date", "weekday", "start", "end", "minutes", "tz"],
          args, lines)
    return 0


def cmd_stats(args) -> int:
    cal, occurrences, _, _ = _expand(args)
    stats = compute_stats(cal, occurrences)
    if args.json:
        print(json.dumps(stats, indent=2, ensure_ascii=False))
        return 0
    if args.csv:
        rows = stats["by_summary"]
        _emit(rows, ["summary", "occurrences", "busy_hours", "all_day"],
              args, [])
        return 0
    print(f"Calendar: {stats['calendar_name'] or '(unnamed)'}")
    print(f"Events in file: {stats['events']} "
          f"({stats['recurring_events']} recurring, "
          f"{stats['cancelled_events']} cancelled)")
    print(f"Occurrences in window: {stats['occurrences']} "
          f"({stats['all_day_occurrences']} all-day)")
    print(f"Busy time in window: {stats['busy_hours']:g} hours "
          "(timed occurrences only; overlaps counted per occurrence)")
    print("By summary:")
    for entry in stats["by_summary"]:
        print(f"  {entry['summary']}: {entry['occurrences']} occurrence(s), "
              f"{entry['busy_hours']:g} busy hour(s)"
              + (f", {entry['all_day']} all-day" if entry["all_day"] else ""))
    return 0


def cmd_check(args) -> int:
    cal = _load(args.file)
    warnings = check_calendar(cal)
    if args.json:
        print(json.dumps({"file": args.file, "events": len(cal.events),
                          "warnings": warnings},
                         indent=2, ensure_ascii=False))
    elif args.csv:
        _emit([{"warning": w} for w in warnings], ["warning"], args, [])
    elif warnings:
        for warning in warnings:
            print(f"WARNING: {warning}")
        print(f"{len(warnings)} warning(s) in {len(cal.events)} event(s).")
    else:
        print(f"OK: no warnings in {len(cal.events)} event(s).")
    return 1 if warnings else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ics-doctor",
        description="Offline iCalendar (.ics) schedule doctor: expand "
                    "recurrences, find conflicts and free slots, check "
                    "a calendar for problems. Input files are never "
                    "modified. Developer: Zeraig Amine.")
    parser.add_argument("--version", action="version",
                        version=f"ics-schedule-doctor-offline {VERSION} "
                                "by Zeraig Amine")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(name: str, help_text: str, window: bool = True):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("file", help="path to the .ics file")
        if window:
            cmd.add_argument("--from", dest="from_date", required=True,
                             metavar="DATE",
                             help="window start, YYYY-MM-DD or ISO "
                                  "datetime (required: expansion is "
                                  "always bounded)")
            cmd.add_argument("--to", dest="to_date", required=True,
                             metavar="DATE",
                             help="window end; a date includes that "
                                  "whole day, a datetime is exclusive")
        fmt = cmd.add_mutually_exclusive_group()
        fmt.add_argument("--json", action="store_true",
                         help="output JSON")
        fmt.add_argument("--csv", action="store_true",
                         help="output CSV")
        return cmd

    common("expand", "list occurrences in the window") \
        .set_defaults(func=cmd_expand)

    conflicts = common("conflicts", "list overlapping occurrence pairs")
    conflicts.add_argument(
        "--include-all-day", action="store_true",
        help="also treat all-day occurrences as conflicts "
             "(default: all-day events are date markers and are ignored)")
    conflicts.set_defaults(func=cmd_conflicts)

    free = common("free", "list free slots inside working hours")
    free.add_argument("--min-minutes", type=float, default=60,
                      help="minimum slot length in minutes (default 60)")
    free.add_argument("--work-start", type=_parse_clock, default=time(9, 0),
                      metavar="HH:MM", help="working day start (default 09:00)")
    free.add_argument("--work-end", type=_parse_clock, default=time(17, 0),
                      metavar="HH:MM", help="working day end (default 17:00)")
    free.add_argument("--weekdays", type=_parse_weekdays,
                      default=[0, 1, 2, 3, 4], metavar="MO,TU,...",
                      help="days to consider (default MO,TU,WE,TH,FR)")
    free.add_argument("--tz", default="UTC", metavar="ZONE",
                      help="time zone the working hours are in "
                           "(default UTC; e.g. Europe/Paris)")
    free.set_defaults(func=cmd_free)

    common("stats", "occurrence and busy-hour statistics") \
        .set_defaults(func=cmd_stats)
    common("check", "validate the calendar and report warnings",
           window=False).set_defaults(func=cmd_check)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
