"""Module B - classify, extract, ticket actions, assess, worker pipeline/purge sweeps."""
from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from .. import clock, settings
from ..config import get_config
from ..models import (
    InboundMessage, IntakeFieldRule, LlmRun, Notification, NotificationChannel, NotificationOutbox,
    Priority, Project, Ticket, TicketType, User,
)
from ..permissions import load_principal
from ..providers import gemini, gemini_decision
from ..seed import TEMPLATES
from . import intake_ingest, jobs, notify, tickets

# ---------------------------------------------------------------------------
# llm_run helpers
# ---------------------------------------------------------------------------

RETRYABLE = {"INVALID_JSON", "TIMEOUT", "RATE_LIMITED", "PROVIDER_ERROR"}
MAX_ATTEMPTS = 3
NOISE_INTENTS = {"SPAM", "ADVERTISEMENT", "PROMPT_INJECTION", "NOISE"}


def next_attempt_no(db: Session, inbound_message_id: int | None, stage: str) -> int:
    if inbound_message_id is None:
        return 1
    n = db.scalar(select(func.max(LlmRun.attempt_no)).where(
        LlmRun.inbound_message_id == inbound_message_id, LlmRun.stage == stage))
    return int(n or 0) + 1


def record_run(db: Session, *, inbound_message_id: int | None, ticket_id: int | None, stage: str,
               model: str, prompt_version: str, request_payload: dict, response_payload: dict | None,
               finish_status: str, attempt_no: int | None = None, prompt_tokens=None, completion_tokens=None,
               latency_ms=None, error_text=None) -> LlmRun:
    retain_days = int(settings.get(db, "intake.llm_retain_days"))
    run = LlmRun(
        inbound_message_id=inbound_message_id,
        ticket_id=ticket_id,
        stage=stage,
        model=model,
        prompt_version=prompt_version,
        attempt_no=attempt_no or next_attempt_no(db, inbound_message_id, stage),
        request_payload=request_payload,
        response_payload=response_payload,
        finish_status=finish_status,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        latency_ms=latency_ms,
        error_text=error_text,
        retain_until=(clock.now() + timedelta(days=retain_days)).date(),
    )
    db.add(run)
    db.flush()
    return run


# ---------------------------------------------------------------------------
# ticket actions from inbound
# ---------------------------------------------------------------------------

def _intake_requester(db: Session, msg: InboundMessage) -> User:
    if msg.sender_user_id:
        u = db.get(User, msg.sender_user_id)
        if u and u.is_active:
            return u
    uid = int(settings.get(db, "intake.system_user_id") or 0)
    if uid:
        u = db.get(User, uid)
        if u and u.is_active:
            return u
    u = db.scalar(select(User).where(User.is_platform_admin.is_(True), User.is_active.is_(True)).order_by(User.id))
    if u is None:
        raise RuntimeError("no intake system user configured")
    return u


def create_from_inbound(db: Session, msg: InboundMessage, *, title: str, description: str) -> InboundMessage:
    requester = _intake_requester(db, msg)
    p = load_principal(db, requester)
    data = {
        "project_id": msg.project_id,
        "type_id": msg.ticket_type_id,
        "priority_id": msg.priority_id,
        "title": title,
        "description": description,
    }
    t, _ = tickets.create_ticket(
        db, p, data, source="API",
        origin="AUTOMATED",
        inbound_message_id=msg.id,
        custom_fields=msg.extracted_fields,
        source_received_at=msg.received_at,
        skip_assess=True,
    )
    msg.ticket_id = t.id
    msg.status = "TICKET_CREATED"
    msg.review_reason = None
    if msg.parent_inbound_message_id:
        parent = db.get(InboundMessage, msg.parent_inbound_message_id)
        if parent:
            parent.ticket_id = t.id
            parent.status = "TICKET_CREATED"
            parent.extracted_fields = msg.extracted_fields
            parent.fields_ok = True
            parent.missing_fields = []
    tickets.add_event(
        db, t, "intake_meta", None, t.status_code, t.status_code,
        note_text=None, visibility="INTERNAL",
        data={
            "origin": "AUTOMATED",
            "sender_email": msg.sender_email,
            "sender_display_name": msg.sender_display_name,
            "inbound_message_id": msg.id,
        },
        inbound_message_id=msg.id,
    )
    db.flush()
    return msg


