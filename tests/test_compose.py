"""Разбор и сборка писем — без сети."""

from email.message import EmailMessage

import pytest

from mail_mcp import compose
from mail_mcp.config import Account
from mail_mcp.errors import MailError


def make_account(**overrides) -> Account:
    base = dict(
        name="student", email="bob@uni.test", provider="custom", auth="password", username="bob@uni.test",
        imap_host="localhost", imap_port=993, imap_security="ssl", smtp_host="localhost", smtp_port=465,
        smtp_security="ssl", oauth_provider=None, append_to_sent=True, gmail_extensions=False,
        display_name="Боб Студентов", signature="--\nБоб, группа 42",
    )
    return Account(**{**base, **overrides})


def incoming(**headers: str) -> EmailMessage:
    msg = EmailMessage()
    for key, value in headers.items():
        msg[key.replace("_", "-")] = value
    msg.set_content("Первая строка\n\nВторая строка")
    return compose.parse_message(msg.as_bytes())


def test_html_to_text_keeps_structure_and_links():
    html = """<html><head><style>p{color:red}</style></head><body>
      <p>Привет,&nbsp;<b>мир</b></p><ul><li>раз</li><li>два</li></ul>
      <a href="https://uni.edu/schedule">Расписание</a><br>конец<script>alert(1)</script></body></html>"""
    text = compose.html_to_text(html)
    assert "Привет, мир" in text
    assert "• раз\n" in text and "• два" in text
    assert "Расписание (https://uni.edu/schedule)" in text
    assert "alert" not in text and "color" not in text


def test_body_prefers_plain_but_falls_back_to_html():
    msg = EmailMessage()
    msg.set_content("   ")
    msg.add_alternative("<p>Только в HTML</p>", subtype="html")
    text, source = compose.body_text(compose.parse_message(msg.as_bytes()))
    assert (text, source) == ("Только в HTML", "html")


def test_body_survives_lying_charset():
    raw = (
        "Content-Type: text/plain; charset=x-unknown\r\nContent-Transfer-Encoding: 8bit\r\n\r\n"
    ).encode() + "Привет".encode("cp1251")
    text, _ = compose.body_text(compose.parse_message(raw))
    assert text == "Привет"


@pytest.mark.parametrize(
    ("subject", "expected"),
    [("Экзамен", "Re: Экзамен"), ("Re: Экзамен", "Re: Экзамен"), ("RE[2]: x", "RE[2]: x"), ("Ответ: x", "Ответ: x")],
)
def test_reply_subject(subject, expected):
    assert compose.reply_subject(subject) == expected


def test_reply_all_excludes_self_and_duplicates():
    original = incoming(
        From="Преподаватель <prof@uni.test>",
        To="bob@uni.test, group@uni.test",
        Cc="PROF@uni.test, dean@uni.test",
        Message_ID="<orig@uni.test>",
        Subject="Экзамен",
    )
    to, cc = compose.reply_recipients(original, make_account(), reply_all=True)
    assert to == ["Преподаватель <prof@uni.test>"]
    assert cc == ["group@uni.test", "dean@uni.test"]


def test_reply_to_own_sent_message_goes_to_original_recipients():
    original = incoming(From="bob@uni.test", To="prof@uni.test", Subject="Вопрос")
    to, _ = compose.reply_recipients(original, make_account(), reply_all=False)
    assert to == ["prof@uni.test"]


def test_reply_to_header_wins():
    original = incoming(From="noreply@lms.test", Reply_To="tutor@uni.test", Subject="x")
    assert compose.reply_recipients(original, make_account(), reply_all=False)[0] == ["tutor@uni.test"]


def test_build_reply_threads_signs_and_quotes():
    original = incoming(
        From="prof@uni.test", To="bob@uni.test", Subject="Экзамен",
        Message_ID="<orig@uni.test>", References="<root@uni.test>",
    )
    msg = compose.build_message(
        make_account(), to=["prof@uni.test"], subject="Re: Экзамен", body="Спасибо!",
        bcc=["me@gmail.test"], reply_to=original,
    )
    assert msg["In-Reply-To"] == "<orig@uni.test>"
    assert msg["References"] == "<root@uni.test> <orig@uni.test>"
    assert msg["Message-ID"].endswith("@uni.test>")
    assert msg["Content-Transfer-Encoding"] == "base64"

    body = msg.get_content()
    assert body.index("Спасибо!") < body.index("Боб, группа 42") < body.index("> Первая строка")

    wire = compose.to_bytes(msg)
    assert b"\r\n" in wire and "Спасибо".encode() not in wire  # кириллица не уходит «голым» 8bit
    assert b"Bcc: me@gmail.test" in wire  # Bcc остаётся в копии для «Отправленных»


@pytest.mark.parametrize("bad", ["not an address", "a@b.ru, мусор", ["ok@x.ru", "bad"]])
def test_parse_recipients_rejects_garbage(bad):
    with pytest.raises(MailError):
        compose.parse_recipients(bad, "to")


def test_parse_recipients_keeps_display_names():
    assert compose.parse_recipients("Иван <i@x.ru>, p@y.ru", "to") == ["Иван <i@x.ru>", "p@y.ru"]


def test_format_date_is_sortable_local_time():
    assert len(compose.format_date("Mon, 15 Dec 2026 14:03:00 +0000")) == len("2026-12-15 16:03")
    assert compose.format_date("garbage") == "garbage"
