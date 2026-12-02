"""Offline tests for log_call. No network and no Google credentials."""
import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import main

ET = ZoneInfo("America/New_York")
FIXED = datetime(2026, 12, 2, 15, 5, tzinfo=ET)
PHONE = "(813) 555-0199"
DIGITS = "8135550199"
TEXT_PHONE = "'+1" + DIGITS
SECRET = "SUPERSECRETKEYDATA"
HEADERS = [
    "Timestamp (ET)",
    "Caller Phone",
    "Caller Name",
    "Client / Non-client",
    "Pet",
    "Reason",
    "Outcome",
    "Urgent",
    "Summary",
    "Appointment ID",
    "Vetter Client ID",
    "Alert Status",
]


class FakeResp:
    def __init__(self, status, payload):
        self.status_code = status
        self.text = ""
        self._payload = payload

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, status=200, payload=None, sheets=None):
        self.calls = []
        self._status = status
        self._payload = payload if payload is not None else {"updates": {"updatedRange": "'Call Log'!A2:L2"}}
        if sheets is None:
            sheets = [
                {"properties": {"title": "Contacts"}},
                {"properties": {"title": "Call Log"}},
            ]
        self._sheets = sheets

    def get(self, url, params=None, timeout=None):
        self.calls.append({"method": "GET", "url": url, "params": params, "timeout": timeout})
        return FakeResp(200, {"sheets": self._sheets})

    def post(self, url, params=None, json=None, timeout=None):
        self.calls.append({"method": "POST", "url": url, "params": params, "json": json, "timeout": timeout})
        if str(url).endswith(":batchUpdate"):
            return FakeResp(200, {})
        if "Contacts" in str(url):
            return FakeResp(200, {"updates": {"updatedRange": "Contacts!A6:M6"}})
        return FakeResp(self._status, self._payload)

    def put(self, url, params=None, json=None, timeout=None):
        self.calls.append({"method": "PUT", "url": url, "params": params, "json": json, "timeout": timeout})
        return FakeResp(200, {})


def _appends(session, needle):
    return [
        call for call in session.calls
        if call["method"] == "POST" and needle in call["url"] and str(call["url"]).endswith(":append")
    ]


