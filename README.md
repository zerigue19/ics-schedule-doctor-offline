# ics-schedule-doctor-offline

An offline iCalendar (`.ics`) schedule doctor: expand recurrences, find
conflicts, find free slots inside working hours, compute busy-time
statistics, and validate a calendar for common problems. Pure Python 3
standard library, no network, no dependencies, and the input file is
never modified.

**Developer: Zeraig Amine** · License: MIT · Version 1.0.0

## Why

Exported calendars from Google Calendar, Outlook, Apple Calendar and
Thunderbird are easy to produce and hard to audit. Questions like
"where do my recurring meetings actually land next quarter?", "which
occurrences overlap?", "where is a free two-hour block this week?" or
"is this `.ics` file even well-formed?" normally need a calendar app.
This tool answers them from the command line, offline, with text, JSON
or CSV output you can pipe into other tools.

## Requirements

- Python 3.9 or newer (uses `zoneinfo` from the standard library).
- On Windows, install the `tzdata` package so `zoneinfo` can resolve
  IANA zone names such as `Europe/Paris`:
  `python -m pip install tzdata`. On Linux and macOS the system time
  zone database is used and nothing extra is needed.

No installation step is required: run it from the repository root with
`python -m ics_doctor ...`.

## Usage

Every command except `check` needs an explicit `--from`/`--to` window.
That is deliberate: recurrence expansion is always bounded, so an
open-ended rule can never run forever. A date-only `--from` means the
start of that day; a date-only `--to` includes the whole day. ISO
datetimes are also accepted (`2026-01-05T09:00`, `...Z`,
`...+01:00`); a datetime `--to` is exclusive. Window bounds are read
on the UTC timeline (see "Known limits").

```text
python -m ics_doctor expand    FILE --from DATE --to DATE [--json|--csv]
python -m ics_doctor conflicts FILE --from DATE --to DATE [--include-all-day] [--json|--csv]
python -m ics_doctor free      FILE --from DATE --to DATE [--min-minutes N]
                               [--work-start HH:MM] [--work-end HH:MM]
                               [--weekdays MO,TU,WE,TH,FR] [--tz ZONE]
                               [--json|--csv]
python -m ics_doctor stats     FILE --from DATE --to DATE [--json|--csv]
python -m ics_doctor check     FILE [--json|--csv]
```

- `expand` lists every occurrence overlapping the window, sorted by
  start, with its time zone offset preserved.
- `conflicts` lists overlapping occurrence pairs and the overlap in
  minutes. Back-to-back occurrences (one ends exactly when the next
  starts) are **not** conflicts. All-day occurrences are ignored by
  default because they are date markers, not timed commitments; pass
  `--include-all-day` to include them. Zero-duration occurrences never
  conflict.
- `free` lists free slots of at least `--min-minutes` (default 60)
  inside working hours (default 09:00-17:00, Monday-Friday). Working
  hours are wall-clock times in `--tz` (default `UTC`, for example
  `--tz Europe/Paris`). All-day occurrences do not block free slots.
- `stats` reports event counts, occurrence counts, total busy hours
  (timed occurrences only; overlaps are counted per occurrence) and a
  per-summary breakdown.
- `check` validates the file and prints warnings (missing UID or
  DTSTART, DTEND before DTSTART, unknown TZID, unsupported RRULE
  parts, duplicate UID+RECURRENCE-ID, and more). Exit code is `0` when
  clean and `1` when warnings were found, so it works in scripts/CI.

## Example (real output)

`examples/sample.ics` contains a weekly `Europe/Paris` meeting with an
`EXDATE` (2026-01-19 removed) and an `RDATE` (extra session on
2026-01-23), a monthly second-Tuesday review, an all-day holiday, and
a deliberate conflict on 2026-01-12. The output below was produced by
running these exact commands against that file.

