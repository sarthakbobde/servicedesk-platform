"""Auto-ticket intake: Module A extract, Module B classify/create, review, assess."""
from datetime import datetime, timezone

from sqlalchemy import select

from ticketing import settings
from ticketing.models import InboundMessage, LlmRun, Ticket, User
from ticketing.permissions import load_principal
from ticketing.providers import gemini, gemini_decision, mailbox_imap
from ticketing.providers.mailbox_imap import RawMail
from ticketing.services import intake_admin, intake_engine, intake_ingest
from ticketing.services.intake_engine import process_claimed
from ticketing.services.tickets import create_ticket


def _admin(db):
    return db.scalar(select(User).where(User.email == "root@example.com"))


def _mail(**kw):
    base = dict(
        external_message_id="<msg-1@example.com>",
        in_reply_to=None,
        sender_email="alice@example.com",
        sender_display_name="Alice",
        subject="Printer is broken",
        body_text="Please help. My email is alice@example.com and phone 555-123-4567.",
        received_at=datetime(2026, 11, 16, 10, 5, tzinfo=timezone.utc),
        headers={"From": "Alice <alice@example.com>", "Message-ID": "<msg-1@example.com>"},
        has_attachments=False,
    )
    base.update(kw)
    return RawMail(**base)


def test_pii_mask_and_ingest_dedupe(f):
    masked, mapping = intake_ingest.mask_text("Contact me at bob@x.com or 555-000-1111")
    assert "[EMAIL_1]" in masked
    assert "[PHONE_1]" in masked
    assert mapping["[EMAIL_1]"] == "bob@x.com"

    msg = intake_ingest.ingest_raw(f.db, _mail())
    f.db.commit()
    assert msg is not None
    assert msg.status == "RECEIVED"
    assert "[EMAIL_1]" in msg.body_masked
    assert "alice@example.com" in msg.body_raw
    assert msg.sender_email == "alice@example.com"

    dup = intake_ingest.ingest_raw(f.db, _mail())
    f.db.commit()
    assert dup is None


def test_pipeline_create_ticket_happy_path(f):
    org = f.internal_org()
    proj = f.project(org, "RPT", "Reports")
    team = f.team(proj)
    tt = f.ticket_type(proj, team, "Hardware")
    admin = _admin(f.db)
    p = load_principal(f.db, admin)
    settings.put_global(f.db, {"intake.project_allowlist": str(proj.id), "intake.system_user_id": admin.id}, admin.id)
    intake_admin.create_rule(f.db, p, tt.id, {
        "field_key": "asset_tag", "label": "Asset tag", "data_type": "TEXT", "is_mandatory": True,
    })
    f.db.commit()

    gemini_decision.set_classify_fn(lambda body, subject: {
        "intent": "VALID_ISSUE", "is_abusive": False, "confidence": 0.95, "model": "test-decision",
    })
    gemini.set_extract_fn(lambda ctx: {
        "project_id": proj.id, "ticket_type_id": tt.id,
        "priority_id": f.priority("Medium").id, "title": "Printer down",
        "description": "Needs fix", "extracted_fields": {"asset_tag": "A-100"},
        "routing_confidence": 0.9,
    })
    try:
        msg = intake_ingest.ingest_raw(f.db, _mail(external_message_id="<happy@ex.com>"))
        f.db.commit()
        claimed = intake_ingest.claim_received(f.db)
        assert len(claimed) == 1
        stats = process_claimed(f.db, claimed)
        f.db.commit()
        assert stats["extracted"] == 1
        msg = f.db.get(InboundMessage, msg.id)
        assert msg.status == "TICKET_CREATED"
        assert msg.ticket_id is not None
        t = f.db.get(Ticket, msg.ticket_id)
        assert t.origin == "AUTOMATED"
        assert t.custom_fields["asset_tag"] == "A-100"
        assert f.db.scalar(select(LlmRun).where(LlmRun.inbound_message_id == msg.id, LlmRun.stage == "CLASSIFY"))
        assert f.db.scalar(select(LlmRun).where(LlmRun.inbound_message_id == msg.id, LlmRun.stage == "EXTRACT"))
    finally:
        gemini_decision.set_classify_fn(None)
        gemini.set_extract_fn(None)


