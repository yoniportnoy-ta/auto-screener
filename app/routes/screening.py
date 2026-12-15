"""/api/screening/*: CV screening for the Riverside Screening Claude plugin.

Only the sourcing gateway calls these. It authenticates each recruiter with their
personal access code and passes their name here; this service trusts it because the
call carries SCREENER_GATEWAY_TOKEN. Comeet writes run as the recruiter-app bot
(see app/screening_actions.py) and every decision comment names the recruiter.
"""
from __future__ import annotations

import hmac
import logging
import threading
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from .. import screening_actions as sa
from ..comeet_client import (
    ComeetClient,
    candidate_active_for_screening,
    candidate_full_name,
    candidate_in_allowed_step,
)
from ..config import settings

log = logging.getLogger(__name__)
router = APIRouter()

QUEUE_TTL_SECONDS = 300


def _require_gateway(x_gateway_token: str | None = Header(default=None, alias="X-Gateway-Token")) -> None:
    expected = (settings.screener_gateway_token or "").strip()
    if not expected:
        raise HTTPException(503, "screening isn't configured on the server (set SCREENER_GATEWAY_TOKEN)")
    if not x_gateway_token or not hmac.compare_digest(x_gateway_token.strip(), expected):
        raise HTTPException(401, "invalid or missing X-Gateway-Token")


# ─── Position candidates (cached briefly: the Comeet listing is slow) ────────
_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_cache_lock = threading.Lock()


def _position_candidates(position_uid: str, *, fresh: bool = False) -> list[dict[str, Any]]:
    with _cache_lock:
        hit = _cache.get(position_uid)
    if hit and not fresh and time.time() - hit[0] < QUEUE_TTL_SECONDS:
        return hit[1]
    with ComeetClient() as client:
        cands = [c for c in client.list_candidates_for_position(position_uid) if isinstance(c, dict) and c.get("uid")]
    with _cache_lock:
        _cache[position_uid] = (time.time(), cands)
    return cands


def _forget(position_uid: str) -> None:
    with _cache_lock:
        _cache.pop(position_uid, None)


def _source_name(c: dict[str, Any]) -> str:
    src = c.get("source")
    if isinstance(src, dict):
        return str(src.get("name") or src.get("type") or "")
    return str(src or "")


def _summary(c: dict[str, Any]) -> dict[str, Any]:
    url = str(c.get("URL") or "")
    resume = c.get("resume") or {}
    return {
        "uid": str(c["uid"]),
        "name": candidate_full_name(c),
        "comeet_url": url,
        "numeric_id": sa.numeric_id_from_url(url),
        "linkedin_url": c.get("linkedin_url") or "",
        "source": _source_name(c),
        "applied": c.get("time_created") or "",
        "has_cv": bool(isinstance(resume, dict) and resume.get("url")),
        "current_step": ", ".join(str(s.get("name") or "") for s in (c.get("current_steps") or [])),
        # Filled custom fields (e.g. a role's application questions: University, GPA) and tags,
        # straight from the Recruiting API listing.
        "custom_fields": {str(k): v for k, v in (c.get("custom_fields") or {}).items()
                          if v not in (None, "", [], {})} if isinstance(c.get("custom_fields"), dict) else {},
        "tags": [str(t.get("name")) for t in (c.get("tags") or []) if isinstance(t, dict) and t.get("name")],
    }


def _in_queue(c: dict[str, Any]) -> bool:
    return candidate_in_allowed_step(c) and candidate_active_for_screening(c)


def _find(position_uid: str, candidate_uid: str) -> dict[str, Any]:
    for fresh in (False, True):
        for c in _position_candidates(position_uid, fresh=fresh):
            if str(c.get("uid")) == candidate_uid:
                return c
    raise HTTPException(404, f"candidate {candidate_uid} isn't on position {position_uid}")


# ─── Routes ──────────────────────────────────────────────────────────────────
@router.get("/queue", dependencies=[Depends(_require_gateway)])
def queue(position_uid: str, limit: int = 50) -> dict[str, Any]:
    """Candidates waiting at CV screen on a position, oldest application first."""
    pos = position_uid.strip()
    if not pos:
        raise HTTPException(400, "position_uid is required")
    waiting = sorted((c for c in _position_candidates(pos) if _in_queue(c)), key=lambda c: str(c.get("time_created") or ""))
    limit = max(1, min(limit, 200))
    return {"position_uid": pos, "waiting": len(waiting), "candidates": [_summary(c) for c in waiting[:limit]]}


