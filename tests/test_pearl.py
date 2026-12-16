"""Automated test suite for Pearl — runs with stdlib unittest (no extra deps)."""
import asyncio
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

# Ensure Twilio signature validation is skipped during local tests
os.environ["PEARL_SKIP_TWILIO_VALIDATION"] = "1"
os.environ["PEARL_ADMIN_KEY"] = "test-admin-secret"
os.environ.pop("PEARL_EMAIL_WEBHOOK_SECRET", None)

from pearl import agent, app as app_mod, notify, reminders, store, tenants, tools  # noqa: E402


def asgi_request(method: str, path: str, body: bytes = b"", headers: dict | None = None, query: str = ""):
    """Minimal ASGI caller for FastAPI without requiring httpx."""
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    sent = False
    status = 500
    resp_headers = {}
    chunks = []

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(msg):
        nonlocal status
        if msg["type"] == "http.response.start":
            status = msg["status"]
            resp_headers.update({k.decode().lower(): v.decode() for k, v in msg.get("headers", [])})
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    asyncio.run(app_mod.app(scope, receive, send))
    return status, resp_headers, b"".join(chunks).decode("utf-8", errors="replace")


def next_weekday(tz_name: str = "Africa/Johannesburg", weekday: int = 0) -> datetime:
    """Return a future date matching weekday (0=Mon .. 6=Sun) at 10:00 local time."""
    now = datetime.now(ZoneInfo(tz_name)).replace(tzinfo=None)
    days_ahead = (weekday - now.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    d = (now + timedelta(days=days_ahead)).date()
    return datetime(d.year, d.month, d.day, 10, 0)


class PearlTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = store.DB
        store.DB = Path(self._tmp.name) / "test_pearl.db"
        store.init_db()

        self._orig_biz_dir = tenants.BUSINESS_DIR
        self._biz_dir = Path(self._tmp.name) / "businesses"
        self._biz_dir.mkdir()
        # Copy sample business into isolated temp dir
        src = Path(__file__).resolve().parent.parent / "businesses" / "bright-smile-dental.yaml"
        (self._biz_dir / "bright-smile-dental.yaml").write_text(src.read_text())
        tenants.BUSINESS_DIR = self._biz_dir
        tenants.reload()
        self.biz = tenants.get("bright-smile-dental")

    def tearDown(self):
        store.DB = self._orig_db
        tenants.BUSINESS_DIR = self._orig_biz_dir
        tenants.reload()
        self._tmp.cleanup()

    # ---------- TENANTS ----------
    def test_tenant_routing_and_save(self):
        self.assertIsNotNone(tenants.by_phone_number("+27870000000"))
        self.assertIsNotNone(tenants.by_email("Bright Smile <hello@brightsmile.example>"))
        self.assertIsNone(tenants.by_email("unknown@other.example"))

        saved = tenants.save_business({
            "id": "acme-spa",
            "name": "Acme Day Spa",
            "industry": "wellness",
            "timezone": "UTC",
            "contact": {"email": "hi@acmespa.example"},
        })
        self.assertEqual(saved["id"], "acme-spa")
        self.assertEqual(tenants.by_email("hi@acmespa.example")["id"], "acme-spa")

        with self.assertRaises(ValueError):
            tenants.save_business({"id": "../bad", "name": "Bad"})

    # ---------- TOOLS & PRIVACY ----------
    def test_booking_clashes_holidays_and_privacy(self):
        mon = next_weekday("Africa/Johannesburg", 0)
        date_str = mon.date().isoformat()

        # Check availability on Monday
        avail = tools.execute(self.biz, "check_availability", {"date": date_str, "service": "Check-up"}, {})
        self.assertTrue(avail["success"])
        self.assertIn("10:00", avail["slots"])

        # Book Dr Naledi at 10:00 (no phone)
        b1 = tools.execute(self.biz, "book_appointment", {
            "customer_name": "Alice", "service": "Check-up", "staff": "Dr Naledi Mokoena",
            "start": f"{date_str}T10:00"
        }, {})
        self.assertTrue(b1["success"])

        # Same staff at 10:00 clashes
        clash = tools.execute(self.biz, "book_appointment", {
            "customer_name": "Bob", "service": "Check-up", "staff": "Dr Naledi Mokoena",
            "start": f"{date_str}T10:00"
        }, {})
        self.assertFalse(clash["success"])

        # Different staff at 10:00 succeeds
        b2 = tools.execute(self.biz, "book_appointment", {
            "customer_name": "Bob", "service": "Check-up", "staff": "Dr James Patel",
            "start": f"{date_str}T10:00"
        }, {})
        self.assertTrue(b2["success"])

        # Privacy check: searching by name 'Bob' with empty phone must NOT return Alice's booking
        found = tools.execute(self.biz, "find_appointments", {"customer_name": "Bob"}, {})
        self.assertTrue(found["success"])
        self.assertEqual(len(found["appointments"]), 1)
        self.assertEqual(found["appointments"][0]["customer_name"], "Bob")

        # Searching with neither phone nor name returns error
        empty_find = tools.execute(self.biz, "find_appointments", {}, {})
        self.assertFalse(empty_find["success"])

        # Closed dates / holidays
        self.biz["closed_dates"] = [{"date": date_str, "reason": "Public Holiday"}]
        hol = tools.execute(self.biz, "check_availability", {"date": date_str}, {})
        self.assertEqual(hol["slots"], [])
        self.assertIn("Public Holiday", hol["note"])

    def test_reschedule_and_late_cancellation(self):
        # Book an appointment 2 hours from now (or tomorrow morning if after hours)
        tz = ZoneInfo(self.biz["timezone"])
        now = datetime.now(tz).replace(tzinfo=None)
        soon = (now + timedelta(hours=2)).isoformat(timespec="minutes")
        ref = store.insert("appointments", {
            "business_id": self.biz["id"], "customer_name": "Charlie", "customer_phone": "+27821112222",
            "service": "Check-up", "start": soon, "duration_min": 30, "reminder_sent": 1,
        })
        res = tools.execute(self.biz, "cancel_appointment", {"appointment_id": ref}, {})
        self.assertTrue(res["success"])
        self.assertTrue(res.get("late_cancellation"))

    # ---------- REMINDERS ----------
    def test_reminders_honest_delivery(self):
        tz = ZoneInfo(self.biz["timezone"])
        now = datetime.now(tz).replace(tzinfo=None)
        in_3h = (now + timedelta(hours=3)).isoformat(timespec="minutes")
        in_5d = (now + timedelta(days=5)).isoformat(timespec="minutes")

        ref_due = store.insert("appointments", {
            "business_id": self.biz["id"], "customer_name": "Dana", "customer_phone": "+27823334444",
            "service": "Check-up", "start": in_3h, "duration_min": 30,
        })
        store.insert("appointments", {
            "business_id": self.biz["id"], "customer_name": "Eve", "customer_phone": "+27825556666",
            "service": "Check-up", "start": in_5d, "duration_min": 30,
        })

        # Failure should NOT mark reminder_sent=1
        with patch.object(notify, "send_sms", return_value={"success": False, "error": "not configured"}):
            r1 = reminders.send_due_reminders(self.biz, window_hours=24)
            self.assertEqual(r1["checked"], 1)
            self.assertEqual(r1["sent"], 0)
            self.assertEqual(r1["failed"], 1)

        # Success marks reminder_sent=1, and a second run sends 0
        with patch.object(notify, "send_sms", return_value={"success": True, "provider_id": "SM123"}):
            r2 = reminders.send_due_reminders(self.biz, window_hours=24)
            self.assertEqual(r2["sent"], 1)
            self.assertEqual(r2["details"][0]["appointment_id"], ref_due)

            r3 = reminders.send_due_reminders(self.biz, window_hours=24)
            self.assertEqual(r3["checked"], 0)

    # ---------- AGENT RESILIENCE & LOGGING ----------
    def test_agent_logs_and_recovers_stale_session(self):
        store.save_session(self.biz["id"], "chat:s1", "stale-id")
        calls = {"n": 0}

        def fake_create(**kwargs):
            calls["n"] += 1
            if kwargs.get("previous_interaction_id") == "stale-id":
                raise RuntimeError("Interaction expired")
            return SimpleNamespace(id="fresh-id", output_text="Hello! How can I help?", steps=[])

        fake_client = SimpleNamespace(interactions=SimpleNamespace(create=fake_create))
        with patch.object(agent, "client", return_value=fake_client):
            out = agent.reply(self.biz, "chat:s1", "Hi there", channel="chat")
            self.assertEqual(out["text"], "Hello! How can I help?")
            self.assertEqual(calls["n"], 2)

        convs = store.list_conversations(self.biz["id"])
        self.assertEqual(len(convs), 1)
        self.assertEqual(convs[0]["turns"], 2)

    # ---------- HTTP ENDPOINTS ----------
    def test_health_chat_widget_and_reset(self):
        code, _, body = asgi_request("GET", "/health")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["status"], "ok")

        code, headers, body = asgi_request("GET", "/widget.js", query="b=bright-smile-dental")
        self.assertEqual(code, 200)
        self.assertIn("javascript", headers["content-type"])
        self.assertIn("bright-smile-dental", body)

        with patch.object(agent, "reply", return_value={"text": "Hi!", "transfer_to": None}):
            code, _, body = asgi_request(
                "POST", "/chat",
                body=json.dumps({"business_id": "bright-smile-dental", "message": "Hello"}).encode(),
                headers={"content-type": "application/json"},
            )
            self.assertEqual(code, 200)
            sid = json.loads(body)["session_id"]

        code, _, _ = asgi_request(
            "POST", "/chat/reset",
            body=json.dumps({"business_id": "bright-smile-dental", "session_id": sid}).encode(),
            headers={"content-type": "application/json"},
        )
        self.assertEqual(code, 200)

    def test_voice_silence_transfer_and_status(self):
        form = urlencode({"To": "+27870000000", "From": "+27829998888", "CallSid": "CA1"}).encode()
        code, _, body = asgi_request("POST", "/voice/incoming", body=form,
                                     headers={"content-type": "application/x-www-form-urlencoded"})
        self.assertEqual(code, 200)
        self.assertIn("Bright Smile Dental", body)

        # Silence 1 prompts again; Silence 2 hangs up
        f_sil = urlencode({"CallSid": "CA1", "From": "+27829998888", "SpeechResult": ""}).encode()
        code, _, body = asgi_request("POST", "/voice/respond", body=f_sil, query="b=bright-smile-dental&silent=1",
                                     headers={"content-type": "application/x-www-form-urlencoded"})
        self.assertIn("Are you still there", body)
        code, _, body = asgi_request("POST", "/voice/respond", body=f_sil, query="b=bright-smile-dental&silent=2",
                                     headers={"content-type": "application/x-www-form-urlencoded"})
        self.assertIn("<Hangup/>", body)

        # Live transfer includes fallback action
        with patch.object(agent, "reply", return_value={"text": "Transferring now.", "transfer_to": "+27820000000"}):
            f_tr = urlencode({"CallSid": "CA1", "From": "+27829998888", "SpeechResult": "Speak to manager"}).encode()
            code, _, body = asgi_request("POST", "/voice/respond", body=f_tr, query="b=bright-smile-dental",
                                         headers={"content-type": "application/x-www-form-urlencoded"})
            self.assertIn("/voice/transfer-status?b=bright-smile-dental", body)

        # Unanswered transfer offers to take a message
        f_noans = urlencode({"CallSid": "CA1", "DialCallStatus": "no-answer"}).encode()
        code, _, body = asgi_request("POST", "/voice/transfer-status", body=f_noans, query="b=bright-smile-dental",
                                     headers={"content-type": "application/x-www-form-urlencoded"})
        self.assertIn("take a message", body)

        # Call status callback updates duration
        f_st = urlencode({"CallSid": "CA1", "CallStatus": "completed", "CallDuration": "95", "To": "+27870000000"}).encode()
        code, _, _ = asgi_request("POST", "/voice/status", body=f_st,
                                  headers={"content-type": "application/x-www-form-urlencoded"})
        self.assertEqual(code, 200)
        row = store.query("SELECT * FROM calls WHERE call_sid='CA1'")[0]
        self.assertEqual(row["duration_sec"], 95)

    def test_inbound_email_endpoint(self):
        with patch.object(agent, "reply", return_value={"text": "We open at 8am.", "transfer_to": None}), \
             patch.object(notify, "send_email", return_value={"success": True}) as mock_mail:
            payload = json.dumps({
                "to": "hello@brightsmile.example",
                "from": "Patient <patient@example.com>",
                "subject": "Opening hours",
                "text": "When do you open?",
            }).encode()
            code, _, body = asgi_request("POST", "/email/incoming", body=payload,
                                         headers={"content-type": "application/json"})
            self.assertEqual(code, 200)
            data = json.loads(body)
            self.assertTrue(data["email_sent"])
            self.assertEqual(data["reply"], "We open at 8am.")
            mock_mail.assert_called_once()

    def test_admin_auth_and_crud(self):
        # 401 without key
        code, _, _ = asgi_request("GET", "/admin/businesses")
        self.assertEqual(code, 401)

        hdrs = {"x-admin-key": "test-admin-secret", "content-type": "application/json"}
        code, _, body = asgi_request("GET", "/admin/businesses", headers=hdrs)
        self.assertEqual(code, 200)
        self.assertEqual(len(json.loads(body)["businesses"]), 1)

        # Create message & escalation, then update statuses via PATCH
        mid = store.insert("messages", {"business_id": "bright-smile-dental", "for_whom": "Thandi",
                                        "caller_name": "Sam", "caller_contact": "0821234567", "message": "Billing query"})
        eid = store.insert("escalations", {"business_id": "bright-smile-dental", "reason": "Complaint",
                                           "summary": "Wait time", "priority": "high"})

        code, _, _ = asgi_request("PATCH", f"/admin/bright-smile-dental/messages/{mid}",
                                  body=json.dumps({"status": "handled"}).encode(), headers=hdrs)
        self.assertEqual(code, 200)
        code, _, _ = asgi_request("PATCH", f"/admin/bright-smile-dental/escalations/{eid}",
                                  body=json.dumps({"status": "resolved"}).encode(), headers=hdrs)
        self.assertEqual(code, 200)

        code, _, body = asgi_request("GET", "/admin/bright-smile-dental/overview", headers=hdrs)
        self.assertEqual(code, 200)
        ov = json.loads(body)
        self.assertEqual(ov["analytics"]["messages_unread"], 0)
        self.assertEqual(ov["analytics"]["escalations_open"], 0)


if __name__ == "__main__":
    unittest.main()