def test_noise_discarded_without_extract(f):
    gemini_decision.set_classify_fn(lambda body, subject: {
        "intent": "SPAM", "is_abusive": False, "confidence": 0.99,
    })
    gemini.set_extract_fn(lambda ctx: (_ for _ in ()).throw(AssertionError("extract should not run")))
    try:
        msg = intake_ingest.ingest_raw(f.db, _mail(external_message_id="<spam@ex.com>", body_text="Buy crypto now"))
        f.db.commit()
        claimed = intake_ingest.claim_received(f.db)
        process_claimed(f.db, claimed)
        f.db.commit()
        msg = f.db.get(InboundMessage, msg.id)
        assert msg.status == "DISCARDED"
        assert not f.db.scalar(select(LlmRun.id).where(LlmRun.inbound_message_id == msg.id, LlmRun.stage == "EXTRACT"))
    finally:
        gemini_decision.set_classify_fn(None)
        gemini.set_extract_fn(None)


def test_missing_fields_awaiting_info(f):
    org = f.internal_org()
    proj = f.project(org, "OPS", "Ops")
    team = f.team(proj)
    tt = f.ticket_type(proj, team, "Access")
    admin = _admin(f.db)
    p = load_principal(f.db, admin)
    settings.put_global(f.db, {"intake.project_allowlist": str(proj.id), "intake.system_user_id": admin.id}, admin.id)
    intake_admin.create_rule(f.db, p, tt.id, {
        "field_key": "employee_id", "label": "Employee ID", "data_type": "TEXT", "is_mandatory": True,
    })
    f.db.commit()
    gemini_decision.set_classify_fn(lambda body, subject: {
        "intent": "VALID_ISSUE", "is_abusive": False, "confidence": 0.9,
    })
    gemini.set_extract_fn(lambda ctx: {
        "project_id": proj.id, "ticket_type_id": tt.id, "priority_id": f.priority("Low").id,
        "title": "Need access", "description": "Please", "extracted_fields": {},
        "routing_confidence": 0.9,
    })
    try:
        msg = intake_ingest.ingest_raw(f.db, _mail(external_message_id="<miss@ex.com>"))
        f.db.commit()
        claimed = intake_ingest.claim_received(f.db)
        process_claimed(f.db, claimed)
        f.db.commit()
        msg = f.db.get(InboundMessage, msg.id)
        assert msg.status == "AWAITING_INFO"
        assert "employee_id" in (msg.missing_fields or [])
    finally:
        gemini_decision.set_classify_fn(None)
        gemini.set_extract_fn(None)


def test_review_dispose_create(f):
    org = f.internal_org()
    proj = f.project(org, "HR", "HR")
    team = f.team(proj)
    tt = f.ticket_type(proj, team, "Onboarding")
    admin = _admin(f.db)
    p = load_principal(f.db, admin)
    settings.put_global(f.db, {"intake.system_user_id": admin.id}, admin.id)
    msg = intake_ingest.ingest_raw(f.db, _mail(external_message_id="<rev@ex.com>"))
    msg.status = "NEEDS_REVIEW"
    msg.review_reason = "UNCERTAIN_INTENT"
    msg.project_id = proj.id
    msg.ticket_type_id = tt.id
    msg.priority_id = f.priority("Medium").id
    msg.extracted_fields = {}
    msg.fields_ok = True
    msg.missing_fields = []
    f.db.commit()
    out = intake_admin.dispose(f.db, p, msg.id, "create", note="looks fine")
    f.db.commit()
    assert out.status == "TICKET_CREATED"
    assert out.ticket_id is not None


def test_assess_manual_ticket_flags(f):
    org = f.internal_org()
    proj = f.project(org, "IT", "IT")
    team = f.team(proj)
    tt = f.ticket_type(proj, team, "Incident")
    admin = _admin(f.db)
    p = load_principal(f.db, admin)
    settings.put_global(f.db, {"intake.assess_manual_tickets": True}, admin.id)
    f.db.commit()
    gemini.set_assess_fn(lambda ctx: {
        "team_ok": False, "assignee_ok": True, "priority_ok": False,
        "notes": ["priority too low"], "suggested_priority_id": f.priority("High").id,
        "suggested_team_id": None,
    })
    try:
        t, _ = create_ticket(f.db, p, {
            "project_id": proj.id, "type_id": tt.id, "title": "VPN down", "description": "Cannot connect",
        }, source="PORTAL", skip_assess=True)
        f.db.commit()
        result = intake_engine.assess_ticket(f.db, t.id)
        f.db.commit()
        assert result.get("ok") is True, result
        t = f.db.get(Ticket, t.id)
        assert t.custom_fields and "_assessment" in t.custom_fields
        assert "priority_flagged" in t.custom_fields["_assessment"]["mismatches"]
    finally:
        gemini.set_assess_fn(None)
        settings.put_global(f.db, {"intake.assess_manual_tickets": False}, admin.id)
        f.db.commit()


