"""Rejection email with a chosen template, now or scheduled. Payload pinned to Yoni's recordings
(reject2.har / reject3.har, 2026-12-14)."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app import process_actions as pa
from app import screening_actions as sa
from app.config import settings

REJECTED = {"id": 65356689, "full_name": "yoni test5", "process_type": 1, "status": 3, "email": "cand@gmail.com",
            "requisition": {"id": 482961, "name": "Junior Software Engineer"}}
TEMPLATE = {"id": 254778, "name": "Junior program - rejection after 1st interview",
            "subject": "Update on your Junior Software Engineer interview at Riverside", "event": 10,
            "body": "<div>Hi <input value=\"Candidate First Name\"></div>"}
DRAFT = {"subject": TEMPLATE["subject"], "event": 10, "template_event": 10, "template_id": 254778,
         "body": "<html><head><meta charset=utf-8></head><body><div>Hi yoni, Riverside Talent Team</div></body></html>",
         "to": [{"type": "candidate", "id": 65356689, "email": "cand@gmail.com"}],
         "discussion_context": {"type": "candidate", "id": 65356689, "step_id": None}, "from": "x"}


class FakeApp:
    email = "tlv-interviews@riverside.fm"

    def __init__(self, record=REJECTED):
        self.calls, self.record = [], record

    def _request(self, method, path, *, json_body=None, **_):
        self.calls.append((method, path, json_body))
        if path.startswith("/api/v2/candidates/"):
            return 200, self.record
        if path.startswith("/api/v1/msgtemplates/"):
            return 200, TEMPLATE
        if path == "/api/v1/users":
            return 200, [{"id": 1, "email": "tlv-interviews@riverside.fm", "full_name": "Riverside Talent Team"},
                         {"id": 131480, "email": "yoni.portnoy@riverside.fm", "full_name": "Yoni Portnoy",
                          "time_zone": "Asia/Jerusalem"}]
        if "/sendmessages?" in path and method == "GET":
            return 200, [DRAFT]
        if path == "/api/v1/sendmessages" and method == "POST":
            return 200, [{"id": 5, "messages": [{"time_sent": None, "delay_hours": 65.0}]}]
        raise AssertionError(f"unexpected {method} {path}")

    def posts(self):
        return [c for c in self.calls if c[0] == "POST"]


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(settings, "comeet_scheduler_email", "tlv-interviews@riverside.fm")
    monkeypatch.setattr(pa, "user_timezone", lambda email, app=None: "Asia/Jerusalem")


def test_preview_sends_nothing():
    app = FakeApp()
    out = pa.rejection_email(65356689, "yoni.portnoy@riverside.fm", "254778", app=app)
    assert out["sent"] is False and out["template"]["id"] == 254778
    assert "[Candidate First Name]" in out["preview"]["text"]
    assert app.posts() == []


def test_send_now_matches_the_recording():
    app = FakeApp()
    out = pa.rejection_email(65356689, "yoni.portnoy@riverside.fm", "254778", send=True, app=app)
    (_, path, body), = app.posts()
    m = body[0]
    assert path == "/api/v1/sendmessages" and out["sent"]
    assert (m["event"], m["template_event"], m["template_id"], m["send"]) == (19, 19, 254778, True)
    assert m["is_delayed"] is False and m["delay_hours"] == 0 and "time_to_send_message" not in m
    assert m["discussion_context"] == {"type": "candidate", "id": 65356689}
    assert "<html" not in m["body"] and "<head" not in m["body"] and "<div>Hi yoni" in m["body"]
    assert m["reply_to"] == "yoni.portnoy@riverside.fm"
    assert "Yoni Portnoy" in m["body"] and "Riverside Talent Team" not in m["body"]


def test_scheduled_send_sets_the_time():
    app = FakeApp()
    day = (datetime.now(ZoneInfo("Asia/Jerusalem")) + timedelta(days=2)).strftime("%Y-%m-%d")
    out = pa.rejection_email(65356689, "yoni.portnoy@riverside.fm", "254778", send=True, send_at=f"{day}T09:00", app=app)
    m = app.posts()[0][2][0]
    assert m["time_to_send_message"] == f"{day}T09:00:00+02:00" and m["copy_time"] == "9:00 am"
    assert m["date"]["start_date"].endswith("21:59:59.000Z")
    assert out["scheduled"] is True and out["sends_in_hours"] == 65.0


def test_refuses_night_time_and_not_rejected():
    day = (datetime.now(ZoneInfo("Asia/Jerusalem")) + timedelta(days=2)).strftime("%Y-%m-%d")
    with pytest.raises(sa.ScreeningError, match="middle of the night"):
        pa.rejection_email(65356689, "yoni.portnoy@riverside.fm", "254778", send=True, send_at=f"{day}T03:00", app=FakeApp())
    app = FakeApp({**REJECTED, "status": 0})
    with pytest.raises(sa.ScreeningError, match="isn't rejected"):
        pa.rejection_email(65356689, "yoni.portnoy@riverside.fm", "254778", send=True, app=app)
    assert app.posts() == []