CV_SEARCH_MAX = 600  # CVs read per cv_contains search (cached after the first read)


@router.get("/position-candidates", dependencies=[Depends(_require_gateway)])
def position_candidates(position_uid: str, status: str = "", field: str = "", value: str = "", tag: str = "",
                        q: str = "", cv_contains: str = "", limit: int = 200, offset: int = 0) -> dict[str, Any]:
    """Every candidate on a position, any status (rejected too), with custom fields and tags.

    Filters (all optional, case-insensitive): status (In progress / Rejected / Hired / Withdrawn),
    field + value (custom field contains value; value alone searches every field), tag (contains),
    q (name contains), cv_contains (words in the CV text, "|" between alternatives; applied last, to
    at most CV_SEARCH_MAX candidates, each match with a snippet). Also returns each custom field's
    values with counts, to see what to filter on."""
    pos = position_uid.strip()
    if not pos:
        raise HTTPException(400, "position_uid is required")
    rows = _position_candidates(pos)
    low = lambda x: str(x or "").strip().lower()  # noqa: E731

    def keep(c: dict[str, Any]) -> bool:
        if status and low(c.get("status")) != low(status):
            return False
        cf = c.get("custom_fields") if isinstance(c.get("custom_fields"), dict) else {}
        if value:
            if field:
                hit = [v for k, v in cf.items() if low(k) == low(field)]
            else:
                hit = list(cf.values())
            if not any(low(value) in low(v) for v in hit):
                return False
        elif field and not any(low(k) == low(field) and v not in (None, "", [], {}) for k, v in cf.items()):
            return False
        if tag and not any(low(tag) in low(t.get("name")) for t in (c.get("tags") or []) if isinstance(t, dict)):
            return False
        if q and low(q) not in low(candidate_full_name(c)):
            return False
        return True

    hits = sorted((c for c in rows if keep(c)), key=lambda c: str(c.get("time_created") or ""), reverse=True)
    cv_note: dict[str, Any] = {}
    snippets: dict[str, str] = {}
    if cv_contains.strip():
        import re as _re
        from concurrent.futures import ThreadPoolExecutor

        alts = [a.strip() for a in cv_contains.split("|") if a.strip()]
        rx = _re.compile("|".join(_re.escape(a) for a in alts), _re.I)
        pool = hits[:CV_SEARCH_MAX]

        def look(c: dict[str, Any]) -> tuple[str, str, str]:
            resume = c.get("resume") or {}
            url = resume.get("url") if isinstance(resume, dict) else None
            if not url:
                return str(c["uid"]), "none", ""
            text, st = sa.cached_cv_text(str(c["uid"]), url)
            m = rx.search(text or "")
            return str(c["uid"]), st, (" ".join(text[max(0, m.start() - 80):m.end() + 80].split()) if m else "")

        with ThreadPoolExecutor(max_workers=8) as ex:
            found = list(ex.map(look, pool))
        snippets = {u: snip for u, _, snip in found if snip}
        cv_note = {"cv_searched": len(pool), "cv_not_searched": max(0, len(hits) - len(pool)),
                   "cv_unreadable_or_missing": sum(1 for _, st, _ in found if st != "ok")}
        hits = [c for c in pool if str(c["uid"]) in snippets]
    values: dict[str, dict[str, int]] = {}
    for c in hits:
        for k, v in (c.get("custom_fields") or {}).items() if isinstance(c.get("custom_fields"), dict) else []:
            if v in (None, "", [], {}) or str(k).startswith("utm_"):
                continue
            values.setdefault(str(k), {})
            values[str(k)][str(v)] = values[str(k)].get(str(v), 0) + 1
    field_values = {k: dict(sorted(v.items(), key=lambda kv: -kv[1])[:40]) for k, v in values.items()
                    if len(v) <= 60 or k.lower() in ("university", "degree", "country")}
    limit, offset = max(1, min(limit, 500)), max(0, offset)
    statuses: dict[str, int] = {}
    for c in rows:
        statuses[str(c.get("status") or "unknown")] = statuses.get(str(c.get("status") or "unknown"), 0) + 1
    return {"position_uid": pos, "on_position": len(rows), "by_status": statuses, "matched": len(hits), **cv_note,
            "offset": offset, "returned": len(hits[offset:offset + limit]), "field_values": field_values,
            "candidates": [{**_summary(c), "status": c.get("status") or "",
                            **({"cv_match": snippets[str(c["uid"])]} if str(c["uid"]) in snippets else {})}
                           for c in hits[offset:offset + limit]]}


