"""Tests for ics-schedule-doctor-offline. Developer: Zeraig Amine."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ics_doctor.cli import main, parse_window_bound
from ics_doctor.core import (
    ExpansionError,
    check_calendar,
    compute_stats,
    expand_calendar,
    find_conflicts,
    find_free_slots,
    parse_calendar,
    parse_duration,
    unescape_text,
    unfold_lines,
)

SAMPLE = (Path(__file__).resolve().parent.parent
          / "examples" / "sample.ics").read_text(encoding="utf-8")


def cal(*events):
    body = "\n".join(events)
    return parse_calendar(
        "BEGIN:VCALENDAR\nVERSION:2.0\n" + body + "\nEND:VCALENDAR\n")


def event(uid="e1", summary="Event", start="20260105T090000Z",
          end="20260105T100000Z", extra="", start_params="", end_params=""):
    lines = ["BEGIN:VEVENT", f"UID:{uid}", f"SUMMARY:{summary}",
             f"DTSTART{start_params}:{start}"]
    if end is not None:
        lines.append(f"DTEND{end_params}:{end}")
    if extra:
        lines.append(extra)
    lines.append("END:VEVENT")
    return "\n".join(lines)


def expand(calendar, first="2026-01-01", last="2026-12-31"):
    return expand_calendar(
        calendar,
        parse_window_bound(first, is_end=False),
        parse_window_bound(last, is_end=True))


def starts(calendar, first="2026-01-01", last="2026-12-31"):
    return [occ.start.date().isoformat()
            for occ in expand(calendar, first, last)]


class ParserTests(unittest.TestCase):
    def test_unfolding_space_and_tab(self):
        lines = unfold_lines("SUMMARY:Long ti\r\n tle\r\n\tcontinued\r\nUID:x")
        self.assertEqual(lines[0][1], "SUMMARY:Long titlecontinued")
        self.assertEqual(lines[1][1], "UID:x")

    def test_text_unescaping(self):
        self.assertEqual(
            unescape_text(r"a\,b\;c\nd\\e\Nf"), "a,b;c\nd\\e\nf")

    def test_escaped_summary_and_location(self):
        calendar = cal(event(summary=r"Meet\, greet\; plan"))
        self.assertEqual(calendar.events[0].summary, "Meet, greet; plan")

    def test_crlf_and_params(self):
        text = ("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:u1\r\n"
                "SUMMARY:Paris\r\n"
                "DTSTART;TZID=Europe/Paris:20260105T090000\r\n"
                "DTEND;TZID=Europe/Paris:20260105T100000\r\n"
                "END:VEVENT\r\nEND:VCALENDAR\r\n")
        calendar = parse_calendar(text)
        occ = expand(calendar)[0]
        self.assertEqual(occ.start.utcoffset().total_seconds(), 3600)

    def test_quoted_tzid_param(self):
        calendar = cal(event(
            start="20260105T090000", end="20260105T100000",
            start_params=';TZID="Europe/Paris"',
            end_params=';TZID="Europe/Paris"'))
        self.assertEqual(expand(calendar)[0].start.hour, 9)
        self.assertIsNotNone(expand(calendar)[0].start.tzinfo)

    def test_utc_and_floating(self):
        calendar = cal(
            event(uid="utc"),
            event(uid="float", start="20260106T090000",
                  end="20260106T100000"))
        occs = expand(calendar)
        self.assertIsNotNone(occs[0].start.tzinfo)
        self.assertIsNone(occs[1].start.tzinfo)

    def test_all_day_date(self):
        calendar = cal(event(start="20260120", end="20260121",
                             start_params=";VALUE=DATE",
                             end_params=";VALUE=DATE"))
        occ = expand(calendar)[0]
        self.assertTrue(occ.is_all_day)
        self.assertEqual((occ.end - occ.start).days, 1)

    def test_duration_parsing(self):
        self.assertEqual(parse_duration("PT45M").total_seconds(), 2700)
        self.assertEqual(parse_duration("P1DT2H30M").total_seconds(),
                         95400)
        self.assertEqual(parse_duration("P2W").days, 14)
        self.assertIsNone(parse_duration("P"))
        self.assertIsNone(parse_duration("tomorrow"))

    def test_duration_instead_of_dtend(self):
        calendar = cal(event(end=None, extra="DURATION:PT90M"))
        occ = expand(calendar)[0]
        self.assertEqual((occ.end - occ.start).total_seconds(), 5400)

    def test_unknown_tzid_warns_and_keeps_event(self):
        calendar = cal(event(start="20260105T090000",
                             end="20260105T100000",
                             start_params=";TZID=Nowhere/Special",
                             end_params=";TZID=Nowhere/Special"))
        warnings = check_calendar(calendar)
        self.assertTrue(any("unknown TZID" in w for w in warnings))
        self.assertEqual(len(expand(calendar)), 1)

    def test_invalid_datetime_warns(self):
        calendar = cal(event(start="20261340T090000Z"))
        self.assertTrue(any("DTSTART" in w
                            for w in check_calendar(calendar)))

    def test_nested_valarm_ignored(self):
        calendar = cal(event(extra=(
            "BEGIN:VALARM\nTRIGGER:-PT15M\nSUMMARY:Alarm\nEND:VALARM")))
        self.assertEqual(calendar.events[0].summary, "Event")

    def test_cancelled_event_excluded(self):
        calendar = cal(event(extra="STATUS:CANCELLED"))
        self.assertEqual(expand(calendar), [])

    def test_sample_calendar_parses(self):
        calendar = parse_calendar(SAMPLE)
        self.assertEqual(len(calendar.events), 4)
        self.assertEqual(calendar.name, "Sample Schedule")
        self.assertEqual(check_calendar(calendar), [])


class RecurrenceTests(unittest.TestCase):
    def test_daily_count(self):
        calendar = cal(event(extra="RRULE:FREQ=DAILY;COUNT=3"))
        self.assertEqual(starts(calendar),
                         ["2026-01-05", "2026-01-06", "2026-01-07"])

    def test_daily_interval(self):
        calendar = cal(event(extra="RRULE:FREQ=DAILY;INTERVAL=3;COUNT=3"))
        self.assertEqual(starts(calendar),
                         ["2026-01-05", "2026-01-08", "2026-01-11"])

    def test_daily_until_datetime_inclusive(self):
        calendar = cal(event(
            extra="RRULE:FREQ=DAILY;UNTIL=20260107T090000Z"))
        self.assertEqual(len(starts(calendar)), 3)

    def test_daily_until_date_inclusive(self):
        calendar = cal(event(start="20260105", end="20260106",
                             start_params=";VALUE=DATE",
                             end_params=";VALUE=DATE",
                             extra="RRULE:FREQ=DAILY;UNTIL=20260107"))
        self.assertEqual(starts(calendar),
                         ["2026-01-05", "2026-01-06", "2026-01-07"])

    def test_daily_byday_weekday_filter(self):
        # 2026-01-02 is a Friday; weekdays only from there.
        calendar = cal(event(
            start="20260102T090000Z", end="20260102T100000Z",
            extra="RRULE:FREQ=DAILY;BYDAY=MO,TU,WE,TH,FR;COUNT=4"))
        self.assertEqual(starts(calendar), ["2026-01-02", "2026-01-05",
                                            "2026-01-06", "2026-01-07"])

    def test_weekly_default_weekday(self):
        calendar = cal(event(extra="RRULE:FREQ=WEEKLY;COUNT=3"))
        self.assertEqual(starts(calendar),
                         ["2026-01-05", "2026-01-12", "2026-01-19"])

    def test_weekly_byday_multiple_days(self):
        calendar = cal(event(
            extra="RRULE:FREQ=WEEKLY;BYDAY=MO,WE,FR;COUNT=5"))
        self.assertEqual(starts(calendar),
                         ["2026-01-05", "2026-01-07", "2026-01-09",
                          "2026-01-12", "2026-01-14"])

    def test_weekly_interval_and_wkst(self):
        calendar = cal(event(
            start="20260107T090000Z", end="20260107T100000Z",
            extra="RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE;WKST=MO;COUNT=4"))
        # Mon 2026-01-05 is before DTSTART: excluded and not counted.
        self.assertEqual(starts(calendar),
                         ["2026-01-07", "2026-01-19",
                          "2026-01-21", "2026-02-02"])

    def test_monthly_same_day_skips_short_months(self):
        calendar = cal(event(
            start="20260131T090000Z", end="20260131T100000Z",
            extra="RRULE:FREQ=MONTHLY;COUNT=3"))
        self.assertEqual(starts(calendar),
                         ["2026-01-31", "2026-03-31", "2026-05-31"])

    def test_monthly_ordinal_byday(self):
        calendar = cal(event(
            start="20260113T140000Z", end="20260113T150000Z",
            extra="RRULE:FREQ=MONTHLY;BYDAY=2TU;COUNT=4"))
        self.assertEqual(starts(calendar),
                         ["2026-01-13", "2026-02-10",
                          "2026-03-10", "2026-04-14"])

    def test_monthly_negative_ordinal_byday(self):
        calendar = cal(event(
            start="20260130T090000Z", end="20260130T100000Z",
            extra="RRULE:FREQ=MONTHLY;BYDAY=-1FR;COUNT=3"))
        self.assertEqual(starts(calendar),
                         ["2026-01-30", "2026-02-27", "2026-03-27"])

    def test_monthly_bymonthday_negative(self):
        calendar = cal(event(
            start="20260131T090000Z", end="20260131T100000Z",
            extra="RRULE:FREQ=MONTHLY;BYMONTHDAY=-1;COUNT=3"))
        self.assertEqual(starts(calendar),
                         ["2026-01-31", "2026-02-28", "2026-03-31"])

    def test_monthly_byday_and_bymonthday_intersect(self):
        # Friday the 13th: Feb, Mar and Nov 2026.
        calendar = cal(event(
            start="20260213T090000Z", end="20260213T100000Z",
            extra="RRULE:FREQ=MONTHLY;BYDAY=FR;BYMONTHDAY=13;COUNT=3"))
        self.assertEqual(starts(calendar),
                         ["2026-02-13", "2026-03-13", "2026-11-13"])

    def test_monthly_bysetpos_last_weekday(self):
        calendar = cal(event(
            start="20260130T090000Z", end="20260130T100000Z",
            extra=("RRULE:FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;"
                   "BYSETPOS=-1;COUNT=3")))
        self.assertEqual(starts(calendar),
                         ["2026-01-30", "2026-02-27", "2026-03-31"])

    def test_monthly_bymonth_filter(self):
        calendar = cal(event(
            extra="RRULE:FREQ=MONTHLY;BYMONTH=1,3;COUNT=3"))
        self.assertEqual(starts(calendar, last="2027-12-31"),
                         ["2026-01-05", "2026-03-05", "2027-01-05"])

    def test_yearly_leap_day(self):
        calendar = cal(event(
            start="20240229T090000Z", end="20240229T100000Z",
            extra="RRULE:FREQ=YEARLY;COUNT=3"))
        self.assertEqual(starts(calendar, "2024-01-01", "2033-12-31"),
                         ["2024-02-29", "2028-02-29", "2032-02-29"])

    def test_yearly_bymonth_bymonthday(self):
        calendar = cal(event(
            start="20260115T090000Z", end="20260115T100000Z",
            extra="RRULE:FREQ=YEARLY;BYMONTH=1,7;BYMONTHDAY=15;COUNT=4"))
        self.assertEqual(starts(calendar, last="2027-12-31"),
                         ["2026-01-15", "2026-07-15",
                          "2027-01-15", "2027-07-15"])

    def test_yearly_ordinal_byday_with_bymonth(self):
        # First Monday of September (Labor Day pattern).
        calendar = cal(event(
            start="20260907T090000Z", end="20260907T100000Z",
            extra="RRULE:FREQ=YEARLY;BYMONTH=9;BYDAY=1MO;COUNT=3"))
        self.assertEqual(starts(calendar, last="2028-12-31"),
                         ["2026-09-07", "2027-09-06", "2028-09-04"])

    def test_yearly_ordinal_byday_of_year(self):
        calendar = cal(event(
            start="20260518T090000Z", end="20260518T100000Z",
            extra="RRULE:FREQ=YEARLY;BYDAY=20MO;COUNT=2"))
        self.assertEqual(starts(calendar, last="2027-12-31"),
                         ["2026-05-18", "2027-05-17"])

    def test_exdate_removes_and_rdate_adds(self):
        calendar = cal(event(extra=(
            "RRULE:FREQ=WEEKLY;COUNT=4\n"
            "EXDATE:20260112T090000Z\n"
            "RDATE:20260123T090000Z")))
        self.assertEqual(starts(calendar),
                         ["2026-01-05", "2026-01-19",
                          "2026-01-23", "2026-01-26"])

    def test_exdate_multiple_values_one_line(self):
        calendar = cal(event(extra=(
            "RRULE:FREQ=DAILY;COUNT=5\n"
            "EXDATE:20260106T090000Z,20260108T090000Z")))
        self.assertEqual(starts(calendar),
                         ["2026-01-05", "2026-01-07", "2026-01-09"])

    def test_window_bounds_expansion(self):
        calendar = cal(event(extra="RRULE:FREQ=DAILY"))
        self.assertEqual(starts(calendar, "2026-02-01", "2026-02-03"),
                         ["2026-02-01", "2026-02-02", "2026-02-03"])

    def test_count_before_window_still_counts(self):
        calendar = cal(event(extra="RRULE:FREQ=DAILY;COUNT=10"))
        self.assertEqual(starts(calendar, "2026-01-12", "2026-01-31"),
                         ["2026-01-12", "2026-01-13", "2026-01-14"])

    def test_dst_weekly_keeps_wall_time_paris(self):
        calendar = cal(event(
            start="20260323T090000", end="20260323T100000",
            start_params=";TZID=Europe/Paris",
            end_params=";TZID=Europe/Paris",
            extra="RRULE:FREQ=WEEKLY;COUNT=3"))
        occs = expand(calendar, "2026-03-01", "2026-04-30")
        self.assertEqual([o.start.hour for o in occs], [9, 9, 9])
        offsets = [o.start.utcoffset().total_seconds() / 3600
                   for o in occs]
        # DST in Europe/Paris starts 2026-03-29: +01:00 then +02:00.
        self.assertEqual(offsets, [1.0, 2.0, 2.0])

    def test_dst_autumn_keeps_wall_time_paris(self):
        calendar = cal(event(
            start="20261019T090000", end="20261019T100000",
            start_params=";TZID=Europe/Paris",
            end_params=";TZID=Europe/Paris",
            extra="RRULE:FREQ=WEEKLY;COUNT=3"))
        occs = expand(calendar, "2026-10-01", "2026-11-30")
        offsets = [o.start.utcoffset().total_seconds() / 3600
                   for o in occs]
        self.assertEqual(offsets, [2.0, 1.0, 1.0])

    def test_safety_cap_raises(self):
        calendar = cal(event(
            start="20200101T090000Z", end="20200101T100000Z",
            extra="RRULE:FREQ=DAILY;COUNT=100000"))
        with self.assertRaises(ExpansionError):
            expand(calendar, "2020-01-01", "2099-12-31")

    def test_unsupported_freq_single_occurrence(self):
        calendar = cal(event(extra="RRULE:FREQ=HOURLY;COUNT=5"))
        self.assertEqual(len(expand(calendar)), 1)
        self.assertTrue(any("FREQ=HOURLY" in w
                            for w in check_calendar(calendar)))

    def test_recurrence_id_override_moves_instance(self):
        calendar = cal(
            event(extra="RRULE:FREQ=WEEKLY;COUNT=3"),
            event(summary="Moved", start="20260113T110000Z",
                  end="20260113T120000Z",
                  extra="RECURRENCE-ID:20260112T090000Z"))
        occs = expand(calendar)
        self.assertEqual(
            [(o.start.day, o.summary) for o in occs],
            [(5, "Event"), (13, "Moved"), (19, "Event")])

    def test_recurrence_id_cancelled_override_removes(self):
        calendar = cal(
            event(extra="RRULE:FREQ=WEEKLY;COUNT=3"),
            event(start="20260112T090000Z", end="20260112T100000Z",
                  extra="RECURRENCE-ID:20260112T090000Z\nSTATUS:CANCELLED"))
        self.assertEqual(starts(calendar),
                         ["2026-01-05", "2026-01-19"])

    def test_sample_expansion(self):
        calendar = parse_calendar(SAMPLE)
        occs = expand(calendar, "2026-01-01", "2026-02-28")
        weekly = [o for o in occs if o.summary == "Weekly team meeting"]
        # 6 generated, 2026-01-19 excluded, 2026-01-23 added via RDATE.
        self.assertEqual([o.start.date().isoformat() for o in weekly],
                         ["2026-01-05", "2026-01-12", "2026-01-23",
                          "2026-01-26", "2026-02-02", "2026-02-09"])


class AnalysisTests(unittest.TestCase):
    def test_conflict_detected(self):
        calendar = cal(
            event(uid="a"),
            event(uid="b", summary="Other", start="20260105T093000Z",
                  end="20260105T103000Z"))
        pairs = find_conflicts(expand(calendar))
        self.assertEqual(len(pairs), 1)

    def test_back_to_back_not_conflict(self):
        calendar = cal(
            event(uid="a"),
            event(uid="b", summary="Next", start="20260105T100000Z",
                  end="20260105T110000Z"))
        self.assertEqual(find_conflicts(expand(calendar)), [])

    def test_all_day_ignored_by_default_included_on_request(self):
        calendar = cal(
            event(uid="a"),
            event(uid="b", summary="Holiday", start="20260105",
                  end="20260106", start_params=";VALUE=DATE",
                  end_params=";VALUE=DATE"))
        occs = expand(calendar)
        self.assertEqual(find_conflicts(occs), [])
        self.assertEqual(len(find_conflicts(occs, include_all_day=True)), 1)

    def test_sample_has_one_conflict(self):
        calendar = parse_calendar(SAMPLE)
        pairs = find_conflicts(expand(calendar, "2026-01-01", "2026-02-28"))
        self.assertEqual(len(pairs), 1)
        summaries = {pairs[0][0].summary, pairs[0][1].summary}
        self.assertEqual(summaries,
                         {"Weekly team meeting", "Design review"})

    def test_free_slots_basic(self):
        calendar = cal(event(start="20260105T100000Z",
                             end="20260105T110000Z"))
        slots = find_free_slots(
            expand(calendar), date(2026, 1, 5), date(2026, 1, 5),
            min_minutes=60, work_start=time(9, 0), work_end=time(17, 0),
            weekdays=[0], tz_name="UTC")
        self.assertEqual([(s.start.hour, s.end.hour) for s in slots],
                         [(9, 10), (11, 17)])

    def test_free_slots_min_minutes_and_weekend_skip(self):
        calendar = cal(event(start="20260102T090000Z",
                             end="20260102T163000Z"))  # Friday
        slots = find_free_slots(
            expand(calendar), date(2026, 1, 2), date(2026, 1, 5),
            min_minutes=60, weekdays=[0, 1, 2, 3, 4], tz_name="UTC")
        # Fri has only 30 min free; Sat/Sun skipped; Mon fully free.
        self.assertEqual([s.day.isoformat() for s in slots],
                         ["2026-01-05"])
        self.assertEqual(slots[0].minutes, 480)

    def test_free_slots_timezone_conversion(self):
        # 09:00-10:00 Europe/Paris is 08:00-09:00 UTC in January.
        calendar = cal(event(
            start="20260105T090000", end="20260105T100000",
            start_params=";TZID=Europe/Paris",
            end_params=";TZID=Europe/Paris"))
        slots = find_free_slots(
            expand(calendar), date(2026, 1, 5), date(2026, 1, 5),
            min_minutes=30, work_start=time(9, 0), work_end=time(17, 0),
            weekdays=[0], tz_name="Europe/Paris")
        self.assertEqual([(s.start.hour, s.end.hour) for s in slots],
                         [(10, 17)])

    def test_free_slots_unknown_tz_raises(self):
        with self.assertRaises(ValueError):
            find_free_slots([], date(2026, 1, 5), date(2026, 1, 5),
                            tz_name="Nowhere/Special")

    def test_stats(self):
        calendar = parse_calendar(SAMPLE)
        occs = expand(calendar, "2026-01-01", "2026-02-28")
        stats = compute_stats(calendar, occs)
        self.assertEqual(stats["events"], 4)
        self.assertEqual(stats["occurrences"], 10)
        self.assertEqual(stats["all_day_occurrences"], 1)
        # 6x1h weekly + 2x1h monthly in window + 1h design review.
        self.assertEqual(stats["busy_hours"], 9.0)


class CheckTests(unittest.TestCase):
    def test_missing_uid_and_dtstart(self):
        calendar = parse_calendar(
            "BEGIN:VCALENDAR\nBEGIN:VEVENT\nSUMMARY:No ids\n"
            "END:VEVENT\nEND:VCALENDAR\n")
        warnings = check_calendar(calendar)
        self.assertTrue(any("missing UID" in w for w in warnings))
        self.assertTrue(any("missing or invalid DTSTART" in w
                            for w in warnings))

    def test_dtend_before_dtstart(self):
        calendar = cal(event(end="20260105T080000Z"))
        self.assertTrue(any("DTEND is before DTSTART" in w
                            for w in check_calendar(calendar)))

    def test_unsupported_rrule_part(self):
        calendar = cal(event(
            extra="RRULE:FREQ=DAILY;BYHOUR=9,17;COUNT=3"))
        self.assertTrue(any("unsupported RRULE part BYHOUR" in w
                            for w in check_calendar(calendar)))

    def test_duplicate_uid_recurrence_id(self):
        calendar = cal(event(uid="dup"), event(uid="dup"))
        self.assertTrue(any("duplicate UID+RECURRENCE-ID" in w
                            for w in check_calendar(calendar)))

    def test_count_and_until_warning(self):
        calendar = cal(event(
            extra="RRULE:FREQ=DAILY;COUNT=3;UNTIL=20260110T090000Z"))
        self.assertTrue(any("both COUNT and UNTIL" in w
                            for w in check_calendar(calendar)))

    def test_invalid_byday_warning(self):
        calendar = cal(event(extra="RRULE:FREQ=WEEKLY;BYDAY=XX;COUNT=2"))
        self.assertTrue(any("invalid BYDAY" in w
                            for w in check_calendar(calendar)))


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "sample.ics")
        Path(self.path).write_text(SAMPLE, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *argv):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = main(list(argv))
        return code, buffer.getvalue()

    def test_cli_expand_text(self):
        code, out = self.run_cli(
            "expand", self.path, "--from", "2026-01-01",
            "--to", "2026-01-31")
        self.assertEqual(code, 0)
        self.assertIn("Weekly team meeting", out)
        self.assertIn("Company holiday", out)

    def test_cli_expand_json(self):
        code, out = self.run_cli(
            "expand", self.path, "--from", "2026-01-01",
            "--to", "2026-02-28", "--json")
        rows = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(len(rows), 10)
        self.assertEqual(rows[0]["summary"], "Weekly team meeting")

    def test_cli_conflicts_csv(self):
        code, out = self.run_cli(
            "conflicts", self.path, "--from", "2026-01-01",
            "--to", "2026-02-28", "--csv")
        self.assertEqual(code, 0)
        self.assertIn("overlap_minutes", out.splitlines()[0])
        self.assertIn("Design review", out)

    def test_cli_free_and_stats(self):
        code, out = self.run_cli(
            "free", self.path, "--from", "2026-01-05",
            "--to", "2026-01-05", "--tz", "Europe/Paris",
            "--min-minutes", "120")
        self.assertEqual(code, 0)
        self.assertIn("2026-01-05", out)
        code, out = self.run_cli(
            "stats", self.path, "--from", "2026-01-01",
            "--to", "2026-02-28", "--json")
        self.assertEqual(json.loads(out)["busy_hours"], 9.0)

    def test_cli_check_ok_and_warning_exit_codes(self):
        code, out = self.run_cli("check", self.path)
        self.assertEqual(code, 0)
        self.assertIn("OK", out)
        bad = Path(self.tmp.name) / "bad.ics"
        bad.write_text("BEGIN:VCALENDAR\nBEGIN:VEVENT\nSUMMARY:X\n"
                       "END:VEVENT\nEND:VCALENDAR\n", encoding="utf-8")
        code, out = self.run_cli("check", str(bad))
        self.assertEqual(code, 1)
        self.assertIn("WARNING", out)

    def test_cli_input_file_not_modified(self):
        before = Path(self.path).read_bytes()
        self.run_cli("expand", self.path, "--from", "2026-01-01",
                     "--to", "2026-02-28")
        self.assertEqual(Path(self.path).read_bytes(), before)

    def test_window_bound_date_to_inclusive(self):
        end = parse_window_bound("2026-01-31", is_end=True)
        self.assertEqual(end.date().isoformat(), "2026-02-01")
        start = parse_window_bound("2026-01-31", is_end=False)
        self.assertEqual(start.hour, 0)


if __name__ == "__main__":
    unittest.main()
