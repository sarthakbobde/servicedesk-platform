"""Module A - email ingest: PII mask, IMAP poll, normalize/dedupe, claim PROCESSING."""
from __future__ import annotations

import re
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import clock, settings
from ..config import get_config
from ..models import InboundMessage, Notification, User
from ..providers import mailbox_imap
from . import jobs

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
PHONE_RE = re.compile(r"\b(?:\+?\d[\d\-\s().]{7,}\d)\b")
CARD_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")


def mask_text(text: str) -> tuple[str, dict]:
    """Return (masked_text, pii_map token->original)."""
    mapping: dict[str, str] = {}
    counters = {"EMAIL": 0, "PHONE": 0, "CARD": 0}

    def repl(kind: str, match: re.Match) -> str:
        counters[kind] += 1
        token = f"[{kind}_{counters[kind]}]"
        mapping[token] = match.group(0)
        return token

    out = EMAIL_RE.sub(lambda m: repl("EMAIL", m), text or "")
    out = PHONE_RE.sub(lambda m: repl("PHONE", m), out)
    out = CARD_RE.sub(lambda m: repl("CARD", m), out)
    return out, mapping


def unmask_text(text: str, pii_map: dict | None) -> str:
    if not text or not pii_map:
        return text or ""
    out = text
    for token, original in pii_map.items():
        out = out.replace(token, original)
    return out


def _retain_until(days: int) -> date:
    return (clock.now() + timedelta(days=days)).date()


def resolve_sender_user(db: Session, email_addr: str | None) -> User | None:
    if not email_addr:
        return None
    return db.scalar(select(User).where(User.email.ilike(email_addr.strip()), User.is_active.is_(True)))


def find_parent_for_reply(db: Session, in_reply_to: str | None) -> InboundMessage | None:
    if not in_reply_to:
        return None
    n = db.scalar(select(Notification).where(Notification.provider_message_id == in_reply_to))
    if n and n.inbound_message_id:
        return db.get(InboundMessage, n.inbound_message_id)
    return db.scalar(select(InboundMessage).where(InboundMessage.external_message_id == in_reply_to))


def ingest_raw(db: Session, mail: mailbox_imap.RawMail, source: str = "EMAIL") -> InboundMessage | None:
    """Insert one normalised inbound_message or return None if duplicate."""
    if mail.external_message_id:
        exists = db.scalar(select(InboundMessage.id).where(
            InboundMessage.source == source,
            InboundMessage.external_message_id == mail.external_message_id,
        ))
        if exists:
            return None
    retain_days = int(settings.get(db, "intake.message_retain_days"))
    masked, pii_map = mask_text(mail.body_text)
    sender_user = resolve_sender_user(db, mail.sender_email)
    parent = find_parent_for_reply(db, mail.in_reply_to)
    msg = InboundMessage(
        source=source,
        external_message_id=mail.external_message_id,
        in_reply_to=mail.in_reply_to,
        parent_inbound_message_id=parent.id if parent else None,
        sender_email=mail.sender_email,
        sender_display_name=mail.sender_display_name,
        sender_user_id=sender_user.id if sender_user else None,
        subject=mail.subject,
        body_raw=mail.body_text or "",
        body_masked=masked,
        pii_map=pii_map or None,
        payload={
            "headers": mail.headers,
            "has_attachments": mail.has_attachments,
            "from_raw": mail.headers.get("From"),
        },
        received_at=mail.received_at,
        status="RECEIVED",
        retain_until=_retain_until(retain_days),
        extracted_fields=(parent.extracted_fields or {}) if parent else None,
        project_id=parent.project_id if parent else None,
        ticket_type_id=parent.ticket_type_id if parent else None,
        priority_id=parent.priority_id if parent else None,
    )
    if parent and parent.status == "AWAITING_INFO":
        msg.parent_inbound_message_id = parent.parent_inbound_message_id or parent.id
    db.add(msg)
    db.flush()
    return msg


def poll_mailbox(db: Session) -> dict:
    cfg = get_config()
    if not cfg.imap_host:
        return {"fetched": 0, "stored": 0, "skipped": 0}
    mails = mailbox_imap.fetch_unseen(
        cfg.imap_host, cfg.imap_port, cfg.imap_username, cfg.imap_password,
        folder=cfg.imap_folder, use_ssl=cfg.imap_use_ssl,
    )
    stored = skipped = 0
    for mail in mails:
        row = ingest_raw(db, mail)
        if row is None:
            skipped += 1
        else:
            stored += 1
    return {"fetched": len(mails), "stored": stored, "skipped": skipped}


def claim_received(db: Session, limit: int = 20) -> list[InboundMessage]:
    """Claim RECEIVED rows for Module B (SKIP LOCKED)."""
    rows = list(db.scalars(
        select(InboundMessage).where(InboundMessage.status == "RECEIVED")
        .order_by(InboundMessage.received_at, InboundMessage.id)
        .limit(limit).with_for_update(skip_locked=True)
    ))
    for row in rows:
        row.status = "PROCESSING"
    db.flush()
    return rows


@jobs.sweep("intake_mail")
def sweep_intake_mail(db: Session) -> dict:
    return poll_mailbox(db)