def request_missing_info(db: Session, msg: InboundMessage, *, title: str, description: str) -> InboundMessage:
    msg.status = "AWAITING_INFO"
    labels = msg.missing_fields or []
    missing_text = ", ".join(labels) if labels else "additional details"
    to_email = msg.sender_email
    requester = _intake_requester(db, msg)
    subject_t, body_t = TEMPLATES["MISSING_INFO_REQUEST"]
    ctx = {
        "ticket_number": "(pending)",
        "title": title,
        "missing_fields": missing_text,
        "status": "", "priority": "", "resolver": "", "due_time": "", "link": "",
    }
    subject = notify.render(subject_t, ctx)[:300]
    body = notify.render(body_t, ctx)
    provider_id = f"<intake-{msg.id}-{uuid.uuid4().hex[:12]}@ticketing.local>"
    n = Notification(
        user_id=requester.id,
        ticket_id=None,
        inbound_message_id=msg.id,
        type="MISSING_INFO_REQUEST",
        channel="EMAIL",
        to_email=to_email,
        provider_message_id=provider_id,
        delivery_status="QUEUED",
        subject=subject,
        body=body,
        created_at=clock.now(),
    )
    db.add(n)
    db.flush()
    ch = db.scalar(select(NotificationChannel).where(
        NotificationChannel.type == "EMAIL", NotificationChannel.enabled.is_(True)).order_by(NotificationChannel.id))
    if ch and to_email:
        db.add(NotificationOutbox(
            notification_id=n.id, channel_id=ch.id, subject=subject, body=body,
            status="PENDING", next_attempt_at=clock.now(), created_at=clock.now(),
        ))
    else:
        n.delivery_status = "SENT"
    root = db.get(InboundMessage, msg.parent_inbound_message_id) if msg.parent_inbound_message_id else msg
    if root and root.id != msg.id:
        root.status = "AWAITING_INFO"
        root.extracted_fields = msg.extracted_fields
        root.missing_fields = msg.missing_fields
        root.fields_ok = False
        root.project_id = msg.project_id
        root.ticket_type_id = msg.ticket_type_id
        root.priority_id = msg.priority_id
    db.flush()
    return msg


def link_reply_to_ticket(db: Session, msg: InboundMessage, ticket_id: int) -> InboundMessage:
    t = db.get(Ticket, ticket_id)
    if t is None:
        return msg
    msg.ticket_id = ticket_id
    msg.status = "LINKED_TO_TICKET"
    tickets.add_event(
        db, t, "requester_response", None, t.status_code, t.status_code,
        note_text=(msg.body_raw or "")[:2000], note_public=True,
        data={"inbound_message_id": msg.id}, inbound_message_id=msg.id,
    )
    db.flush()
    return msg


# ---------------------------------------------------------------------------
# extract + field validation
# ---------------------------------------------------------------------------

def _allowlist_ids(db: Session) -> set[int] | None:
    raw = str(settings.get(db, "intake.project_allowlist") or "").strip()
    if not raw:
        return None
    ids = set()
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            ids.add(int(part))
    return ids or None


def _routing_floor(db: Session) -> float:
    try:
        return float(settings.get(db, "intake.routing_confidence_floor"))
    except (TypeError, ValueError):
        return 0.70


def build_context(db: Session, msg: InboundMessage) -> dict:
    allow = _allowlist_ids(db)
    pq = select(Project).where(Project.is_active.is_(True))
    if allow is not None:
        pq = pq.where(Project.id.in_(allow or {-1}))
    projects = [{"id": p.id, "key": p.key, "name": p.name} for p in db.scalars(pq)]
    tq = select(TicketType).where(TicketType.is_active.is_(True), TicketType.intake_enabled.is_(True))
    if allow is not None:
        tq = tq.where(TicketType.project_id.in_(allow or {-1}))
    types = [
        {"id": t.id, "project_id": t.project_id, "name": t.name,
         "llm_description": t.llm_description or t.description or t.name, "team_id": t.team_id}
        for t in db.scalars(tq)
    ]
    priorities = [{"id": p.id, "name": p.name, "rank": p.rank}
                  for p in db.scalars(select(Priority).where(Priority.is_active.is_(True)).order_by(Priority.rank))]
    type_ids = [t["id"] for t in types]
    rules = []
    if type_ids:
        for r in db.scalars(select(IntakeFieldRule).where(
                IntakeFieldRule.ticket_type_id.in_(type_ids), IntakeFieldRule.is_active.is_(True)
        ).order_by(IntakeFieldRule.sort_order, IntakeFieldRule.id)):
            rules.append({
                "ticket_type_id": r.ticket_type_id, "field_key": r.field_key, "label": r.label,
                "data_type": r.data_type, "is_mandatory": r.is_mandatory,
                "enum_values": r.enum_values, "prompt_hint": r.prompt_hint,
            })
    return {
        "subject": msg.subject,
        "body": msg.body_masked,
        "projects": projects,
        "ticket_types": types,
        "priorities": priorities,
        "field_rules": rules,
        "org_context": settings.get(db, "intake.org_context") or "",
        "existing_fields": msg.extracted_fields or {},
    }


