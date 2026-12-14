"""IMAP mailbox adapter for Module A. Returns normalised message dicts; no DB writes."""
from __future__ import annotations

import email
import imaplib
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime
from typing import Callable


@dataclass
class RawMail:
    external_message_id: str | None
    in_reply_to: str | None
    sender_email: str | None
    sender_display_name: str | None
    subject: str | None
    body_text: str
    received_at: datetime
    headers: dict
    has_attachments: bool


# Tests replace this to avoid live IMAP.
_imap_factory: Callable[..., imaplib.IMAP4] | None = None


def set_imap_factory(factory: Callable[..., imaplib.IMAP4] | None) -> None:
    global _imap_factory
    _imap_factory = factory


def _decode(value) -> str:
    if value is None:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return str(value)


def _body_text(msg: email.message.Message) -> str:
    if msg.is_multipart():
        plain, html = [], []
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if "attachment" in disp.lower():
                continue
            try:
                payload = part.get_payload(decode=True) or b""
                charset = part.get_content_charset() or "utf-8"
                text = payload.decode(charset, errors="replace")
            except Exception:
                continue
            if ctype == "text/plain":
                plain.append(text)
            elif ctype == "text/html":
                html.append(text)
        if plain:
            return "\n".join(plain).strip()
        if html:
            return re.sub(r"<[^>]+>", " ", "\n".join(html)).strip()
        return ""
    try:
        payload = msg.get_payload(decode=True) or b""
        charset = msg.get_content_charset() or "utf-8"
        text = payload.decode(charset, errors="replace")
        if msg.get_content_type() == "text/html":
            return re.sub(r"<[^>]+>", " ", text).strip()
        return text.strip()
    except Exception:
        return ""


def _has_attachments(msg: email.message.Message) -> bool:
    for part in msg.walk():
        disp = str(part.get("Content-Disposition") or "")
        if "attachment" in disp.lower():
            return True
    return False


def parse_bytes(raw: bytes) -> RawMail:
    msg = email.message_from_bytes(raw)
    mid = (msg.get("Message-ID") or msg.get("Message-Id") or "").strip() or None
    irt = (msg.get("In-Reply-To") or "").strip() or None
    name, addr = parseaddr(msg.get("From") or "")
    subject = _decode(msg.get("Subject"))
    try:
        received_at = parsedate_to_datetime(msg.get("Date")) if msg.get("Date") else datetime.now(timezone.utc)
        if received_at.tzinfo is None:
            received_at = received_at.replace(tzinfo=timezone.utc)
    except Exception:
        received_at = datetime.now(timezone.utc)
    headers = {k: _decode(v) for k, v in msg.items()}
    return RawMail(
        external_message_id=mid,
        in_reply_to=irt,
        sender_email=(addr or None),
        sender_display_name=(_decode(name) or None),
        subject=subject or None,
        body_text=_body_text(msg),
        received_at=received_at,
        headers=headers,
        has_attachments=_has_attachments(msg),
    )


def fetch_unseen(host: str, port: int, username: str, password: str, folder: str = "INBOX",
                 use_ssl: bool = True, limit: int = 50) -> list[RawMail]:
    if not host or not username:
        return []
    factory = _imap_factory
    if factory is None:
        cls = imaplib.IMAP4_SSL if use_ssl else imaplib.IMAP4
        client = cls(host, port)
    else:
        client = factory(host, port)
    out: list[RawMail] = []
    try:
        client.login(username, password)
        client.select(folder)
        typ, data = client.search(None, "UNSEEN")
        if typ != "OK" or not data or not data[0]:
            return []
        ids = data[0].split()[:limit]
        for mid in ids:
            typ, msg_data = client.fetch(mid, "(RFC822)")
            if typ != "OK" or not msg_data or not msg_data[0]:
                continue
            raw = msg_data[0][1]
            if isinstance(raw, memoryview):
                raw = raw.tobytes()
            out.append(parse_bytes(raw))
            client.store(mid, "+FLAGS", "\\Seen")
    finally:
        try:
            client.logout()
        except Exception:
            pass
    return out