```console
$ python -m ics_doctor expand examples/sample.ics --from 2026-01-01 --to 2026-02-28
2026-01-05T09:00:00+01:00 -> 2026-01-05T10:00:00+01:00  [timed  ]  Weekly team meeting  @ Room A
2026-01-12T09:00:00+01:00 -> 2026-01-12T10:00:00+01:00  [timed  ]  Weekly team meeting  @ Room A
2026-01-12T09:30:00+01:00 -> 2026-01-12T10:30:00+01:00  [timed  ]  Design review  @ Room A
2026-01-13T14:00:00+00:00 -> 2026-01-13T15:00:00+00:00  [timed  ]  Monthly report review  @ Room B
2026-01-20T00:00:00 -> 2026-01-21T00:00:00  [all-day]  Company holiday
2026-01-23T09:00:00+01:00 -> 2026-01-23T10:00:00+01:00  [timed  ]  Weekly team meeting  @ Room A
2026-01-26T09:00:00+01:00 -> 2026-01-26T10:00:00+01:00  [timed  ]  Weekly team meeting  @ Room A
2026-02-02T09:00:00+01:00 -> 2026-02-02T10:00:00+01:00  [timed  ]  Weekly team meeting  @ Room A
2026-02-09T09:00:00+01:00 -> 2026-02-09T10:00:00+01:00  [timed  ]  Weekly team meeting  @ Room A
2026-02-10T14:00:00+00:00 -> 2026-02-10T15:00:00+00:00  [timed  ]  Monthly report review  @ Room B

$ python -m ics_doctor conflicts examples/sample.ics --from 2026-01-01 --to 2026-02-28
CONFLICT 30 min: Weekly team meeting (2026-01-12T09:00:00+01:00 -> 2026-01-12T10:00:00+01:00)  overlaps  Design review (2026-01-12T09:30:00+01:00 -> 2026-01-12T10:30:00+01:00)

$ python -m ics_doctor free examples/sample.ics --from 2026-01-05 --to 2026-01-09 --tz Europe/Paris --min-minutes 120
2026-01-05 Mon  10:00 -> 17:00  (420 min free, Europe/Paris)
2026-01-06 Tue  09:00 -> 17:00  (480 min free, Europe/Paris)
2026-01-07 Wed  09:00 -> 17:00  (480 min free, Europe/Paris)
2026-01-08 Thu  09:00 -> 17:00  (480 min free, Europe/Paris)
2026-01-09 Fri  09:00 -> 17:00  (480 min free, Europe/Paris)
```

```console
$ python -m ics_doctor stats examples/sample.ics --from 2026-01-01 --to 2026-02-28
Calendar: Sample Schedule
Events in file: 4 (2 recurring, 0 cancelled)
Occurrences in window: 10 (1 all-day)
Busy time in window: 9 hours (timed occurrences only; overlaps counted per occurrence)
By summary:
  Weekly team meeting: 6 occurrence(s), 6 busy hour(s)
  Monthly report review: 2 occurrence(s), 2 busy hour(s)
  Design review: 1 occurrence(s), 1 busy hour(s)
  Company holiday: 1 occurrence(s), 0 busy hour(s), 1 all-day

$ python -m ics_doctor check examples/sample.ics
OK: no warnings in 4 event(s).
```

## Supported iCalendar subset (RFC 5545)

Parsing:

- Line unfolding (CRLF/LF/CR, space/tab continuations), property
  parameters (`TZID`, `VALUE=DATE`, quoted parameter values), and TEXT
  unescaping (`\,` `\;` `\n` `\\`).
- `VEVENT` with `UID`, `SUMMARY`, `LOCATION`, `DESCRIPTION`, `STATUS`
  (cancelled events are excluded from expansion), `DTSTART`, `DTEND`,
  `DURATION` (for example `PT90M`, `P1DT2H30M`, `P2W`), `RRULE`,
  `EXDATE`, `RDATE` (multiple lines and comma-separated values), and
  exact-instance `RECURRENCE-ID` overrides (a moved instance replaces
  the master occurrence; a cancelled override removes it).
- Date-times: UTC (`Z`), floating, all-day `DATE`, and `TZID` resolved
  through `zoneinfo`. An unknown TZID produces a clear warning and the
  value is kept as floating time instead of failing the whole file.
- Recurring events keep their local wall time across DST changes: a
  weekly 09:00 `Europe/Paris` meeting stays at 09:00 local while its
  UTC offset moves between +01:00 and +02:00 (covered by tests).

Recurrence (`RRULE`):

- `FREQ=DAILY|WEEKLY|MONTHLY|YEARLY`, `INTERVAL`, `COUNT`, `UNTIL`
  (DATE and DATE-TIME, inclusive), `WKST`.
- `BYDAY` including ordinal forms for MONTHLY/YEARLY (`2TU`, `-1FR`,
  `1MO` with `BYMONTH`, `20MO` for the 20th Monday of the year),
  `BYMONTHDAY` including negative values (`-1` = last day of month),
  `BYMONTH`, and `BYSETPOS` (for example last weekday of the month:
  `FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1`).