def test_parse_email_bytes():
    raw = b"""From: Bob <bob@example.com>\r
To: help@example.com\r
Subject: Hello\r
Message-ID: <abc@example.com>\r
Content-Type: text/plain; charset=utf-8\r
\r
Body line\r
"""
    mail = mailbox_imap.parse_bytes(raw)
    assert mail.sender_email == "bob@example.com"
    assert mail.subject == "Hello"
    assert "Body line" in mail.body_text


def test_decisions_noul_is_probability_not_bool():
    """Decisions API returns noul as P(yes); tiny values must not become True via bool()."""
    low = gemini_decision._map_result({
        "answers": {
            "intent": {"type": "choice", "choice": "valid_issue", "confidence": 0.99},
            "is_abusive": {"type": "noul", "noul": 0.01, "confidence": 0.99},
        },
        "usage": {},
    }, "test")
    assert low.intent == "VALID_ISSUE"
    assert low.is_abusive is False

    # Below auto-action threshold stays false even if above 0.5.
    mid = gemini_decision._map_result({
        "answers": {
            "intent": {"type": "choice", "choice": "valid_issue", "confidence": 0.9},
            "is_abusive": {"type": "noul", "noul": 0.65, "confidence": 0.65},
        },
        "usage": {},
    }, "test")
    assert mid.is_abusive is False

    high = gemini_decision._map_result({
        "answers": {
            "intent": {"type": "choice", "choice": "valid_issue", "confidence": 0.9},
            "is_abusive": {"type": "noul", "noul": 0.92, "confidence": 0.92},
        },
        "usage": {},
    }, "test")
    assert high.is_abusive is True


def test_config_rules_one_candidate_continues(f):
    from ticketing.models import IntakeCheckRule

    org = f.internal_org()
    proj = f.project(org, "CFG", "Config")
    team = f.team(proj)
    tt = f.ticket_type(proj, team, "Hardware")
    admin = _admin(f.db)
    p = load_principal(f.db, admin)
    settings.put_global(f.db, {
        "intake.project_allowlist": str(proj.id),
        "intake.system_user_id": admin.id,
        "intake.classification_engine": "CONFIG_RULES",
    }, admin.id)
    # Seeded deferred globals may already exist; ensure intent/abuse exist.
    if not f.db.scalar(select(IntakeCheckRule.id).where(IntakeCheckRule.code == "intent")):
        intake_admin.create_check_rule(f.db, p, {
            "scope_type": "GLOBAL", "code": "intent", "display_name": "Intent",
            "decision_type": "CHOICE", "polarity": "INCLUDE", "allow_override": True,
            "sort_order": 10, "on_match_action": "CONTINUE", "on_mismatch_action": "NEEDS_REVIEW",
            "review_reason_code": "UNCERTAIN_INTENT",
            "config_json": {
                "pass_choices": ["valid_issue"], "min_confidence": 0.5,
                "criteria": {"valid_issue": "ok", "spam": "no"},
            },
        })
    gemini.set_route_fn(lambda ctx: {
        "candidates": [{"project_id": proj.id, "ticket_type_id": tt.id, "team_id": team.id, "confidence": 0.9}],
    })
    gemini_decision.set_decide_batch_fn(lambda shared, questions: {
        "answers": {
            "intent": {"type": "choice", "choice": "valid_issue", "confidence": 0.95},
            "is_abusive": {"type": "noul", "noul": 0.05, "confidence": 0.9},
        },
        "finish_status": "SUCCESS",
        "model": "test-batch",
    })
    gemini.set_extract_fn(lambda ctx: {
        "project_id": proj.id, "ticket_type_id": tt.id, "priority_id": f.priority("Medium").id,
        "title": "Printer", "description": "Broken", "extracted_fields": {},
        "routing_confidence": 0.9,
    })
    try:
        msg = intake_ingest.ingest_raw(f.db, _mail(external_message_id="<cfg1@ex.com>"))
        f.db.commit()
        claimed = intake_ingest.claim_received(f.db)
        stats = process_claimed(f.db, claimed)
        f.db.commit()
        msg = f.db.get(InboundMessage, msg.id)
        assert stats["extracted"] == 1
        assert msg.status == "TICKET_CREATED"
        assert msg.classification_outcome == "CONTINUE_EXTRACT"
        assert len(msg.route_passed or []) == 1
        assert f.db.scalar(select(LlmRun).where(
            LlmRun.inbound_message_id == msg.id, LlmRun.stage == "ROUTE"))
        assert f.db.scalar(select(LlmRun).where(
            LlmRun.inbound_message_id == msg.id, LlmRun.stage == "CLASSIFY_TEAM_1"))
    finally:
        gemini.set_route_fn(None)
        gemini_decision.set_decide_batch_fn(None)
        gemini.set_extract_fn(None)
        settings.put_global(f.db, {"intake.classification_engine": "LEGACY_HARDCODED"}, admin.id)
        f.db.commit()