@router.get("/my-positions", dependencies=[Depends(_require_gateway)])
def my_positions(email: str = "", all: bool = False) -> dict[str, Any]:
    """Open positions with how many CVs wait at CV screen on each.

    By default only the positions whose lead recruiter is `email`; `all=true` lists every
    open position with CVs waiting. Counts come from the hourly-warmed cache behind
    /positions/unscreened-counts, so this is fast after the first call.
    """
    from .api import compute_unscreened_counts

    me = email.strip().lower()
    with ComeetClient() as client:
        positions = client.list_open_positions()
    counts = compute_unscreened_counts()
    out = []
    for p in positions:
        uid = str(p.get("uid") or "")
        if not uid:
            continue
        lead = ((p.get("users") or {}).get("lead_recruiter") or {})
        lead_email = str(lead.get("email") or "").strip().lower()
        mine = bool(me) and lead_email == me
        pending = int(counts.get(uid) or 0)
        if (all and pending) or (not all and mine):
            out.append({"uid": uid, "name": str(p.get("name") or ""), "pending": pending,
                        "lead_recruiter": " ".join(x for x in (lead.get("first_name"), lead.get("last_name")) if x)})
    out.sort(key=lambda x: (-x["pending"], x["name"].lower()))
    return {"positions": out, "total_pending": sum(x["pending"] for x in out)}


@router.get("/batch", dependencies=[Depends(_require_gateway)])
def batch(position_uid: str, size: int = 25, offset: int = 0, cv_chars: int = 8000) -> dict[str, Any]:
    """The next `size` candidates waiting at CV screen, oldest first, each with CV text.

    CVs are fetched three at a time (Comeet throttles more) and cut to `cv_chars`.
    `offset` skips candidates already shown in this session.
    """
    from concurrent.futures import ThreadPoolExecutor

    pos = position_uid.strip()
    if not pos:
        raise HTTPException(400, "position_uid is required")
    size, offset, cv_chars = max(1, min(size, 40)), max(0, offset), max(1000, min(cv_chars, sa.CV_TEXT_LIMIT))
    waiting = sorted((c for c in _position_candidates(pos) if _in_queue(c)), key=lambda c: str(c.get("time_created") or ""))
    chunk = waiting[offset:offset + size]

    def one(c: dict[str, Any]) -> dict[str, Any]:
        resume = c.get("resume") or {}
        text, status = sa.cached_cv_text(str(c["uid"]), resume.get("url") if isinstance(resume, dict) else None)
        return {**_summary(c), "cv_status": status, "cv_text": text[:cv_chars]}

    with ThreadPoolExecutor(max_workers=3) as pool:
        cands = list(pool.map(one, chunk))
    return {"position_uid": pos, "waiting": len(waiting), "offset": offset,
            "remaining_after": max(0, len(waiting) - offset - len(chunk)), "candidates": cands}


@router.get("/candidate", dependencies=[Depends(_require_gateway)])
def candidate(position_uid: str, candidate_uid: str) -> dict[str, Any]:
    """One candidate with their CV as text."""
    c = _find(position_uid.strip(), candidate_uid.strip())
    resume = c.get("resume") or {}
    text, status = sa.cv_text(resume.get("url") if isinstance(resume, dict) else None)
    return {**_summary(c), "status": c.get("status") or "", "cv_status": status, "cv_text": text}


@router.get("/reasons", dependencies=[Depends(_require_gateway)])
def reasons() -> dict[str, Any]:
    try:
        return {"reasons": sa.reject_reasons()}
    except sa.ComeetAppError as exc:
        raise HTTPException(502, f"Comeet error: {exc}") from exc


class Recruiter(BaseModel):
    name: str = Field(min_length=1)
    email: str = ""


