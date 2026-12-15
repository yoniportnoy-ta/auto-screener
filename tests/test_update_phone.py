import pytest
from app import process_actions as pa


@pytest.mark.parametrize("raw,want", [
    ("050-123-4567", "+972501234567"), ("+972 50 123 4567", "+972501234567"), ("972501234567", "+972501234567"),
    ("00447911123456", "+447911123456"), ("+1 (415) 555-0100", "+14155550100"), ("hello", ""), ("123", ""),
])
def test_normalize_phone(raw, want):
    assert pa.normalize_phone(raw) == want


class FakeApp:
    def __init__(self, rec):
        self.rec = dict(rec); self.calls = []
    def _request(self, method, path, json_body=None, **kw):
        self.calls.append((method, path, json_body))
        if method == "PATCH":
            self.rec.update(json_body)
        return 200, self.rec


def test_update_phone(monkeypatch):
    app = FakeApp({"id": 5, "mobile_phone": "", "email": "a@gmail.com"})
    monkeypatch.setattr(pa, "_get", lambda a, path: dict(a.rec))
    res = pa.update_phone(5, "050-123-4567", app=app)
    assert res == {"phone": "+972501234567", "previous": "", "changed": True}
    assert app.calls == [("PATCH", "/api/v1/candidates/5", {"mobile_phone": "+972501234567"})]
    assert pa.update_phone(5, "+972501234567", app=app)["changed"] is False