- `BYDAY` together with `BYMONTHDAY` intersects, so
  `FREQ=MONTHLY;BYDAY=FR;BYMONTHDAY=13` means Friday the 13th.
- Candidates before `DTSTART` are excluded and do not count toward
  `COUNT`; occurrences before the window still count toward `COUNT`.
  `EXDATE` removes generated occurrences after counting, `RDATE` adds
  extra ones, duplicates are merged.
- Safety caps: expansion stops with a clear error after 20,000
  candidate occurrences or 20,000 periods for one event, instead of
  running forever on a pathological rule.

## Library use

```python
from datetime import datetime
from pathlib import Path
from ics_doctor import parse_calendar, expand_calendar, find_conflicts

cal = parse_calendar(Path("examples/sample.ics").read_text(encoding="utf-8"))
occurrences = expand_calendar(cal, datetime(2026, 1, 1), datetime(2026, 3, 1))
print(len(occurrences), "occurrences,", len(find_conflicts(occurrences)), "conflict(s)")
# 10 occurrences, 1 conflict(s)
```

`expand_calendar` takes window bounds on the UTC timeline as naive
datetimes (aware bounds are converted by the CLI layer; in library use
pass naive UTC bounds).

## Known limits (honest list)

- Only `VEVENT` is analyzed. `VTODO`, `VJOURNAL`, `VFREEBUSY` and
  alarms are ignored, and `VTIMEZONE` definitions are not parsed:
  `TZID` must be an IANA name resolvable by `zoneinfo`, otherwise the
  event is treated as floating time with a warning.
- Unsupported `RRULE` parts (`BYHOUR`, `BYMINUTE`, `BYSECOND`,
  `BYWEEKNO`, `BYYEARDAY`, `BYEASTER`) are reported by `check` and
  ignored during expansion, which can make expansion of such rules
  differ from a full RFC 5545 implementation. `FREQ=HOURLY`,
  `MINUTELY` and `SECONDLY` are not expanded (the event contributes
  its `DTSTART` occurrence only) and are reported by `check`.
- `RECURRENCE-ID;RANGE=THISANDFUTURE` is not supported (warned by
  `check`); only exact-instance overrides are merged. An override that
  moves an instance from outside the window into the window may be
  missed, because the master occurrence itself is outside the window.
- `RDATE` values of type `PERIOD` are not supported (DATE and
  DATE-TIME only) and produce a warning.
- Floating date-times have no zone: for window filtering and conflict
  detection they are taken at face value on the UTC timeline, and for
  `free` they are read as wall time in `--tz`. Window bounds are also
  on the UTC timeline, so a date-only window can shift by a few hours
  relative to a local calendar day; pass datetimes with an offset for
  exact bounds.
- Ambiguous or non-existent local times during a DST transition use
  `zoneinfo` defaults (`fold=0`); they are not specially detected.
- All-day occurrences are excluded from `conflicts` (unless
  `--include-all-day`) and from `free` slots, and contribute 0 busy
  hours in `stats`.
- The tool is read-only by design: it never writes to or modifies the
  input calendar, and there is no export command.

## Tests

```console
$ python -m unittest discover -s tests -v
```

66 tests cover the parser (unfolding, escaping, parameters, unknown
TZID, durations), daily/weekly/monthly/yearly recurrence including
ordinal `BYDAY`, `BYSETPOS`, leap years, `COUNT`/`UNTIL`/`INTERVAL`,
`EXDATE`/`RDATE`, `RECURRENCE-ID` overrides, DST transitions in
`Europe/Paris` (spring and autumn), conflicts, free slots, statistics,
validation warnings, the safety cap, and the CLI in text/JSON/CSV
modes. All tests pass on Python 3.12; CI runs the suite on Python
3.9-3.13 (`.github/workflows/ci.yml`).

## Project layout

```text
ics_doctor/
  __init__.py   public API
  __main__.py   python -m ics_doctor entry point
  core.py       parser, recurrence expansion, conflicts/free/stats/check
  cli.py        argparse CLI (expand/conflicts/free/stats/check)
examples/
  sample.ics    weekly + monthly-ordinal + all-day + deliberate conflict
tests/
  test_ics_doctor.py
```

## License

MIT, Copyright (c) 2026 Zeraig Amine. See `LICENSE`.
