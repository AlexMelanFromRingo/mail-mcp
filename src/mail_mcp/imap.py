"""IMAP: подключение, папки, поиск, чтение, флаги, APPEND.

Каждый вызов инструмента открывает своё соединение и закрывает его (connect → login → … → logout).
Это ~0.5 с на TLS+логин, зато нет общих сокетов между потоками и протухших сессий.
"""

from __future__ import annotations

import ssl
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import date, datetime
from typing import Any

from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientError, LoginError
from imapclient.imapclient import ALL, ARCHIVE, DRAFTS, FLAGGED, JUNK, SEEN, SENT, TRASH

from .compose import format_received, parse_headers, summarize_headers
from .config import Account, Config
from .credentials import get_auth
from .errors import AuthError, MailError

IMPORTANT = rb"\Important"

# Человеческие имена → SPECIAL-USE флаги (RFC 6154). Настоящие имена папок зависят от
# провайдера и языка интерфейса: "[Gmail]/Отправленные", "Sent Items", "INBOX.Sent"…
FOLDER_ALIASES: dict[str, bytes] = {
    # английский / русский / украинский
    "sent": SENT, "отправленные": SENT, "надіслані": SENT,
    "drafts": DRAFTS, "черновики": DRAFTS, "чернетки": DRAFTS,
    "trash": TRASH, "корзина": TRASH, "кошик": TRASH,
    "spam": JUNK, "junk": JUNK, "спам": JUNK,
    "all": ALL, "all mail": ALL, "вся почта": ALL, "уся пошта": ALL, "вся пошта": ALL,
    "archive": ARCHIVE, "архив": ARCHIVE, "архів": ARCHIVE,
    "starred": FLAGGED, "помеченные": FLAGGED, "із зірочкою": FLAGGED, "позначені": FLAGGED,
    "important": IMPORTANT, "важное": IMPORTANT, "важливі": IMPORTANT,
}
_FLAG_NAMES = {SENT: "sent", DRAFTS: "drafts", TRASH: "trash", JUNK: "spam", ALL: "all",
               ARCHIVE: "archive", FLAGGED: "starred", IMPORTANT: "important"}

_HEADER_FIELDS = "BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT)]"


def _login_hint(account: Account, error: Exception) -> str:
    base = f"{account.name} ({account.email}): сервер отклонил вход — {error}."
    if account.auth == "oauth":
        return (
            f"{base} Возможно, при `mail-mcp login {account.name}` был выбран другой аккаунт, "
            "или администратор домена запретил IMAP/сторонние приложения."
        )
    if account.provider == "gmail":
        return (
            f"{base} Для Gmail нужен пароль приложения (не обычный пароль) и включённая 2FA; "
            "в Workspace-домене вуза администратор может их запрещать — тогда используй auth=\"oauth\". "
            f"Обновить пароль: mail-mcp login {account.name}"
        )
    return f"{base} Проверь логин/пароль: mail-mcp login {account.name}"


@contextmanager
def connect(account: Account, config: Config) -> Iterator[IMAPClient]:
    auth = get_auth(account, config)
    use_ssl = account.imap_security == "ssl"
    try:
        client = IMAPClient(
            account.imap_host,
            port=account.imap_port,
            ssl=use_ssl,
            ssl_context=ssl.create_default_context() if use_ssl else None,
            timeout=30,
        )
    except (OSError, IMAPClientError) as e:
        raise MailError(
            f"{account.name}: не удалось подключиться к IMAP {account.imap_host}:{account.imap_port} — {e}"
        ) from e
    try:
        try:
            if auth.mechanism == "password":
                client.login(auth.username, auth.secret)
            else:
                client.oauth2_login(auth.username, auth.secret)
        except LoginError as e:
            raise AuthError(_login_hint(account, e)) from e
        yield client
    finally:
        with suppress(Exception):
            client.logout()