def validate_fields(db: Session, ticket_type_id: int | None, extracted: dict | None) -> tuple[bool, list, dict]:
    extracted = dict(extracted or {})
    if not ticket_type_id:
        return False, ["ticket_type"], extracted
    rules = list(db.scalars(select(IntakeFieldRule).where(
        IntakeFieldRule.ticket_type_id == ticket_type_id, IntakeFieldRule.is_active.is_(True),
        IntakeFieldRule.is_mandatory.is_(True),
    ).order_by(IntakeFieldRule.sort_order)))
    missing = []
    clean = {}
    all_rules = {r.field_key: r for r in db.scalars(select(IntakeFieldRule).where(
        IntakeFieldRule.ticket_type_id == ticket_type_id, IntakeFieldRule.is_active.is_(True)))}
    for key, val in extracted.items():
        rule = all_rules.get(key)
        if rule is None:
            continue
        if val is None or (isinstance(val, str) and not val.strip()):
            continue
        if rule.data_type == "NUMBER":
            try:
                clean[key] = float(val) if not isinstance(val, (int, float)) else val
            except (TypeError, ValueError):
                continue
        elif rule.data_type == "BOOLEAN":
            clean[key] = bool(val) if not isinstance(val, str) else val.lower() in ("1", "true", "yes", "y")
        elif rule.data_type == "ENUM":
            allowed = rule.enum_values or []
            if val in allowed:
                clean[key] = val
        else:
            clean[key] = val
    for rule in rules:
        if rule.field_key not in clean:
            missing.append(rule.field_key)
    return len(missing) == 0, missing, clean


def extract_and_act(db: Session, msg: InboundMessage) -> InboundMessage:
    cfg = get_config()
    context = build_context(db, msg)
    if not context["projects"] or not context["ticket_types"]:
        msg.status = "NEEDS_REVIEW"
        msg.review_reason = "ROUTING_UNRESOLVED"
        return msg

    result = None
    base_attempt = next_attempt_no(db, msg.id, "EXTRACT")
    for attempt in range(base_attempt, base_attempt + MAX_ATTEMPTS):
        result = gemini.extract(context)
        safe_req = {**context, "body": msg.body_masked}
        record_run(
            db, inbound_message_id=msg.id, ticket_id=msg.ticket_id, stage="EXTRACT",
            model=result.model, prompt_version=cfg.intake_prompt_version,
            request_payload=safe_req, response_payload=result.raw or result.data,
            finish_status=result.finish_status, attempt_no=attempt,
            prompt_tokens=result.prompt_tokens, completion_tokens=result.completion_tokens,
            latency_ms=result.latency_ms, error_text=result.error_text,
        )
        if result.finish_status == "SUCCESS":
            break
        if result.finish_status == "SAFETY_BLOCKED" or result.finish_status not in RETRYABLE:
            msg.status = "NEEDS_REVIEW"
            msg.review_reason = "LLM_FAILED"
            return msg
    if result is None or result.finish_status != "SUCCESS" or not result.data:
        msg.status = "FAILED"
        msg.review_reason = "LLM_FAILED"
        return msg

    data = result.data
    allow = _allowlist_ids(db)
    project_id = data.get("project_id")
    type_id = data.get("ticket_type_id")
    priority_id = data.get("priority_id")
    conf = float(data.get("routing_confidence") or 0)
    msg.routing_confidence = Decimal(str(round(conf, 4)))

    if project_id is not None:
        try:
            project_id = int(project_id)
        except (TypeError, ValueError):
            project_id = None
    if type_id is not None:
        try:
            type_id = int(type_id)
        except (TypeError, ValueError):
            type_id = None
    if priority_id is not None:
        try:
            priority_id = int(priority_id)
        except (TypeError, ValueError):
            priority_id = None

    if project_id is None or type_id is None or (allow is not None and project_id not in allow):
        msg.status = "NEEDS_REVIEW"
        msg.review_reason = "ROUTING_UNRESOLVED"
        return msg
    tt = db.get(TicketType, type_id)
    if tt is None or not tt.is_active or not tt.intake_enabled or tt.project_id != project_id:
        msg.status = "NEEDS_REVIEW"
        msg.review_reason = "ROUTING_UNRESOLVED"
        return msg
    if conf < _routing_floor(db):
        msg.project_id, msg.ticket_type_id, msg.priority_id = project_id, type_id, priority_id
        msg.status = "NEEDS_REVIEW"
        msg.review_reason = "LOW_CONFIDENCE"
        return msg

    merged = dict(msg.extracted_fields or {})
    merged.update(data.get("extracted_fields") or {})
    root_id = msg.parent_inbound_message_id
    if root_id:
        parent = db.get(InboundMessage, root_id)
        if parent and parent.extracted_fields:
            base = dict(parent.extracted_fields)
            base.update(merged)
            merged = base

    fields_ok, missing, clean = validate_fields(db, type_id, merged)
    msg.project_id = project_id
    msg.ticket_type_id = type_id
    msg.priority_id = priority_id
    msg.extracted_fields = clean
    msg.fields_ok = fields_ok
    msg.missing_fields = missing

    title = (data.get("title") or msg.subject or "Email request")[:200]
    description = (data.get("description") or msg.body_raw or "")[:10000]

    if fields_ok:
        return create_from_inbound(db, msg, title=title, description=description)
    return request_missing_info(db, msg, title=title, description=description)


