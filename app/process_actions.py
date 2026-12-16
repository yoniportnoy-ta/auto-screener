"""Working with any existing Comeet lead or candidate, for the RiverTalent plugin.

Same path as screening (gateway → here → recruiter-app session as the bot). Decoded from
Yoni's recording of a test lead (2026-10-21):
  lead step      PATCH /api/v1/candidates/{num}/outreach-status  {"lead_details": {"outreach_status": N}}
                 N: 1 Not Contacted, 2 Contacted, 3 Responded
  not interested PATCH /api/v1/candidates/{num}  {"status": 5, "disposition_type_id": <withdrawn reason>,
                 "step_ids_completed_by": []}   (reasons with disposition status 2)
  convert        POST /api/v1/candidates/{num}/lead_to_candidate
                 {"new_requisition_id": <req>, "source_id": <the lead's source>, "step_to_start_id": <req step>}
  process        GET /api/v2/candidates/{num}: process_type 2 = lead, 1 = candidate
Moving a candidate forward is only "pass the current step", and only on steps that need no
interview summary (step_type 1 review, 3 assignment): interviews and offers stay with people.
Comments are internal (never emails) and name the recruiter.
Availability (read; the recruiter app calls it just to show times):
  POST /api/v1/candidates/{num}/steps/{step}/interview-availability?parent_id={num}
       {"id": step, "start": <now Z>, "days": N, "parent_id": num, "meeting_room": [], "duration_minutes": M}
  -> each assignee's free slots (their Comeet working hours, notice, daily/weekly caps, minus Google busy)
     and availability_intersection (slots they all share), all in UTC.
Reminders use the envelope linkedin-to-comeet decoded from the recruiter UI's "Add reminder":
  POST /api/v1/sendmessages [{"action": 2, "event": 32, "discussion_type": 3, "body": <mention chip + text>,
       "participants": [<bot>, <recruiter>], "time_to_send_message": "...Z", ...}]
The recruiter's mention chip plus their id in participants is what makes Comeet notify them.
Interview feedback, text only (Yoni's recording, 2026-10-28; verified on test candidate 63429397):
  the step's latest draft is GET /api/v1/candidates/{num}/steps -> step.interview.id; each field
  saves alone with PATCH /api/v1/interviews/{id} {"id": id, "<field>": value, "time_updated": now}.
  No draft yet: POST /api/v1/candidates/{num}/steps/{step}/interviews {"for_step": step} creates
  one owned by the step's assignee (Comeet ignores any interviewer we name), so it's only done
  when the recruiter is the step's sole interviewer and step.interview is empty. Never POST over
  an existing draft: a second create lost the first one's text (test candidate 63470107).
  Submitting is a PUT with is_completed true, and the decision is recommendation /
  decision_candidate_status: none of those is ever sent from here, so feedback stays a draft
  the interviewer submits (with their own recommendation) in Comeet.
Email (Yoni's "add email" recording, 2026-10-28): PATCH /api/v1/candidates/{num}; the UI sends the
  whole edit form, here only {"email": ...} is sent and the record is read back to prove nothing
  else moved. Whether an address is personal (never a work email) is decided by the gateway.
"""
from __future__ import annotations

import html
import os
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any

from . import screening_actions as sa
from .comeet_app_client import ComeetAppClient

log = logging.getLogger(__name__)

LEAD, CANDIDATE = 2, 1
OUTREACH = {1: "Not Contacted", 2: "Contacted", 3: "Responded"}
OUTREACH_BY_NAME = {v.lower(): k for k, v in OUTREACH.items()}
WITHDRAWN_BY_CANDIDATE = 2
NOT_INTERESTED_STATUS = 5
PASSABLE_STEP_TYPES = {1, 3}          # review / approve, send assignment
# Comeet also gives an "Offer" step type 3 (seen on AI Agents, 2026-10-22): never passable from here.
NEVER_PASS = re.compile(r"(?i)\boffer")


def _passable(step: dict[str, Any]) -> bool:
    return step.get("step_type") in PASSABLE_STEP_TYPES and not NEVER_PASS.search(str(step.get("name") or ""))
STEP_TYPE_NAMES = {1: "review", 2: "interview", 3: "assignment", 5: "notification", 8: "offer"}


def _app(app: ComeetAppClient | None) -> ComeetAppClient:
    return app or sa.app_client()


def numeric_id(ref: str, app: ComeetAppClient | None = None) -> int:
    """A Comeet candidate link (…/can/12345), a numeric id, or an alphanumeric uid."""
    ref = (ref or "").strip()
    m = re.search(r"/can/(\d+)", ref) or re.fullmatch(r"(\d{5,})", ref)
    if m:
        return int(m.group(1))
    if not ref:
        raise sa.ScreeningError("pass a Comeet link, id or uid", status=400)
    return sa.resolve_numeric_id(ref, _app(app))


def _get(app: ComeetAppClient, path: str) -> Any:
    return sa._body(app._request("GET", path))


def withdrawal_reasons(app: ComeetAppClient | None = None) -> list[dict[str, Any]]:
    app = _app(app)
    items = _get(app, f"/api/v1/companies/{sa.COMEET_COMPANY_ID}/disposition-types?parent_id={sa.COMEET_COMPANY_ID}")
    if isinstance(items, dict):
        items = items.get("results") or []
    out = [{"id": int(x["id"]), "reason": str(x.get("reason") or "").strip(), "order": x.get("order") or 0}
           for x in (items or []) if isinstance(x, dict) and x.get("id") and x.get("status") == WITHDRAWN_BY_CANDIDATE]
    out.sort(key=lambda x: (x["order"], x["reason"].lower()))
    return [{"id": x["id"], "reason": x["reason"]} for x in out]


def position_steps(req_id: int, app: ComeetAppClient | None = None) -> list[dict[str, Any]]:
    steps = _get(_app(app), f"/api/v1/requisitions/{req_id}/steps?parent_id={req_id}") or []
    steps = [s for s in steps if isinstance(s, dict) and s.get("id")]
    steps.sort(key=lambda s: float(s.get("group_number") or 0))
    return [{"id": int(s["id"]), "name": s.get("name") or "", "type": STEP_TYPE_NAMES.get(s.get("step_type"), "other")}
            for s in steps]


def _who(u: Any) -> str:
    if not isinstance(u, dict):
        return ""
    return (u.get("full_name") or f"{u.get('first_name') or ''} {u.get('last_name') or ''}").strip()


ISRAEL = "Asia/Jerusalem"
_user_tz: dict[str, str] = {}


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo((name or "").strip() or ISRAEL)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(ISRAEL)


def user_timezone(email: str, app: ComeetAppClient | None = None) -> str:
    """A Riverside user's time zone from their Comeet profile (Israel when unknown)."""
    want = (email or "").strip().lower().replace("@riverside.com", "@riverside.fm")
    if not want:
        return ISRAEL
    if want not in _user_tz:
        for u in _get(_app(app), "/api/v1/users") or []:
            if isinstance(u, dict) and u.get("email"):
                _user_tz[str(u["email"]).strip().lower()] = u.get("timezone") or u.get("default_timezone") or ISRAEL
        _user_tz.setdefault(want, ISRAEL)
    return _user_tz[want]


def default_hours(tz_name: str | None) -> dict[str, list[dict[str, str]]]:
    """Working hours for someone with none set in Comeet: Israel works Sunday to Thursday,
    everywhere else Monday to Friday (Comeet keys 1=Mon..7=Sun), in their own time zone."""
    if (tz_name or ISRAEL) == ISRAEL:
        return {d: [{"start_time": "09:00", "end_time": "18:00"}] for d in ("7", "1", "2", "3", "4")}
    return {d: [{"start_time": "09:00", "end_time": "17:00"}] for d in ("1", "2", "3", "4", "5")}


def _local(ts: str | None, tz: str = ISRAEL) -> str | None:
    """Comeet UTC time as wall time in `tz`, e.g. "Sun 25 Oct 10:00"."""
    if not ts:
        return None
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(_zone(tz))
    except ValueError:
        return None
    return t.strftime("%a %d %b %H:%M")


def _step_view(s: dict[str, Any], tz: str = ISRAEL) -> dict[str, Any]:
    """One candidate step with who it's assigned to, who actually did it and when.
    The actor is assigned_to[].filled_by; null means unknown, never "the assignee"."""
    slots = [a for a in (s.get("assigned_to") or []) if isinstance(a, dict)]
    did = [n for n in dict.fromkeys(_who(a.get("filled_by")) for a in slots) if n] or (
        [_who(s.get("filled_by"))] if _who(s.get("filled_by")) else [])
    done = bool(s.get("is_completed"))
    return {"name": s.get("name"), "done": done, "type": STEP_TYPE_NAMES.get(s.get("step_type"), "other"),
            "assignees": [n for n in dict.fromkeys(_who(a) for a in slots) if n],
            "completed_by": did if done else [],
            "completed": _local(s.get("time_completed"), tz) if done else None,
            "scheduled": _local(s.get("time_scheduled"), tz)}


def _field_value(v: Any) -> Any:
    """A custom field's value as text: dropdowns can come back as an option object or a list."""
    if isinstance(v, dict):
        return v.get("name") or v.get("label") or v.get("value") or v.get("text")
    if isinstance(v, list):
        vals = [x for x in (_field_value(i) for i in v) if x not in (None, "")]
        return ", ".join(str(x) for x in vals) or None
    return v


_tag_names: dict[int, str] = {}


def _tags(tags: Any, app: ComeetAppClient) -> list[str]:
    """The candidate's tags by name. Items come as tag objects; a bare id is named from
    /api/v1/persontags (the company's tag list, cached)."""
    out = []
    for t in tags or []:
        if isinstance(t, dict):
            inner = t.get("tag") if isinstance(t.get("tag"), dict) else {}
            name = t.get("name") or inner.get("name")
            tid = t.get("id")
        else:
            name, tid = None, t
        if not name and str(tid or "").isdigit():
            if int(tid) not in _tag_names:
                for x in _get(app, "/api/v1/persontags") or []:
                    if isinstance(x, dict) and x.get("id"):
                        _tag_names[int(x["id"])] = x.get("name") or ""
            name = _tag_names.get(int(tid))
        if name:
            out.append(name)
    return out


def _custom_fields(fields: Any) -> dict[str, Any]:
    """The candidate's custom fields from /api/v2/candidates: filled ones by name, plus the empty
    fields Comeet requires before a hire (so a recruiter can see what's still missing)."""
    filled: dict[str, Any] = {}
    missing: list[str] = []
    for f in fields or []:
        if not isinstance(f, dict) or not f.get("name"):
            continue
        v = _field_value(f.get("value"))
        if v in (None, "") or (isinstance(v, str) and not v.strip()):
            if f.get("is_required_for_hire"):
                missing.append(f["name"])
        else:
            filled[f["name"]] = v
    return {"custom_fields": filled, "missing_for_hire": missing}


def process(num: int, app: ComeetAppClient | None = None, viewer_email: str = "") -> dict[str, Any]:
    """Who this is, lead or candidate, which position, and where they are (times in the viewer's zone)."""
    app = _app(app)
    tz = user_timezone(viewer_email, app) if viewer_email else ISRAEL
    c = _get(app, f"/api/v2/candidates/{num}") or {}
    if not isinstance(c, dict) or not c.get("id"):
        raise sa.ScreeningError("no such lead or candidate in Comeet", status=404)
    req = c.get("requisition") or {}
    is_lead = c.get("process_type") == LEAD
    out: dict[str, Any] = {
        "numeric_id": num, "name": c.get("full_name") or "", "email": c.get("email") or "",
        "linkedin_url": c.get("linkedin_url") or "", "comeet_url": f"https://app.comeet.co/app/can/{num}",
        "position": {"id": req.get("id"), "name": req.get("name")}, "kind": "lead" if is_lead else "candidate",
        "status_code": c.get("status"), "source": (c.get("source") or {}).get("name"),
        **_custom_fields(c.get("custom_fields")),
        "tags": _tags(c.get("tags"), app),
    }
    if is_lead:
        ld = c.get("lead_details") or {}
        out["lead_step"] = OUTREACH.get(ld.get("outreach_status"), str(ld.get("outreach_status")))
        out["not_interested"] = c.get("status") == NOT_INTERESTED_STATUS
        if req.get("id"):
            out["position_steps"] = position_steps(int(req["id"]), app)
        return out
    steps = [s for s in (_get(app, f"/api/v1/candidates/{num}/steps") or []) if isinstance(s, dict)]
    current = next((s for s in steps if not s.get("is_completed")), None)
    out["steps"] = [_step_view(s, tz) for s in steps]
    out["current_step"] = None if current is None else {
        **_step_view(current, tz), "can_pass_here": _passable(current)}
    out["times_in"] = tz
    return out


def _require(num: int, kind: str, app: ComeetAppClient) -> dict[str, Any]:
    c = _get(app, f"/api/v2/candidates/{num}") or {}
    is_lead = isinstance(c, dict) and c.get("process_type") == LEAD
    if kind == "lead" and not is_lead:
        raise sa.ScreeningError("this is a candidate, not a lead")
    if kind == "candidate" and is_lead:
        raise sa.ScreeningError("this is a lead, not a candidate: convert it first")
    return c