class LogCallTests(unittest.TestCase):
    def setUp(self):
        main._call_log_ready.clear()

    def test_appends_one_row(self):
        session = FakeSession()
        with patch.object(main, "now_et", return_value=FIXED), patch.object(
            main, "open_sheets_session", return_value=session
        ), patch.dict(os.environ, {"NONCLIENT_SHEET_ID": "sheet-123"}, clear=False):
            buf = io.StringIO()
            with redirect_stdout(buf):
                result = main.log_call(
                    phone=PHONE,
                    caller_name="Sam\nRivera",
                    caller_type="client",
                    pet_name="Luna",
                    reason="Wellness",
                    outcome="booked",
                    urgent=False,
                    summary="Booked a visit",
                    appointment_id="appt1",
                    client_id="c1",
                )
        self.assertEqual(result, "CALL_LOGGED 'Call Log'!A2:L2")
        appends = _appends(session, "Call%20Log")
        self.assertEqual(len(appends), 1)
        call = appends[0]
        self.assertIn("/spreadsheets/sheet-123/values/", call["url"])
        self.assertIn("%27Call%20Log%27%21A%3AL", call["url"])
        self.assertEqual(call["params"]["valueInputOption"], "USER_ENTERED")
        self.assertEqual(call["params"]["insertDataOption"], "INSERT_ROWS")
        row = call["json"]["values"][0]
        self.assertEqual(len(row), 12)
        self.assertEqual(row[0], "2026-12-02 3:05 PM")
        self.assertEqual(row[1], TEXT_PHONE)
        self.assertEqual(row[2], "Sam Rivera")
        self.assertEqual(row[3], "client")
        self.assertEqual(row[4], "Luna")
        self.assertEqual(row[5], "Wellness")
        self.assertEqual(row[6], "booked")
        self.assertEqual(row[7], "")
        self.assertEqual(row[8], "Booked a visit")
        self.assertEqual(row[9], "appt1")
        self.assertEqual(row[10], "c1")
        self.assertEqual(row[11], "")
        log = buf.getvalue()
        self.assertIn("CALL_LOG booked urgent=False phone ending 0199 saved", log)
        self.assertNotIn(DIGITS, log)
        self.assertNotIn("+18135550199", log)

    def test_creates_tab_once_and_skips_when_present(self):
        absent = FakeSession(sheets=[{"properties": {"title": "Contacts"}}])
        with patch.object(main, "now_et", return_value=FIXED), patch.object(
            main, "open_sheets_session", return_value=absent
        ):
            main.log_call(phone=PHONE, outcome="info-only")
            main.log_call(phone=PHONE, outcome="info-only")
        adds = [c for c in absent.calls if c["method"] == "POST" and c["url"].endswith(":batchUpdate")]
        puts = [c for c in absent.calls if c["method"] == "PUT"]
        gets = [c for c in absent.calls if c["method"] == "GET"]
        self.assertEqual(len(adds), 1)
        self.assertEqual(adds[0]["json"]["requests"][0]["addSheet"]["properties"]["title"], "Call Log")
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["params"]["valueInputOption"], "RAW")
        self.assertEqual(puts[0]["json"]["values"], [HEADERS])
        self.assertIn("%27Call%20Log%27%21A1%3AL1", puts[0]["url"])
        self.assertEqual(len(gets), 1)

        main._call_log_ready.clear()
        present = FakeSession()
        with patch.object(main, "now_et", return_value=FIXED), patch.object(
            main, "open_sheets_session", return_value=present
        ):
            main.log_call(phone=PHONE, outcome="info-only")
        self.assertFalse(any(c["method"] == "POST" and c["url"].endswith(":batchUpdate") for c in present.calls))
        self.assertFalse(any(c["method"] == "PUT" for c in present.calls))
        self.assertEqual(len(_appends(present, "Call%20Log")), 1)

    def test_urgent_flag_sets_pending(self):
        urgent = FakeSession()
        quiet = FakeSession()
        with patch.object(main, "now_et", return_value=FIXED), patch.object(
            main, "open_sheets_session", side_effect=[urgent, quiet]
        ):
            main.log_call(phone=PHONE, outcome="callback", urgent=True, reason="Distress")
            main._call_log_ready.clear()
            main.log_call(phone=PHONE, outcome="info-only", urgent=False)
        urgent_row = _appends(urgent, "Call%20Log")[0]["json"]["values"][0]
        quiet_row = _appends(quiet, "Call%20Log")[0]["json"]["values"][0]
        self.assertEqual(urgent_row[7], "URGENT")
        self.assertEqual(urgent_row[11], "PENDING")
        self.assertEqual(quiet_row[7], "")
        self.assertEqual(quiet_row[11], "")

    def test_missing_credentials(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GOOGLE_SERVICE_ACCOUNT_JSON", None)
            buf = io.StringIO()
            with redirect_stdout(buf):
                result = main.log_call(phone=PHONE, outcome="info-only")
        self.assertTrue(result.startswith("CALL_LOG_NOT_SAVED:"), result)
        self.assertIn("Google Sheets is not configured", result)
        self.assertIn("GOOGLE_SERVICE_ACCOUNT_JSON", result)
        self.assertNotIn(DIGITS, result)
        self.assertNotIn(DIGITS, buf.getvalue())
        self.assertIn("phone ending 0199", buf.getvalue())

    def test_append_failure_does_not_raise_or_leak(self):
        session = FakeSession(status=500, payload={"error": SECRET, "private_key": SECRET})
        with patch.object(main, "now_et", return_value=FIXED), patch.object(
            main, "open_sheets_session", return_value=session
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                result = main.log_call(phone=PHONE, outcome="hung-up", summary=SECRET)
        self.assertTrue(result.startswith("CALL_LOG_NOT_SAVED"), result)
        self.assertIn("sheets append HTTP 500", result)
        self.assertNotIn(SECRET, result)
        self.assertNotIn(SECRET, buf.getvalue())
        self.assertNotIn(DIGITS, result)
        self.assertNotIn(DIGITS, buf.getvalue())
        self.assertNotIn("+18135550199", result)
        self.assertNotIn("+18135550199", buf.getvalue())
        self.assertIn("phone ending 0199", buf.getvalue())

    def test_empty_phone_is_saved_blank(self):
        session = FakeSession()
        with patch.object(main, "now_et", return_value=FIXED), patch.object(
            main, "open_sheets_session", return_value=session
        ):
            result = main.log_call(phone="", outcome="hung-up")
        self.assertTrue(result.startswith("CALL_LOGGED"), result)
        row = _appends(session, "Call%20Log")[0]["json"]["values"][0]
        self.assertEqual(len(row), 12)
        self.assertEqual(row[1], "")
        self.assertEqual(row[0], "2026-12-02 3:05 PM")

    def test_long_text_is_truncated(self):
        session = FakeSession()
        summary = ("A" * 600) + "\nsecret-tail"
        with patch.object(main, "now_et", return_value=FIXED), patch.object(
            main, "open_sheets_session", return_value=session
        ):
            main.log_call(phone=PHONE, outcome="info-only", summary=summary)
        stored = _appends(session, "Call%20Log")[0]["json"]["values"][0][8]
        self.assertEqual(len(stored), 500)
        self.assertNotIn("\n", stored)

    def _callback(self, session, urgent):
        def fake_api(method, path, **kwargs):
            if method == "POST" and path == "/communications":
                return FakeResp(200, {"response": {"resource": {"id": "note9"}}})
            return FakeResp(200, {"response": {"resources": [], "meta": {"timezone": "America/Los_Angeles"}}})

        with patch.object(main, "api", side_effect=fake_api), patch.object(
            main, "now_et", return_value=FIXED
        ), patch.object(main, "open_sheets_session", return_value=session):
            return main.log_callback(
                caller_name="Sam Rivera",
                phone=PHONE,
                reason="Pet in distress",
                client_id="c1",
                pet_name="Luna",
                urgent=urgent,
                details="Cannot breathe",
            )

    def test_log_callback_urgent_writes_pending_row(self):
        session = FakeSession()
        result = self._callback(session, True)
        self.assertEqual(result, "Callback logged (URGENT) | client id: c1 | note id: note9")
        row = _appends(session, "Call%20Log")[0]["json"]["values"][0]
        self.assertEqual(row[1], TEXT_PHONE)
        self.assertEqual(row[3], "client")
        self.assertEqual(row[4], "Luna")
        self.assertEqual(row[5], "Pet in distress")
        self.assertEqual(row[6], "callback")
        self.assertEqual(row[7], "URGENT")
        self.assertEqual(row[8], "Cannot breathe")
        self.assertEqual(row[10], "c1")
        self.assertEqual(row[11], "PENDING")

    def test_log_callback_sheets_failure_keeps_reply(self):
        session = FakeSession(status=500, payload={"error": SECRET})
        result = self._callback(session, True)
        self.assertEqual(result, "Callback logged (URGENT) | client id: c1 | note id: note9")
        self.assertNotIn("CALL_LOG", result)
        self.assertNotIn(SECRET, result)

    def test_log_callback_not_urgent_skips_call_log(self):
        session = FakeSession()
        result = self._callback(session, False)
        self.assertEqual(result, "Callback logged | client id: c1 | note id: note9")
        self.assertEqual(_appends(session, "Call%20Log"), [])

    def test_log_non_client_urgent_summary_writes_pending_row(self):
        session = FakeSession()
        with patch.object(main, "now_et", return_value=FIXED), patch.object(
            main, "open_sheets_session", return_value=session
        ), patch.dict(os.environ, {"NONCLIENT_SHEET_ID": "sheet-123"}, clear=False):
            result = main.log_non_client(
                caller_name="Sam Rivera",
                phone=PHONE,
                reason="Out of area",
                summary="URGENT breathing problem",
                area_city="Tampa, FL",
                pet_name="Luna",
            )
        self.assertEqual(result, "NONCLIENT_SAVED Contacts!A6:M6")
        contacts = _appends(session, "Contacts")
        self.assertEqual(len(contacts), 1)
        sent = contacts[0]["json"]["values"][0]
        self.assertIsNone(sent[8])
        self.assertIsNone(sent[12])
        self.assertEqual(sent[0], TEXT_PHONE)
        row = _appends(session, "Call%20Log")[0]["json"]["values"][0]
        self.assertEqual(row[3], "non-client")
        self.assertEqual(row[6], "callback")
        self.assertEqual(row[7], "URGENT")
        self.assertEqual(row[11], "PENDING")
        self.assertEqual(row[1], TEXT_PHONE)

    def test_log_non_client_call_log_failure_keeps_saved_reply(self):
        session = FakeSession(status=500, payload={"error": SECRET})
        with patch.object(main, "now_et", return_value=FIXED), patch.object(
            main, "open_sheets_session", return_value=session
        ):
            result = main.log_non_client(
                "Sam Rivera", PHONE, "Out of area", summary="URGENT breathing problem",
            )
        self.assertEqual(result, "NONCLIENT_SAVED Contacts!A6:M6")
        self.assertNotIn(SECRET, result)
        self.assertNotIn("CALL_LOG", result)


if __name__ == "__main__":
    unittest.main()
