"""Admin intake: field-rule CRUD, check-rule CRUD, and manual review console."""
from __future__ import annotations

import json

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import audit, clock, settings
from ..errors import AppError
from ..models import InboundMessage, IntakeCheckRule, IntakeFieldRule, Project, Team, Ticket, TicketType
from ..permissions import Principal
from . import configuration as cfg, intake_engine
from .common import bool_field, get_or_404, int_field, paginate, raise_if, text_field

DATA_TYPES = ("TEXT", "NUMBER", "DATE", "BOOLEAN", "ENUM")
DECISION_TYPES = ("BOOL", "CHOICE")
POLARITIES = ("INCLUDE", "EXCLUDE")
ACTIONS = ("CONTINUE", "DISCARD", "NEEDS_REVIEW", "SET_FLAG")
OVERRIDE_MODES = ("DISABLE", "REPLACE_CONFIG", "REPLACE_ACTIONS", "REPLACE_ALL")
SCOPE_TYPES = ("GLOBAL", "PROJECT", "TEAM")


# ---------------------------------------------------------------------------
# intake field rules
# ---------------------------------------------------------------------------

def list_rules(db: Session, p: Principal, ticket_type_id: int) -> list[IntakeFieldRule]:
    tt = cfg.get_ticket_type(db, p, ticket_type_id)
    return list(db.scalars(select(IntakeFieldRule).where(IntakeFieldRule.ticket_type_id == tt.id)
                           .order_by(IntakeFieldRule.sort_order, IntakeFieldRule.id)))


def create_rule(db: Session, p: Principal, ticket_type_id: int, data: dict) -> IntakeFieldRule:
    tt = cfg.get_ticket_type(db, p, ticket_type_id)
    fields = {}
    key = text_field(fields, data, "field_key", 100)
    label = text_field(fields, data, "label", 200)
    dtype = data.get("data_type")
    if dtype not in DATA_TYPES:
        fields["data_type"] = "one of " + ", ".join(DATA_TYPES)
    hint = text_field(fields, data, "prompt_hint", 2000, required=False)
    try:
        sort_order = int(data.get("sort_order") or 0)
    except (TypeError, ValueError):
        fields["sort_order"] = "integer"
        sort_order = 0
    mandatory = bool_field(fields, data, "is_mandatory")
    if mandatory is None:
        mandatory = True
    enum_values = data.get("enum_values")
    if dtype == "ENUM":
        if isinstance(enum_values, str):
            enum_values = [x.strip() for x in enum_values.split(",") if x.strip()]
        if not enum_values:
            fields["enum_values"] = "required for ENUM"
    else:
        enum_values = None
    raise_if(fields)
    if db.scalar(select(IntakeFieldRule.id).where(
            IntakeFieldRule.ticket_type_id == tt.id, func.lower(IntakeFieldRule.field_key) == key.lower())):
        raise AppError("validation_failed", fields={"field_key": "already exists for this type"})
    row = IntakeFieldRule(
        ticket_type_id=tt.id, field_key=key, label=label, data_type=dtype,
        is_mandatory=mandatory, enum_values=enum_values, prompt_hint=hint,
        sort_order=sort_order or 0, is_active=True,
    )
    db.add(row)
    db.flush()
    audit.record(db, p.id, "create", "intake_field_rule", row.id, None, audit.snapshot(row),
                 p.org_of(tt.project_id), tt.project_id)
    return row


def update_rule(db: Session, p: Principal, rule_id: int, data: dict) -> IntakeFieldRule:
    row = get_or_404(db, IntakeFieldRule, rule_id)
    cfg.get_ticket_type(db, p, row.ticket_type_id)
    old = audit.snapshot(row)
    fields = {}
    if "label" in data:
        row.label = text_field(fields, data, "label", 200)
    if "data_type" in data:
        if data["data_type"] not in DATA_TYPES:
            fields["data_type"] = "invalid"
        else:
            row.data_type = data["data_type"]
    if "prompt_hint" in data:
        row.prompt_hint = text_field(fields, data, "prompt_hint", 2000, required=False)
    if "sort_order" in data and data.get("sort_order") not in (None, ""):
        try:
            row.sort_order = int(data.get("sort_order") or 0)
        except (TypeError, ValueError):
            fields["sort_order"] = "integer"
    if "is_mandatory" in data:
        v = bool_field(fields, data, "is_mandatory")
        if v is not None:
            row.is_mandatory = v
    if "is_active" in data:
        v = bool_field(fields, data, "is_active")
        if v is not None:
            row.is_active = v
    if "enum_values" in data:
        enum_values = data.get("enum_values")
        if isinstance(enum_values, str):
            enum_values = [x.strip() for x in enum_values.split(",") if x.strip()]
        row.enum_values = enum_values or None
    raise_if(fields)
    audit.record(db, p.id, "update", "intake_field_rule", row.id, old, audit.snapshot(row),
                 p.org_of(db.get(TicketType, row.ticket_type_id).project_id),
                 db.get(TicketType, row.ticket_type_id).project_id)
    return row