def set_lead_step(num: int, step: str, app: ComeetAppClient | None = None) -> str:
    app = _app(app)
    _require(num, "lead", app)
    code = OUTREACH_BY_NAME.get((step or "").strip().lower())
    if not code:
        raise sa.ScreeningError("lead step must be Not Contacted, Contacted or Responded", status=400)
    app._request("PATCH", f"/api/v1/candidates/{num}/outreach-status", json_body={"lead_details": {"outreach_status": code}})
    return OUTREACH[code]


def lead_not_interested(num: int, reason_id: int, app: ComeetAppClient | None = None) -> str:
    app = _app(app)
    _require(num, "lead", app)
    reasons = {r["id"]: r["reason"] for r in withdrawal_reasons(app)}
    if reason_id not in reasons:
        raise sa.ScreeningError("pick one of Comeet's withdrawal reasons", status=400)
    app._request("PATCH", f"/api/v1/candidates/{num}",
                 json_body={"status": NOT_INTERESTED_STATUS, "disposition_type_id": reason_id, "step_ids_completed_by": []})
    return reasons[reason_id]


def convert_lead(num: int, step_name: str, position_id: int | None = None, app: ComeetAppClient | None = None) -> dict[str, Any]:
    """Turn a lead into a candidate on its position (or another), landing on the named step."""
    app = _app(app)
    c = _require(num, "lead", app)
    req_id = int(position_id or (c.get("requisition") or {}).get("id") or 0)
    if not req_id:
        raise sa.ScreeningError("this lead has no position; pass one", status=400)
    steps = position_steps(req_id, app)
    want = (step_name or "").strip().lower()
    step = next((s for s in steps if s["name"].strip().lower() == want), None) if want else (steps[0] if steps else None)
    if step is None:
        raise sa.ScreeningError(f"no step \"{step_name}\" on that position (steps: {', '.join(s['name'] for s in steps)})", status=400)
    source_id = (c.get("source") or {}).get("id")
    if not source_id:
        raise sa.ScreeningError("this lead has no source in Comeet", status=400)
    app._request("POST", f"/api/v1/candidates/{num}/lead_to_candidate",
                 json_body={"new_requisition_id": req_id, "source_id": int(source_id), "step_to_start_id": step["id"]})
    return {"position_id": req_id, "step": step["name"]}


def pass_current_step(num: int, app: ComeetAppClient | None = None) -> dict[str, Any]:
    """Pass the candidate's current step, only when it needs no interview summary."""
    app = _app(app)
    _require(num, "candidate", app)
    steps = [s for s in (_get(app, f"/api/v1/candidates/{num}/steps") or []) if isinstance(s, dict)]
    current = next((s for s in steps if not s.get("is_completed")), None)
    if current is None:
        raise sa.ScreeningError("this candidate has no open step (the process is finished)")
    if NEVER_PASS.search(str(current.get("name") or "")):
        raise sa.ScreeningError(f"\"{current.get('name')}\" is an offer step: offers are handled in Comeet, never passed from here")
    if current.get("step_type") not in PASSABLE_STEP_TYPES:
        kind = STEP_TYPE_NAMES.get(current.get("step_type"), "this kind of")
        raise sa.ScreeningError(f"\"{current.get('name')}\" is {'an' if kind[0] in 'aeiou' else 'a'} {kind} step: it needs the "
                                f"interviewer's summary in Comeet, so it can't be passed from here")
    sa.submit_decision(num, int(current["id"]), "pass", None, app)
    nxt = next((s for s in steps if not s.get("is_completed") and s is not current), None)
    return {"passed": current.get("name"), "now_at": nxt.get("name") if nxt else None}


