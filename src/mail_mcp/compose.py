"""Разбор входящих писем в компактный вид для модели и сборка исходящих (новых и ответов)."""

from __future__ import annotations

import re
from datetime import datetime
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formatdate, getaddresses, make_msgid, parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any

from .config import Account
from .errors import MailError

_parser = BytesParser(policy=policy.default)
_REPLY_PREFIX = re.compile(r"^\s*(re|aw|sv|ответ|отв)\s*(\[\d+\])?\s*:", re.IGNORECASE)
QUOTE_LIMIT = 8000


# --- чтение ----------------------------------------------------------------------


def parse_message(raw: bytes) -> EmailMessage:
    return _parser.parsebytes(raw)  # type: ignore[return-value]


def parse_headers(raw: bytes) -> EmailMessage:
    return _parser.parsebytes(raw, headersonly=True)  # type: ignore[return-value]


def header(msg: EmailMessage, name: str) -> str:
    """Декодированный заголовок; на битых заголовках (частых в спаме) — сырое значение."""
    try:
        return str(msg.get(name, "") or "").strip()
    except Exception:
        for key, value in msg.raw_items():
            if key.lower() == name.lower():
                return str(value).strip()
        return ""


def format_date(value: str) -> str:
    """'Mon, 15 Dec 2026 14:03:00 +0000' → '2026-12-15 16:03' в локальном времени.

    Единый часовой пояс делает строки сортируемыми — так письма из разных ящиков
    можно слить в одну ленту простым sort().
    """
    try:
        dt: datetime = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return value
    return dt.astimezone().strftime("%Y-%m-%d %H:%M")


def summarize_headers(msg: EmailMessage) -> dict[str, Any]:
    summary = {
        "date": format_date(header(msg, "Date")),
        "from": header(msg, "From"),
        "to": header(msg, "To"),
        "subject": header(msg, "Subject"),
    }
    if cc := header(msg, "Cc"):
        summary["cc"] = cc
    return summary