class DecisionBody(BaseModel):
    position_uid: str = Field(min_length=1)
    candidate_uid: str = Field(min_length=1)
    decision: Literal["pass", "reject"]
    reason_id: int | None = None
    comment: str = ""
    send_rejection_email: bool = False   # rejects only; the recruiter chose it on this candidate
    recruiter: Recruiter


@router.post("/decision", dependencies=[Depends(_require_gateway)])
def decision(body: DecisionBody) -> dict[str, Any]:
    """Pass or reject a candidate at CV screen, then add an internal comment.

    Refused unless the candidate is on this position and their current step is the CV
    screen, so a decision is never written twice or on the wrong step.
    """
    pos, uid = body.position_uid.strip(), body.candidate_uid.strip()
    c = _find(pos, uid)
    try:
        num = sa.numeric_id_from_url(str(c.get("URL") or "")) or sa.resolve_numeric_id(uid)
        step = sa.current_cv_screen_step(num)
        reason = None
        if body.decision == "reject":
            reason = next((r["reason"] for r in sa.reject_reasons() if r["id"] == body.reason_id), None)
        sa.submit_decision(num, int(step["id"]), body.decision, body.reason_id)
    except sa.ScreeningError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except sa.ComeetAppError as exc:
        raise HTTPException(502, f"Comeet error: {exc}") from exc
    finally:
        _forget(pos)

    log.info("screening: %s %s on %s by %s", body.decision, uid, pos, body.recruiter.email or body.recruiter.name)
    comment_posted, comment_error = False, ""
    try:
        sa.post_comment(num, sa.comment_text(body.recruiter.name, body.decision, reason, body.comment))
        comment_posted = True
    except Exception as exc:  # noqa: BLE001  the decision is already saved; report, don't fail
        comment_error = str(exc)[:200]
        log.warning("screening: comment on %s failed: %s", uid, comment_error)
    email: dict[str, Any] | None = None
    email_error = ""
    if body.decision == "reject" and body.send_rejection_email:
        try:
            email = sa.send_rejection_email(num)
            log.info("screening: rejection email for %s sent by %s", uid, body.recruiter.email or body.recruiter.name)
        except Exception as exc:  # noqa: BLE001  the reject is saved; report, don't fail
            email_error = str(exc)[:200]
            log.warning("screening: rejection email for %s failed: %s", uid, email_error)
    return {
        "ok": True, "decision": body.decision, "reason": reason, "candidate_uid": uid, "numeric_id": num,
        "comeet_url": str(c.get("URL") or ""), "comment_posted": comment_posted, "comment_error": comment_error,
        "rejection_email": email, "rejection_email_error": email_error,
    }


class ScheduleBody(BaseModel):
    candidate: str = Field(min_length=1)
    recruiter: Recruiter
    action: str = Field(min_length=1)          # book | reschedule | cancel
    step: str = ""
    start: str = ""
    duration: int | None = None
    tz: str = ""
    add_interviewers: list[str] = []
    email_candidate: bool = True
    ignore_busy: bool = False
    send: bool = False
    video_link: str = ""


@router.post("/process/schedule-interview", dependencies=[Depends(_require_gateway)])
def process_schedule_interview(body: ScheduleBody) -> dict[str, Any]:
    """Preview, or do, booking / rescheduling / cancelling an interview at a set time."""
    num = _process_call(pa.numeric_id, body.candidate)
    res = _process_call(pa.schedule_interview, num, body.recruiter.email, body.action, body.step, body.start,
                        body.duration, body.tz, body.add_interviewers, body.email_candidate, body.ignore_busy, body.send,
                        body.video_link)
    if body.send:
        log.info("process: %s interview on %s step %s at %s by %s (candidate emailed: %s)", body.action, num,
                 res.get("step"), res.get("new_time") or "-", body.recruiter.email, res.get("candidate_emailed"))
    return res


class WorkflowBody(BaseModel):
    position: str = Field(min_length=1)    # Comeet link (…/app/req/<n>) or the number
    recruiter: Recruiter
    action: str = "list"
    step: str = ""
    template: str = ""
    after: str = ""
    add_interviewers: list[str] = []
    remove_interviewers: list[str] = []
    meeting: str = ""
    duration: int | None = None
    send: bool = False
    link: str = ""