def resolve_folder(client: IMAPClient, folder: str) -> str:
    key = folder.strip().casefold()
    if key in ("", "inbox", "входящие", "вхідні"):
        return "INBOX"
    if flag := FOLDER_ALIASES.get(key):
        if found := client.find_special_folder(flag):
            return found
        raise MailError(f"На этом сервере нет папки {folder!r}. Посмотри доступные через list_folders.")
    return folder  # настоящее имя, как его вернул list_folders


def select(client: IMAPClient, folder: str, *, readonly: bool = True) -> None:
    try:
        client.select_folder(folder, readonly=readonly)
    except IMAPClientError as e:
        raise MailError(f"Не удалось открыть папку {folder!r} ({e}). Точные имена папок — через list_folders.") from e


def list_folders(client: IMAPClient) -> list[dict[str, Any]]:
    result = []
    for flags, _delim, name in client.list_folders():
        lowered = {f.lower() for f in flags}
        if b"\\noselect" in lowered or b"\\nonexistent" in lowered:
            continue  # контейнеры вроде "[Gmail]" — открыть нельзя
        special = next((alias for flag, alias in _FLAG_NAMES.items() if flag.lower() in lowered), None)
        result.append({"name": name, "special": special} if special else {"name": name})
    return result


def build_criteria(
    *,
    query: str,
    sender: str | None,
    recipient: str | None,
    subject: str | None,
    since: date | None,
    before: date | None,
    unread_only: bool,
    gmail: bool,
) -> list[Any]:
    criteria: list[Any] = []
    if unread_only:
        criteria.append("UNSEEN")
    if sender:
        criteria += ["FROM", sender]
    if recipient:
        criteria += ["TO", recipient]
    if subject:
        criteria += ["SUBJECT", subject]
    if since:
        criteria += ["SINCE", since]
    if before:
        criteria += ["BEFORE", before]
    if query:
        # Gmail понимает свой синтаксис поиска прямо через IMAP (расширение X-GM-RAW)
        criteria += ["X-GM-RAW", query] if gmail else ["TEXT", query]
    return criteria or ["ALL"]


SCAN_WINDOW = 1000  # сколько последних по UID писем пересортировать по дате, если сервер не умеет SORT


def search(client: IMAPClient, folder: str, criteria: list[Any], limit: int) -> tuple[list[int], int]:
    """UID'ы самых новых по времени получения (INTERNALDATE) писем и общее число совпадений.

    Если сервер умеет SORT (RFC 5256), сортирует он сам. Иначе (Gmail, Exchange) берём хвост
    из SCAN_WINDOW последних UID и сортируем его по INTERNALDATE: UID растёт с поступлением письма
    в папку, так что настоящие новые туда попадают, а письма, перенесённые из старых папок
    со старой датой, опускаются на своё место.
    """
    select(client, folder)
    needs_utf8 = any(isinstance(c, str) and not c.isascii() for c in criteria)
    charset = "UTF-8" if needs_utf8 else None
    uids = client.search(criteria, charset=charset)
    total = len(uids)
    if total <= limit:
        return sorted(uids, reverse=True), total  # точный порядок наведёт fetch_summaries
    if client.has_capability("SORT"):
        try:
            return client.sort(["REVERSE ARRIVAL"], criteria, charset=charset or "US-ASCII")[:limit], total
        except IMAPClientError:
            pass  # SORT заявлен, но не справился с критериями (бывает с X-GM-RAW) — сортируем сами
    tail = sorted(uids)[-max(SCAN_WINDOW, limit):]
    dates = client.fetch(tail, ["INTERNALDATE"])

    def received(uid: int) -> tuple[datetime, int]:
        return dates.get(uid, {}).get(b"INTERNALDATE") or datetime.min, uid

    return sorted(tail, key=received, reverse=True)[:limit], total


