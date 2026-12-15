"""Position workflow edits. Payloads follow the live capture on test position 485880 (2026-12-15)."""
import pytest

from app import process_actions as pa
from app import screening_actions as sa


class FakeApp:
    def __init__(self):
        self.calls = []
        self.steps = [
            {"id": 1, "name": "CV Screen / Recruiter", "step_type": 1, "group_number": 1, "assigned_to": [{"id": 131480, "full_name": "Yoni Portnoy"}]},
            {"id": 2, "name": "Interview / Manager", "step_type": 2, "method": 1, "duration_minutes": 60, "group_number": 3,
             "assigned_to": [{"id": 131480, "full_name": "Yoni Portnoy"}]},
            {"id": 3, "name": "Offer", "step_type": 8, "group_number": 6, "assigned_to": []}]

    def _request(self, method, path, *, json_body=None, **_):
        self.calls.append((method, path, json_body))
        if path == "/api/v1/requisitions/485880":
            return 200, {"id": 485880, "name": "TEST", "status": 1}
        if path.startswith("/api/v1/requisitions/485880/steps?"):
            return 200, self.steps
        if path == "/api/v1/requisitions/steptemplates":
            return 200, [{"id": 71047, "name": "Interview / Technical", "step_type": 2, "method": 1, "duration_minutes": 60},
                         {"id": 71046, "name": "Interview / Manager", "step_type": 2, "method": 1},
                         {"id": 9, "name": "Old", "step_type": 1, "is_archived": True}]
        if path == "/api/v1/users":
            return 200, [{"id": 131480, "email": "yoni.portnoy@riverside.fm", "full_name": "Yoni Portnoy"},
                         {"id": 140689, "email": "shilo@riverside.fm", "full_name": "Shilo Magen"}]
        if method == "POST" and path.endswith("/steps"):
            self.steps.append({"id": 99, "name": "Interview / Technical", "step_type": 2, "group_number": 4.5,
                               "assigned_to": [{"id": 160785, "full_name": "Yoni Admin (Bot)"}]})
            return 200, {"id": 99}
        if method != "GET":
            return 200, {}
        raise AssertionError(f"unexpected {method} {path}")


def writes(app):
    return [c for c in app.calls if c[0] != "GET"]


def test_list_and_preview_write_nothing():
    app = FakeApp()
    out = pa.position_workflow("https://app.comeet.co/app/req/485880", "y@riverside.fm", "list", app=app)
    assert [s["name"] for s in out["steps"]] == ["CV Screen / Recruiter", "Interview / Manager", "Offer"]
    assert out["steps"][1]["meeting"] == "in person"
    pa.position_workflow("485880", "yoni.portnoy@riverside.fm", "add_step", template="technical", after="Interview / Manager", app=app)
    assert not writes(app)


def test_add_step_goes_between_neighbours_and_before_offer_by_default():
    app = FakeApp()
    pa.position_workflow("485880", "yoni.portnoy@riverside.fm", "add_step", template="Interview / Technical", send=True, app=app)
    m, path, body = writes(app)[0]
    assert (m, path) == ("POST", "/api/v1/requisitions/485880/steps")
    assert body["step_template_id"] == 71047 and body["group_number"] == 4.5 and body["index"] == 2
    assert writes(app)[1:] == [("POST", "/api/v1/requisitions/485880/steps/99/participants", {"user_id": 131480}),
                               ("DELETE", "/api/v1/requisitions/485880/steps/99/participants/160785", None)]
    with pytest.raises(sa.ScreeningError):   # each template once
        pa.position_workflow("485880", "y@riverside.fm", "add_step", template="Interview / Manager", app=app)


def test_interviewers_and_meeting():
    app = FakeApp()
    pa.position_workflow("485880", "y@riverside.fm", "set_interviewers", step="manager",
                         add_interviewers=["shilo@riverside.fm"], remove_interviewers=["yoni.portnoy@riverside.fm"], send=True, app=app)
    assert writes(app) == [("POST", "/api/v1/requisitions/485880/steps/2/participants", {"user_id": 140689}),
                           ("DELETE", "/api/v1/requisitions/485880/steps/2/participants/131480", None)]
    with pytest.raises(sa.ScreeningError):   # never empty a step
        pa.position_workflow("485880", "y@riverside.fm", "set_interviewers", step="manager",
                             remove_interviewers=["yoni.portnoy@riverside.fm"], app=app)
    app2 = FakeApp()
    pa.position_workflow("485880", "y@riverside.fm", "set_meeting", step="manager", meeting="video", duration=45, send=True, app=app2)
    put = writes(app2)[0]
    assert put[0] == "PUT" and put[2]["method"] == 3 and put[2]["duration_minutes"] == 45 and put[2]["name"] == "Interview / Manager"


def test_move_and_remove():
    app = FakeApp()
    pa.position_workflow("485880", "y@riverside.fm", "move_step", step="CV Screen", after="Interview / Manager", send=True, app=app)
    assert writes(app)[0][2]["group_number"] == 4.5
    pa.position_workflow("485880", "y@riverside.fm", "remove_step", step="Interview / Manager", send=True, app=app)
    assert writes(app)[-1][:2] == ("DELETE", "/api/v1/requisitions/485880/steps/2")