def update_ticket_type_intake(db: Session, p: Principal, type_id: int, data: dict) -> TicketType:
    tt = cfg.get_ticket_type(db, p, type_id)
    old = audit.snapshot(tt)
    fields = {}
    if "intake_enabled" in data:
        v = bool_field(fields, data, "intake_enabled")
        if v is not None:
            tt.intake_enabled = v
    if "llm_description" in data:
        tt.llm_description = text_field(fields, data, "llm_description", 2000, required=False)
    raise_if(fields)
    audit.record(db, p.id, "update", "ticket_type", tt.id, old, audit.snapshot(tt),
                 p.org_of(tt.project_id), tt.project_id)
    return tt


# ---------------------------------------------------------------------------
# intake check rules (configurable Decision classification)
# ---------------------------------------------------------------------------

def _parse_config_json(fields: dict, data: dict) -> dict:
    raw = data.get("config_json")
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(str(raw))
    except (TypeError, json.JSONDecodeError):
        fields["config_json"] = "must be valid JSON"
        return {}
    if not isinstance(parsed, dict):
        fields["config_json"] = "must be a JSON object"
        return {}
    return parsed


def _can_manage_checks(p: Principal) -> None:
    if not (p.is_platform_admin or p.any_admin()):
        raise AppError("forbidden")


def list_check_rules(db: Session, p: Principal, *, scope_type: str | None = None,
                     scope_id: int | None = None) -> list[IntakeCheckRule]:
    _can_manage_checks(p)
    q = select(IntakeCheckRule)
    if scope_type:
        q = q.where(IntakeCheckRule.scope_type == scope_type)
        if scope_type == "GLOBAL":
            q = q.where(IntakeCheckRule.scope_id.is_(None))
        elif scope_id is not None:
            q = q.where(IntakeCheckRule.scope_id == scope_id)
    return list(db.scalars(q.order_by(
        IntakeCheckRule.scope_type, IntakeCheckRule.scope_id,
        IntakeCheckRule.sort_order, IntakeCheckRule.id)))


def get_check_rule(db: Session, p: Principal, rule_id: int) -> IntakeCheckRule:
    _can_manage_checks(p)
    return get_or_404(db, IntakeCheckRule, rule_id)


def create_check_rule(db: Session, p: Principal, data: dict) -> IntakeCheckRule:
    _can_manage_checks(p)
    fields = {}
    scope_type = data.get("scope_type") or "GLOBAL"
    if scope_type not in SCOPE_TYPES:
        fields["scope_type"] = "one of " + ", ".join(SCOPE_TYPES)
    scope_id = None
    if scope_type == "GLOBAL":
        if data.get("scope_id") not in (None, "", 0, "0"):
            fields["scope_id"] = "must be empty for GLOBAL"
    else:
        scope_id = int_field(fields, data, "scope_id", required=True)
        if scope_id is not None:
            if scope_type == "PROJECT" and db.get(Project, scope_id) is None:
                fields["scope_id"] = "unknown project"
            if scope_type == "TEAM" and db.get(Team, scope_id) is None:
                fields["scope_id"] = "unknown team"
    code = text_field(fields, data, "code", 60)
    display_name = text_field(fields, data, "display_name", 120)
    decision_type = data.get("decision_type")
    if decision_type not in DECISION_TYPES:
        fields["decision_type"] = "BOOL or CHOICE"
    polarity = data.get("polarity") or "INCLUDE"
    if polarity not in POLARITIES:
        fields["polarity"] = "INCLUDE or EXCLUDE"
    allow_override = bool_field(fields, data, "allow_override")
    if allow_override is None:
        allow_override = False
    if scope_type != "GLOBAL":
        allow_override = False
    sort_order = int_field(fields, data, "sort_order") or 10
    on_match = data.get("on_match_action") or "CONTINUE"
    on_mismatch = data.get("on_mismatch_action") or "NEEDS_REVIEW"
    if on_match not in ACTIONS:
        fields["on_match_action"] = "invalid"
    if on_mismatch not in ACTIONS:
        fields["on_mismatch_action"] = "invalid"
    review_reason = text_field(fields, data, "review_reason_code", 40, required=False)
    notes = text_field(fields, data, "notes", 2000, required=False)
    config_json = _parse_config_json(fields, data)
    overrides_rule_id = int_field(fields, data, "overrides_rule_id")
    override_mode = data.get("override_mode") or None
    if override_mode == "":
        override_mode = None
    if overrides_rule_id:
        base = db.get(IntakeCheckRule, overrides_rule_id)
        if base is None or base.scope_type != "GLOBAL" or not base.allow_override:
            fields["overrides_rule_id"] = "must reference an overridable GLOBAL rule"
        if override_mode not in OVERRIDE_MODES:
            fields["override_mode"] = "required when overriding"
        if scope_type == "GLOBAL":
            fields["scope_type"] = "overrides must be PROJECT or TEAM"
    elif override_mode:
        fields["override_mode"] = "only valid with overrides_rule_id"
    raise_if(fields)
    row = IntakeCheckRule(
        scope_type=scope_type, scope_id=scope_id, sort_order=sort_order, code=code,
        display_name=display_name, decision_type=decision_type, polarity=polarity,
        allow_override=allow_override, config_json=config_json,
        on_match_action=on_match, on_mismatch_action=on_mismatch,
        review_reason_code=review_reason, overrides_rule_id=overrides_rule_id,
        override_mode=override_mode, is_active=True, notes=notes,
        created_by_id=p.id, updated_by_id=p.id,
    )
    db.add(row)
    db.flush()
    proj = scope_id if scope_type == "PROJECT" else None
    if scope_type == "TEAM":
        team = db.get(Team, scope_id)
        proj = team.project_id if team else None
    audit.record(db, p.id, "create", "intake_check_rule", row.id, None, audit.snapshot(row),
                 None, proj)
    return row