@router.post("/process/position-workflow", dependencies=[Depends(_require_gateway)])
def process_position_workflow(body: WorkflowBody) -> dict[str, Any]:
    """List a position's workflow, or preview / make one change to it."""
    res = _process_call(pa.position_workflow, body.position, body.recruiter.email, body.action, body.step, body.template,
                        body.after, body.add_interviewers, body.remove_interviewers, body.meeting, body.duration, body.send,
                        body.link)
    if body.send:
        log.info("process: workflow %s on position %s (%s) by %s", res.get("change"), res.get("req_id"), res.get("position"),
                 body.recruiter.email)
    return res


class RejectionEmailBody(BaseModel):
    position_uid: str = Field(min_length=1)
    candidate_uid: str = Field(min_length=1)
    recruiter: Recruiter


@router.post("/rejection-email", dependencies=[Depends(_require_gateway)])
def rejection_email(body: RejectionEmailBody) -> dict[str, Any]:
    """Send the waiting rejection email for a candidate rejected earlier."""
    pos, uid = body.position_uid.strip(), body.candidate_uid.strip()
    c = _find(pos, uid)
    try:
        num = sa.numeric_id_from_url(str(c.get("URL") or "")) or sa.resolve_numeric_id(uid)
        email = sa.send_rejection_email(num)
    except sa.ScreeningError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except sa.ComeetAppError as exc:
        raise HTTPException(502, f"Comeet error: {exc}") from exc
    finally:
        _forget(pos)
    log.info("screening: rejection email for %s sent by %s", uid, body.recruiter.email or body.recruiter.name)
    return {"ok": True, "candidate_uid": uid, "comeet_url": str(c.get("URL") or ""), "rejection_email": email}


# ─── CV prefetch (hourly, from the prewarm cron) ─────────────────────────────
def prefetch_waiting_cvs(*, time_budget_s: float = 600.0, per_position: int = 60) -> dict[str, Any]:
    """Read and cache the CVs waiting at CV screen on every open position with people
    waiting, oldest first, so recruiters' batches come from the cache. Skips CVs that
    are already cached; stops when the time budget is used up."""
    from concurrent.futures import ThreadPoolExecutor

    from .api import compute_unscreened_counts

    started = time.monotonic()
    counts = compute_unscreened_counts()
    fetched = positions = 0
    for pos, pending in sorted(counts.items(), key=lambda kv: -int(kv[1] or 0)):
        if not pending:
            continue
        if time.monotonic() - started > time_budget_s:
            break
        positions += 1
        try:
            waiting = sorted((c for c in _position_candidates(str(pos), fresh=True) if _in_queue(c)),
                             key=lambda c: str(c.get("time_created") or ""))[:per_position]
        except Exception as exc:  # noqa: BLE001
            log.warning("prefetch: listing %s failed: %s", pos, exc)
            continue

        def one(c: dict[str, Any]) -> int:
            if time.monotonic() - started > time_budget_s:
                return 0
            resume = c.get("resume") or {}
            sa.cached_cv_text(str(c["uid"]), resume.get("url") if isinstance(resume, dict) else None)
            return 1

        with ThreadPoolExecutor(max_workers=3) as pool:
            fetched += sum(pool.map(one, waiting))
    return {"positions": positions, "cvs_checked": fetched, "elapsed_s": round(time.monotonic() - started, 1)}


# ─── Any lead or candidate: find, comment, pass a review step, lead steps, convert ───
from .. import process_actions as pa  # noqa: E402


def _process_call(fn, *args):
    try:
        return fn(*args)
    except sa.ScreeningError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except sa.ComeetAppError as exc:
        raise HTTPException(502, f"Comeet error: {exc}") from exc


def _note(num: int, recruiter: "Recruiter", text: str) -> str:
    """Internal comment recording what the recruiter did; never fails the action."""
    try:
        sa.post_comment(num, f"{text} By {recruiter.name} via RiverTalent.")
        return ""
    except Exception as exc:  # noqa: BLE001
        log.warning("process: comment on %s failed: %s", num, exc)
        return str(exc)[:200]


@router.get("/process", dependencies=[Depends(_require_gateway)])
def process_get(candidate: str, viewer: str = "") -> dict[str, Any]:
    """Who this is (lead or candidate), the position, and where they are in it."""
    num = _process_call(pa.numeric_id, candidate)
    return _process_call(pa.process, num, None, viewer)


