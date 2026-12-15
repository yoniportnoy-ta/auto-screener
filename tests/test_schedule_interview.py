"""Book / reschedule / cancel an interview at a set time. Payloads follow the live capture on test
candidate 65403124 (2026-12-15, memory comeet-interview-scheduling)."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from app import process_actions as pa
from app import screening_actions as sa
from app.config import settings

SOON = (datetime.now(timezone.utc) + timedelta(days=2)).replace(hour=9, minute=0, second=0, microsecond=0)


class FakeApp:
    email = "tlv-interviews@riverside.fm"

    def __init__(self, booked=None, free=True):
        self.calls, self.last_headers = [], {}
        self.steps = [{"id": 1, "name": "CV", "step_type": 1, "is_completed": True},
                      {"id": 2, "name": "Interview / Manager", "step_type": 2, "is_completed": False,
                       "duration_minutes": 60, "time_scheduled": booked,
                       "assigned_to": [{"id": 131480, "full_name": "Yoni Portnoy"}]}]
        self.free = free

    def _request(self, method, path, *, json_body=None, **_):
        self.calls.append((method, path, json_body))
        if path.startswith("/api/v2/candidates/"):
            return 200, {"id": 65403124, "full_name": "Yoni TestSched", "process_type": 1, "status": 0,
                         "email": "yoni1984+sched@gmail.com", "requisition": {"id": 485880, "name": "TEST"}}
        if path.startswith("/api/v1/requisitions/"):
            return 200, {"id": 485880, "status": 1}
        if path == "/api/v1/users":
            return 200, [{"id": 131480, "email": "yoni.portnoy@riverside.fm", "full_name": "Yoni Portnoy", "timezone": "Asia/Jerusalem"},
                         {"id": 132245, "email": "tlv-interviews@riverside.fm", "full_name": "Riverside Talent Team"}]
        if path.endswith("/steps"):
            return 200, self.steps
        if "interview-availability" in path:
            slot = SOON.strftime("%Y-%m-%dT%H:%M:%SZ")
            return 200, {"assigned_to": [{"full_name": "Yoni Portnoy", "timezone": "UTC",
                                          "scheduling": {"availability": [slot] if self.free else []}}]}
        if "/assignees" in path:
            return 200, {"id": 132245}
        if method == "PUT" and "/steps/2" in path:
            self.last_headers = {"mail-action": json.dumps({"context": 77})}
            return 200, {}
        if path.startswith("/api/v1/sendmessages/77") and method == "GET":
            return 200, [{"subject": "Your video interview with Riverside", "event": 5, "body": "Hi, Riverside Talent Team",
                          "to": [{"email": "yoni1984+sched@gmail.com"}]}]
        if path.startswith("/api/v1/sendmessages/77") and method == "PUT":
            return 200, [{"id": 555}]
        raise AssertionError(f"unexpected {method} {path}")


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(sa, "_bot_user_id", None)
    monkeypatch.setattr(settings, "comeet_app_email", "comeetadmin@riverside.fm")
    monkeypatch.setattr(pa, "user_timezone", lambda *a, **k: "UTC")


def writes(app):
    return [c for c in app.calls if c[0] != "GET" and "interview-availability" not in c[1]]


def test_preview_writes_nothing_and_flags_busy():
    app = FakeApp(free=False)
    out = pa.schedule_interview(65403124, "yoni.portnoy@riverside.fm", "book", "manager",
                                SOON.strftime("%Y-%m-%dT%H:%M"), app=app)
    assert out["sent"] is False and out["busy"] == ["Yoni Portnoy"] and not writes(app)
    with pytest.raises(sa.ScreeningError):
        pa.schedule_interview(65403124, "yoni.portnoy@riverside.fm", "book", "manager",
                              SOON.strftime("%Y-%m-%dT%H:%M"), send=True, app=app)
    assert not writes(app)


def test_book_adds_interviewer_puts_time_and_emails():
    app = FakeApp()
    out = pa.schedule_interview(65403124, "yoni.portnoy@riverside.fm", "book", "manager",
                                SOON.strftime("%Y-%m-%dT%H:%M"), add_interviewers=["tlv-interviews@riverside.fm"],
                                send=True, app=app)
    w = writes(app)
    assert w[0][0] == "POST" and w[0][2] == {"user_id": 132245}
    put = next(c for c in w if c[0] == "PUT" and "/steps/2" in c[1])
    assert put[2]["time_scheduled"] == SOON.strftime("%Y-%m-%dT%H:%M:%S.000Z") and put[2]["user_action"] == 0
    send = next(c for c in w if "sendmessages" in c[1])
    assert send[2][0]["send"] is True and "Yoni Portnoy" in send[2][0]["body"] and "Talent Team" not in send[2][0]["body"]
    assert out["candidate_emailed"] is True


def test_book_refuses_an_already_booked_step_and_cancel_clears_time():
    booked = SOON.strftime("%Y-%m-%dT%H:%M:%SZ")
    app = FakeApp(booked=booked)
    with pytest.raises(sa.ScreeningError):
        pa.schedule_interview(65403124, "yoni.portnoy@riverside.fm", "book", "manager",
                              (SOON + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M"), send=True, app=app)
    out = pa.schedule_interview(65403124, "yoni.portnoy@riverside.fm", "cancel", "", email_candidate=False,
                                send=True, app=app)
    put = next(c for c in writes(app) if c[0] == "PUT")
    assert put[2]["time_scheduled"] is None and put[2]["user_action"] == 1
    assert out["candidate_emailed"] is False and not any("sendmessages" in c[1] for c in app.calls)


def test_video_link_goes_on_the_booking_as_a_custom_link():
    app = FakeApp()
    with pytest.raises(sa.ScreeningError):
        pa.schedule_interview(65403124, "yoni.portnoy@riverside.fm", "book", "manager", SOON.strftime("%Y-%m-%dT%H:%M"),
                              video_link="riverside.fm/studio/x", app=app)
    out = pa.schedule_interview(65403124, "yoni.portnoy@riverside.fm", "book", "manager", SOON.strftime("%Y-%m-%dT%H:%M"),
                                video_link="https://riverside.fm/studio/claude-test", email_candidate=False, send=True, app=app)
    put = next(c for c in writes(app) if c[0] == "PUT")
    assert put[2]["virtual_room"] == {"tool": 2, "url": "https://riverside.fm/studio/claude-test"}
    assert out["video_link"] == "https://riverside.fm/studio/claude-test"


def test_link_keeps_the_time_and_adds_the_room():
    booked = SOON.strftime("%Y-%m-%dT%H:%M:%SZ")
    app = FakeApp(booked=booked)
    pa.schedule_interview(65403124, "yoni.portnoy@riverside.fm", "link", "", video_link="https://riverside.fm/studio/x",
                          email_candidate=False, send=True, app=app)
    put = next(c for c in writes(app) if c[0] == "PUT")
    assert put[2]["time_scheduled"] == SOON.strftime("%Y-%m-%dT%H:%M:%S.000Z") and put[2]["user_action"] == 1
    assert put[2]["virtual_room"] == {"tool": 2, "url": "https://riverside.fm/studio/x"}


def test_book_moves_the_candidate_past_review_steps_first(monkeypatch):
    passed = []
    monkeypatch.setattr(sa, "submit_decision", lambda num, sid, d, r, app=None: passed.append((sid, d)))
    app = FakeApp()
    app.steps[0]["is_completed"] = False          # still at CV (a review step)
    prev = pa.schedule_interview(65403124, "yoni.portnoy@riverside.fm", "book", "manager", SOON.strftime("%Y-%m-%dT%H:%M"), app=app)
    assert prev["moves_candidate"] == {"passes": ["CV"], "to": "Interview / Manager"} and not passed
    out = pa.schedule_interview(65403124, "yoni.portnoy@riverside.fm", "book", "manager", SOON.strftime("%Y-%m-%dT%H:%M"),
                                email_candidate=False, send=True, app=app)
    assert passed == [(1, "pass")] and out["passed"] == ["CV"]


def test_an_open_interview_before_it_is_never_passed(monkeypatch):
    passed = []
    monkeypatch.setattr(sa, "submit_decision", lambda *a, **k: passed.append(a))
    app = FakeApp()
    app.steps.insert(1, {"id": 5, "name": "Phone screen", "step_type": 2, "is_completed": False, "assigned_to": []})
    out = pa.schedule_interview(65403124, "yoni.portnoy@riverside.fm", "book", "manager", SOON.strftime("%Y-%m-%dT%H:%M"),
                                email_candidate=False, send=True, app=app)
    assert not passed and not out.get("moves_candidate") and any("Phone screen" in w for w in out["warnings"])