class _HTMLToText(HTMLParser):
    _BLOCK = {
        "p", "div", "tr", "li", "ul", "ol", "table", "blockquote", "section", "article",
        "header", "footer", "h1", "h2", "h3", "h4", "h5", "h6", "hr",
    }
    _SKIP = {"script", "style", "head", "title", "noscript"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip = 0
        self._href: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skip += 1
        elif tag == "br":
            self.out.append("\n")
        elif tag in self._BLOCK:
            self.out.append("\n")
            if tag == "li":
                self.out.append("• ")
        elif tag == "a":
            self._href = dict(attrs).get("href")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag in self._BLOCK:
            self.out.append("\n")
        elif tag == "a" and self._href:
            href, self._href = self._href, None
            # трекинговые ссылки рассылок бывают на килобайты — такие не нужны модели
            if href.startswith(("http", "mailto:")) and len(href) <= 300:
                self.out.append(f" ({href})")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.out.append(data)


def html_to_text(html: str) -> str:
    parser = _HTMLToText()
    parser.feed(html)
    parser.close()
    text = "".join(parser.out)
    text = re.sub(r"[ \t\r\f\v\xa0‌]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _part_text(part: EmailMessage) -> str:
    try:
        return part.get_content()
    except (LookupError, UnicodeError, ValueError, AssertionError):
        # неизвестная/враньё в charset — пробуем типичные для русской почты кодировки
        payload = part.get_payload(decode=True) or b""
        for charset in (part.get_content_charset(), "utf-8", "cp1251", "koi8-r"):
            if not charset:
                continue
            try:
                return payload.decode(charset)
            except (LookupError, UnicodeDecodeError):
                continue
        return payload.decode("utf-8", errors="replace")


def body_text(msg: EmailMessage) -> tuple[str, str]:
    """(текст, формат-источник). text/plain предпочтительнее; пустой plain → берём html."""
    for preference in (("plain",), ("html",)):
        part = msg.get_body(preferencelist=preference)
        if part is None:
            continue
        text = _part_text(part)  # type: ignore[arg-type]
        if part.get_content_type() == "text/html":
            text = html_to_text(text)
        if text.strip():
            return text.strip(), preference[0]
    return "", "none"


def attachments(msg: EmailMessage) -> list[dict[str, Any]]:
    result = []
    for part in msg.iter_attachments():
        payload = part.get_payload(decode=True)
        size = len(payload) if isinstance(payload, bytes) else 0
        result.append(
            {
                "filename": part.get_filename() or "(без имени)",
                "content_type": part.get_content_type(),
                "size_kb": round(size / 1024, 1),
            }
        )
    return result


def message_to_dict(msg: EmailMessage, *, max_chars: int) -> dict[str, Any]:
    text, source = body_text(msg)
    data = summarize_headers(msg)
    if reply_to := header(msg, "Reply-To"):
        data["reply_to"] = reply_to
    data.update(
        {
            "body": text[:max_chars],
            "body_format": source,
            "truncated": len(text) > max_chars,
            "attachments": attachments(msg),
        }
    )
    return data


# --- сборка исходящих ------------------------------------------------------------


def _pairs(*values: str) -> list[tuple[str, str]]:
    return [(name, addr) for name, addr in getaddresses(list(values)) if addr]


def _format(name: str, addr: str) -> str:
    return str(Address(display_name=name, addr_spec=addr)) if name else addr


def parse_recipients(value: str | list[str] | None, field: str) -> list[str]:
    """'a@x.ru, Иван <b@y.ru>' или список → нормализованные адреса; мусор → понятная ошибка."""
    if not value:
        return []
    items = [value] if isinstance(value, str) else list(value)
    result: list[str] = []
    for name, addr in getaddresses(items):
        if not addr or "@" not in addr or " " in addr:
            raise MailError(f"Не удалось разобрать адрес в поле {field}: {items!r}")
        try:
            result.append(_format(name, addr))
        except (ValueError, IndexError) as e:
            raise MailError(f"Некорректный адрес в поле {field}: {addr!r} ({e})") from e
    return result


def reply_recipients(
    original: EmailMessage, account: Account, reply_all: bool
) -> tuple[list[str], list[str]]:
    me = account.email.casefold()
    to = _pairs(header(original, "Reply-To") or header(original, "From"))
    if to and all(addr.casefold() == me for _, addr in to):
        # отвечаем на собственное письмо (из «Отправленных») — тем же получателям
        to = _pairs(header(original, "To"))

    cc: list[tuple[str, str]] = []
    if reply_all:
        seen = {addr.casefold() for _, addr in to} | {me}
        for name, addr in _pairs(header(original, "To"), header(original, "Cc")):
            if addr.casefold() not in seen:
                seen.add(addr.casefold())
                cc.append((name, addr))
    return [_format(*p) for p in to], [_format(*p) for p in cc]


def reply_subject(subject: str) -> str:
    return subject if _REPLY_PREFIX.match(subject) else f"Re: {subject}".rstrip()


def quote(original: EmailMessage) -> str:
    text, _ = body_text(original)
    if len(text) > QUOTE_LIMIT:
        text = text[:QUOTE_LIMIT] + "\n[…]"
    quoted = "\n".join(f"> {line}" if line else ">" for line in text.splitlines())
    return f"{header(original, 'Date')}, {header(original, 'From')}:\n{quoted}"


def build_message(
    account: Account,
    *,
    to: list[str],
    subject: str,
    body: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    reply_to: EmailMessage | None = None,
    include_quote: bool = True,
) -> EmailMessage:
    if not to:
        raise MailError("Нужен хотя бы один получатель (to)")
    msg = EmailMessage()
    msg["From"] = Address(display_name=account.display_name or "", addr_spec=account.email)
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:
        msg["Bcc"] = ", ".join(bcc)  # smtplib сам вырежет Bcc при отправке; в копии для «Отправленных» он нужен
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    # domain= обязателен: иначе make_msgid берёт hostname машины (утечка + медленный DNS под WSL)
    msg["Message-ID"] = make_msgid(domain=account.email.rpartition("@")[2])

    text = body.rstrip()
    if account.signature:
        text += "\n\n" + account.signature.strip("\n")
    if reply_to is not None:
        if original_id := header(reply_to, "Message-ID"):
            msg["In-Reply-To"] = original_id
            msg["References"] = f"{header(reply_to, 'References')} {original_id}".strip()
        if include_quote:
            text += "\n\n" + quote(reply_to)

    text += "\n"
    # кириллица → base64: иначе policy выберет «8bit», а он без 8BITMIME формально невалиден
    msg.set_content(text, cte=None if text.isascii() else "base64")
    return msg


def to_bytes(msg: EmailMessage) -> bytes:
    """Сериализация для IMAP APPEND (CRLF, заголовки в RFC 2047)."""
    return msg.as_bytes(policy=msg.policy.clone(linesep="\r\n"))