@router.get("/process/availability", dependencies=[Depends(_require_gateway)])
def process_availability(candidate: str, step: str = "", days: int = 7, duration: int | None = None,
                         viewer: str = "") -> dict[str, Any]:
    """Free slots of a step's interviewers (read only), shown in the viewer's time zone."""
    num = _process_call(pa.numeric_id, candidate)
    return {"numeric_id": num, **_process_call(pa.availability, num, step, days, duration, None, viewer)}


@router.get("/sourcing-sources", dependencies=[Depends(_require_gateway)])
def sourcing_sources() -> dict[str, Any]:
    """The team's sourcing sources in Comeet (read only)."""
    return {"sources": _process_call(pa.sourcing_sources), "referrals": _process_call(pa.referral_sources)}


@router.get("/withdrawal-reasons", dependencies=[Depends(_require_gateway)])
def process_withdrawal_reasons() -> dict[str, Any]:
    return {"reasons": _process_call(pa.withdrawal_reasons)}


class ProcessBody(BaseModel):
    candidate: str = Field(min_length=1)
    recruiter: Recruiter
    text: str = ""
    step: str = ""
    reason_id: int | None = None
    position_id: int | None = None
    at: str = ""
    tz: str = ""


class EmailBody(BaseModel):
    candidate: str = Field(min_length=1)
    recruiter: Recruiter
    email: str = Field(min_length=3)


@router.get("/process/rooms", dependencies=[Depends(_require_gateway)])
def process_rooms(candidates: str = "") -> dict[str, Any]:
    """Video rooms on candidates' interview steps, with the interviewers (for the studio-link map)."""
    nums = [int(x) for x in candidates.split(",") if x.strip().isdigit()][:50]
    if not nums:
        raise HTTPException(status_code=400, detail="Pass candidates: numeric ids, comma separated (up to 50).")
    return {"rooms": pa.rooms(nums)}


@router.post("/process/email", dependencies=[Depends(_require_gateway)])
def process_email(body: EmailBody) -> dict[str, Any]:
    """Set the email (the gateway has already checked it's personal) and record who did it."""
    num = _process_call(pa.numeric_id, body.candidate)
    res = _process_call(pa.update_email, num, body.email)
    if res["changed"]:
        log.info("process: email on %s changed by %s", num, body.recruiter.email or body.recruiter.name)
        res["comment_error"] = _note(num, body.recruiter, "Email updated" + (" (replaced the previous one)." if res["previous"] else "."))
    return {"ok": True, "numeric_id": num, **res}


class PhoneBody(BaseModel):
    candidate: str = Field(min_length=1)
    phone: str = Field(min_length=6)
    recruiter: Recruiter


@router.post("/process/phone", dependencies=[Depends(_require_gateway)])
def process_phone(body: PhoneBody) -> dict[str, Any]:
    """Set the mobile phone and record who did it."""
    num = _process_call(pa.numeric_id, body.candidate)
    res = _process_call(pa.update_phone, num, body.phone)
    if res["changed"]:
        log.info("process: phone on %s changed by %s", num, body.recruiter.email or body.recruiter.name)
        res["comment_error"] = _note(num, body.recruiter, "Phone updated" + (" (replaced the previous one)." if res["previous"] else "."))
    return {"ok": True, "numeric_id": num, **res}


class FeedbackBody(BaseModel):
    candidate: str = Field(min_length=1)
    recruiter: Recruiter
    fields: dict[str, str] = {}
    step: str = ""
    interview: str = ""
    replace: bool = False
    scores: dict[str, int] = {}             # scorecard criterion name -> 1..5 (0 clears)
    on_behalf_of: str = ""                  # interviewer's email: write into their draft (allow-listed callers)


@router.get("/process/feedback", dependencies=[Depends(_require_gateway)])
def process_feedback_read(candidate: str, step: str = "") -> dict[str, Any]:
    """Submitted interview feedback on a candidate (read only)."""
    num = _process_call(pa.numeric_id, candidate)
    return _process_call(pa.read_feedback, num, step)


@router.get("/position-text", dependencies=[Depends(_require_gateway)])
def position_text(req_id: int) -> dict[str, Any]:
    """A position's description and requirements from the recruiter app, closed or unpublished ones too."""
    return _process_call(pa.requisition_text, req_id)


class SchedulingBody(BaseModel):
    candidate: str = Field(min_length=1)
    recruiter: Recruiter
    step: str = ""
    template: str = ""
    send: bool = False
    send_at: str = ""
    tz: str = ""
    video_link: str = ""