def update_check_rule(db: Session, p: Principal, rule_id: int, data: dict) -> IntakeCheckRule:
    _can_manage_checks(p)
    row = get_or_404(db, IntakeCheckRule, rule_id)
    old = audit.snapshot(row)
    fields = {}
    if "display_name" in data:
        row.display_name = text_field(fields, data, "display_name", 120)
    if "decision_type" in data:
        if data["decision_type"] not in DECISION_TYPES:
            fields["decision_type"] = "BOOL or CHOICE"
        else:
            row.decision_type = data["decision_type"]
    if "polarity" in data:
        if data["polarity"] not in POLARITIES:
            fields["polarity"] = "INCLUDE or EXCLUDE"
        else:
            row.polarity = data["polarity"]
    if "allow_override" in data and row.scope_type == "GLOBAL" and row.overrides_rule_id is None:
        v = bool_field(fields, data, "allow_override")
        if v is not None:
            row.allow_override = v
    if "sort_order" in data and data.get("sort_order") not in (None, ""):
        so = int_field(fields, data, "sort_order")
        if so is not None:
            row.sort_order = so
    if "on_match_action" in data:
        if data["on_match_action"] not in ACTIONS:
            fields["on_match_action"] = "invalid"
        else:
            row.on_match_action = data["on_match_action"]
    if "on_mismatch_action" in data:
        if data["on_mismatch_action"] not in ACTIONS:
            fields["on_mismatch_action"] = "invalid"
        else:
            row.on_mismatch_action = data["on_mismatch_action"]
    if "review_reason_code" in data:
        row.review_reason_code = text_field(fields, data, "review_reason_code", 40, required=False)
    if "notes" in data:
        row.notes = text_field(fields, data, "notes", 2000, required=False)
    if "config_json" in data:
        row.config_json = _parse_config_json(fields, data)
    if "is_active" in data:
        v = bool_field(fields, data, "is_active")
        if v is not None:
            row.is_active = v
    if "override_mode" in data and row.overrides_rule_id:
        mode = data.get("override_mode") or None
        if mode not in OVERRIDE_MODES:
            fields["override_mode"] = "invalid"
        else:
            row.override_mode = mode
    raise_if(fields)
    row.updated_by_id = p.id
    proj = row.scope_id if row.scope_type == "PROJECT" else None
    if row.scope_type == "TEAM":
        team = db.get(Team, row.scope_id)
        proj = team.project_id if team else None
    audit.record(db, p.id, "update", "intake_check_rule", row.id, old, audit.snapshot(row), None, proj)
    return row


def set_allow_global_override(db: Session, p: Principal, enabled: bool) -> bool:
    _can_manage_checks(p)
    if not p.is_platform_admin:
        raise AppError("forbidden")
    settings.put_global(db, {"intake.allow_global_override": bool(enabled)}, p.id)
    return bool(enabled)


