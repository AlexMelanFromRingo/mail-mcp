"""Бэкенд Gmail API на поддельном сервере: ярлыки, поиск, перенос, архив, отправка в ветку."""

from __future__ import annotations

import base64
import email
import email.policy
import json
import re
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from urllib.parse import parse_qs, urlparse

import pytest
import requests
from requests.adapters import BaseAdapter

from mail_mcp import credentials, server
from mail_mcp.backends import Query, open_mailbox
from mail_mcp.backends import http as api_http
from mail_mcp.config import load_config
from mail_mcp.errors import AuthError, MailError

CONFIG = """
default = "main"

[oauth.google]
client_secrets_file = "/dev/null"

[accounts.main]
email = "me@gmail.com"
provider = "gmail"
auth = "oauth"
api = "gmail"
"""

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"


def _raw(subject: str, message_id: str, sender: str = "prof@uni.edu", body: str = "текст") -> str:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, "me@gmail.com", subject
    msg["Message-ID"] = f"<{message_id}@uni.edu>"
    msg.set_content(body)
    return base64.urlsafe_b64encode(msg.as_bytes()).decode().rstrip("=")


class FakeGmail(BaseAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.labels = [
            {"id": i, "name": i, "type": "system"} for i in ("INBOX", "SENT", "DRAFT", "SPAM", "TRASH", "STARRED", "UNREAD", "IMPORTANT", "CATEGORY_SOCIAL")
        ] + [{"id": "Label_7", "name": "Учёба/Курсовая", "type": "user"}]
        now = datetime.now()
        self.messages: dict[str, dict] = {}
        for n, (subject, hours, labels) in enumerate(
            [("Экзамен", 1, ["INBOX", "UNREAD"]), ("Расписание", 30, ["INBOX", "STARRED"]), ("Спам", 2, ["SPAM"]),
             ("Старое", 90, ["INBOX", "Label_7"])], start=1
        ):
            self.add(f"18c{n:013x}", subject, now - timedelta(hours=hours), labels)
        self.requests: list[requests.PreparedRequest] = []
        self.sent: list[tuple[dict, bytes]] = []
        self.drafts: list[tuple[dict, bytes]] = []
        self.fail: list[int] = []  # коды, которые вернуть перед нормальным ответом

    def add(self, message_id: str, subject: str, received: datetime, labels: list[str]) -> None:
        self.messages[message_id] = {
            "id": message_id, "threadId": f"t-{message_id}", "labelIds": list(labels),
            "internalDate": str(int(received.timestamp() * 1000)), "sizeEstimate": 2048, "raw": _raw(subject, message_id),
            "subject": subject,
        }

    def send(self, request, **kwargs):
        self.requests.append(request)
        if self.fail:
            return self._response(request, self.fail.pop(0), {"error": {"code": 0, "message": "boom", "status": "X"}})
        url = urlparse(request.url)
        query = parse_qs(url.query)
        path = url.path.split("/users/me", 1)[1]
        method = request.method
        status, payload = self.route(method, path, query, request)
        return self._response(request, status, payload)

    def route(self, method, path, query, request):
        if method == "GET" and path == "/labels":
            return 200, {"labels": self.labels}
        if method == "GET" and path == "/messages":
            return 200, self.list(query)
        if method == "GET" and (m := re.fullmatch(r"/messages/([\w-]+)", path)):
            message = self.messages.get(m.group(1))
            if message is None:
                return 404, {"error": {"code": 404, "message": "Requested entity was not found.", "status": "NOT_FOUND"}}
            return 200, self.render(message, query.get("format", ["full"])[0], query.get("metadataHeaders", []))
        if method == "POST" and path == "/messages/batchModify":
            body = json.loads(request.body)
            for message_id in body["ids"]:
                labels = self.messages[message_id]["labelIds"]
                labels[:] = [label for label in labels if label not in body.get("removeLabelIds", [])]
                labels += [label for label in body.get("addLabelIds", []) if label not in labels]
            return 204, None
        if m := re.fullmatch(r"/messages/([\w-]+)/(trash|untrash)", path):
            labels = self.messages[m.group(1)]["labelIds"]
            if m.group(2) == "trash":
                labels[:] = [label for label in labels if label != "INBOX"] + ["TRASH"]
            else:
                labels[:] = [label for label in labels if label != "TRASH"] + ["INBOX"]
            return 200, {}
        if method == "POST" and path in ("/messages/send", "/drafts"):
            boundary = re.search(r"boundary=(\S+)", request.headers["Content-Type"]).group(1).encode()
            parts = request.body.split(b"--" + boundary)
            metadata = json.loads(parts[1].split(b"\r\n\r\n", 1)[1])
            raw = parts[2].split(b"\r\n\r\n", 1)[1].rsplit(b"\r\n", 1)[0]
            (self.sent if path == "/messages/send" else self.drafts).append((metadata, raw))
            return 200, {"id": "new", "threadId": metadata.get("threadId", "t-new")}
        return 404, {"error": {"code": 404, "message": f"no route {method} {path}"}}

    def list(self, query):
        labels = query.get("labelIds", [])
        q = query.get("q", [""])[0]
        include_spam = query.get("includeSpamTrash", ["false"])[0] == "true"
        found = []
        for message in self.messages.values():
            if labels and not set(labels) <= set(message["labelIds"]):
                continue
            if not include_spam and {"SPAM", "TRASH"} & set(message["labelIds"]):
                continue
            if m := re.search(r"rfc822msgid:(\S+)", q):
                if m.group(1) not in base64.urlsafe_b64decode(message["raw"] + "==").decode():
                    continue
            elif "is:unread" in q and "UNREAD" not in message["labelIds"]:
                continue
            found.append(message)
        found.sort(key=lambda m: int(m["internalDate"]), reverse=True)
        limit = int(query.get("maxResults", ["100"])[0])
        return {"messages": [{"id": m["id"], "threadId": m["threadId"]} for m in found[:limit]],
                "resultSizeEstimate": len(found)}

    def render(self, message, fmt, headers):
        base = {k: message[k] for k in ("id", "threadId", "labelIds", "internalDate", "sizeEstimate")}
        if fmt == "raw":
            return {**base, "raw": message["raw"]}
        if fmt == "metadata":
            parsed = email.message_from_bytes(base64.urlsafe_b64decode(message["raw"] + "=="))
            return {**base, "payload": {"headers": [{"name": h, "value": parsed[h]} for h in headers if parsed[h]]}}
        return base

    def _response(self, request, status, payload):
        response = requests.Response()
        response.status_code = status
        response._content = b"" if payload is None else json.dumps(payload).encode()
        response.headers["Content-Type"] = "application/json"
        response.headers["Retry-After"] = "0"
        response.request, response.url = request, request.url
        return response

    def close(self):
        pass


@pytest.fixture
def gmail(tmp_path, monkeypatch):
    monkeypatch.setenv("MAIL_MCP_HOME", str(tmp_path))
    (tmp_path / "accounts.toml").write_text(CONFIG, encoding="utf-8")
    monkeypatch.setattr(credentials, "access_token", lambda account, config: "token")
    fake = FakeGmail()
    original = api_http.ApiSession.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self.session.mount("https://", fake)

    monkeypatch.setattr(api_http.ApiSession, "__init__", init)
    return fake


@pytest.fixture
def box(gmail):
    config = load_config()
    with open_mailbox(config.accounts["main"], config) as mailbox:
        yield mailbox


def _ids(gmail, *subjects):
    return [next(m["id"] for m in gmail.messages.values() if m["subject"] == s) for s in subjects]


def test_folders_and_aliases(box):
    names = {f["name"]: f.get("special") for f in box.list_folders()}
    assert names["ALL"] == "all" and names["SENT"] == "sent" and names["Учёба/Курсовая"] is None
    assert "UNREAD" not in names and "CATEGORY_SOCIAL" not in names
    assert [box.resolve_folder(n) for n in ("входящие", "отправленные", "spam", "архив", "учёба/курсовая")] == [
        "INBOX", "SENT", "SPAM", "ALL", "Label_7"
    ]
    with pytest.raises(MailError, match="нет ярлыка"):
        box.resolve_folder("Нет такого")


def test_search_builds_gmail_query_and_sorts_by_arrival(box, gmail):
    messages, total = box.search("INBOX", Query(text="has:attachment", sender="Иван Петров", subject="экзамен",
                                               since=date(2026, 12, 1), unread_only=True), 10)
    q = parse_qs(urlparse(gmail.requests[0].url).query)["q"][0]
    assert q.startswith('has:attachment from:"Иван Петров" subject:экзамен after:') and q.endswith("is:unread")
    assert [m["subject"] for m in messages] == ["Экзамен"] and total == 1
    assert messages[0]["unread"] is True and messages[0]["from"] == "prof@uni.edu"

    everything, _ = box.search("INBOX", Query(), 10)
    assert [m["subject"] for m in everything] == ["Экзамен", "Расписание", "Старое"]
    assert everything[1]["starred"] is True


def test_spam_needs_include_spam_trash(box):
    messages, _ = box.search("SPAM", Query(), 10)
    assert [m["subject"] for m in messages] == ["Спам"]


def test_fetch_returns_mime_and_arrival(box, gmail):
    [exam] = _ids(gmail, "Экзамен")
    raw, received = box.fetch("INBOX", exam)
    assert str(email.message_from_bytes(raw, policy=email.policy.default)["Subject"]) == "Экзамен"
    assert abs(received - datetime.now()) < timedelta(hours=2)
    with pytest.raises(MailError, match="нет в ящике"):
        box.fetch("INBOX", "ffff")
    with pytest.raises(MailError, match="Неверный id"):
        box.fetch("INBOX", "../labels")


def test_flags(box, gmail):
    exam, schedule = _ids(gmail, "Экзамен", "Расписание")
    box.set_flags("INBOX", [exam, schedule], read=True, starred=False)
    assert gmail.messages[exam]["labelIds"] == ["INBOX"]
    assert gmail.messages[schedule]["labelIds"] == ["INBOX"]


def test_move_to_label_trash_and_back(box, gmail):
    exam, schedule = _ids(gmail, "Экзамен", "Расписание")
    moved = box.move("INBOX", [exam, "ffff"], "Label_7")
    assert (moved.target, moved.moved, moved.missing) == ("Учёба/Курсовая", [exam], ["ffff"])
    assert "INBOX" not in gmail.messages[exam]["labelIds"] and "Label_7" in gmail.messages[exam]["labelIds"]

    trashed = box.move("INBOX", [schedule], "TRASH")
    assert trashed.moved == [schedule] and "TRASH" in gmail.messages[schedule]["labelIds"]
    restored = box.move("TRASH", [schedule], "INBOX")
    assert restored.moved == [schedule] and "TRASH" not in gmail.messages[schedule]["labelIds"]

    # письма нет в той папке, откуда его просят забрать
    assert box.move("SPAM", [exam], "INBOX").missing == [exam]


def test_archive_drops_inbox_label(box, gmail):
    [exam] = _ids(gmail, "Экзамен")
    result = box.archive("INBOX", [exam])
    assert result.target == "ALL" and result.moved == [exam]
    assert "INBOX" not in gmail.messages[exam]["labelIds"]


def test_reply_goes_into_the_original_thread(box, gmail):
    reply = EmailMessage()
    reply["From"], reply["To"], reply["Subject"] = "me@gmail.com", "prof@uni.edu", "Re: Экзамен"
    [exam] = _ids(gmail, "Экзамен")
    reply["In-Reply-To"] = f"<{exam}@uni.edu>"
    reply["Bcc"] = "dean@uni.edu"
    reply.set_content("Приду")
    result = box.send(reply)
    [(metadata, raw)] = gmail.sent
    assert metadata == {"threadId": f"t-{exam}"}
    assert b"Bcc: dean@uni.edu" in raw  # Gmail сам разошлёт скрытую копию
    assert result.saved_to == "SENT" and result.refused == {}

    new = EmailMessage()
    new["From"], new["To"], new["Subject"] = "me@gmail.com", "a@b.c", "Новое"
    new.set_content("x")
    assert box.save_draft(new) == "DRAFT"
    assert gmail.drafts[0][0] == {"message": {}}


def test_expired_token_is_refreshed_once(box, gmail, monkeypatch):
    calls = []
    monkeypatch.setattr(credentials, "access_token", lambda account, config: calls.append(1) or f"t{len(calls)}")
    box.api._token = None
    gmail.fail = [401]
    box.labels()
    assert len(calls) == 2  # первый токен отвергнут — взяли новый
    assert gmail.requests[-1].headers["Authorization"] == "Bearer t2"

    box._labels = None
    gmail.fail = [401, 401]
    with pytest.raises(AuthError, match="mail-mcp login main"):
        box.labels()


def test_rate_limit_is_retried(box, gmail):
    gmail.fail = [429, 503]
    assert box.labels()
    gmail.fail = [429, 429, 429]
    box._labels = None
    with pytest.raises(MailError, match="слишком много запросов"):
        box.labels()


async def test_tools_work_on_a_gmail_api_account(gmail):
    from mcp import Client

    async with Client(server.mcp) as client:
        found = await client.call_tool("search_emails", {"account": "main"})
        data = found.structured_content
        assert [m["subject"] for m in data["messages"]] == ["Экзамен", "Расписание", "Старое"]
        first = data["messages"][0]
        assert first["folder"] == "INBOX" and isinstance(first["uid"], str)

        opened = await client.call_tool("read_email", {"account": "main", "uid": first["uid"], "folder": first["folder"]})
        assert "текст" in opened.structured_content["body"]

        archived = await client.call_tool("archive_emails", {"account": "main", "uids": [first["uid"]]})
        assert archived.structured_content["moved"] == [first["uid"]]
        assert "INBOX" not in gmail.messages[first["uid"]]["labelIds"]