@router.post("/process/scheduling-invite", dependencies=[Depends(_require_gateway)])
def process_scheduling_invite(body: SchedulingBody) -> dict[str, Any]:
    """Preview, or send, Comeet's self-scheduling invite on an interview step."""
    num = _process_call(pa.numeric_id, body.candidate)
    res = _process_call(pa.scheduling_invite, num, body.recruiter.email, body.step, body.template, body.send,
                        body.send_at, body.tz, None, body.video_link)
    if body.send:
        log.info("process: self-scheduling invite on %s step %s (template %s) by %s%s", num, res.get("step"),
                 (res.get("template") or {}).get("id"), body.recruiter.email,
                 f", scheduled for {res.get('send_at')}" if body.send_at else "")
    return res


class RejectionEmailBody(BaseModel):
    candidate: str = Field(min_length=1)
    recruiter: Recruiter
    template: str = Field(min_length=1)
    send: bool = False
    send_at: str = ""
    tz: str = ""


@router.post("/process/rejection-email", dependencies=[Depends(_require_gateway)])
def process_rejection_email(body: RejectionEmailBody) -> dict[str, Any]:
    """Preview, or send (now or scheduled), a rejection email with a chosen template to an already
    rejected candidate. Never rejects anyone."""
    num = _process_call(pa.numeric_id, body.candidate)
    res = _process_call(pa.rejection_email, num, body.recruiter.email, body.template, body.send, body.send_at, body.tz)
    if body.send:
        log.info("process: rejection email (template %s) to %s by %s%s", body.template, num, body.recruiter.email,
                 f", scheduled for {res.get('send_at')}" if body.send_at else "")
    return res


@router.get("/process/files", dependencies=[Depends(_require_gateway)])
def process_files(candidate: str, file: str = "", text: bool = True) -> dict[str, Any]:
    """The candidate's CV and every other file on their profile, with each file's text (read only)."""
    num = _process_call(pa.numeric_id, candidate)
    return _process_call(pa.read_files, num, file, text)


@router.post("/process/feedback", dependencies=[Depends(_require_gateway)])
def process_feedback(body: FeedbackBody) -> dict[str, Any]:
    """Interview feedback text into the recruiter's own draft; never submits, never decides."""
    num = _process_call(pa.numeric_id, body.candidate)
    res = _process_call(pa.feedback, num, body.recruiter.email, body.fields, body.step, body.interview, body.replace,
                        None, body.scores, body.on_behalf_of)
    log.info("process: feedback on %s step %s for %s (%s) by %s", num, res["step"], res.get("interviewer"),
             ",".join(res["fields"] + [f"{x['name']}={x['value']}" for x in res.get("scores") or []]),
             body.recruiter.email or body.recruiter.name)
    return {"ok": True, "numeric_id": num, **res}


@router.post("/process/comment", dependencies=[Depends(_require_gateway)])
def process_comment(body: ProcessBody) -> dict[str, Any]:
    num = _process_call(pa.numeric_id, body.candidate)
    _process_call(pa.comment, num, body.recruiter.name, body.text)
    log.info("process: comment on %s by %s", num, body.recruiter.email or body.recruiter.name)
    return {"ok": True, "numeric_id": num}


@router.post("/process/reminder", dependencies=[Depends(_require_gateway)])
def process_reminder(body: ProcessBody) -> dict[str, Any]:
    num = _process_call(pa.numeric_id, body.candidate)
    res = _process_call(pa.reminder, num, body.recruiter.email, body.text, body.at, body.tz)
    log.info("process: reminder on %s for %s at %s", num, res["for"], res["at_utc"])
    return {"ok": True, "numeric_id": num, **res}


@router.post("/process/pass", dependencies=[Depends(_require_gateway)])
def process_pass(body: ProcessBody) -> dict[str, Any]:
    num = _process_call(pa.numeric_id, body.candidate)
    res = _process_call(pa.pass_current_step, num)
    log.info("process: passed %s on %s by %s", res["passed"], num, body.recruiter.email or body.recruiter.name)
    err = _note(num, body.recruiter, f"Passed \"{res['passed']}\"." + (f"\n{body.text.strip()}" if body.text.strip() else ""))
    return {"ok": True, "numeric_id": num, **res, "comment_error": err}


