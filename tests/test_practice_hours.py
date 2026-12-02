"""Offline tests for Eastern practice hours. No network."""
import os
import sys
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import main

ET = ZoneInfo("America/New_York")
PT = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 12, 2, 10, 30, tzinfo=ET)
DEFAULT_SPEC = (
    "sun=closed;mon=10:00-17:30;tue=10:00-17:30;wed=10:00-17:30;"
    "thu=10:00-17:30;fri=10:00-17:30;sat=closed"
)
PROVIDER = {
    "id": "col1",
    "actorId": "staff1",
    "firstName": "Alex",
    "lastName": "Vet",
    "isActive": True,
}


class FakeResp:
    def __init__(self, status, payload):
        self.status_code = status
        self.text = ""
        self._payload = payload

    def json(self):
        return self._payload


class PracticeHoursTests(unittest.TestCase):
    def setUp(self):
        self.api_calls = []
        main._prov_cache.update(at=0.0, rows=[])
        main._tz_cache.update(name=None, at=0.0)
        self._patches = [
            patch.object(main, "api", side_effect=self._api),
            patch.object(main, "clinic_tz", return_value=PT),
            patch.object(main, "practice_now", return_value=NOW),
            patch.object(main, "PRACTICE_TZ", ET),
            patch.object(main, "PRACTICE_HOURS_SPEC", DEFAULT_SPEC),
            patch.object(main, "PRACTICE_CLOSED_DATES", set()),
            patch.dict(os.environ, {"VETTER_CLINIC_HOURS": "08:00-18:00"}, clear=False),
        ]
        for item in self._patches:
            item.start()

    def tearDown(self):
        for item in reversed(self._patches):
            item.stop()

    def _api(self, method, path, **kwargs):
        self.api_calls.append((method, path, kwargs))
        if method == "POST" and path == "/appointments":
            body = kwargs.get("json") or {}
            return FakeResp(200, {"response": {"resource": {
                "id": "appt1",
                "start": body.get("start"),
                "end": body.get("end"),
                "provider": {"id": "staff1", "firstName": "Alex", "lastName": "Vet"},
            }}})
        if path == "/appointment-providers":
            return FakeResp(200, {"response": {"resources": [dict(PROVIDER)]}})
        return FakeResp(200, {"response": {"resources": []}})

    def _lines(self, text):
        lines = [line for line in text.splitlines() if line.strip()]
        self.assertTrue(lines, text)
        self.assertNotIn("PST", text)
        self.assertNotIn("PDT", text)
        return lines

    def _span(self, line):
        start = line.split("start: ", 1)[1].split(" |", 1)[0]
        end = line.split("end: ", 1)[1].strip()
        return datetime.fromisoformat(start), datetime.fromisoformat(end)

    def test_practice_hours_label(self):
        self.assertEqual(main.practice_hours_label(), "Mon-Fri 10:00 AM-5:30 PM Eastern")

    def test_same_day_is_refused(self):
        result = main.check_open_slots("2026-12-02")
        self.assertTrue(result.startswith("NO_SAME_DAY"), result)
        self.assertIn("Next open weekday: 2026-12-03.", result)

    def test_same_day_lead_time_when_allowed(self):
        result = main.check_open_slots("2026-12-02", allow_same_day=True)
        lines = self._lines(result)
        cutoff = datetime(2026, 12, 2, 11, 30, tzinfo=ET)
        for line in lines:
            start, _end = self._span(line)
            self.assertGreaterEqual(start, cutoff, line)
        self.assertNotIn("-08:00", result)

    def test_thursday_intersects_daysmart_pacific_hours(self):
        result = main.check_open_slots("2026-12-03")
        lines = self._lines(result)
        for line in lines:
            self.assertTrue(line.endswith("-05:00"), line)
            self.assertNotIn("-08:00", line)
            start, end = self._span(line)
            self.assertLess(start, datetime(2026, 12, 3, 17, 30, tzinfo=ET), line)
            self.assertLessEqual(end, datetime(2026, 12, 3, 17, 30, tzinfo=ET), line)
        self.assertIn("11:00 AM to 12:00 PM Eastern", lines[0])
        self.assertIn("4:00 PM to 5:00 PM Eastern", lines[-1])
        self.assertNotIn("10:00 AM", result)
        census = [kwargs for method, path, kwargs in self.api_calls if path == "/census"]
        self.assertTrue(census, self.api_calls)
        self.assertIn("2026-12-03T00:00:00-05:00", census[0]["params"]["start"])

    def test_thursday_when_clinic_zone_is_eastern(self):
        with patch.object(main, "clinic_tz", return_value=ET):
            hour = main.check_open_slots("2026-12-03")
            half = main.check_open_slots("2026-12-03", slot_minutes=30)
        hour_lines = self._lines(hour)
        half_lines = self._lines(half)
        for line in hour_lines + half_lines:
            self.assertTrue(line.endswith("-05:00"), line)
        self.assertIn("10:00 AM to 11:00 AM Eastern", hour_lines[0])
        self.assertIn("4:00 PM to 5:00 PM Eastern", hour_lines[-1])
        self.assertNotIn("5:00 PM to 6:00 PM", hour)
        self.assertIn("10:00 AM to 10:30 AM Eastern", half_lines[0])
        self.assertIn("5:00 PM to 5:30 PM Eastern", half_lines[-1])
        last_start, last_end = self._span(half_lines[-1])
        self.assertEqual(last_start, datetime(2026, 12, 3, 17, 0, tzinfo=ET))
        self.assertEqual(last_end, datetime(2026, 12, 3, 17, 30, tzinfo=ET))

    def test_weekend_is_closed(self):
        saturday = main.check_open_slots("2026-12-05")
        sunday = main.check_open_slots("2026-12-06")
        for result, name in ((saturday, "Saturday"), (sunday, "Sunday")):
            self.assertTrue(result.startswith("CLOSED"), result)
            self.assertIn(name + " is closed", result)
            self.assertIn("Next open weekday: 2026-12-07.", result)

    def test_past_date(self):
        result = main.check_open_slots("2026-12-01")
        self.assertTrue(result.startswith("PAST_DATE"), result)
        self.assertIn("Next open weekday: 2026-12-03.", result)

    def test_closed_dates_skip_weekend(self):
        with patch.object(main, "PRACTICE_CLOSED_DATES", {"2026-12-24", "2026-12-25"}):
            result = main.check_open_slots("2026-12-24")
        self.assertTrue(result.startswith("CLOSED"), result)
        self.assertIn("Next open weekday: 2026-12-28.", result)

    def test_weekend_booking_does_not_post(self):
        result = main.book_appointment(
            "c1", "p1", "2026-12-05T11:00:00-05:00", "2026-12-05T12:00:00-05:00", "staff1", "t1",
        )
        self.assertTrue(result.startswith("OUTSIDE_PRACTICE_HOURS"), result)
        self.assertIn("Offer a time from check_open_slots for 2026-12-07.", result)
        self.assertFalse(any(method == "POST" for method, _path, _kwargs in self.api_calls))

    def test_booking_that_ends_after_close_is_refused(self):
        result = main.book_appointment(
            "c1", "p1", "2026-12-03T17:00:00-05:00", "2026-12-03T18:00:00-05:00", "staff1", "t1",
        )
        self.assertTrue(result.startswith("OUTSIDE_PRACTICE_HOURS"), result)
        self.assertNotIn("Booked", result)
        self.assertFalse(any(method == "POST" for method, _path, _kwargs in self.api_calls))

    def test_pacific_input_books_the_same_instant_in_clinic_zone(self):
        result = main.book_appointment(
            "c1", "p1", "2026-12-03T08:00:00-08:00", "2026-12-03T09:00:00-08:00", "staff1", "t1",
        )
        self.assertTrue(result.startswith("Booked."), result)
        posts = [kwargs for method, path, kwargs in self.api_calls if method == "POST" and path == "/appointments"]
        self.assertEqual(len(posts), 1)
        body = posts[0]["json"]
        same = datetime.fromisoformat("2026-12-03T11:00:00-05:00")
        posted = datetime.fromisoformat(body["start"])
        self.assertEqual(posted, same)
        self.assertEqual(body["start"], same.astimezone(PT).isoformat())
        self.assertEqual(body["start"], "2026-12-03T08:00:00-08:00")

    def test_dst_offset_is_eastern_daylight(self):
        result = main.check_open_slots("2027-03-15")
        lines = self._lines(result)
        for line in lines:
            self.assertTrue(line.endswith("-04:00"), line)
            self.assertNotIn("-05:00", line)
            self.assertNotIn("-08:00", line)


if __name__ == "__main__":
    unittest.main()