def test_config_rules_ambiguous_route(f):
    org = f.internal_org()
    proj = f.project(org, "AMB", "Ambiguous")
    team_a = f.team(proj, name="Network")
    team_b = f.team(proj, name="Endpoints")
    tt_a = f.ticket_type(proj, team_a, "Net issue")
    tt_b = f.ticket_type(proj, team_b, "Endpoint issue")
    admin = _admin(f.db)
    settings.put_global(f.db, {
        "intake.project_allowlist": str(proj.id),
        "intake.system_user_id": admin.id,
        "intake.classification_engine": "CONFIG_RULES",
    }, admin.id)
    f.db.commit()
    gemini.set_route_fn(lambda ctx: {
        "candidates": [
            {"project_id": proj.id, "ticket_type_id": tt_a.id, "team_id": team_a.id, "confidence": 0.8},
            {"project_id": proj.id, "ticket_type_id": tt_b.id, "team_id": team_b.id, "confidence": 0.75},
        ],
    })
    gemini_decision.set_decide_batch_fn(lambda shared, questions: {
        "answers": {
            "intent": {"type": "choice", "choice": "valid_issue", "confidence": 0.9},
            "is_abusive": {"type": "noul", "noul": 0.02, "confidence": 0.9},
        },
        "finish_status": "SUCCESS",
        "model": "test-batch",
    })
    gemini.set_extract_fn(lambda ctx: (_ for _ in ()).throw(AssertionError("extract should not run")))
    try:
        msg = intake_ingest.ingest_raw(f.db, _mail(external_message_id="<amb@ex.com>"))
        f.db.commit()
        claimed = intake_ingest.claim_received(f.db)
        process_claimed(f.db, claimed)
        f.db.commit()
        msg = f.db.get(InboundMessage, msg.id)
        assert msg.status == "NEEDS_REVIEW"
        assert msg.review_reason == "AMBIGUOUS_ROUTE"
        assert len(msg.route_passed or []) == 2
        assert msg.classification_outcome == "NEEDS_REVIEW"
    finally:
        gemini.set_route_fn(None)
        gemini_decision.set_decide_batch_fn(None)
        gemini.set_extract_fn(None)
        settings.put_global(f.db, {"intake.classification_engine": "LEGACY_HARDCODED"}, admin.id)
        f.db.commit()