def _steps_to_pass(steps: list[dict[str, Any]], target: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """Open steps before the interview step (Yoni 2026-12-15: an invite for a step the candidate isn't at
    yet must move them there first). Returns (review/assignment steps to pass, why not when one can't be)."""
    before = []
    for s in steps:
        if s is target or int(s.get("id") or 0) == int(target.get("id") or 0):
            break
        if not s.get("is_completed"):
            before.append(s)
    blocked = next((s for s in before if not _passable(s)), None)
    if blocked:
        return [], (f"the candidate is still at \"{blocked.get('name')}\", which needs its interviewer's summary in Comeet, "
                    f"so they can't be moved to \"{target.get('name')}\" from here")
    return before, ""


def _pass_steps(num: int, to_pass: list[dict[str, Any]], app: ComeetAppClient) -> list[str]:
    done = []
    for s in to_pass:
        sa.submit_decision(num, int(s["id"]), "pass", None, app)
        done.append(str(s.get("name") or ""))
    return done


def comment(num: int, recruiter_name: str, text: str, app: ComeetAppClient | None = None) -> None:
    text = (text or "").strip()
    if not text:
        raise sa.ScreeningError("the comment is empty", status=400)
    sa.post_comment(num, f"{text}\n({recruiter_name}, via RiverTalent)", _app(app))


def comeet_user(email: str, app: ComeetAppClient | None = None) -> dict[str, Any]:
    """The recruiter's Comeet user (id and name) by work email."""
    want = (email or "").strip().lower().replace("@riverside.com", "@riverside.fm")
    if not want:
        raise sa.ScreeningError("the recruiter's email is missing", status=400)
    for u in _get(_app(app), "/api/v1/users") or []:
        if isinstance(u, dict) and str(u.get("email") or "").strip().lower() == want:
            name = (u.get("full_name") or f"{u.get('first_name') or ''} {u.get('last_name') or ''}").strip()
            return {"id": int(u["id"]), "name": name or want}
    raise sa.ScreeningError(f"{email} isn't a Comeet user, so the reminder has nobody to notify", status=400)


def _future_time(at: str, tz: str, recruiter_email: str, app: ComeetAppClient, what: str) -> datetime:
    """`at` as an aware datetime: local wall time in `tz` (default the recruiter's Comeet time zone),
    or ISO 8601 with an offset. Must be in the future."""
    try:
        when = datetime.fromisoformat((at or "").strip().replace("Z", "+00:00"))
    except ValueError:
        raise sa.ScreeningError(f"pass the {what} time like 2026-10-22T10:00 (the recruiter's local time)", status=400)
    if when.tzinfo is None:
        try:
            when = when.replace(tzinfo=ZoneInfo((tz or "").strip() or user_timezone(recruiter_email, app)))
        except (ZoneInfoNotFoundError, ValueError):
            raise sa.ScreeningError(f"unknown time zone \"{tz}\" (use a name like Asia/Jerusalem or America/Toronto)", status=400)
    if when <= datetime.now(timezone.utc):
        raise sa.ScreeningError(f"the {what} time is in the past", status=400)
    return when


def reminder(num: int, recruiter_email: str, text: str, at: str, tz: str = "", app: ComeetAppClient | None = None) -> dict[str, Any]:
    """A Comeet reminder on this lead or candidate for the recruiter at `at`: local wall time in `tz`
    (IANA name; default the recruiter's Comeet time zone), or ISO 8601 with an offset."""
    app = _app(app)
    when = _future_time(at, tz, recruiter_email, app, "reminder").astimezone(timezone.utc)
    who = comeet_user(recruiter_email, app)
    text = (text or "").strip() or "Follow up"
    iso = when.strftime("%Y-%m-%dT%H:%M:%S.") + f"{when.microsecond // 1000:03d}Z"
    app._request("POST", "/api/v1/sendmessages", json_body=[{
        "action": 2, "body": f'<b class="bolder mentionItem">{html.escape(who["name"])}</b> {html.escape(text)}',
        "event": 32, "files": [], "groups": [],
        "participants": [{"id": sa.bot_user_id(app), "type": "user"}, {"id": who["id"], "type": "user"}],
        "visibility": 1, "discussion_context": {"id": num, "type": "candidate"}, "discussion_type": 3,
        "is_new": True, "time_to_send_message": iso}])
    return {"for": who["name"], "at_utc": iso, "text": text}


DAY_NAMES = {"7": "Sun", "1": "Mon", "2": "Tue", "3": "Wed", "4": "Thu", "5": "Fri", "6": "Sat"}


def _by_day(slots: list[str], tz: str = ISRAEL) -> dict[str, list[str]]:
    """UTC slot starts grouped by day in `tz`: {"Sun 25 Oct": ["10:00", "14:30"]}."""
    out: dict[str, list[str]] = {}
    for ts in sorted(slots or []):
        local = _local(ts, tz)
        if local:
            day, hm = local.rsplit(" ", 1)
            out.setdefault(day, []).append(hm)
    return out


def busy_blocks(email: str, start: datetime, end: datetime, app: ComeetAppClient,
                tz_name: str = ISRAEL) -> list[tuple[datetime, datetime]]:
    """An interviewer's busy times from their Google calendar, read the way Comeet's scheduling
    screen does (/api/v1/google/calendar/events through a Google-connected Comeet user).
    Keeps only start, end and busy/free: never titles or attendees."""
    q = urlencode([("calendarId", email), ("eventTypes", "default"), ("eventTypes", "focusTime"),
                   ("eventTypes", "outOfOffice"), ("maxResults", "2500"), ("singleEvents", "true"),
                   ("timeMin", start.strftime("%Y-%m-%dT%H:%M:%S+0000")), ("timeMax", end.strftime("%Y-%m-%dT%H:%M:%S+0000")),
                   ("timeZone", "UTC")])
    res = _get(app, f"/api/v1/google/calendar/events?{q}") or {}
    out = []
    for e in res.get("items") or []:
        if not isinstance(e, dict) or e.get("status") == "cancelled" or e.get("transparency") == "transparent":
            continue
        if any(a.get("self") and a.get("responseStatus") == "declined" for a in e.get("attendees") or [] if isinstance(a, dict)):
            continue
        s_, e_ = e.get("start") or {}, e.get("end") or {}
        if s_.get("dateTime") and e_.get("dateTime"):
            out.append((datetime.fromisoformat(s_["dateTime"].replace("Z", "+00:00")),
                        datetime.fromisoformat(e_["dateTime"].replace("Z", "+00:00"))))
        elif e.get("eventType") == "outOfOffice" and s_.get("date") and e_.get("date"):  # all-day OOO only
            tz = _zone(tz_name)
            out.append((datetime.fromisoformat(s_["date"]).replace(tzinfo=tz), datetime.fromisoformat(e_["date"]).replace(tzinfo=tz)))
    return out


def free_slots(working_hours: dict[str, Any], notice_hours: float, tz_name: str, busy: list[tuple[datetime, datetime]],
               start: datetime, days: int, minutes: int, step_minutes: int = 30) -> list[str]:
    """Slot starts (UTC, Comeet's format) inside the person's Comeet working hours, at least
    `notice_hours` ahead, `minutes` long, overlapping nothing busy. Comeet keys weekdays 1=Mon..7=Sun."""
    tz = _zone(tz_name)
    earliest = start + timedelta(hours=float(notice_hours or 0))
    length = timedelta(minutes=minutes)
    out = []
    day0 = start.astimezone(tz).date()
    for i in range(days + 1):
        day = day0 + timedelta(days=i)
        for w in working_hours.get(str(day.isoweekday())) or []:
            try:
                h1, m1 = map(int, str(w.get("start_time")).split(":")[:2])
                h2, m2 = map(int, str(w.get("end_time")).split(":")[:2])
            except (ValueError, AttributeError):
                continue
            t = datetime(day.year, day.month, day.day, h1, m1, tzinfo=tz)
            stop = datetime(day.year, day.month, day.day, h2, m2, tzinfo=tz)
            while t + length <= stop:
                if t >= earliest and t < start + timedelta(days=days) and not any(b0 < t + length and t < b1 for b0, b1 in busy):
                    out.append(t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
                t += timedelta(minutes=step_minutes)
    return out


def availability(num: int, step_name: str = "", days: int = 7, duration: int | None = None,
                 app: ComeetAppClient | None = None, viewer_email: str = "") -> dict[str, Any]:
    """Free slots of the interviewers on one of a candidate's steps: the named step, else the
    current step if it's an interview, else the next open interview step. Each interviewer's
    hours are read in their own time zone; slots are shown in the viewer's."""
    app = _app(app)
    view_tz = user_timezone(viewer_email, app) if viewer_email else ISRAEL
    _require(num, "candidate", app)
    steps = [s for s in (_get(app, f"/api/v1/candidates/{num}/steps") or []) if isinstance(s, dict) and s.get("id")]
    open_steps = [s for s in steps if not s.get("is_completed")]
    want = (step_name or "").strip().lower()
    if want:
        step = next((s for s in steps if str(s.get("name") or "").strip().lower() == want), None)
        if step is None:
            raise sa.ScreeningError(f"no step \"{step_name}\" (steps: {', '.join(str(s.get('name')) for s in steps)})", status=400)
    else:
        step = next((s for s in open_steps if s.get("step_type") == 2), None)
        if step is None:
            raise sa.ScreeningError("this candidate has no interview step ahead")
    days = max(1, min(int(days or 7), 14))
    minutes = int(duration or step.get("duration_minutes") or 30)
    start = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Calendars are read as the scheduling account when it's configured: the bot has no Google connection.
    reader = sa.scheduler_client() if app is sa.app_client() else None
    res = sa._body((reader or app)._request(
        "POST", f"/api/v1/candidates/{num}/steps/{int(step['id'])}/interview-availability?parent_id={num}",
        json_body={"id": int(step["id"]), "start": start, "days": days, "parent_id": num,
                   "meeting_room": [], "duration_minutes": minutes})) or {}
    inter = res.get("availability_intersection")
    if isinstance(inter, dict) and inter.get("is_failed") and not res.get("assigned_to"):
        # Comeet reads calendars through the company scheduling calendar (tlv-interviews@riverside.fm,
        # connected 2026-10-22); without it the answer is empty with code 524.
        raise sa.ScreeningError("Comeet couldn't read the interviewers' calendars "
                                f"({inter.get('message') or 'schedule error'}): check the company scheduling calendar in Comeet", status=503)
    now = datetime.now(timezone.utc)
    people, free_sets = [], []
    for a in res.get("assigned_to") or []:
        if not isinstance(a, dict):
            continue
        sch = dict(a.get("scheduling") or {})
        person_tz = a.get("timezone") or ISRAEL
        hours = a.get("working_hours") or default_hours(person_tz)
        if (sch.get("is_failed") or not sch.get("availability")) and reader and a.get("email"):
            # Comeet's availability call can't read this calendar, or (seen 2026-12-15 for Yoni, whose
            # calendar had free hours) answers with no slots and no error: read it like the scheduling screen does.
            try:
                busy = busy_blocks(a["email"], now, now + timedelta(days=days + 1), reader, person_tz)
                sch = {"availability": free_slots(hours, a.get("minimum_scheduling_notice_hours") or 0,
                                                  person_tz, busy, now, days, minutes),
                       "is_failed": False, "computed": True}
            except Exception as exc:  # noqa: BLE001
                log.warning("availability: calendar read for %s failed: %s", a.get("email"), exc)
        if not sch.get("is_failed"):
            free_sets.append(set(sch.get("availability") or []))
        people.append({
            "name": _who(a), "timezone": person_tz, "slots": _by_day(sch.get("availability") or [], view_tz),
            "calendar_problem": bool(sch.get("is_failed")),
            "computed_from_calendar": bool(sch.get("computed")),
            "calendar_error_code": sch.get("error_reason_code"),
            "working_hours": {DAY_NAMES.get(str(d), str(d)): [f"{w.get('start_time')}-{w.get('end_time')}" for w in ws or []]
                              for d, ws in sorted(hours.items(), key=lambda kv: (int(kv[0]) % 7))},
            "hours_source": "comeet" if a.get("working_hours") else "default for their location",
            "minimum_notice_hours": a.get("minimum_scheduling_notice_hours"),
            "max_interview_hours_per_day": a.get("max_interviews_hours_per_day"),
            "out_of_office": [_local(a.get("ooo_starttime"), view_tz), _local(a.get("ooo_endtime"), view_tz)] if a.get("ooo_starttime") else None,
        })
    return {"step": step.get("name"), "type": STEP_TYPE_NAMES.get(step.get("step_type"), "other"),
            "is_current": step is (open_steps[0] if open_steps else None),
            "already_scheduled": _local(step.get("time_scheduled"), view_tz), "duration_minutes": minutes, "days": days,
            "interviewers": people,
            # Times every interviewer on the step is free (for a panel or pair). Worked out from each
            # person's slots, since Comeet's own intersection fails whenever one calendar can't be read.
            "common_slots": _by_day(sorted(set.intersection(*free_sets)), view_tz)
                            if len(people) > 1 and len(free_sets) == len(people) else {},
            "common_slots_complete": len(people) < 2 or len(free_sets) == len(people),
            "times_in": view_tz}


SOURCING_SOURCE_TYPE = 10   # Comeet's "active search" sources: the team's own sourcing sources


def sourcing_sources(app: ComeetAppClient | None = None) -> list[dict[str, Any]]:
    """The team's sourcing sources (type 10), e.g. "Noga Kaufman (LinkedIn Recruiter)". Other types
    include referral sources named after employees: never offer those for an upload."""
    items = _get(_app(app), "/api/v1/sources") or []
    if isinstance(items, dict):
        items = items.get("results") or []
    out = [{"id": int(x["id"]), "name": str(x.get("name") or "").strip()} for x in items
           if isinstance(x, dict) and x.get("id") and x.get("source_type") == SOURCING_SOURCE_TYPE and (x.get("name") or "").strip()]
    return sorted(out, key=lambda x: x["name"].lower())


REFERRAL_SOURCE_TYPES = {4: True, 9: False}   # Referrer: Compensated / Uncompensated


def referral_sources(app: ComeetAppClient | None = None) -> list[dict[str, Any]]:
    """Employee referral sources (Comeet types 4 and 9), one per referrer: a "(Slack bot)" duplicate
    made by Plus1 is hidden when the plain-name source exists. The referral bot credits a candidate
    added under one of these to that employee (comeet_direct ingest, live since 2026-10-25)."""
    items = _get(_app(app), "/api/v1/sources") or []
    if isinstance(items, dict):
        items = items.get("results") or []
    refs = [{"id": int(x["id"]), "name": str(x.get("name") or "").strip(),
             "compensated": REFERRAL_SOURCE_TYPES[x["source_type"]]}
            for x in items if isinstance(x, dict) and x.get("id") and x.get("source_type") in REFERRAL_SOURCE_TYPES
            and (x.get("name") or "").strip()]
    plain = {r["name"].lower() for r in refs if "(slack bot)" not in r["name"].lower()}
    keep = [r for r in refs if "(slack bot)" not in r["name"].lower()
            or re.sub(r"\s*\(slack bot\).*$", "", r["name"], flags=re.I).strip().lower() not in plain]
    return sorted(keep, key=lambda x: x["name"].lower())


# Feedback fields as the evaluation screen labels them. HTML fields hold <p> paragraphs; salary and
# availability are plain text (shown in Comeet behind their links). Nothing else is ever written.
FEEDBACK_HTML = {"pros": "Pros", "concerns": "Concerns", "further_review": "Further review",
                 "notes": "Notes", "private_notes": "Private notes"}
FEEDBACK_PLAIN = {"salary_expectations": "Salary expectations", "availability": "Availability to start"}
FEEDBACK_FIELDS = {**FEEDBACK_HTML, **FEEDBACK_PLAIN}
# Who may write feedback into another interviewer's draft (Comeet's fill_on_behalf; HAR 2026-12-09:
# the same create + PATCH calls, Comeet records the writer as step.assigned_to[].filled_by).
ON_BEHALF_ALLOWED = {e.strip().lower() for e in os.environ.get(
    "FEEDBACK_ON_BEHALF_FOR", "yoni.portnoy@riverside.fm").split(",") if e.strip()}
EMPTY_DRAFT = re.compile(r"^\s*(<p>\s*(\.|&nbsp;|<br\s*/?>)?\s*</p>\s*)*$")


def _paragraphs(text: str) -> str:
    return "".join(f"<p>{html.escape(line)}</p>" for line in text.strip().splitlines() if line.strip())


def interview_id(ref: str) -> int | None:
    """A feedback link (…/app/interview/71303438?view=evaluate) or a bare id."""
    m = re.search(r"/interview/(\d+)", ref or "") or re.fullmatch(r"\s*(\d{6,})\s*", ref or "")
    return int(m.group(1)) if m else None


def _rank_key(name: str) -> str:
    return re.sub(r"\s+", " ", str(name or "")).strip().lower()


def _scored_ranks(ranks: list[dict], scores: dict[str, Any]) -> tuple[list[dict], list[dict]]:
    """The draft's scorecard rows with the recruiter's scores applied. A criterion is named as on the
    scorecard; when the position's own scorecard and Comeet's default share a name (Motivation), the
    position's wins unless the name is given as "<scorecard>: <criterion>". Values run 1..5, 0 clears."""
    rows = [dict(r) for r in ranks if isinstance(r, dict) and r.get("id")]
    if not rows:
        raise sa.ScreeningError("this feedback has no scorecard in Comeet, so there's nothing to score", status=400)
    names = sorted({str(r.get("name") or "") for r in rows})
    done, unknown = [], []
    for raw, val in scores.items():
        key = _rank_key(raw)
        card = ""
        if ":" in key:
            card, key = (x.strip() for x in key.split(":", 1))
        hits = [r for r in rows if _rank_key(r.get("name")) == key
                and (not card or card in _rank_key(r.get("scorecard_name")))]
        if len(hits) > 1:
            own = [r for r in hits if r.get("parent_type") == 2]
            hits = own if len(own) == 1 else hits
        if len(hits) != 1:
            unknown.append(raw)
            continue
        try:
            v = int(val)
        except (TypeError, ValueError):
            raise sa.ScreeningError(f"the score for {raw} must be a whole number from 1 to 5", status=400)
        top = len(hits[0].get("tips") or []) or 5
        if not 0 <= v <= top:
            raise sa.ScreeningError(f"the score for {raw} must be from 1 to {top} (0 clears it)", status=400)
        hits[0]["value"] = v if v else -1
        done.append({"name": hits[0].get("name"), "scorecard": hits[0].get("scorecard_name"),
                     "value": v or None, "label": hits[0].get(f"tip{v}") if v else None})
    if unknown:
        raise sa.ScreeningError(f"no criterion {', '.join(map(str, unknown))} on this scorecard (or it's on two cards: "
                                f"write \"<scorecard>: <criterion>\"). Criteria: {', '.join(names)}", status=400)
    return rows, done


def feedback(num: int, recruiter_email: str, fields: dict[str, str], step_name: str = "",
             interview: str = "", replace: bool = False, app: ComeetAppClient | None = None,
             scores: dict[str, Any] | None = None, on_behalf_of: str = "") -> dict[str, Any]:
    """Write the recruiter's interview feedback text and scorecard scores into their own unsubmitted
    draft on a step. Never submits and never sets a recommendation or decision. Text is added after
    what's there unless `replace`; a draft holding only a placeholder (a dot) is overwritten.
    Scores save the way Comeet's evaluation screen autosaves a click (Yoni's HAR, 2026-12-06):
    PATCH /api/v1/interviews/{id} {"id", "interviewrank_set": <every row, value 1..5 or -1>, "time_updated"}."""
    app = _app(app)
    scores = {str(k): v for k, v in (scores or {}).items() if str(k).strip() and v not in (None, "")}
    unknown = sorted(set(fields) - set(FEEDBACK_FIELDS))
    if unknown:
        raise sa.ScreeningError(f"only feedback text can be written ({', '.join(FEEDBACK_FIELDS.values())}); "
                                f"not {', '.join(unknown)}. Recommendation and decision are set in Comeet by the interviewer", status=400)
    fields = {k: str(v).strip() for k, v in fields.items() if str(v or "").strip()}
    if not fields and not scores:
        raise sa.ScreeningError("there's no feedback text or score to write", status=400)
    _require(num, "candidate", app)
    caller = (recruiter_email or "").strip().lower().replace("@riverside.com", "@riverside.fm")
    me = (on_behalf_of or "").strip().lower().replace("@riverside.com", "@riverside.fm") or caller
    behalf = me != caller
    if behalf and caller not in ON_BEHALF_ALLOWED:
        raise sa.ScreeningError("writing feedback for another interviewer is limited to "
                                + ", ".join(sorted(ON_BEHALF_ALLOWED)), status=403)
    steps = [s for s in (_get(app, f"/api/v1/candidates/{num}/steps") or []) if isinstance(s, dict)]
    mine = lambda s: [a for a in (s.get("assigned_to") or []) if isinstance(a, dict)
                      and str(a.get("email") or "").lower() == me]
    owner = lambda d: str((d.get("interviewer") or {}).get("email") or "").lower()
    link = "paste your feedback link from Comeet (…/app/interview/<number>) so it lands in yours"
    created = False
    iid = interview_id(interview)
    if iid:
        d = _get(app, f"/api/v1/interviews/{iid}") or {}
        step = next((s for s in steps if s.get("id") == d.get("candidate_step_id")), None)
        if step is None:
            raise sa.ScreeningError("that feedback link belongs to a different candidate", status=400)
    else:
        want = (step_name or "").strip().lower()
        pool = [s for s in steps if mine(s) and not any(a.get("interview_submitted") for a in mine(s))
                and (not want or want in str(s.get("name") or "").lower())]
        if not pool:
            where = f"\"{step_name}\"" if want else "any open step"
            raise sa.ScreeningError(f"you aren't an interviewer with unsubmitted feedback on {where} for this candidate", status=400)
        drafts = []                                   # the recruiter's own open drafts, read from Comeet
        for s in pool:
            sid = int((s.get("interview") or {}).get("id") or 0)
            if sid:
                d = _get(app, f"/api/v1/interviews/{sid}") or {}
                if owner(d) == me and not d.get("is_completed"):
                    drafts.append((s, sid, d))
        if len(drafts) > 1 and not want:
            raise sa.ScreeningError("you have open feedback on " + ", ".join(f"\"{s.get('name')}\"" for s, *_ in drafts)
                                    + ": say which step this feedback is for", status=400)
        if drafts:
            step, iid, d = drafts[-1]
        else:
            fresh = [s for s in pool if not s.get("is_completed") and s.get("status") != 1]
            if len(fresh) > 1:
                current = [s for s in fresh if s.get("status") == 2]
                fresh = current if len(current) == 1 else fresh
            if len(fresh) != 1:
                names = ", ".join(f"\"{s.get('name')}\"" for s in fresh) or "none open"
                raise sa.ScreeningError(f"say which step this feedback is for ({names})", status=400)
            step = fresh[0]
            if (step.get("interview") or {}).get("id"):
                raise sa.ScreeningError(f"\"{step.get('name')}\" already has another interviewer's feedback: {link}", status=400)
            if len([a for a in step.get("assigned_to") or [] if isinstance(a, dict)]) != 1:
                raise sa.ScreeningError(f"\"{step.get('name')}\" has more than one interviewer: open your feedback in Comeet "
                                        f"once (close it without submitting) or {link}", status=400)
            sid = int(step["id"])
            d = sa._body(app._request("POST", f"/api/v1/candidates/{num}/steps/{sid}/interviews?for_step={sid}",
                                      json_body={"for_step": sid})) or {}
            iid, created = int(d.get("id") or 0), True
            if not iid or owner(d) != me:
                raise sa.ScreeningError(f"Comeet opened the feedback on \"{step.get('name')}\" under someone else: "
                                        f"nothing was written, {link}", status=409)
    if not mine(step):
        raise sa.ScreeningError(f"you aren't an interviewer on \"{step.get('name')}\", so this feedback isn't yours to write", status=403)
    if d.get("is_completed") or any(a.get("interview_submitted") for a in mine(step)):
        raise sa.ScreeningError(f"your feedback on \"{step.get('name')}\" is already submitted: edit it in Comeet", status=400)
    if behalf and not created:
        taken = [FEEDBACK_FIELDS[k] for k in fields if not replace and k in FEEDBACK_HTML
                 and not EMPTY_DRAFT.match(str(d.get(k) or ""))]
        taken += [FEEDBACK_FIELDS[k] for k in fields if not replace and k in FEEDBACK_PLAIN and str(d.get(k) or "").strip()]
        if taken:
            raise sa.ScreeningError(f"{me}'s feedback on \"{step.get('name')}\" already has {', '.join(taken)}: "
                                    "nothing was written (pass replace to overwrite it)", status=409)
    written, scored = [], []
    stamp = lambda: (lambda n: n.strftime("%Y-%m-%dT%H:%M:%S.") + f"{n.microsecond:06d}Z")(datetime.now(timezone.utc))  # noqa: E731
    if scores:
        if created or not d.get("interviewrank_set"):
            d = _get(app, f"/api/v1/interviews/{iid}") or d
        rows, scored = _scored_ranks(d.get("interviewrank_set") or [], scores)
        app._request("PATCH", f"/api/v1/interviews/{iid}", json_body={
            "id": iid, "interviewrank_set": rows, "time_updated": stamp()})
    for key, text in fields.items():
        if key in FEEDBACK_HTML:
            old = str(d.get(key) or "")
            value = _paragraphs(text) if replace or EMPTY_DRAFT.match(old) else old + _paragraphs(text)
        else:
            value = text if replace or not str(d.get(key) or "").strip() else f"{d[key]}; {text}"
        now = datetime.now(timezone.utc)
        app._request("PATCH", f"/api/v1/interviews/{iid}", json_body={
            "id": iid, key: value, "time_updated": now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond:06d}Z"})
        written.append(FEEDBACK_FIELDS[key])
    return {"step": step.get("name"), "fields": written, "scores": scored, "submitted": False, "draft_created": created,
            "interviewer": me, "written_by": caller,
            "feedback_url": f"https://app.comeet.co/app/interview/{iid}?view=evaluate"}


def _text(h: Any) -> str:
    """Comeet's feedback HTML as plain text, one paragraph or bullet per line."""
    t = re.sub(r"(?i)<\s*(br|/p|/li|/div|/h\d)\s*/?>", "\n", str(h or ""))
    t = re.sub(r"(?i)<li[^>]*>", "- ", t)
    t = html.unescape(re.sub(r"<[^>]+>", "", t)).replace("\xa0", " ")
    return "\n".join(line.strip() for line in t.splitlines() if line.strip())


READ_FIELDS = {"pros": "pros", "concerns": "concerns", "further_review": "further_review", "notes": "notes",
               "salary_expectations": "salary_expectations", "availability": "availability"}


def read_feedback(num: int, step_name: str = "", app: ComeetAppClient | None = None) -> dict[str, Any]:
    """Submitted interview feedback on a candidate's steps, read from Comeet's v1 API: per step the
    interviewer, recommendation, decision, text and scorecard. Private notes and unsubmitted drafts'
    text are never returned. Comeet's step object points at ONE interview, so on a step shared by
    several interviewers the others' feedback can't be listed yet: they're named in not_visible."""
    app = _app(app)
    _require(num, "candidate", app)
    want = (step_name or "").strip().lower()
    steps = [s for s in (_get(app, f"/api/v1/candidates/{num}/steps") or []) if isinstance(s, dict)
             and (not want or want in str(s.get("name") or "").lower())]
    if want and not steps:
        raise sa.ScreeningError(f"this candidate has no step named like \"{step_name}\"", status=400)
    out = []
    for s in steps:
        people = [a for a in (s.get("assigned_to") or []) if isinstance(a, dict)]
        submitted = [a for a in people if a.get("interview_submitted")]
        iid = int((s.get("interview") or {}).get("id") or 0)
        if not iid and not submitted:
            continue
        row: dict[str, Any] = {"step": s.get("name"), "type": STEP_TYPE_NAMES.get(s.get("step_type"), "other"),
                               "interviewers": [_who(a) for a in people], "feedback": [], "not_visible": [], "drafts": []}
        seen = ""
        if iid:
            d = _get(app, f"/api/v1/interviews/{iid}") or {}
            who = d.get("interviewer") or {}
            seen = str(who.get("email") or "").lower()
            if d.get("is_completed"):
                fb = {"interviewer": who.get("full_name") or _who(who), "submitted": _local(d.get("time_completed")),
                      "recommendation": d.get("recommendation_label") or None,
                      "decision": None if str(d.get("decision_candidate_status_label") or "").lower() in ("", "in progress")
                      else d.get("decision_candidate_status_label"),
                      "link": f"https://app.comeet.co/app/interview/{iid}"}
                if d.get("disposition_reason"):
                    fb["reason"] = (d["disposition_reason"] or {}).get("name") if isinstance(d["disposition_reason"], dict) else d["disposition_reason"]
                for key, name in READ_FIELDS.items():
                    v = _text(d.get(key))
                    if v:
                        fb[name] = v
                scores = []
                for r in d.get("interviewrank_set") or []:
                    v = r.get("value")
                    if isinstance(v, int) and v >= 0:
                        scores.append({"name": r.get("name"), "value": v, "label": r.get(f"tip{v}") or None,
                                       **({"note": _text(r.get("notes"))} if _text(r.get("notes")) else {})})
                if scores:
                    fb["scores"] = scores
                row["feedback"].append(fb)
            else:
                row["drafts"].append(who.get("full_name") or _who(who))
        row["not_visible"] = [_who(a) for a in submitted if str(a.get("email") or "").lower() != seen]
        out.append(row)
    missing = sum(len(r["not_visible"]) for r in out)
    return {"numeric_id": num, "comeet_url": f"https://app.comeet.co/app/can/{num}", "steps": out,
            **({"note": f"{missing} submitted feedback can't be read from here yet (a step shared by several "
                        "interviewers shows only one of them): open the candidate in Comeet for those"} if missing else {})}


EMAIL_RE = re.compile(r"[^@\s]+@[a-z0-9.-]+\.[a-z0-9-]+")
KEEP_ON_EMAIL = ("first_name", "last_name", "mobile_phone", "phone", "linkedin_url", "custom_fields")


def rooms(nums: list[int], app: ComeetAppClient | None = None) -> list[dict[str, Any]]:
    """Each interview step with a video room (step.virtual_room.url, Comeet's "online room"), with the
    step's interviewers: how the team's Riverside studio links are learned, one per interviewer."""
    app = _app(app)
    out = []
    for num in nums[:50]:
        try:
            steps = _get(app, f"/api/v1/candidates/{int(num)}/steps") or []
        except Exception as exc:  # noqa: BLE001
            out.append({"candidate": int(num), "error": str(exc)[:120]})
            continue
        for s in steps:
            if not isinstance(s, dict):
                continue
            url = str(((s.get("virtual_room") or {}).get("url")) or "").strip()
            if not url:
                continue
            out.append({"candidate": int(num), "step": s.get("name"), "scheduled_at": s.get("time_scheduled") or s.get("scheduled_at"),
                        "completed_at": s.get("time_completed"), "url": url,
                        "interviewers": [{"email": str(a.get("email") or "").lower(), "name": a.get("full_name") or
                                          " ".join(x for x in (a.get("first_name"), a.get("last_name")) if x)}
                                         for a in (s.get("assigned_to") or []) if isinstance(a, dict) and a.get("email")]})
    return out


def normalize_phone(phone: str) -> str:
    """+<country><number>; an Israeli local number (05x...) gets +972. Returns "" when it isn't a phone number."""
    raw = (phone or "").strip()
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+"):
        return "+" + digits if 8 <= len(digits) <= 15 else ""
    if raw.startswith("00") and 10 <= len(digits) <= 17:
        return "+" + digits[2:]
    if digits.startswith("0") and len(digits) in (9, 10):
        return "+972" + digits[1:]
    if digits.startswith("972") and 11 <= len(digits) <= 12:
        return "+" + digits
    return ""


KEEP_ON_PHONE = ("first_name", "last_name", "email", "phone", "linkedin_url", "custom_fields")


def update_phone(num: int, phone: str, app: ComeetAppClient | None = None) -> dict[str, Any]:
    """Set a lead's or candidate's mobile phone, then check nothing else changed."""
    app = _app(app)
    phone_n = normalize_phone(phone)
    if not phone_n:
        raise sa.ScreeningError("that isn't a phone number: give it with the country code, e.g. +972 50 123 4567", status=400)
    before = _get(app, f"/api/v1/candidates/{num}") or {}
    if not before.get("id"):
        raise sa.ScreeningError("no such lead or candidate in Comeet", status=404)
    old = str(before.get("mobile_phone") or "").strip()
    if re.sub(r"\D", "", old) == phone_n[1:]:
        return {"phone": phone_n, "previous": old, "changed": False}
    app._request("PATCH", f"/api/v1/candidates/{num}", json_body={"mobile_phone": phone_n})
    after = _get(app, f"/api/v1/candidates/{num}") or {}
    moved = [k for k in KEEP_ON_PHONE if before.get(k) != after.get(k)]
    if re.sub(r"\D", "", str(after.get("mobile_phone") or "")) != phone_n[1:] or moved:
        log.error("phone on %s: saved %r, other fields changed: %s", num, after.get("mobile_phone"), moved)
        raise sa.ScreeningError("Comeet didn't save the phone cleanly" + (f" (also changed: {', '.join(moved)})" if moved else ""), status=502)
    return {"phone": phone_n, "previous": old, "changed": True}


def update_email(num: int, email: str, app: ComeetAppClient | None = None) -> dict[str, Any]:
    """Set a lead's or candidate's email (Comeet keeps one), then check nothing else changed."""
    app = _app(app)
    email = (email or "").strip().lower()
    if not EMAIL_RE.fullmatch(email):
        raise sa.ScreeningError("that isn't an email address", status=400)
    before = _get(app, f"/api/v1/candidates/{num}") or {}
    if not before.get("id"):
        raise sa.ScreeningError("no such lead or candidate in Comeet", status=404)
    old = str(before.get("email") or "").strip().lower()
    if old == email:
        return {"email": email, "previous": old, "changed": False}
    app._request("PATCH", f"/api/v1/candidates/{num}", json_body={"email": email})
    after = _get(app, f"/api/v1/candidates/{num}") or {}
    moved = [k for k in KEEP_ON_EMAIL if before.get(k) != after.get(k)]
    if str(after.get("email") or "").strip().lower() != email or moved:
        log.error("email on %s: saved %r, other fields changed: %s", num, after.get("email"), moved)
        raise sa.ScreeningError("Comeet didn't save the email cleanly" + (f" (also changed: {', '.join(moved)})" if moved else ""), status=502)
    return {"email": email, "previous": old, "changed": True}



# ─── Files (CV and every other file on the candidate; read only) ────────────
FILE_TEXT_LIMIT = 25_000
FILE_SIZE_LIMIT = 15 * 1024 * 1024


def _file_text(content: bytes, mime: str, name: str) -> tuple[str, str]:
    """Readable text and a status: ok / no_text / too_large / unsupported."""
    from .scan import _extract_doc_binary_text, _extract_docx_text, _extract_rtf_text

    if len(content) > FILE_SIZE_LIMIT:
        return "", "too_large"
    low = (name or "").lower()
    text = None
    if "pdf" in mime or low.endswith(".pdf") or content.startswith(b"%PDF"):
        text = sa._pdf_text(content)
    elif "wordprocessingml" in mime or low.endswith(".docx") or content.startswith(b"PK\x03\x04"):
        text = _extract_docx_text(content)
    elif "msword" in mime or low.endswith(".doc"):
        text = _extract_doc_binary_text(content)
    elif "rtf" in mime or low.endswith(".rtf") or content.startswith(b"{\\rtf"):
        text = _extract_rtf_text(content)
    elif mime.startswith("text/") or low.endswith((".txt", ".md", ".csv")):
        text = content.decode("utf-8", "replace")
    else:
        return "", "unsupported"
    text = re.sub(r"[ \t]+", " ", text or "")
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return (text[:FILE_TEXT_LIMIT], "ok") if text else ("", "no_text")


def read_files(num: int, file: str = "", with_text: bool = True,
               app: ComeetAppClient | None = None) -> dict[str, Any]:
    """The candidate's CV and every other file on their profile, with the text of each.

    `file` picks one: "cv", a file id, or part of a file name."""
    app = _app(app)
    items: list[dict[str, Any]] = [{"id": "cv", "name": "CV", "kind": "cv", "_path": f"/api/v1/candidates/{num}/resume"}]
    for f in (_get(app, f"/api/v1/candidates/{num}/files") or []):
        if isinstance(f, dict) and f.get("url"):
            items.append({"id": str(f.get("id")), "name": f.get("original_name") or f.get("file_name") or "",
                          "kind": "file", "flagged_malicious": bool(f.get("is_malicious")), "_path": f["url"]})
    if file:
        want = file.strip().lower()
        pick = [i for i in items if i["id"] == want] or [i for i in items if want and want in i["name"].lower()]
        if not pick:
            raise sa.ScreeningError(f"no file '{file}' on this candidate; files: "
                                    + ", ".join(f"{i['name']} ({i['id']})" for i in items), status=404)
        items = pick[:1]
    out = []
    for i in items:
        row = {k: v for k, v in i.items() if not k.startswith("_")}
        if i.get("flagged_malicious"):
            row["status"] = "flagged_malicious"
        elif with_text or file:
            try:
                status, content, mime = app.download(i["_path"])
            except Exception as exc:  # noqa: BLE001
                log.info("files: download failed on %s %s: %s", num, i["id"], exc)
                status, content, mime = 0, b"", ""
            if status == 404 and i["kind"] == "cv":
                continue  # no CV on file
            if status != 200 or not content:
                row["status"] = "download_failed"
            else:
                row["type"] = mime.split(";")[0]
                row["size_kb"] = round(len(content) / 1024)
                row["text"], row["status"] = _file_text(content, mime, i["name"])
        out.append(row)
    return {"numeric_id": num, "comeet_url": f"https://app.comeet.co/app/can/{num}", "files": out}


# ─── A position's job description from the recruiter app (works for closed and unpublished ones) ──
def _md(h: Any) -> str:
    """Comeet editor HTML as light markdown: **bold** kept, bullets as "- ", one paragraph per line."""
    t = re.sub(r"(?i)<\s*(strong|b)(\s[^>]*)?>", "**", str(h or ""))
    t = re.sub(r"(?i)<\s*/\s*(strong|b)\s*>", "**", t)
    t = t.replace("****", "")
    return _text(t).replace("** **", " ")


def requisition_text(req_id: int, app: ComeetAppClient | None = None) -> dict[str, Any]:
    r = _get(_app(app), f"/api/v1/requisitions/{int(req_id)}") or {}
    if not isinstance(r, dict) or not r.get("id"):
        raise sa.ScreeningError("no such position in Comeet", status=404)
    return {"req_id": r["id"], "name": r.get("name") or "", "public_name": r.get("public_name") or "",
            "description": _md(r.get("description")), "requirements": _md(r.get("requirements")),
            "last_published": r.get("time_last_published") or ""}


# ─── Self-scheduling invite (the candidate picks a time from the interviewers' free slots) ──
SELF_SCHEDULE_EVENT = 36   # Comeet's "self-scheduling invite" mail event
SELF_SCHEDULE_METHOD = 3   # the step's scheduling method: candidate self-schedules


def scheduling_templates(app: ComeetAppClient | None = None) -> list[dict[str, Any]]:
    """Mail templates that carry Comeet's self-scheduling link."""
    out = []
    for t in _get(_app(app), "/api/v1/msgtemplates?extended=true") or []:
        if not isinstance(t, dict) or not t.get("is_publish", True) or t.get("is_enabled") is False:
            continue
        if t.get("event") == SELF_SCHEDULE_EVENT or t.get("has_auto_scheduling_link"):
            out.append({"id": int(t["id"]), "name": t.get("name") or "", "subject": t.get("subject") or "",
                        "default": t.get("event") == SELF_SCHEDULE_EVENT})
    return sorted(out, key=lambda t: (not t["default"], t["name"].lower()))


def _pick_template(templates: list[dict[str, Any]], want: str) -> dict[str, Any] | None:
    want = (want or "").strip().lower()
    if not want:
        return next((t for t in templates if t["default"]), templates[0] if templates else None)
    return (next((t for t in templates if str(t["id"]) == want), None)
            or next((t for t in templates if t["name"].lower() == want), None)
            or next((t for t in templates if want in t["name"].lower() or want in t["subject"].lower()), None))


def _interview_step(steps: list[dict[str, Any]], step_name: str) -> dict[str, Any]:
    want = (step_name or "").strip().lower()
    open_iv = [s for s in steps if not s.get("is_completed") and s.get("step_type") == 2]
    if want:
        step = (next((s for s in steps if str(s.get("name") or "").strip().lower() == want), None)
                or next((s for s in steps if want in str(s.get("name") or "").lower()), None))
        if step is None:
            raise sa.ScreeningError(f"no step \"{step_name}\" (steps: {', '.join(str(s.get('name')) for s in steps)})", status=400)
        if step.get("step_type") != 2:
            raise sa.ScreeningError(f"\"{step.get('name')}\" isn't an interview step", status=400)
        if step.get("is_completed"):
            raise sa.ScreeningError(f"\"{step.get('name')}\" is already done", status=400)
        return step
    if not open_iv:
        raise sa.ScreeningError("this candidate has no interview step ahead")
    return open_iv[0]


def settings_scheduler_email() -> str:
    from .config import settings
    return settings.comeet_scheduler_email or ""


def scheduling_invite(num: int, recruiter_email: str, step_name: str = "", template: str = "", send: bool = False,
                      send_at: str = "", tz: str = "", app: ComeetAppClient | None = None,
                      video_link: str = "") -> dict[str, Any]:
    """Preview (send=False) or send Comeet's self-scheduling invite for one interview step. The
    candidate gets an email with a link to pick a time from the step's interviewers' free slots;
    Comeet books it and sends the interview invite. Sending is an email to the candidate. With
    send_at (local time in tz, default the recruiter's zone, or ISO with an offset) Comeet holds the
    email and sends it then, the same as "Schedule send" in Comeet."""
    app = _app(app)
    when = None
    if (send_at or "").strip():
        when = _future_time(send_at, tz, recruiter_email, app, "send")
        if when - datetime.now(timezone.utc) > timedelta(days=30):
            raise sa.ScreeningError("a scheduled send can be at most 30 days ahead", status=400)
    c = _require(num, "candidate", app)
    steps = [s for s in (_get(app, f"/api/v1/candidates/{num}/steps") or []) if isinstance(s, dict) and s.get("id")]
    step = _interview_step(steps, step_name)
    templates = scheduling_templates(app)
    tpl = _pick_template(templates, template)
    if tpl is None and (template or "").strip().isdigit():
        # A recruiter's personal template isn't in the bot's list; fetch it by id.
        try:
            t = _get(app, f"/api/v1/msgtemplates/{int(template)}?with_position_counts=false") or {}
        except sa.ComeetAppError:
            t = {}
        if isinstance(t, dict) and t.get("id") and (t.get("event") == SELF_SCHEDULE_EVENT or t.get("has_auto_scheduling_link")):
            tpl = {"id": int(t["id"]), "name": t.get("name") or "", "subject": t.get("subject") or "",
                   "default": t.get("event") == SELF_SCHEDULE_EVENT}
    if tpl is None:
        raise sa.ScreeningError(f"no self-scheduling template \"{template}\" (a personal template is visible only to its owner, so RiverTalent can't use it: make it shared in Comeet first); shared templates: "
                                + ", ".join(f"{t['name']} ({t['id']})" for t in templates), status=400)
    email = str(c.get("email") or "").strip()
    warnings = []
    req_id = (c.get("requisition") or {}).get("id")
    req = _get(app, f"/api/v1/requisitions/{int(req_id)}") if req_id else {}
    position_open = not isinstance(req, dict) or req.get("status") in (None, 1)
    if not position_open:
        warnings.append("the position isn't open in Comeet, so the candidate's link would open as expired: reopen it first")
    if not email:
        warnings.append("the candidate has no email in Comeet: add one first (comeet_set_email), the invite goes by email")
    if step.get("time_scheduled"):
        warnings.append(f"this step is already scheduled for {_local(step.get('time_scheduled'))} (Israel time)")
    if step.get("candidate_scheduling_status"):
        warnings.append("a self-scheduling invite was already sent on this step: a second invite's link opens as expired (Comeet sends it without the step), so point the candidate to the first email instead of sending again")
    assignees = [_who(a) for a in (step.get("assigned_to") or []) if isinstance(a, dict)]
    if not assignees:
        warnings.append("nobody is assigned to this step, so the candidate would see no free times")
    to_pass, cant_move = _steps_to_pass(steps, step)
    if cant_move:
        warnings.append(cant_move)
    room = (step.get("virtual_room") or {}).get("url") if isinstance(step.get("virtual_room"), dict) else None
    link = (video_link or "").strip()
    if link:
        # Comeet's own "Invite candidate to select a time" sends the link the same way (decoded 2026-12-15):
        # virtual_room {tool 2, url} + online_room 2 on the step PUT. It isn't shown on the step until the
        # candidate books, then the booking carries it.
        if not re.fullmatch(r"https://[^\s<>\"']{4,500}", link):
            raise sa.ScreeningError("video_link must be a full https:// link (e.g. https://riverside.fm/studio/<room>)", status=400)
        room = link
    elif step.get("method") == 3 and not room:
        warnings.append("video interview with no meeting link: pass video_link (the interviewer's studio link) so the "
                        "booking the candidate makes carries it")
    out: dict[str, Any] = {
        "numeric_id": num, "candidate": c.get("full_name") or "", "email": email,
        "position": (c.get("requisition") or {}).get("name"), "step": step.get("name"),
        "interviewers": assignees, "duration_minutes": step.get("duration_minutes"), "video_room": room,
        "video_step": step.get("method") == 3,
        "interviewer_emails": [str(a.get("email") or "").lower() for a in (step.get("assigned_to") or []) if isinstance(a, dict) and a.get("email")],
        "template": tpl, "other_templates": [t for t in templates if t["id"] != tpl["id"]], "warnings": warnings,
        "moves_candidate": {"passes": [x.get("name") for x in to_pass], "to": step.get("name")} if to_pass else None,
        "comeet_url": f"https://app.comeet.co/app/can/{num}"}
    if when is not None:
        out["send_at"] = when.strftime("%a %d %b %Y, %H:%M") + f" ({when.tzinfo})"
    if not send:
        t = _get(app, f"/api/v1/msgtemplates/{tpl['id']}?with_position_counts=false") or {}
        var = lambda h: re.sub(r'<input[^>]*value="([^"]*)"[^>]*>', r"[\1]", str(h or ""))  # noqa: E731
        body = re.sub(r'<img[^>]*>', "[image]\n", var(t.get("body")))
        body = re.sub(r'<span[^>]*class="scheduling_link"[^>]*>(.*?)</span>', r"[link: \1]", body, flags=re.S)
        out["preview"] = {"subject": _text(var(t.get("subject"))) or tpl["subject"], "text": _text(body)[:3000],
                          "note": "Comeet fills in the [bracketed] fields and the link when it sends"}
        out["sent"] = False
        return out
    if not email:
        raise sa.ScreeningError("the candidate has no email in Comeet, so the invite can't be sent", status=400)
    if not position_open:
        raise sa.ScreeningError("the position isn't open in Comeet, so the link would open as expired: reopen it, then send", status=400)
    if not assignees:
        raise sa.ScreeningError("nobody is assigned to this step, so there are no times to offer", status=400)
    if step.get("method") == 3 and not room:
        raise sa.ScreeningError("this is a video interview and no studio link was given, so the invite wasn't sent: "
                                "pass video_link (the interviewer's riverside.fm studio) so the booking carries it", status=400)
    who = comeet_user(recruiter_email, app)
    # Invites go out from the candidate-facing account (tlv-interviews, "Riverside Talent Team"): Comeet
    # puts the sending account's own name on the email, and the internal bot keeps its own name.
    sender = sa.scheduler_client() if app is sa.app_client() else app
    if sender is None:
        raise sa.ScreeningError("the candidate-facing Comeet account isn't set up, so invites can't be sent", status=503)
    users = {int(u["id"]): u for u in (_get(app, "/api/v1/users") or []) if isinstance(u, dict) and u.get("id")}
    me_email = str(getattr(sender, "email", "") or settings_scheduler_email()).strip().lower()
    bot = next((u for u in users.values() if str(u.get("email") or "").strip().lower() == me_email), {})
    full = lambda u: (u.get("full_name") or f"{u.get('first_name') or ''} {u.get('last_name') or ''}").strip()  # noqa: E731
    if not bot or re.search(r"(?i)\b(bot|admin)\b", full(bot)):
        raise sa.ScreeningError(f"the account invites are sent from is still named \"{full(bot) or me_email}\" in Comeet, "
                                "and candidates would see that name: rename it (e.g. Riverside Talent Team) first", status=409)
    if to_pass:   # move the candidate to the interview step first (as the internal bot, like comeet_pass_step)
        out["passed"] = _pass_steps(num, to_pass, app)
    app = sender
    sid = int(step["id"])
    if link:
        # Link first (Yoni 2026-12-16: the invite went out and the link came after it): a plain step PUT with
        # the custom room and no mail event, re-read, then the invite PUT, which carries the room as well.
        app._request("PUT", f"/api/v1/candidates/{num}/steps/{sid}?parent_id={num}",
                     json_body={**step, "method": SELF_SCHEDULE_METHOD, "virtual_room": {"tool": 2, "url": link}, "online_room": 2})
        fresh = next((x for x in (_get(app, f"/api/v1/candidates/{num}/steps") or [])
                      if isinstance(x, dict) and int(x.get("id") or 0) == sid), None)
        if isinstance(fresh, dict):
            step = fresh
    step_body = {**step, "send_mail_by_event": SELF_SCHEDULE_EVENT, "method": SELF_SCHEDULE_METHOD}
    if link:
        step_body.update({"virtual_room": {"tool": 2, "url": link}, "online_room": 2})   # "Use custom link"
    app._request("PUT", f"/api/v1/candidates/{num}/steps/{sid}?parent_id={num}", json_body=step_body)
    try:
        ctx = int(json.loads(getattr(app, "last_headers", {}).get("mail-action") or "{}").get("context"))
    except (ValueError, TypeError):
        raise sa.ScreeningError("Comeet didn't open the self-scheduling email for this step", status=502)
    if tpl["default"]:
        drafts = _get(app, f"/api/v1/sendmessages/{ctx}?fake_send=true")
    else:
        drafts = _get(app, f"/api/v1/candidates/{num}/sendmessages?context_id={ctx}&fake_send=true&for_role=1"
                           f"&template_id={tpl['id']}")
    draft = (drafts[0] if isinstance(drafts, list) and drafts else drafts) or {}
    if not isinstance(draft, dict) or "scheduling_link" not in str(draft.get("body") or ""):
        raise sa.ScreeningError("the email Comeet prepared has no scheduling link, so it wasn't sent", status=502)
    if not any(str(t.get("email") or "").lower() == email.lower() for t in draft.get("to") or [] if isinstance(t, dict)):
        raise sa.ScreeningError("Comeet addressed the email to someone other than the candidate, so it wasn't sent", status=502)
    # Comeet fills [Sender Full Name] / [Sender Email] from the sending account: put the recruiter there.
    rec = users.get(who["id"]) or {}
    pairs = [(full(bot), full(rec)), (str(bot.get("email") or ""), str(rec.get("email") or recruiter_email))]
    for field in ("subject", "body"):
        txt = str(draft.get(field) or "")
        for old_v, new_v in pairs:
            if old_v:
                txt = re.sub(r"(?<![\w@.])" + re.escape(old_v) + r"(?![\w@])", new_v, txt)
        draft[field] = txt
    if str(bot.get("email") or "x@x").lower() in (str(draft.get("subject")) + str(draft.get("body"))).lower():
        raise sa.ScreeningError("the email Comeet prepared still carries the sending account's address, so it wasn't sent", status=502)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    msg = {**draft, "send": True, "id": None, "context_id": None, "type_id": f"undefined_{ctx}", "files": [],
           "date": {"start_date": now, "end_date": now}, "participant_users": [], "removed_participant_users": [],
           "from": who["name"], "user_id": who["id"], "reply_to": recruiter_email.strip().lower()}
    if when is not None:
        # Comeet's "Schedule send": same PUT plus the local send time; it holds the email until then.
        msg["time_to_send_message"] = when.isoformat(timespec="seconds")
        msg["copy_time"] = when.strftime("%I:%M %p").lstrip("0").lower()
    res = sa._body(app._request("PUT", f"/api/v1/sendmessages/{ctx}?fake_send=true", json_body=[msg]))
    first = (res[0] if isinstance(res, list) and res else res) or {}
    owner = first.get("owner") if isinstance(first, dict) else None
    out.update({"sent": True, "sent_as": _who(owner) if owner else None, "discussion_id": first.get("id") if isinstance(first, dict) else None})
    m0 = next((m for m in (first.get("messages") or []) if isinstance(m, dict)), {}) if isinstance(first, dict) else {}
    if when is not None:
        out["scheduled"] = not m0.get("time_sent")
        if m0.get("delay_hours") is not None:
            out["sends_in_hours"] = round(float(m0["delay_hours"]), 1)
    return out


# ─── Book, reschedule or cancel an interview at a set time (Yoni 2026-12-15) ─
# Decoded live in Comeet on test candidate 65403124 (position 485880), see memory comeet-interview-scheduling:
#   add interviewer  POST /api/v1/candidates/{num}/steps/{step}/assignees?parent_id={num} {"user_id": id}
#                    (each panelist gets their own candidate step, linked by cluster_number)
#   book             PUT  /api/v1/candidates/{num}/steps/{step}?parent_id={num} full step + time_scheduled (UTC),
#                    duration_minutes, user_action 0 -> mail-action context -> draft event 5 + ics type 1
#   reschedule       same PUT, new time_scheduled, user_action 1 -> draft event 12 ("Updated: ...") + ics type 2
#   cancel           same PUT, time_scheduled null, user_action 1 -> draft event 11 + ics type 3
# Interviewers' calendar invites come from Comeet's own scheduler (scheduler@careers.riverside.com) on the PUT.
# The candidate's email (with the calendar invite) is the draft, sent like the self-scheduling invite.
SCHEDULE_ACTIONS = ("book", "reschedule", "cancel", "link")
MEETING_METHODS = {"in person": 1, "in-person": 1, "onsite": 1, "phone": 2, "video": 3}
METHOD_NAMES = {1: "in person", 2: "phone", 3: "video"}


def _send_step_draft(app: ComeetAppClient, num: int, recruiter_email: str, cand_email: str,
                     users: dict[int, Any], bot: dict[str, Any], who: dict[str, Any]) -> dict[str, Any]:
    """Send the email Comeet prepared after a step PUT (its context is in the last mail-action header),
    with the recruiter's name and email in place of the sending account's."""
    try:
        ctx = int(json.loads(getattr(app, "last_headers", {}).get("mail-action") or "{}").get("context"))
    except (ValueError, TypeError):
        return {"candidate_emailed": False, "why": "Comeet didn't prepare an email for this change"}
    drafts = _get(app, f"/api/v1/sendmessages/{ctx}?fake_send=true")
    draft = (drafts[0] if isinstance(drafts, list) and drafts else drafts) or {}
    if not isinstance(draft, dict) or not draft.get("subject"):
        return {"candidate_emailed": False, "why": "Comeet's prepared email was empty"}
    if not any(str(t.get("email") or "").lower() == cand_email.lower() for t in draft.get("to") or [] if isinstance(t, dict)):
        raise sa.ScreeningError("Comeet addressed the email to someone other than the candidate, so it wasn't sent", status=502)
    full = lambda u: (u.get("full_name") or f"{u.get('first_name') or ''} {u.get('last_name') or ''}").strip()  # noqa: E731
    rec = users.get(who["id"]) or {}
    for field in ("subject", "body"):
        txt = str(draft.get(field) or "")
        for old_v, new_v in ((full(bot), full(rec)), (str(bot.get("email") or ""), str(rec.get("email") or recruiter_email))):
            if old_v:
                txt = re.sub(r"(?<![\w@.])" + re.escape(old_v) + r"(?![\w@])", new_v, txt)
        draft[field] = txt
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    msg = {**draft, "send": True, "id": None, "context_id": None, "type_id": f"undefined_{ctx}", "files": [],
           "date": {"start_date": now, "end_date": now}, "participant_users": [], "removed_participant_users": [],
           "from": who["name"], "user_id": who["id"], "reply_to": recruiter_email.strip().lower()}
    res = sa._body(app._request("PUT", f"/api/v1/sendmessages/{ctx}?fake_send=true", json_body=[msg]))
    first = (res[0] if isinstance(res, list) and res else res) or {}
    return {"candidate_emailed": True, "email_subject": draft.get("subject"), "email_event": draft.get("event"),
            "discussion_id": first.get("id") if isinstance(first, dict) else None}


def schedule_interview(num: int, recruiter_email: str, action: str, step_name: str = "", start: str = "",
                       duration: int | None = None, tz: str = "", add_interviewers: list[str] | None = None,
                       email_candidate: bool = True, ignore_busy: bool = False, send: bool = False,
                       video_link: str = "", app: ComeetAppClient | None = None) -> dict[str, Any]:
    """Book an interview step at a set time, move it, or cancel it, the way Comeet's "Select a time"
    does: the interviewers get calendar invites from Comeet's scheduler and the candidate gets Comeet's
    email with a calendar invite (unless email_candidate is False). send=False previews only: it
    checks the step, the interviewers' calendars at that time and the candidate's other interviews."""
    app = _app(app)
    action = (action or "").strip().lower()
    if action not in SCHEDULE_ACTIONS:
        raise sa.ScreeningError("action is book, reschedule, cancel or link", status=400)
    c = _require(num, "candidate", app)
    view_tz = (tz or "").strip() or user_timezone(recruiter_email, app)
    steps = [s for s in (_get(app, f"/api/v1/candidates/{num}/steps") or []) if isinstance(s, dict) and s.get("id")]
    if action == "book":
        step = _interview_step(steps, step_name)
    else:
        want = (step_name or "").strip().lower()
        booked = [s for s in steps if s.get("time_scheduled") and not s.get("is_completed")]
        step = (next((s for s in booked if str(s.get("name") or "").strip().lower() == want), None)
                or next((s for s in booked if want and want in str(s.get("name") or "").lower()), None)
                or (booked[0] if not want and len(booked) == 1 else None))
        if step is None:
            raise sa.ScreeningError("no booked interview to " + action + (f" called \"{step_name}\"" if want else "")
                                    + (": booked are " + ", ".join(f"{s.get('name')} ({_local(s.get('time_scheduled'), view_tz)})" for s in booked)
                                       if booked else ": nothing is booked for this candidate"), status=400)
    warnings: list[str] = []
    when = None
    minutes = int(duration or step.get("duration_minutes") or 60)
    if action == "link":
        if not (video_link or "").strip():
            raise sa.ScreeningError("pass video_link, the meeting link to add to the booked interview", status=400)
        when = datetime.fromisoformat(str(step["time_scheduled"]).replace("Z", "+00:00"))
    elif action != "cancel":
        if not (start or "").strip():
            raise sa.ScreeningError("pass start, the interview time in the recruiter's local time (e.g. 2026-12-17T11:00)", status=400)
        when = _future_time(start, view_tz, recruiter_email, app, "interview")
        if not 5 <= minutes <= 480:
            raise sa.ScreeningError("duration is minutes, between 5 and 480", status=400)
        if action == "book" and step.get("time_scheduled"):
            raise sa.ScreeningError(f"\"{step.get('name')}\" is already booked for {_local(step.get('time_scheduled'), view_tz)}: "
                                    "use reschedule to move it", status=409)
    email = str(c.get("email") or "").strip()
    if email_candidate and not email:
        warnings.append("the candidate has no email in Comeet, so only the interviewers get an invite")
    req_id = (c.get("requisition") or {}).get("id")
    req = _get(app, f"/api/v1/requisitions/{int(req_id)}") if req_id else {}
    if isinstance(req, dict) and req.get("status") not in (None, 1):
        warnings.append("the position isn't open in Comeet")
    users = {int(u["id"]): u for u in (_get(app, "/api/v1/users") or []) if isinstance(u, dict) and u.get("id")}
    by_email = {str(u.get("email") or "").strip().lower(): u for u in users.values()}
    current = [a for a in (step.get("assigned_to") or []) if isinstance(a, dict)]
    to_add = []
    for e in add_interviewers or []:
        e2 = (e or "").strip().lower().replace("@riverside.com", "@riverside.fm")
        u = by_email.get(e2)
        if not u:
            raise sa.ScreeningError(f"{e} isn't a Comeet user", status=400)
        if all(int(a.get("id") or 0) != int(u["id"]) for a in current):
            to_add.append(u)
    names = [_who(a) for a in current] + [_who(u) for u in to_add]
    if action != "cancel" and not names:
        raise sa.ScreeningError("nobody is assigned to this step: pass add_interviewers", status=400)
    link = (video_link or "").strip()
    if link and not re.fullmatch(r"https://[^\s<>\"']{4,500}", link):
        raise sa.ScreeningError("video_link must be a full https:// link (e.g. https://riverside.fm/studio/<room>)", status=400)
    room = step.get("virtual_room") if isinstance(step.get("virtual_room"), dict) else {}
    out_link = link or (room.get("url") if room else None)
    if action != "cancel" and step.get("method") == 3 and not out_link:
        warnings.append("video interview with no meeting link: pass video_link (the interviewer's studio link)")
    out: dict[str, Any] = {"numeric_id": num, "candidate": c.get("full_name") or "", "email": email,
                           "position": (c.get("requisition") or {}).get("name"), "step": step.get("name"),
                           "meeting": METHOD_NAMES.get(step.get("method")), "video_link": out_link,
                           "video_step": step.get("method") == 3,
                           "interviewer_emails": [str(a.get("email") or "").lower() for a in current if a.get("email")]
                                                 + [str(u.get("email") or "").lower() for u in to_add if u.get("email")],
                           "action": action, "interviewers": names, "adding": [_who(u) for u in to_add],
                           "booked_now": _local(step.get("time_scheduled"), view_tz),
                           "times_in": view_tz, "comeet_url": f"https://app.comeet.co/app/can/{num}"}
    if when is not None and action == "link":
        out["new_time"] = when.astimezone(_zone(view_tz)).strftime("%a %d %b %Y %H:%M") + f", {minutes} min (unchanged)"
    elif when is not None:
        out["new_time"] = when.astimezone(_zone(view_tz)).strftime("%a %d %b %Y %H:%M") + f", {minutes} min"
        # Is everyone free then? Read the same way as comeet_availability (existing interviewers only).
        days = max(1, min(14, (when.date() - datetime.now(timezone.utc).date()).days + 2))
        busy = []
        if days <= 14 and current and action != "link":   # a link change keeps the slot they already hold
            try:
                av = availability(num, str(step.get("name") or ""), days, minutes, app, recruiter_email)
                day = when.astimezone(_zone(view_tz)).strftime("%a %d %b")
                hm = when.astimezone(_zone(view_tz)).strftime("%H:%M")
                for p in av.get("interviewers") or []:
                    if p.get("calendar_problem"):
                        warnings.append(f"couldn't read {p['name']}'s calendar")
                    elif hm not in (p.get("slots") or {}).get(day, []):
                        busy.append(p["name"])
            except sa.ScreeningError as exc:
                warnings.append(f"couldn't check calendars: {exc}")
        if busy:
            warnings.append("not free then (busy, outside working hours or too soon): " + ", ".join(busy))
        out["busy"] = busy
    person = (c.get("person") or {}).get("id") if isinstance(c.get("person"), dict) else c.get("person")
    if person:
        try:
            other = [x for x in (_get(app, f"/api/v1/persons/{int(person)}/interviews/scheduled") or []) if isinstance(x, dict)]
            mine = {int(s["id"]) for s in steps}
            others = [x for x in other if int(x.get("id") or x.get("step_id") or 0) not in mine]
            if others:
                out["candidate_other_interviews"] = [str(x.get("name") or x.get("step_name") or "interview") + " "
                                                     + str(_local(x.get("time_scheduled"), view_tz) or "") for x in others][:5]
        except (sa.ComeetAppError, ValueError, TypeError):
            pass
    to_pass = []
    if action == "book":
        to_pass, cant_move = _steps_to_pass(steps, step)
        if cant_move:
            warnings.append(cant_move)
        if to_pass:
            out["moves_candidate"] = {"passes": [x.get("name") for x in to_pass], "to": step.get("name")}
    out["warnings"] = warnings
    out["email_candidate"] = bool(email_candidate and email)
    if not send:
        out["sent"] = False
        return out
    if out.get("busy") and not ignore_busy:
        raise sa.ScreeningError("not everyone is free then (" + ", ".join(out["busy"]) + "): pick another time, "
                                "or pass ignore_busy if the recruiter confirmed it", status=409)
    who = comeet_user(recruiter_email, app)
    sender = sa.scheduler_client() if app is sa.app_client() else app
    if sender is None:
        raise sa.ScreeningError("the candidate-facing Comeet account isn't set up", status=503)
    me_email = str(getattr(sender, "email", "") or settings_scheduler_email()).strip().lower()
    bot = by_email.get(me_email) or {}
    if out["email_candidate"] and (not bot or re.search(r"(?i)\b(bot|admin)\b", _who(bot))):
        raise sa.ScreeningError("the account candidate emails are sent from has a bot name in Comeet", status=409)
    if to_pass:   # move the candidate to the interview step first (as the internal bot, like comeet_pass_step)
        out["passed"] = _pass_steps(num, to_pass, app)
    sid = int(step["id"])
    for u in to_add:
        sender._request("POST", f"/api/v1/candidates/{num}/steps/{sid}/assignees?parent_id={num}",
                        json_body={"user_id": int(u["id"])})
    if to_add:   # re-read: the step now lists every interviewer
        step = next((s for s in (_get(sender, f"/api/v1/candidates/{num}/steps") or [])
                     if isinstance(s, dict) and int(s.get("id") or 0) == sid), step)
    if link:
        step = {**step, "virtual_room": {"tool": 2, "url": link}}   # Comeet's "Use custom link"
    body = {**step, "duration_minutes": minutes, "user_action": 0 if action == "book" else 1,
            "time_scheduled": when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z") if when else None}
    sender.last_headers = {}
    sender._request("PUT", f"/api/v1/candidates/{num}/steps/{sid}?parent_id={num}", json_body=body)
    out["sent"] = True
    out.update({"candidate_emailed": False} if not out["email_candidate"]
               else _send_step_draft(sender, num, recruiter_email, email, users, bot, who))
    return out


# ─── Position workflow: steps, interviewers, meeting (Yoni 2026-12-15) ──────
# Decoded live in Comeet on test position 485880 (memory comeet-position-workflow-edit):
#   templates   GET    /api/v1/requisitions/steptemplates  (company step templates: id, name, step_type, method, duration)
#   add step    POST   /api/v1/requisitions/{req}/steps {"index", "is_editable": true, "is_being_created": true,
#                      "group_number": <between neighbours, e.g. 3.5>, "step_template_id"}  -> assigned to the session user
#   edit step   PUT    /api/v1/requisitions/{req}/steps/{id}  FULL step object (name/template, method, duration, group_number)
#   remove step DELETE /api/v1/requisitions/{req}/steps/{id}  -> 202
#   interviewer POST   /api/v1/requisitions/{req}/steps/{id}/participants {"user_id"}; DELETE .../participants/{user_id}
#   method: 1 in person, 2 phone, 3 video
WORKFLOW_ACTIONS = ("list", "add_step", "remove_step", "move_step", "set_interviewers", "set_meeting")


def req_numeric(position: str) -> int:
    m = re.search(r"/req/(\d+)", position or "") or re.fullmatch(r"\s*(\d{4,})\s*", position or "")
    if not m:
        raise sa.ScreeningError("pass the position's Comeet link (…/app/req/<number>) or its number", status=400)
    return int(m.group(1))


def _req_steps(app: ComeetAppClient, req: int) -> list[dict[str, Any]]:
    steps = [s for s in (_get(app, f"/api/v1/requisitions/{req}/steps?parent_id={req}") or []) if isinstance(s, dict) and s.get("id")]
    return sorted(steps, key=lambda s: float(s.get("group_number") or 0))


def _step_line(s: dict[str, Any]) -> dict[str, Any]:
    out = {"name": s.get("name") or "", "type": STEP_TYPE_NAMES.get(s.get("step_type"), "other"),
           "interviewers": [_who(a) for a in (s.get("assigned_to") or []) if isinstance(a, dict)]}
    if s.get("step_type") == 2:
        out.update({"meeting": METHOD_NAMES.get(s.get("method"), str(s.get("method"))), "duration_minutes": s.get("duration_minutes"),
                    "meeting_link": {0: "none", 1: "zoom", 2: "custom link per booking"}.get(s.get("online_room"), str(s.get("online_room")))})
    return out


def _find_step(steps: list[dict[str, Any]], name: str) -> dict[str, Any]:
    want = (name or "").strip().lower()
    hit = (next((s for s in steps if str(s.get("name") or "").strip().lower() == want), None)
           or (next((s for s in steps if want in str(s.get("name") or "").lower()), None) if want else None))
    if hit is None:
        raise sa.ScreeningError(f"no step \"{name}\" (steps: {', '.join(str(s.get('name')) for s in steps)})", status=400)
    return hit


def step_templates(app: ComeetAppClient | None = None) -> list[dict[str, Any]]:
    t = _get(_app(app), "/api/v1/requisitions/steptemplates") or []
    t = t if isinstance(t, list) else (t.get("results") or [])
    return [{"id": int(x["id"]), "name": x.get("name") or "", "type": STEP_TYPE_NAMES.get(x.get("step_type"), "other"),
             "meeting": METHOD_NAMES.get(x.get("method")) if x.get("step_type") == 2 else None,
             "duration_minutes": x.get("duration_minutes")}
            for x in t if isinstance(x, dict) and x.get("id") and not x.get("is_archived")]


def position_workflow(position: str, recruiter_email: str, action: str = "list", step: str = "", template: str = "",
                      after: str = "", add_interviewers: list[str] | None = None,
                      remove_interviewers: list[str] | None = None, meeting: str = "", duration: int | None = None,
                      send: bool = False, link: str = "", app: ComeetAppClient | None = None) -> dict[str, Any]:
    """A position's hiring workflow: list it, or preview / make one change. Changes apply to the
    position's workflow (Comeet's Workflow tab), never to one candidate's own steps."""
    app = _app(app)
    action = (action or "list").strip().lower()
    if action not in WORKFLOW_ACTIONS:
        raise sa.ScreeningError("action is list, add_step, remove_step, move_step, set_interviewers or set_meeting", status=400)
    req = req_numeric(position)
    r = _get(app, f"/api/v1/requisitions/{req}") or {}
    if not isinstance(r, dict) or not r.get("id"):
        raise sa.ScreeningError("no such position in Comeet", status=404)
    steps = _req_steps(app, req)
    out: dict[str, Any] = {"position": r.get("name") or "", "req_id": req, "open": r.get("status") in (None, 1),
                           "comeet_url": f"https://app.comeet.co/app/req/{req}", "action": action,
                           "steps": [_step_line(s) for s in steps]}
    if action == "list":
        return out
    warnings: list[str] = []
    users = {str(u.get("email") or "").strip().lower(): u for u in (_get(app, "/api/v1/users") or []) if isinstance(u, dict) and u.get("email")}

    def user(e: str) -> dict[str, Any]:
        u = users.get((e or "").strip().lower().replace("@riverside.com", "@riverside.fm"))
        if not u:
            raise sa.ScreeningError(f"{e} isn't a Comeet user", status=400)
        return u
    plan: list[tuple[str, str, Any]] = []      # (method, path, body)
    change = ""
    if action == "add_step":
        tpls = step_templates(app)
        want = (template or step or "").strip().lower()
        if not want:
            raise sa.ScreeningError("pass template, the step to add (e.g. Interview / Technical, Assignment, Phone screen / Manager)", status=400)
        tpl = (next((t for t in tpls if t["name"].lower() == want), None)
               or next((t for t in tpls if want in t["name"].lower()), None))
        if tpl is None:
            raise sa.ScreeningError(f"no step template \"{template or step}\"; templates: " + ", ".join(t["name"] for t in tpls), status=400)
        if any(str(s.get("name") or "").lower() == tpl["name"].lower() for s in steps):
            raise sa.ScreeningError(f"the position already has \"{tpl['name']}\": Comeet allows each template once (pick another, e.g. Interview / Technical II)", status=409)
        if after.strip():
            prev = _find_step(steps, after)
            i = steps.index(prev)
            lo = float(prev.get("group_number") or 0)
            hi = float(steps[i + 1].get("group_number") or lo + 1) if i + 1 < len(steps) else lo + 1
            index = i + 1
        else:      # before an Offer step if there is one, else at the end
            off = next((k for k, s in enumerate(steps) if s.get("step_type") == 8), len(steps))
            lo = float(steps[off - 1].get("group_number") or 0) if off > 0 else 0.0
            hi = float(steps[off].get("group_number")) if off < len(steps) else lo + 1
            index = off
        gn = round((lo + hi) / 2, 4)
        # Comeet assigns a new step to whoever creates it (the bot): give it the named interviewers,
        # else the recruiter who asked, then take the bot off.
        who_add = [user(e) for e in (add_interviewers or [])] or [user(recruiter_email)]
        out["adding"] = {**tpl, "interviewers": [_who(u) for u in who_add]}
        change = f"add {tpl['name']} as step {index + 1}, interviewers {', '.join(_who(u) for u in who_add)}"
        plan.append(("POST", f"/api/v1/requisitions/{req}/steps",
                     {"index": index, "is_editable": True, "is_being_created": True, "group_number": gn, "step_template_id": tpl["id"]}))
        plan.append(("ASSIGN_NEW", "", [int(u["id"]) for u in who_add]))
    else:
        s = _find_step(steps, step)
        sid = int(s["id"])
        out["step"] = s.get("name")
        if action == "remove_step":
            if s.get("step_type") == 8:
                warnings.append("this is the Offer step")
            change = f"remove {s.get('name')}"
            plan.append(("DELETE", f"/api/v1/requisitions/{req}/steps/{sid}", None))
        elif action == "move_step":
            rest = [x for x in steps if int(x["id"]) != sid]
            if (after or "").strip().lower() in ("", "start", "first", "beginning"):
                gn = float(rest[0].get("group_number") or 1) - 1 if rest else 1.0
                change = f"move {s.get('name')} to the start"
            else:
                prev = _find_step(rest, after)
                i = rest.index(prev)
                lo = float(prev.get("group_number") or 0)
                hi = float(rest[i + 1].get("group_number") or lo + 1) if i + 1 < len(rest) else lo + 1
                gn = round((lo + hi) / 2, 4)
                change = f"move {s.get('name')} after {prev.get('name')}"
            plan.append(("PUT", f"/api/v1/requisitions/{req}/steps/{sid}", {**s, "group_number": gn}))
        elif action == "set_interviewers":
            have = {int(a.get("id") or 0) for a in (s.get("assigned_to") or []) if isinstance(a, dict)}
            adds = [user(e) for e in add_interviewers or []]
            rems = [user(e) for e in remove_interviewers or []]
            adds = [u for u in adds if int(u["id"]) not in have]
            rems = [u for u in rems if int(u["id"]) in have]
            if not adds and not rems:
                raise sa.ScreeningError("nothing to change: pass add_interviewers or remove_interviewers (work emails)", status=400)
            if rems and len(have) - len(rems) + len(adds) < 1:
                raise sa.ScreeningError("that would leave the step with no interviewer: add someone in the same change", status=400)
            for u in adds:
                plan.append(("POST", f"/api/v1/requisitions/{req}/steps/{sid}/participants", {"user_id": int(u["id"])}))
            for u in rems:
                plan.append(("DELETE", f"/api/v1/requisitions/{req}/steps/{sid}/participants/{int(u['id'])}", None))
            change = "; ".join(([f"add {', '.join(_who(u) for u in adds)}"] if adds else [])
                               + ([f"remove {', '.join(_who(u) for u in rems)}"] if rems else [])) + f" on {s.get('name')}"
            warnings.append("only candidates who reach this step from now on get the new interviewers; anyone already in "
                            "the process keeps their own (change those in the candidate's workflow)")
        elif action == "set_meeting":
            if s.get("step_type") != 2:
                raise sa.ScreeningError(f"\"{s.get('name')}\" isn't an interview step", status=400)
            body = dict(s)
            parts = []
            if (meeting or "").strip():
                m = MEETING_METHODS.get(meeting.strip().lower())
                if not m:
                    raise sa.ScreeningError("meeting is video, phone or in person", status=400)
                body["method"] = m
                parts.append(METHOD_NAMES[m])
            if duration:
                if not 5 <= int(duration) <= 480:
                    raise sa.ScreeningError("duration is minutes, between 5 and 480", status=400)
                body["duration_minutes"] = int(duration)
                parts.append(f"{int(duration)} min")
            if (link or "").strip():
                lk = link.strip().lower()
                if lk not in ("custom", "none"):
                    raise sa.ScreeningError("link is custom (each booking carries its own link, e.g. the interviewer's studio) or none", status=400)
                body["online_room"] = 2 if lk == "custom" else 0
                parts.append("meeting link: " + ("custom link per booking" if lk == "custom" else "none"))
            if not parts:
                raise sa.ScreeningError("pass meeting (video, phone, in person), duration and/or link", status=400)
            change = f"{s.get('name')}: " + ", ".join(parts)
            plan.append(("PUT", f"/api/v1/requisitions/{req}/steps/{sid}", body))
    out.update({"change": change, "warnings": warnings})
    if action in ("add_step", "remove_step", "move_step"):
        out["warnings"].append("this changes the workflow for candidates already in the process too (seen 2026-12-15: an added "
                               "step appeared on an existing candidate), not only new ones")
    if not send:
        out["sent"] = False
        return out
    new_id = None
    for method, path, body in plan:
        if method == "ASSIGN_NEW":
            if not new_id:
                warnings.append("the step was added, but Comeet didn't return it, so its interviewers weren't set")
                continue
            created = next((x for x in _req_steps(app, req) if int(x["id"]) == new_id), {})
            have = {int(a.get("id") or 0) for a in (created.get("assigned_to") or []) if isinstance(a, dict)}
            for uid in body:
                if uid not in have:
                    app._request("POST", f"/api/v1/requisitions/{req}/steps/{new_id}/participants", json_body={"user_id": uid})
            for uid in have - set(body):
                app._request("DELETE", f"/api/v1/requisitions/{req}/steps/{new_id}/participants/{uid}")
            continue
        res = sa._body(app._request(method, path) if body is None else app._request(method, path, json_body=body))
        if method == "POST" and path.endswith("/steps") and isinstance(res, dict) and res.get("id"):
            new_id = int(res["id"])
    out["sent"] = True
    out["steps"] = [_step_line(x) for x in _req_steps(app, req)]
    return out


# ─── Rejection email with a chosen template, now or scheduled ────────────────
# Yoni's recordings (2026-12-14, reject2.har / reject3.har, test candidate 65356689, template 254778):
#   render  GET  /api/v1/candidates/{num}/sendmessages?forRole=1&for_role=1&templateId={t}&template_id={t}
#           -> [draft]  (merge fields filled for this candidate; event/template_event come back as the
#              template's own event, 10 for a general template)
#   send    POST /api/v1/sendmessages [draft + send: true, event 19, template_event 19, files: [],
#           missing_email: false, discussion_context without step_id]
#   later   same POST plus time_to_send_message (local ISO with offset), date {start_date, end_date}
#           and copy_time ("9:00 am"); is_delayed / delay_hours stay false / 0 and Comeet works out
#           the delay itself (response messages[-1].delay_hours, time_sent null until it goes).
#           The "in N days" dropdown sends nothing of its own: it fills the same fields.
REJECTION_EVENT = 19


def _strip_html_shell(body: str) -> str:
    """The rendered draft is a full HTML page; the recruiter app sends only what's inside it."""
    body = re.sub(r"(?is)<head\b.*?</head>", "", body or "")
    return re.sub(r"(?is)</?(html|body|meta)\b[^>]*>", "", body)


def rejection_email(num: int, recruiter_email: str, template: str, send: bool = False, send_at: str = "",
                    tz: str = "", app: ComeetAppClient | None = None) -> dict[str, Any]:
    """Preview (send=False) or send a rejection email to an already rejected candidate with a chosen
    Comeet template, now or at send_at (local time in tz, default the recruiter's zone, or ISO with
    an offset). Never rejects anyone and never touches the process: the candidate must already be
    rejected. Sent from the candidate-facing account, with the recruiter as reply-to."""
    app = _app(app)
    when = None
    if (send_at or "").strip():
        when = _future_time(send_at, tz, recruiter_email, app, "send")
        if when - datetime.now(timezone.utc) > timedelta(days=30):
            raise sa.ScreeningError("a scheduled send can be at most 30 days ahead", status=400)
        local_hour = when.hour + when.minute / 60
        if local_hour < 8 or local_hour >= 21:
            raise sa.ScreeningError(f"{when.strftime('%H:%M')} is the middle of the night for the candidate: pick a time "
                                    "between 08:00 and 21:00", status=400)
    c = _require(num, "candidate", app)
    if c.get("status") != sa.REJECTED_STATUS:
        raise sa.ScreeningError("this candidate isn't rejected in Comeet: reject them first, then send the email", status=409)
    email = str(c.get("email") or "").strip()
    tid = str(template or "").strip()
    if not tid.isdigit():
        raise sa.ScreeningError("pass the template's Comeet id (the number in its link)", status=400)
    try:
        t = _get(app, f"/api/v1/msgtemplates/{int(tid)}?with_position_counts=false") or {}
    except sa.ComeetAppError:
        t = {}
    if not isinstance(t, dict) or not (t.get("id") or t.get("name")):
        raise sa.ScreeningError(f"no Comeet template {tid} that RiverTalent can see (a personal template is visible "
                                "only to its owner: make it shared in Comeet first)", status=400)
    tpl = {"id": int(tid), "name": t.get("name") or "", "subject": t.get("subject") or ""}
    out: dict[str, Any] = {
        "numeric_id": num, "candidate": c.get("full_name") or "", "email": email,
        "position": (c.get("requisition") or {}).get("name"), "template": tpl, "warnings": [],
        "comeet_url": f"https://app.comeet.co/app/can/{num}"}
    if not email:
        out["warnings"].append("the candidate has no email in Comeet, so there's nobody to send it to")
    if t.get("has_auto_scheduling_link"):
        out["warnings"].append("this template carries a self-scheduling link, which doesn't belong in a rejection")
    if when is not None:
        out["send_at"] = when.strftime("%a %d %b %Y, %H:%M") + f" ({when.tzinfo})"
    if not send:
        var = lambda h: re.sub(r'<input[^>]*value="([^"]*)"[^>]*>', r"[\1]", str(h or ""))  # noqa: E731
        body = re.sub(r'<img[^>]*>', "[image]\n", var(t.get("body")))
        out["preview"] = {"subject": _text(var(t.get("subject"))) or tpl["subject"], "text": _text(body)[:3000],
                          "note": "Comeet fills in the [bracketed] fields when it sends"}
        out["sent"] = False
        return out
    if not email:
        raise sa.ScreeningError("the candidate has no email in Comeet, so the rejection can't be sent", status=400)
    who = comeet_user(recruiter_email, app)
    sender = sa.scheduler_client() if app is sa.app_client() else app
    if sender is None:
        raise sa.ScreeningError("the candidate-facing Comeet account isn't set up, so emails can't be sent", status=503)
    users = {int(u["id"]): u for u in (_get(app, "/api/v1/users") or []) if isinstance(u, dict) and u.get("id")}
    me_email = str(getattr(sender, "email", "") or settings_scheduler_email()).strip().lower()
    bot = next((u for u in users.values() if str(u.get("email") or "").strip().lower() == me_email), {})
    full = lambda u: (u.get("full_name") or f"{u.get('first_name') or ''} {u.get('last_name') or ''}").strip()  # noqa: E731
    if not bot or re.search(r"(?i)\b(bot|admin)\b", full(bot)):
        raise sa.ScreeningError(f"the account emails are sent from is still named \"{full(bot) or me_email}\" in Comeet, "
                                "and candidates would see that name: rename it first", status=409)
    drafts = _get(sender, f"/api/v1/candidates/{num}/sendmessages?forRole=1&for_role=1"
                          f"&templateId={tpl['id']}&template_id={tpl['id']}")
    drafts = [d for d in (drafts if isinstance(drafts, list) else [drafts]) if isinstance(d, dict)]
    mine = [d for d in drafts if any(isinstance(x, dict) and str(x.get("email") or "").lower() == email.lower()
                                     for x in d.get("to") or [])]
    if len(mine) != 1:
        raise sa.ScreeningError("Comeet didn't prepare exactly one email addressed to the candidate, so nothing was sent", status=502)
    draft = dict(mine[0])
    # [Sender Full Name] / [Sender Email] come out as the sending account: put the recruiter there.
    rec = users.get(who["id"]) or {}
    pairs = [(full(bot), full(rec)), (str(bot.get("email") or ""), str(rec.get("email") or recruiter_email))]
    for field in ("subject", "body"):
        txt = str(draft.get(field) or "")
        for old_v, new_v in pairs:
            if old_v:
                txt = re.sub(r"(?<![\w@.])" + re.escape(old_v) + r"(?![\w@])", new_v, txt)
        draft[field] = txt
    if str(bot.get("email") or "x@x").lower() in (str(draft.get("subject")) + str(draft.get("body"))).lower():
        raise sa.ScreeningError("the email Comeet prepared still carries the sending account's address, so it wasn't sent", status=502)
    ctx = dict(draft.get("discussion_context") or {"type": "candidate", "id": num})
    ctx.pop("step_id", None)
    msg = {**draft, "body": _strip_html_shell(str(draft.get("body") or "")), "send": True, "files": [],
           "missing_email": False, "event": REJECTION_EVENT, "template_event": REJECTION_EVENT,
           "template_id": tpl["id"], "discussion_context": ctx, "from": "Riverside",
           "reply_to": recruiter_email.strip().lower(), "is_delayed": False, "delay_hours": 0,
           "is_delayed_until_business_hours": False}
    if when is not None:
        day_end = when.replace(hour=23, minute=59, second=59, microsecond=0).astimezone(timezone.utc)
        msg["time_to_send_message"] = when.isoformat(timespec="seconds")
        msg["copy_time"] = when.strftime("%I:%M %p").lstrip("0").lower()
        msg["date"] = {"start_date": day_end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                       "end_date": day_end.strftime("%Y-%m-%dT%H:%M:%S.999Z")}
    res = sa._body(sender._request("POST", "/api/v1/sendmessages", json_body=[msg]))
    first = (res[0] if isinstance(res, list) and res else res) or {}
    m0 = next((m for m in reversed(first.get("messages") or []) if isinstance(m, dict)), {}) if isinstance(first, dict) else {}
    out.update({"sent": True, "subject": draft.get("subject") or "",
                "discussion_id": first.get("id") if isinstance(first, dict) else None})
    if when is not None:
        out["scheduled"] = not m0.get("time_sent")
        if m0.get("delay_hours") is not None:
            out["sends_in_hours"] = round(float(m0["delay_hours"]), 1)
    return out