# ---------------------------------------------------------------------------
# classify
# ---------------------------------------------------------------------------

def _intent_floor(db: Session) -> float:
    try:
        return float(settings.get(db, "intake.intent_confidence_floor"))
    except (TypeError, ValueError):
        return 0.70


def classify_message_legacy(db: Session, msg: InboundMessage) -> InboundMessage:
    cfg = get_config()
    result = None
    base_attempt = next_attempt_no(db, msg.id, "CLASSIFY")
    for attempt in range(base_attempt, base_attempt + MAX_ATTEMPTS):
        result = gemini_decision.classify(msg.body_masked, msg.subject)
        record_run(
            db,
            inbound_message_id=msg.id,
            ticket_id=msg.ticket_id,
            stage="CLASSIFY",
            model=result.model,
            prompt_version=cfg.intake_prompt_version,
            request_payload={"subject": msg.subject, "body_masked": msg.body_masked,
                             "provider": "gemini_decision"},
            response_payload=result.raw,
            finish_status=result.finish_status,
            attempt_no=attempt,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            latency_ms=result.latency_ms,
            error_text=result.error_text,
        )
        if result.finish_status == "SUCCESS":
            break
        if result.finish_status == "SAFETY_BLOCKED" or result.finish_status not in RETRYABLE:
            msg.status = "NEEDS_REVIEW"
            msg.review_reason = "LLM_FAILED"
            return msg
    if result is None or result.finish_status != "SUCCESS":
        msg.status = "FAILED"
        msg.review_reason = "LLM_FAILED"
        return msg

    msg.intent = result.intent
    msg.is_abusive = result.is_abusive
    msg.intent_confidence = Decimal(str(round(result.confidence, 4)))

    if result.intent in NOISE_INTENTS and not result.is_abusive:
        msg.status = "DISCARDED"
        msg.review_reason = None
        return msg

    if result.intent == "UNCERTAIN" or result.confidence < _intent_floor(db):
        msg.status = "NEEDS_REVIEW"
        msg.review_reason = "UNCERTAIN_INTENT"
        return msg

    if result.is_abusive and result.intent == "VALID_ISSUE":
        msg.status = "NEEDS_REVIEW"
        msg.review_reason = "ABUSIVE_VALID_INTENT"
        return msg

    if result.intent != "VALID_ISSUE":
        msg.status = "DISCARDED"
        return msg

    return msg


def classify_message(db: Session, msg: InboundMessage) -> InboundMessage:
    from . import intake_checks
    if intake_checks.engine_mode(db) == "CONFIG_RULES":
        return intake_checks.classify_with_rules(db, msg)
    return classify_message_legacy(db, msg)