def test_config_rules_locked_global_discards(f):
    from ticketing.models import IntakeCheckRule

    org = f.internal_org()
    proj = f.project(org, "LCK", "Locked")
    team = f.team(proj)
    f.ticket_type(proj, team, "Hardware")
    admin = _admin(f.db)
    p = load_principal(f.db, admin)
    settings.put_global(f.db, {
        "intake.project_allowlist": str(proj.id),
        "intake.system_user_id": admin.id,
        "intake.classification_engine": "CONFIG_RULES",
    }, admin.id)
    intake_admin.create_check_rule(f.db, p, {
        "scope_type": "GLOBAL", "code": "locked_spam", "display_name": "Locked spam",
        "decision_type": "BOOL", "polarity": "EXCLUDE", "allow_override": False,
        "sort_order": 5, "on_match_action": "DISCARD", "on_mismatch_action": "CONTINUE",
        "config_json": {
            "instructions": "Is this spam?",
            "true_description": "spam", "false_description": "not spam", "noul_threshold": 0.8,
        },
    })
    f.db.commit()
    gemini.set_route_fn(lambda ctx: (_ for _ in ()).throw(AssertionError("route should not run")))
    gemini_decision.set_decide_batch_fn(lambda shared, questions: {
        "answers": {"locked_spam": {"type": "noul", "noul": 0.95, "confidence": 0.95}},
        "finish_status": "SUCCESS", "model": "test-batch",
    })
    try:
        msg = intake_ingest.ingest_raw(f.db, _mail(external_message_id="<lck@ex.com>"))
        f.db.commit()
        process_claimed(f.db, intake_ingest.claim_received(f.db))
        f.db.commit()
        msg = f.db.get(InboundMessage, msg.id)
        assert msg.status == "DISCARDED"
        assert msg.classification_outcome == "DISCARDED"
        assert f.db.scalar(select(LlmRun).where(
            LlmRun.inbound_message_id == msg.id, LlmRun.stage == "CLASSIFY_LOCKED"))
        assert not f.db.scalar(select(LlmRun.id).where(
            LlmRun.inbound_message_id == msg.id, LlmRun.stage == "ROUTE"))
    finally:
        gemini.set_route_fn(None)
        gemini_decision.set_decide_batch_fn(None)
        settings.put_global(f.db, {"intake.classification_engine": "LEGACY_HARDCODED"}, admin.id)
        f.db.commit()


def test_config_rules_zero_candidates(f):
    org = f.internal_org()
    proj = f.project(org, "ZRO", "Zero")
    team = f.team(proj)
    f.ticket_type(proj, team, "Hardware")
    admin = _admin(f.db)
    settings.put_global(f.db, {
        "intake.project_allowlist": str(proj.id),
        "intake.system_user_id": admin.id,
        "intake.classification_engine": "CONFIG_RULES",
    }, admin.id)
    f.db.commit()
    gemini.set_route_fn(lambda ctx: {"candidates": []})
    gemini_decision.set_decide_batch_fn(lambda shared, questions: {
        "answers": {
            "intent": {"type": "choice", "choice": "valid_issue", "confidence": 0.9},
            "is_abusive": {"type": "noul", "noul": 0.02, "confidence": 0.9},
        },
        "finish_status": "SUCCESS", "model": "test-batch",
    })
    try:
        msg = intake_ingest.ingest_raw(f.db, _mail(external_message_id="<zro@ex.com>"))
        f.db.commit()
        process_claimed(f.db, intake_ingest.claim_received(f.db))
        f.db.commit()
        msg = f.db.get(InboundMessage, msg.id)
        assert msg.status == "NEEDS_REVIEW"
        assert msg.review_reason == "ROUTING_UNRESOLVED"
        assert msg.classification_outcome == "NEEDS_REVIEW"
        assert (msg.route_candidates or []) == []
    finally:
        gemini.set_route_fn(None)
        gemini_decision.set_decide_batch_fn(None)
        settings.put_global(f.db, {"intake.classification_engine": "LEGACY_HARDCODED"}, admin.id)
        f.db.commit()