@router.post("/process/lead-step", dependencies=[Depends(_require_gateway)])
def process_lead_step(body: ProcessBody) -> dict[str, Any]:
    num = _process_call(pa.numeric_id, body.candidate)
    name = _process_call(pa.set_lead_step, num, body.step)
    log.info("process: lead %s -> %s by %s", num, name, body.recruiter.email or body.recruiter.name)
    err = _note(num, body.recruiter, f"Lead moved to {name}." + (f"\n{body.text.strip()}" if body.text.strip() else ""))
    return {"ok": True, "numeric_id": num, "lead_step": name, "comment_error": err}


@router.post("/process/not-interested", dependencies=[Depends(_require_gateway)])
def process_not_interested(body: ProcessBody) -> dict[str, Any]:
    if not body.reason_id:
        raise HTTPException(400, "pick one of Comeet's withdrawal reasons")
    num = _process_call(pa.numeric_id, body.candidate)
    reason = _process_call(pa.lead_not_interested, num, body.reason_id)
    log.info("process: lead %s not interested (%s) by %s", num, reason, body.recruiter.email or body.recruiter.name)
    err = _note(num, body.recruiter, f"Lead marked not interested ({reason})." + (f"\n{body.text.strip()}" if body.text.strip() else ""))
    return {"ok": True, "numeric_id": num, "reason": reason, "comment_error": err}


@router.post("/process/convert", dependencies=[Depends(_require_gateway)])
def process_convert(body: ProcessBody) -> dict[str, Any]:
    num = _process_call(pa.numeric_id, body.candidate)
    res = _process_call(pa.convert_lead, num, body.step, body.position_id)
    log.info("process: lead %s converted to candidate at %s by %s", num, res["step"], body.recruiter.email or body.recruiter.name)
    err = _note(num, body.recruiter, f"Converted from lead to candidate, starting at \"{res['step']}\"." + (f"\n{body.text.strip()}" if body.text.strip() else ""))
    return {"ok": True, "numeric_id": num, **res, "comment_error": err}


# ─── Claude for the gateway's position-request portal ───
# The RiverTalent gateway runs a page where hiring managers describe a new position and get a
# JD. It holds no Anthropic key: it sends its own prompt here. Model and limits are fixed on
# this side; the gateway keeps its own per-day spend cap and logs.
_LLM_PRICE = {"in": 3.0, "out": 15.0, "cache_read": 0.3, "cache_write": 3.75}   # USD per million tokens


class LlmMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=60000)


class LlmBody(BaseModel):
    system: str = Field(min_length=1, max_length=60000)
    messages: list[LlmMessage] = Field(min_length=1, max_length=200)
    max_tokens: int = Field(default=1500, ge=100, le=6000)


@router.post("/llm", dependencies=[Depends(_require_gateway)])
def llm(body: LlmBody) -> dict[str, Any]:
    from anthropic import Anthropic, APIError
    if not settings.anthropic_api_key:
        raise HTTPException(503, "no Anthropic key on the screener")
    client = Anthropic(api_key=settings.anthropic_api_key, max_retries=2, timeout=120)
    try:
        msg = client.messages.create(
            model=settings.intake_model, max_tokens=body.max_tokens,
            system=[{"type": "text", "text": body.system, "cache_control": {"type": "ephemeral"}}],
            messages=[m.model_dump() for m in body.messages])
    except APIError as exc:
        log.warning("llm: Anthropic error %s", type(exc).__name__)
        raise HTTPException(502, f"Claude didn't answer ({type(exc).__name__}), try again in a minute")
    u = msg.usage
    tok = {"in": u.input_tokens or 0, "out": u.output_tokens or 0,
           "cache_read": getattr(u, "cache_read_input_tokens", 0) or 0,
           "cache_write": getattr(u, "cache_creation_input_tokens", 0) or 0}
    usd = sum(tok[k] * _LLM_PRICE[k] for k in tok) / 1_000_000
    text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()
    log.info("llm: %s in=%s out=%s cached=%s usd=%.4f", settings.intake_model, tok["in"], tok["out"], tok["cache_read"], usd)
    return {"text": text, "stop_reason": msg.stop_reason, "tokens": tok, "usd": round(usd, 5), "model": settings.intake_model}
