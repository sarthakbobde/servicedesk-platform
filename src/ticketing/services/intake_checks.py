"""Configurable Gemini Decision classification: 1 locked-global batch + route + N team batches."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import settings
from ..config import get_config
from ..models import InboundMessage, IntakeCheckRule, TicketType
from ..providers import gemini, gemini_decision

ACTIONS = {"CONTINUE", "DISCARD", "NEEDS_REVIEW", "SET_FLAG"}
NOISE_INTENTS = {"SPAM", "ADVERTISEMENT", "PROMPT_INJECTION", "NOISE"}
_INTENT_MAP = {
    "valid_issue": "VALID_ISSUE",
    "spam": "SPAM",
    "advertisement": "ADVERTISEMENT",
    "prompt_injection": "PROMPT_INJECTION",
    "noise": "NOISE",
    "uncertain": "UNCERTAIN",
}


@dataclass
class EffectiveRule:
    id: int | None
    code: str
    display_name: str
    decision_type: str
    polarity: str
    config_json: dict
    on_match_action: str
    on_mismatch_action: str
    review_reason_code: str | None
    sort_order: int
    source: str  # LOCKED | DEFERRED | OVERRIDE | LOCAL
    base_rule_id: int | None = None


@dataclass
class BatchApplyResult:
    outcome: str  # CONTINUE | DISCARD | NEEDS_REVIEW | FAILED
    review_reason: str | None = None
    flags: dict = field(default_factory=dict)
    trace: list = field(default_factory=list)
    intent: str | None = None
    is_abusive: bool | None = None
    intent_confidence: float | None = None


def engine_mode(db: Session) -> str:
    mode = str(settings.get(db, "intake.classification_engine") or "LEGACY_HARDCODED")
    if mode == "HYBRID":
        has_rules = db.scalar(select(IntakeCheckRule.id).where(
            IntakeCheckRule.scope_type == "GLOBAL", IntakeCheckRule.is_active.is_(True)).limit(1))
        return "CONFIG_RULES" if has_rules else "LEGACY_HARDCODED"
    return mode


def _as_effective(row: IntakeCheckRule, source: str, *, config=None, match=None, mismatch=None,
                  reason=None) -> EffectiveRule:
    return EffectiveRule(
        id=row.id,
        code=row.code,
        display_name=row.display_name,
        decision_type=row.decision_type,
        polarity=row.polarity,
        config_json=deepcopy(config if config is not None else (row.config_json or {})),
        on_match_action=match or row.on_match_action,
        on_mismatch_action=mismatch or row.on_mismatch_action,
        review_reason_code=reason if reason is not None else row.review_reason_code,
        sort_order=row.sort_order,
        source=source,
        base_rule_id=row.id,
    )


def load_locked_globals(db: Session) -> list[EffectiveRule]:
    rows = list(db.scalars(
        select(IntakeCheckRule).where(
            IntakeCheckRule.scope_type == "GLOBAL",
            IntakeCheckRule.is_active.is_(True),
            IntakeCheckRule.allow_override.is_(False),
            IntakeCheckRule.overrides_rule_id.is_(None),
        ).order_by(IntakeCheckRule.sort_order, IntakeCheckRule.id)
    ))
    return [_as_effective(r, "LOCKED") for r in rows]


def load_deferred_globals(db: Session) -> list[IntakeCheckRule]:
    return list(db.scalars(
        select(IntakeCheckRule).where(
            IntakeCheckRule.scope_type == "GLOBAL",
            IntakeCheckRule.is_active.is_(True),
            IntakeCheckRule.allow_override.is_(True),
            IntakeCheckRule.overrides_rule_id.is_(None),
        ).order_by(IntakeCheckRule.sort_order, IntakeCheckRule.id)
    ))


def resolve_candidate_stack(db: Session, project_id: int, team_id: int | None) -> list[EffectiveRule]:
    deferred = load_deferred_globals(db)
    allow_master = bool(settings.get(db, "intake.allow_global_override"))
    override_local = bool(settings.get(db, "intake.override_global", project_id))
    use_overrides = allow_master and override_local

    override_rows = []
    if use_overrides and deferred:
        ids = [r.id for r in deferred]
        q = select(IntakeCheckRule).where(
            IntakeCheckRule.is_active.is_(True),
            IntakeCheckRule.overrides_rule_id.in_(ids),
            IntakeCheckRule.scope_type.in_(("PROJECT", "TEAM")),
        )
        override_rows = list(db.scalars(q))
    # TEAM override beats PROJECT for the same global rule.
    by_base: dict[int, IntakeCheckRule] = {}
    for ov in override_rows:
        if ov.scope_type == "PROJECT" and ov.scope_id != project_id:
            continue
        if ov.scope_type == "TEAM" and (team_id is None or ov.scope_id != team_id):
            continue
        cur = by_base.get(ov.overrides_rule_id)
        if cur is None or (cur.scope_type == "PROJECT" and ov.scope_type == "TEAM"):
            by_base[ov.overrides_rule_id] = ov

    stack: list[EffectiveRule] = []
    for g in deferred:
        ov = by_base.get(g.id) if use_overrides else None
        if ov is None:
            stack.append(_as_effective(g, "DEFERRED"))
            continue
        mode = ov.override_mode or "REPLACE_ALL"
        if mode == "DISABLE":
            continue
        if mode == "REPLACE_CONFIG":
            stack.append(_as_effective(g, "OVERRIDE", config=ov.config_json or {}))
        elif mode == "REPLACE_ACTIONS":
            stack.append(_as_effective(
                g, "OVERRIDE", match=ov.on_match_action, mismatch=ov.on_mismatch_action,
                reason=ov.review_reason_code))
        else:  # REPLACE_ALL
            stack.append(EffectiveRule(
                id=ov.id, code=g.code, display_name=ov.display_name or g.display_name,
                decision_type=ov.decision_type or g.decision_type, polarity=ov.polarity or g.polarity,
                config_json=deepcopy(ov.config_json or {}),
                on_match_action=ov.on_match_action, on_mismatch_action=ov.on_mismatch_action,
                review_reason_code=ov.review_reason_code, sort_order=ov.sort_order or g.sort_order,
                source="OVERRIDE", base_rule_id=g.id,
            ))

    locals_q = select(IntakeCheckRule).where(
        IntakeCheckRule.is_active.is_(True),
        IntakeCheckRule.overrides_rule_id.is_(None),
        (
            ((IntakeCheckRule.scope_type == "PROJECT") & (IntakeCheckRule.scope_id == project_id))
            | ((IntakeCheckRule.scope_type == "TEAM") & (IntakeCheckRule.scope_id == team_id))
            if team_id is not None else
            ((IntakeCheckRule.scope_type == "PROJECT") & (IntakeCheckRule.scope_id == project_id))
        ),
    ).order_by(IntakeCheckRule.sort_order, IntakeCheckRule.id)
    for row in db.scalars(locals_q):
        stack.append(_as_effective(row, "LOCAL"))

    stack.sort(key=lambda r: (r.sort_order, r.code))
    return stack


def questions_from_rules(rules: list[EffectiveRule]) -> dict:
    out = {}
    for r in rules:
        cfg = r.config_json or {}
        if r.decision_type == "BOOL":
            out[r.code] = {
                "type": "noul",
                "instructions": cfg.get("instructions") or r.display_name,
                "criteria": {
                    "true_description": cfg.get("true_description") or "Yes / true for this check.",
                    "false_description": cfg.get("false_description") or "No / false for this check.",
                },
            }
        else:
            out[r.code] = {
                "type": "choice",
                "instructions": cfg.get("instructions") or r.display_name,
                "criteria": cfg.get("criteria") or {"uncertain": "Not enough signal."},
            }
    return out


def rule_hit(rule: EffectiveRule, answers: dict) -> tuple[bool, dict]:
    ans = answers.get(rule.code) or {}
    cfg = rule.config_json or {}
    if rule.decision_type == "BOOL":
        thr = float(cfg.get("noul_threshold") or gemini_decision._ABUSE_NOUL_THRESHOLD)
        hit = gemini_decision.noul_is_true(ans.get("noul"), thr)
        return hit, ans
    choice = str(ans.get("choice") or "").lower()
    pass_choices = [str(c).lower() for c in (cfg.get("pass_choices") or [])]
    if not pass_choices:
        pass_choices = [str(c).lower() for c in (cfg.get("criteria") or {}).keys()]
    conf = ans.get("confidence")
    if conf is None:
        probs = ans.get("probabilities") or {}
        if isinstance(probs, dict) and choice in probs:
            conf = probs[choice]
        else:
            conf = 0.0
    min_conf = float(cfg.get("min_confidence") or 0.0)
    hit = bool(choice) and choice in pass_choices and float(conf or 0.0) >= min_conf
    return hit, ans


def apply_batch(rules: list[EffectiveRule], answers: dict, *, phase: str,
                flags: dict | None = None) -> BatchApplyResult:
    flags = dict(flags or {})
    trace = []
    intent = None
    is_abusive = None
    intent_confidence = None
    for rule in rules:
        hit, detail = rule_hit(rule, answers)
        action = rule.on_match_action if hit else rule.on_mismatch_action
        if action not in ACTIONS:
            action = "NEEDS_REVIEW"
        entry = {
            "phase": phase,
            "rule_id": rule.id,
            "code": rule.code,
            "source": rule.source,
            "hit": hit,
            "action": action,
            "answer": detail,
        }
        if rule.code == "intent" and detail.get("choice"):
            intent = _INTENT_MAP.get(str(detail["choice"]).lower(), "UNCERTAIN")
            intent_confidence = float(detail.get("confidence") or 0.5)
            entry["mapped_intent"] = intent
        if rule.code in ("is_abusive", "abuse"):
            thr = float((rule.config_json or {}).get("noul_threshold") or gemini_decision._ABUSE_NOUL_THRESHOLD)
            is_abusive = gemini_decision.noul_is_true(detail.get("noul"), thr)
            entry["mapped_abusive"] = is_abusive
        if action == "SET_FLAG":
            flag_name = (rule.config_json or {}).get("flag_name") or rule.code
            flags[flag_name] = True
            entry["flag"] = flag_name
            trace.append(entry)
            continue
        trace.append(entry)
        if action == "DISCARD":
            return BatchApplyResult(
                "DISCARD", rule.review_reason_code, flags, trace, intent, is_abusive, intent_confidence)
        if action == "NEEDS_REVIEW":
            reason = rule.review_reason_code or "RULE_FAIL"
            return BatchApplyResult(
                "NEEDS_REVIEW", reason, flags, trace, intent, is_abusive, intent_confidence)
    return BatchApplyResult("CONTINUE", None, flags, trace, intent, is_abusive, intent_confidence)


def _shared_input(msg: InboundMessage) -> str:
    return f"Subject: {msg.subject or ''}\n\n{msg.body_masked or ''}"


def _record_decision(db: Session, msg: InboundMessage, *, stage: str, batch: gemini_decision.BatchResult,
                     questions: dict) -> None:
    from . import intake_engine
    cfg = get_config()
    intake_engine.record_run(
        db,
        inbound_message_id=msg.id,
        ticket_id=msg.ticket_id,
        stage=stage,
        model=batch.model,
        prompt_version=cfg.intake_prompt_version,
        request_payload={"subject": msg.subject, "body_masked": msg.body_masked,
                         "provider": "gemini_decision", "questions": questions},
        response_payload=batch.raw,
        finish_status=batch.finish_status,
        prompt_tokens=batch.prompt_tokens,
        completion_tokens=batch.completion_tokens,
        latency_ms=batch.latency_ms,
        error_text=batch.error_text,
    )


def _run_decision_batch(db: Session, msg: InboundMessage, rules: list[EffectiveRule], *,
                        stage: str, phase: str, flags: dict | None = None) -> BatchApplyResult:
    from . import intake_engine
    if not rules:
        return BatchApplyResult("CONTINUE", None, dict(flags or {}), [], None, None, None)
    questions = questions_from_rules(rules)
    batch = None
    base = intake_engine.next_attempt_no(db, msg.id, stage)
    for _attempt in range(base, base + intake_engine.MAX_ATTEMPTS):
        batch = gemini_decision.decide_batch(_shared_input(msg), questions)
        _record_decision(db, msg, stage=stage, batch=batch, questions=questions)
        if batch.finish_status == "SUCCESS":
            break
        if batch.finish_status == "SAFETY_BLOCKED" or batch.finish_status not in intake_engine.RETRYABLE:
            return BatchApplyResult("NEEDS_REVIEW", "LLM_FAILED", dict(flags or {}), [{
                "phase": phase, "error": batch.finish_status, "detail": batch.error_text,
            }])
    if batch is None or batch.finish_status != "SUCCESS":
        return BatchApplyResult("FAILED", "LLM_FAILED", dict(flags or {}), [{
            "phase": phase, "error": (batch.finish_status if batch else "NONE"),
        }])
    return apply_batch(rules, batch.answers, phase=phase, flags=flags)


def _route_candidates(db: Session, msg: InboundMessage) -> tuple[list[dict], gemini.GeminiResult]:
    from . import intake_engine
    ctx = intake_engine.build_context(db, msg)
    result = None
    base = intake_engine.next_attempt_no(db, msg.id, "ROUTE")
    cfg = get_config()
    for attempt in range(base, base + intake_engine.MAX_ATTEMPTS):
        result = gemini.route(ctx)
        intake_engine.record_run(
            db,
            inbound_message_id=msg.id,
            ticket_id=msg.ticket_id,
            stage="ROUTE",
            model=result.model,
            prompt_version=cfg.intake_prompt_version,
            request_payload={"subject": msg.subject, "body_masked": msg.body_masked, "provider": "gemini_route"},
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
        if result.finish_status == "SAFETY_BLOCKED" or result.finish_status not in intake_engine.RETRYABLE:
            break
    if result is None or result.finish_status != "SUCCESS" or not result.data:
        return [], result
    raw = result.data.get("candidates") or []
    allow = intake_engine._allowlist_ids(db)
    types = {t["id"]: t for t in ctx.get("ticket_types") or []}
    out = []
    seen = set()
    for c in raw:
        try:
            tid = int(c.get("ticket_type_id"))
        except (TypeError, ValueError):
            continue
        meta = types.get(tid)
        if meta is None:
            continue
        pid = int(c.get("project_id") or meta["project_id"])
        if allow is not None and pid not in allow:
            continue
        if meta["project_id"] != pid:
            continue
        team_id = c.get("team_id") if c.get("team_id") is not None else meta.get("team_id")
        key = (pid, tid, team_id)
        if key in seen:
            continue
        seen.add(key)
        try:
            conf = float(c.get("confidence") or 0.5)
        except (TypeError, ValueError):
            conf = 0.5
        out.append({
            "project_id": pid,
            "ticket_type_id": tid,
            "team_id": team_id,
            "confidence": conf,
            "type_name": meta.get("name"),
        })
    return out, result


def classify_with_rules(db: Session, msg: InboundMessage) -> InboundMessage:
    """CONFIG_RULES path: Call 1 locked globals, route LLM, then N deferred+local batches."""
    trace: list = []
    flags: dict = {}
    msg.classification_flags = flags
    msg.classification_trace = trace
    msg.route_candidates = []
    msg.route_passed = []

    locked = load_locked_globals(db)
    locked_result = _run_decision_batch(
        db, msg, locked, stage="CLASSIFY_LOCKED", phase="locked_globals", flags=flags)
    trace.extend(locked_result.trace)
    flags.update(locked_result.flags)
    if locked_result.intent:
        msg.intent = locked_result.intent
    if locked_result.is_abusive is not None:
        msg.is_abusive = locked_result.is_abusive
    if locked_result.intent_confidence is not None:
        msg.intent_confidence = Decimal(str(round(locked_result.intent_confidence, 4)))
    if locked_result.outcome == "DISCARD":
        msg.status = "DISCARDED"
        msg.review_reason = None
        msg.classification_outcome = "DISCARDED"
        msg.classification_flags = flags
        msg.classification_trace = trace
        return msg
    if locked_result.outcome == "NEEDS_REVIEW":
        msg.status = "NEEDS_REVIEW"
        msg.review_reason = locked_result.review_reason or "RULE_FAIL"
        msg.classification_outcome = "NEEDS_REVIEW"
        msg.classification_flags = flags
        msg.classification_trace = trace
        return msg
    if locked_result.outcome == "FAILED":
        msg.status = "FAILED"
        msg.review_reason = "LLM_FAILED"
        msg.classification_outcome = "FAILED"
        msg.classification_flags = flags
        msg.classification_trace = trace
        return msg

    candidates, route_result = _route_candidates(db, msg)
    msg.route_candidates = candidates
    trace.append({
        "phase": "route",
        "candidate_count": len(candidates),
        "candidates": candidates,
        "finish_status": route_result.finish_status if route_result else "NONE",
    })
    if route_result is None or route_result.finish_status != "SUCCESS":
        msg.status = "NEEDS_REVIEW" if route_result and route_result.finish_status == "SAFETY_BLOCKED" else "FAILED"
        if msg.status == "NEEDS_REVIEW":
            msg.review_reason = "LLM_FAILED"
        else:
            msg.review_reason = "LLM_FAILED"
            msg.status = "FAILED"
        msg.classification_outcome = "FAILED" if msg.status == "FAILED" else "NEEDS_REVIEW"
        msg.classification_flags = flags
        msg.classification_trace = trace
        return msg
    if not candidates:
        msg.status = "NEEDS_REVIEW"
        msg.review_reason = "ROUTING_UNRESOLVED"
        msg.classification_outcome = "NEEDS_REVIEW"
        msg.classification_flags = flags
        msg.classification_trace = trace
        return msg

    passed = []
    for idx, cand in enumerate(candidates, start=1):
        team_id = cand.get("team_id")
        if team_id is None:
            tt = db.get(TicketType, cand["ticket_type_id"])
            team_id = tt.team_id if tt else None
            cand = {**cand, "team_id": team_id}
        stack = resolve_candidate_stack(db, cand["project_id"], team_id)
        phase = f"candidate_{idx}"
        result = _run_decision_batch(
            db, msg, stack, stage=f"CLASSIFY_TEAM_{idx}", phase=phase, flags=flags)
        for entry in result.trace:
            entry["candidate"] = {
                "project_id": cand["project_id"],
                "ticket_type_id": cand["ticket_type_id"],
                "team_id": team_id,
            }
        trace.extend(result.trace)
        flags.update(result.flags)
        if result.intent:
            cand_intent = result.intent
        else:
            cand_intent = msg.intent
        if result.outcome == "CONTINUE":
            passed.append({
                **cand,
                "intent": cand_intent,
                "is_abusive": result.is_abusive if result.is_abusive is not None else msg.is_abusive,
                "intent_confidence": result.intent_confidence,
            })
            if result.intent and not msg.intent:
                msg.intent = result.intent
            if result.is_abusive is not None and not msg.is_abusive:
                msg.is_abusive = result.is_abusive
            if result.intent_confidence is not None and msg.intent_confidence is None:
                msg.intent_confidence = Decimal(str(round(result.intent_confidence, 4)))
        elif result.outcome == "FAILED":
            msg.status = "FAILED"
            msg.review_reason = "LLM_FAILED"
            msg.classification_outcome = "FAILED"
            msg.route_passed = passed
            msg.classification_flags = flags
            msg.classification_trace = trace
            return msg

    msg.route_passed = passed
    msg.classification_flags = flags
    msg.classification_trace = trace

    if len(passed) == 0:
        msg.status = "NEEDS_REVIEW"
        msg.review_reason = "NO_CANDIDATE_PASSED"
        msg.classification_outcome = "NEEDS_REVIEW"
        if not msg.intent:
            msg.intent = "UNCERTAIN"
        return msg

    if len(passed) >= 2:
        msg.status = "NEEDS_REVIEW"
        msg.review_reason = "AMBIGUOUS_ROUTE"
        msg.classification_outcome = "NEEDS_REVIEW"
        # Prefer first candidate fields for review UI defaults.
        first = passed[0]
        msg.project_id = first.get("project_id")
        msg.ticket_type_id = first.get("ticket_type_id")
        if first.get("intent"):
            msg.intent = first["intent"]
        return msg

    winner = passed[0]
    msg.project_id = winner["project_id"]
    msg.ticket_type_id = winner["ticket_type_id"]
    if winner.get("intent"):
        msg.intent = winner["intent"]
    elif not msg.intent:
        msg.intent = "VALID_ISSUE"
    if winner.get("is_abusive") is not None:
        msg.is_abusive = bool(winner["is_abusive"])
    if winner.get("intent_confidence") is not None:
        msg.intent_confidence = Decimal(str(round(float(winner["intent_confidence"]), 4)))
    if msg.intent in NOISE_INTENTS and not msg.is_abusive:
        msg.status = "DISCARDED"
        msg.review_reason = None
        msg.classification_outcome = "DISCARDED"
        return msg
    if msg.intent != "VALID_ISSUE":
        # Candidate passed team checks but intent is not ticketable.
        if msg.intent == "UNCERTAIN":
            msg.status = "NEEDS_REVIEW"
            msg.review_reason = "UNCERTAIN_INTENT"
            msg.classification_outcome = "NEEDS_REVIEW"
        else:
            msg.status = "DISCARDED"
            msg.review_reason = None
            msg.classification_outcome = "DISCARDED"
        return msg
    if msg.is_abusive:
        msg.status = "NEEDS_REVIEW"
        msg.review_reason = "ABUSIVE_VALID_INTENT"
        msg.classification_outcome = "NEEDS_REVIEW"
        return msg
    msg.status = "PROCESSING"
    msg.review_reason = None
    msg.classification_outcome = "CONTINUE_EXTRACT"
    return msg