def test_config_rules_project_override_disables_deferred(f):
    from ticketing.models import IntakeCheckRule

    org = f.internal_org()
    proj = f.project(org, "OVR", "Override")
    team = f.team(proj)
    tt = f.ticket_type(proj, team, "Hardware")
    admin = _admin(f.db)
    p = load_principal(f.db, admin)
    settings.put_global(f.db, {
        "intake.project_allowlist": str(proj.id),
        "intake.system_user_id": admin.id,
        "intake.classification_engine": "CONFIG_RULES",
        "intake.allow_global_override": True,
    }, admin.id)
    settings.put_project(f.db, proj.id, {"intake.override_global": True}, admin.id)
    intent = f.db.scalar(select(IntakeCheckRule).where(
        IntakeCheckRule.code == "intent", IntakeCheckRule.scope_type == "GLOBAL",
        IntakeCheckRule.overrides_rule_id.is_(None)))
    assert intent is not None
    intake_admin.create_check_rule(f.db, p, {
        "scope_type": "PROJECT", "scope_id": proj.id, "code": "intent_off",
        "display_name": "Disable intent", "decision_type": "CHOICE", "polarity": "INCLUDE",
        "sort_order": 10, "on_match_action": "CONTINUE", "on_mismatch_action": "CONTINUE",
        "overrides_rule_id": intent.id, "override_mode": "DISABLE",
        "config_json": {},
    })
    # Keep abuse so the team batch is non-empty.
    f.db.commit()
    seen_codes = []

    def _batch(shared, questions):
        seen_codes.append(sorted(questions.keys()))
        answers = {}
        for key in questions:
            if questions[key].get("type") == "noul":
                answers[key] = {"type": "noul", "noul": 0.05, "confidence": 0.9}
            else:
                answers[key] = {"type": "choice", "choice": "valid_issue", "confidence": 0.9}
        return {"answers": answers, "finish_status": "SUCCESS", "model": "test-batch"}

    gemini.set_route_fn(lambda ctx: {
        "candidates": [{"project_id": proj.id, "ticket_type_id": tt.id, "team_id": team.id, "confidence": 0.9}],
    })
    gemini_decision.set_decide_batch_fn(_batch)
    gemini.set_extract_fn(lambda ctx: {
        "project_id": proj.id, "ticket_type_id": tt.id, "priority_id": f.priority("Medium").id,
        "title": "Override ok", "description": "ok", "extracted_fields": {}, "routing_confidence": 0.9,
    })
    try:
        msg = intake_ingest.ingest_raw(f.db, _mail(external_message_id="<ovr@ex.com>"))
        f.db.commit()
        process_claimed(f.db, intake_ingest.claim_received(f.db))
        f.db.commit()
        msg = f.db.get(InboundMessage, msg.id)
        assert msg.status == "TICKET_CREATED"
        # Team batch must not ask intent (disabled by project override).
        team_batches = [codes for codes in seen_codes if "intent" in codes or "is_abusive" in codes]
        assert team_batches, seen_codes
        assert all("intent" not in codes for codes in team_batches), seen_codes
        assert any("is_abusive" in codes for codes in team_batches), seen_codes
    finally:
        gemini.set_route_fn(None)
        gemini_decision.set_decide_batch_fn(None)
        gemini.set_extract_fn(None)
        settings.put_global(f.db, {
            "intake.classification_engine": "LEGACY_HARDCODED",
            "intake.allow_global_override": True,
        }, admin.id)
        f.db.commit()


def test_hybrid_uses_config_when_global_rules_exist(f):
    from ticketing.services import intake_checks

    admin = _admin(f.db)
    settings.put_global(f.db, {"intake.classification_engine": "HYBRID"}, admin.id)
    f.db.commit()
    assert intake_checks.engine_mode(f.db) == "CONFIG_RULES"
    settings.put_global(f.db, {"intake.classification_engine": "LEGACY_HARDCODED"}, admin.id)
    f.db.commit()
    assert intake_checks.engine_mode(f.db) == "LEGACY_HARDCODED"


def test_check_rule_admin_crud(f):
    admin = _admin(f.db)
    p = load_principal(f.db, admin)
    row = intake_admin.create_check_rule(f.db, p, {
        "scope_type": "GLOBAL", "code": "custom_flag", "display_name": "Custom flag",
        "decision_type": "BOOL", "polarity": "INCLUDE", "allow_override": True,
        "sort_order": 50, "on_match_action": "SET_FLAG", "on_mismatch_action": "CONTINUE",
        "config_json": {"instructions": "Mark VIP?", "flag_name": "vip"},
    })
    f.db.commit()
    assert row.id
    updated = intake_admin.update_check_rule(f.db, p, row.id, {
        "display_name": "VIP flag", "sort_order": 55, "allow_override": False, "is_active": True,
    })
    f.db.commit()
    assert updated.display_name == "VIP flag"
    assert updated.sort_order == 55
    assert updated.allow_override is False
    rows = intake_admin.list_check_rules(f.db, p, scope_type="GLOBAL")
    assert any(r.code == "custom_flag" for r in rows)
