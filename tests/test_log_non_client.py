"""Offline tests for log_non_client. No network and no Google credentials."""
import io
import json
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
# Leading apostrophe forces text under USER_ENTERED. Sheets stores "+18135550199".
CONTACT_ID = "'+1" + DIGITS
TELL = "Nothing was saved. Call log_callback before promising the caller a call."
DEFAULT_SHEET = "1PEYTvnGEOWlz2OrJHVhFMksbNbm-d2lFe1S00LYa0fE"


class FakeResp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, status=200, payload=None):
        self.calls = []
        self._status = status
        self._payload = payload if payload is not None else {"updates": {"updatedRange": "Contacts!A6:M6"}}

    def post(self, url, params=None, json=None, timeout=None):
        self.calls.append({"url": url, "params": params, "json": json, "timeout": timeout})
        return FakeResp(self._status, self._payload)


def _row():
    return [
        CONTACT_ID,
        "Sam Rivera",
        "2026-12-02 3:05 PM",
        "Phone (AI receptionist)",
        "Asked about a home visit | pet: Luna",
        "",
        "Out of area",
        "Tampa, FL",
        None,
        "Open",
        "Team to call back",
        "AI Receptionist",
        None,
    ]


class LogNonClientTests(unittest.TestCase):
    def test_appends_expected_row(self):
        session = FakeSession()
        with patch.object(main, "now_et", return_value=FIXED), patch.object(
            main, "open_sheets_session", return_value=session
        ), patch.dict(os.environ, {"NONCLIENT_SHEET_ID": "sheet-123"}, clear=False):
            buf = io.StringIO()
            with redirect_stdout(buf):
                result = main.log_non_client(
                    caller_name="Sam Rivera",
                    phone=PHONE,
                    reason="Out of area",
                    summary="Asked about a home visit",
                    area_city="Tampa, FL",
                    pet_name="Luna",
                )
        self.assertEqual(result, "NONCLIENT_SAVED Contacts!A6:M6")
        self.assertEqual(len(session.calls), 1)
        call = session.calls[0]
        self.assertIn("/spreadsheets/sheet-123/values/", call["url"])
        self.assertTrue(call["url"].endswith(":append"))
        self.assertIn("Contacts%21A%3AM", call["url"])
        self.assertEqual(call["params"]["valueInputOption"], "USER_ENTERED")
        self.assertEqual(call["params"]["insertDataOption"], "INSERT_ROWS")
        self.assertEqual(call["json"]["values"], [_row()])
        # Formula columns are JSON null, not "" ("" would block ARRAYFORMULA).
        sent = call["json"]["values"][0]
        self.assertEqual(sent[0], "'+18135550199")
        self.assertTrue(sent[0].endswith(DIGITS))
        self.assertIsNone(sent[8])
        self.assertIsNone(sent[12])
        self.assertEqual(sent[5], "")
        log = buf.getvalue()
        self.assertIn("phone ending 0199", log)
        self.assertNotIn(DIGITS, log)
        self.assertNotIn(CONTACT_ID, log)
        self.assertNotIn("+18135550199", log)
        self.assertNotIn("813555", log)

    def test_default_sheet_id_and_summary_without_pet(self):
        session = FakeSession(payload={"updates": {"updatedRange": "Contacts!A7:M7"}})
        with patch.object(main, "now_et", return_value=FIXED), patch.object(
            main, "open_sheets_session", return_value=session
        ), patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NONCLIENT_SHEET_ID", None)
            result = main.log_non_client("Sam Rivera", PHONE, "pricing", summary="Asked about cost")
        self.assertEqual(result, "NONCLIENT_SAVED Contacts!A7:M7")
        call = session.calls[0]
        self.assertIn("/spreadsheets/" + DEFAULT_SHEET + "/values/", call["url"])
        self.assertEqual(call["json"]["values"][0][0], CONTACT_ID)
        self.assertEqual(call["json"]["values"][0][4], "Asked about cost")
        self.assertNotIn("pet:", call["json"]["values"][0][4])

    def test_missing_credentials(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GOOGLE_SERVICE_ACCOUNT_JSON", None)
            buf = io.StringIO()
            with redirect_stdout(buf):
                result = main.log_non_client("Sam Rivera", PHONE, "pricing")
        self.assertTrue(result.startswith("NONCLIENT_NOT_SAVED:"))
        self.assertIn(TELL, result)
        self.assertIn("GOOGLE_SERVICE_ACCOUNT_JSON", result)
        self.assertNotIn(DIGITS, result)
        self.assertNotIn(DIGITS, buf.getvalue())
        self.assertIn("phone ending 0199", buf.getvalue())

    def test_append_failure_does_not_raise(self):
        session = FakeSession(status=500, payload={"error": "nope"})
        with patch.object(main, "now_et", return_value=FIXED), patch.object(
            main, "open_sheets_session", return_value=session
        ):
            result = main.log_non_client("Sam Rivera", PHONE, "pricing")
        self.assertTrue(result.startswith("NONCLIENT_NOT_SAVED:"))
        self.assertIn("sheets append HTTP 500", result)
        self.assertIn(TELL, result)
        self.assertNotIn(DIGITS, result)

    def test_unusable_key_does_not_leak_or_raise(self):
        secret = "SUPERSECRETKEYDATA"
        raw = json.dumps({
            "type": "service_account",
            "client_email": "log-bot@example.iam.gserviceaccount.com",
            "private_key": "-----BEGIN PRIVATE KEY-----\n" + secret + "\n-----END PRIVATE KEY-----\n",
            "token_uri": "https://oauth2.googleapis.com/token",
        })
        with patch.dict(os.environ, {"GOOGLE_SERVICE_ACCOUNT_JSON": raw}):
            buf = io.StringIO()
            with redirect_stdout(buf):
                result = main.log_non_client("Sam Rivera", PHONE, "pricing")
        self.assertTrue(result.startswith("NONCLIENT_NOT_SAVED:"))
        self.assertIn(TELL, result)
        self.assertIn("could not be loaded", result)
        self.assertNotIn(secret, result)
        self.assertNotIn(secret, buf.getvalue())
        self.assertNotIn(DIGITS, result)
        self.assertNotIn(DIGITS, buf.getvalue())

    def test_bad_credentials_do_not_leak_or_raise(self):
        secret = "-----BEGIN PRIVATE KEY-----SUPERSECRETKEYDATA"
        with patch.dict(os.environ, {"GOOGLE_SERVICE_ACCOUNT_JSON": secret}):
            buf = io.StringIO()
            with redirect_stdout(buf):
                result = main.log_non_client("Sam Rivera", PHONE, "pricing")
        self.assertTrue(result.startswith("NONCLIENT_NOT_SAVED:"))
        self.assertIn(TELL, result)
        self.assertNotIn("SUPERSECRETKEYDATA", result)
        self.assertNotIn("SUPERSECRETKEYDATA", buf.getvalue())
        self.assertNotIn(secret, result)
        self.assertNotIn(DIGITS, buf.getvalue())

    def test_format_et(self):
        self.assertEqual(main.format_et(datetime(2026, 12, 2, 15, 5)), "2026-12-02 3:05 PM")
        self.assertEqual(main.format_et(datetime(2026, 1, 5, 9, 0)), "2026-01-05 9:00 AM")
        self.assertEqual(main.format_et(datetime(2026, 1, 5, 0, 0)), "2026-01-05 12:00 AM")
        self.assertEqual(main.format_et(datetime(2026, 1, 5, 12, 0)), "2026-01-05 12:00 PM")


if __name__ == "__main__":
    unittest.main()