def fetch_summaries(client: IMAPClient, uids: list[int]) -> list[dict[str, Any]]:
    if not uids:
        return []
    # INTERNALDATE ставит сервер при получении — в отличие от заголовка Date, его не подделать,
    # и по нему же работают фильтры SINCE/BEFORE
    data = client.fetch(uids, ["FLAGS", "RFC822.SIZE", "INTERNALDATE", _HEADER_FIELDS])
    result = []
    for uid in uids:
        item = data.get(uid)
        if not item:
            continue
        raw = next((v for k, v in item.items() if k.startswith(b"BODY[HEADER")), b"")
        flags = {f.lower() for f in item.get(b"FLAGS", ())}
        result.append(
            {
                "uid": uid,
                "date": format_received(item.get(b"INTERNALDATE")),
                **summarize_headers(parse_headers(raw or b"")),
                "unread": SEEN.lower() not in flags,
                "starred": FLAGGED.lower() in flags,
                "size_kb": round(item.get(b"RFC822.SIZE", 0) / 1024, 1),
            }
        )
    result.sort(key=lambda m: (m["date"] or "", m["uid"]), reverse=True)
    return result


def fetch_raw(client: IMAPClient, folder: str, uid: int) -> tuple[bytes, datetime | None]:
    """Письмо целиком и его INTERNALDATE."""
    # readonly (EXAMINE) + BODY.PEEK: чтение письма Claude'ом не помечает его прочитанным
    select(client, folder)
    item = client.fetch([uid], ["BODY.PEEK[]", "INTERNALDATE"]).get(uid)
    if not item or b"BODY[]" not in item:
        raise MailError(
            f"Письма с UID {uid} нет в папке {folder!r}. UID действителен только для того аккаунта "
            "и той папки, из которых он получен."
        )
    return item[b"BODY[]"], item.get(b"INTERNALDATE")


def set_flags(
    client: IMAPClient, folder: str, uids: list[int], *, read: bool | None, starred: bool | None
) -> None:
    select(client, folder, readonly=False)
    for value, flag in ((read, SEEN), (starred, FLAGGED)):
        if value is True:
            client.add_flags(uids, [flag])
        elif value is False:
            client.remove_flags(uids, [flag])


def move(client: IMAPClient, folder: str, uids: list[int], target: str) -> tuple[list[int], list[int]]:
    """Перенести письма; вернуть (перенесённые, не найденные). UID в новой папке будут другими."""
    if target == folder:
        raise MailError(f"Письма уже в папке {folder!r}")
    select(client, folder, readonly=False)
    present = sorted(client.fetch(uids, ["FLAGS"]))  # MOVE несуществующих UID — молчаливое «ок»
    missing = [u for u in uids if u not in present]
    if not present:
        return [], missing
    try:
        if client.has_capability("MOVE"):
            client.move(present, target)
        elif client.has_capability("UIDPLUS"):
            client.copy(present, target)
            client.delete_messages(present)
            client.uid_expunge(present)  # только эти UID, а не все письма с флагом \Deleted
        else:
            raise MailError(
                "Сервер не поддерживает ни MOVE, ни UIDPLUS: перенести письма, не рискуя стереть "
                "чужие помеченные на удаление, нельзя."
            )
    except IMAPClientError as e:
        raise MailError(f"Не удалось перенести письма в {target!r}: {e}. Имена папок — через list_folders.") from e
    return present, missing


def archive_folder(client: IMAPClient, account: Account) -> str:
    """Куда архивировать: в Gmail — «Вся почта» (письмо просто теряет ярлык «Входящие»),
    у остальных — папка со SPECIAL-USE \\Archive или с именем Archive/Архив."""
    if account.gmail_extensions and (all_mail := client.find_special_folder(ALL)):
        return all_mail
    if found := client.find_special_folder(ARCHIVE):
        return found
    for _flags, _delim, name in client.list_folders():
        if name.rsplit("/", 1)[-1].rsplit(".", 1)[-1].casefold() in ("archive", "архив", "архів"):
            return name
    raise MailError(
        f"{account.name}: на сервере нет папки архива. Создай её в почтовом клиенте "
        "или перенеси письма в нужную папку через move_emails."
    )


def append(client: IMAPClient, folder: str, message: bytes, flags: list[bytes]) -> None:
    client.append(folder, message, flags=flags, msg_time=datetime.now().astimezone())


def special_folder(client: IMAPClient, flag: bytes) -> str | None:
    return client.find_special_folder(flag)