def process_claimed(db: Session, rows: list[InboundMessage]) -> dict:
    classified = extracted = reviewed = discarded = failed = 0
    for msg in rows:
        classify_message(db, msg)
        classified += 1
        if msg.status == "DISCARDED":
            discarded += 1
        elif msg.status in ("NEEDS_REVIEW", "FAILED"):
            reviewed += 1 if msg.status == "NEEDS_REVIEW" else 0
            failed += 1 if msg.status == "FAILED" else 0
        elif msg.status == "PROCESSING" and msg.intent == "VALID_ISSUE":
            extract_and_act(db, msg)
            extracted += 1
            if msg.status == "NEEDS_REVIEW":
                reviewed += 1
            elif msg.status == "FAILED":
                failed += 1
            elif msg.status == "DISCARDED":
                discarded += 1
    return {
        "classified": classified, "extracted": extracted, "reviewed": reviewed,
        "discarded": discarded, "failed": failed,
    }


# ---------------------------------------------------------------------------
# assess MANUAL tickets
# ---------------------------------------------------------------------------

@jobs.handler("assess_ticket")
def handle_assess_ticket(db: Session, payload: dict) -> None:
    tid = int(payload["ticket_id"])
    assess_ticket(db, tid)


def assess_ticket(db: Session, ticket_id: int) -> dict:
    t = db.get(Ticket, ticket_id)
    if t is None or t.origin != "MANUAL":
        return {"skipped": True}
    if not settings.get(db, "intake.assess_manual_tickets"):
        return {"skipped": True}
    cfg = get_config()
    tt = db.get(TicketType, t.type_id)
    prio = db.get(Priority, t.priority_id)
    context = {
        "org_context": settings.get(db, "intake.org_context") or "",
        "ticket": {
            "id": t.id, "title": t.title, "description": t.description,
            "project_id": t.project_id, "team_id": t.team_id, "type_id": t.type_id,
            "type_team_id": tt.team_id if tt else None,
            "priority_id": t.priority_id, "priority_name": prio.name if prio else None,
            "resolver_id": t.resolver_id,
        },
    }
    result = gemini.assess(context)
    record_run(
        db, inbound_message_id=None, ticket_id=t.id, stage="ASSESS",
        model=result.model, prompt_version=cfg.intake_prompt_version,
        request_payload=context, response_payload=result.raw or result.data,
        finish_status=result.finish_status, attempt_no=1,
        prompt_tokens=result.prompt_tokens, completion_tokens=result.completion_tokens,
        latency_ms=result.latency_ms, error_text=result.error_text,
    )
    if result.finish_status != "SUCCESS" or not result.data:
        return {"ok": False, "finish_status": result.finish_status}

    data = result.data
    mismatches = []
    if tt and t.team_id != tt.team_id:
        mismatches.append("team_mismatch")
    if data.get("team_ok") is False:
        mismatches.append("team_flagged")
    if data.get("priority_ok") is False:
        mismatches.append("priority_flagged")
    if data.get("assignee_ok") is False:
        mismatches.append("assignee_flagged")

    tickets.add_event(
        db, t, "assessment", None, t.status_code, t.status_code, visibility="INTERNAL",
        data={"mismatches": mismatches, "notes": data.get("notes") or [],
              "suggested_priority_id": data.get("suggested_priority_id"),
              "suggested_team_id": data.get("suggested_team_id")},
    )
    if mismatches:
        t.custom_fields = {**(t.custom_fields or {}), "_assessment": {
            "mismatches": mismatches,
            "notes": data.get("notes") or [],
            "at": clock.now().isoformat(),
        }}
    return {"ok": True, "mismatches": mismatches}


# ---------------------------------------------------------------------------
# worker sweeps
# ---------------------------------------------------------------------------

@jobs.sweep("intake_pipeline")
def sweep_intake_pipeline(db: Session) -> dict:
    claimed = intake_ingest.claim_received(db, limit=20)
    if not claimed:
        return {"claimed": 0}
    stats = process_claimed(db, claimed)
    stats["claimed"] = len(claimed)
    return stats


@jobs.sweep("intake_purge")
def sweep_intake_purge(db: Session) -> dict:
    today = clock.now().date()
    msgs = db.execute(delete(InboundMessage).where(
        InboundMessage.retain_until < today,
        InboundMessage.status.in_(("DISCARDED", "FAILED")),
    ))
    runs = db.execute(delete(LlmRun).where(LlmRun.retain_until < today))
    return {"messages": msgs.rowcount or 0, "llm_runs": runs.rowcount or 0}