def set_project_override_global(db: Session, p: Principal, project_id: int, enabled: bool) -> bool:
    _can_manage_checks(p)
    proj = get_or_404(db, Project, project_id)
    ids = p.admin_project_ids()
    if ids is not None and proj.id not in ids:
        raise AppError("forbidden")
    settings.put_project(db, proj.id, {"intake.override_global": bool(enabled)}, p.id)
    return bool(enabled)


# ---------------------------------------------------------------------------
# review console
# ---------------------------------------------------------------------------

def list_review_queue(db: Session, p: Principal, page=1, page_size=50):
    if not (p.any_admin() or p.teams()):
        raise AppError("forbidden")
    q = select(InboundMessage).where(InboundMessage.status.in_(("NEEDS_REVIEW", "FAILED", "AWAITING_INFO")))
    q = q.order_by(InboundMessage.received_at.desc(), InboundMessage.id.desc())
    return paginate(db, q, page, page_size, None, None, [InboundMessage.received_at.desc(), InboundMessage.id.desc()])


def list_assessment_mismatches(db: Session, p: Principal, limit: int = 50) -> list[dict]:
    if not (p.any_admin() or p.teams()):
        raise AppError("forbidden")
    from ..models import TicketEvent
    rows = list(db.scalars(
        select(TicketEvent).where(TicketEvent.type == "assessment")
        .order_by(TicketEvent.id.desc()).limit(limit * 3)
    ))
    out = []
    for ev in rows:
        mismatches = (ev.data or {}).get("mismatches") or []
        if not mismatches:
            continue
        t = db.get(Ticket, ev.ticket_id)
        if t is None:
            continue
        out.append({
            "event_id": ev.id, "ticket_id": t.id, "title": t.title,
            "project_id": t.project_id, "mismatches": mismatches,
            "notes": (ev.data or {}).get("notes") or [], "created_at": ev.created_at,
        })
        if len(out) >= limit:
            break
    return out


def get_inbound(db: Session, p: Principal, mid: int) -> InboundMessage:
    if not (p.any_admin() or p.teams()):
        raise AppError("forbidden")
    return get_or_404(db, InboundMessage, mid)


def dispose(db: Session, p: Principal, mid: int, action: str, note: str | None = None,
            overrides: dict | None = None) -> InboundMessage:
    """action: discard | reprocess | create"""
    msg = get_inbound(db, p, mid)
    msg.reviewed_by_id = p.id
    msg.reviewed_at = clock.now()
    msg.review_note = (note or "")[:2000] or None
    overrides = overrides or {}

    if action == "discard":
        msg.status = "DISCARDED"
        msg.review_reason = None
        return msg

    if action == "reprocess":
        msg.status = "RECEIVED"
        msg.review_reason = None
        msg.intent = None
        msg.is_abusive = False
        msg.intent_confidence = None
        msg.fields_ok = None
        msg.missing_fields = None
        msg.extracted_fields = None
        msg.routing_confidence = None
        msg.classification_outcome = None
        msg.classification_flags = None
        msg.classification_trace = None
        msg.route_candidates = None
        msg.route_passed = None
        return msg

    if action == "create":
        if overrides.get("project_id"):
            msg.project_id = int(overrides["project_id"])
        if overrides.get("ticket_type_id"):
            msg.ticket_type_id = int(overrides["ticket_type_id"])
        if overrides.get("priority_id"):
            msg.priority_id = int(overrides["priority_id"])
        if "extracted_fields" in overrides and isinstance(overrides["extracted_fields"], dict):
            msg.extracted_fields = overrides["extracted_fields"]
        if not msg.project_id or not msg.ticket_type_id:
            raise AppError("validation_failed", fields={"project_id": "project and ticket type required"})
        fields_ok, missing, clean = intake_engine.validate_fields(db, msg.ticket_type_id, msg.extracted_fields)
        msg.extracted_fields = clean
        msg.fields_ok = fields_ok
        msg.missing_fields = missing
        title = (msg.subject or "Email request")[:200]
        description = (msg.body_raw or "")[:10000]
        if not fields_ok:
            raise AppError("validation_failed", fields={"missing_fields": ", ".join(missing)})
        return intake_engine.create_from_inbound(db, msg, title=title, description=description)

    raise AppError("validation_failed", fields={"action": "discard, reprocess or create"})


def status_counts(db: Session, p: Principal) -> dict:
    if not (p.any_admin() or p.is_platform_admin):
        raise AppError("forbidden")
    rows = db.execute(select(InboundMessage.status, func.count()).group_by(InboundMessage.status)).all()
    return {status: count for status, count in rows}
