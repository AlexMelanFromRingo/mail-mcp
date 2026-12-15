import pytest

from mail_mcp.config import load_config
from mail_mcp.errors import ConfigError


def write(tmp_path, text: str):
    path = tmp_path / "accounts.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_gmail_preset_fills_hosts_and_oauth(tmp_path):
    cfg = load_config(write(tmp_path, """
default = "main"
[accounts.main]
email = "me@gmail.com"
provider = "gmail"
auth = "oauth"
aliases = ["основная"]
"""))
    acc = cfg.accounts["main"]
    assert (acc.imap_host, acc.smtp_host, acc.smtp_port) == ("imap.gmail.com", "smtp.gmail.com", 465)
    assert acc.oauth_provider == "google" and acc.gmail_extensions and not acc.append_to_sent
    assert acc.aliases == ("основная",)


def test_custom_provider_requires_hosts(tmp_path):
    with pytest.raises(ConfigError, match="imap_host"):
        load_config(write(tmp_path, '[accounts.uni]\nemail = "a@uni.edu"\nprovider = "custom"\n'))


def test_custom_port_587_defaults_to_starttls(tmp_path):
    cfg = load_config(write(tmp_path, """
[accounts.uni]
email = "a@uni.edu"
imap_host = "mail.uni.edu"
smtp_host = "mail.uni.edu"
smtp_port = 587
"""))
    assert cfg.accounts["uni"].smtp_security == "starttls"


def test_plaintext_only_for_localhost(tmp_path):
    with pytest.raises(ConfigError, match="localhost"):
        load_config(write(tmp_path, """
[accounts.uni]
email = "a@uni.edu"
imap_host = "mail.uni.edu"
smtp_host = "mail.uni.edu"
imap_security = "none"
"""))


@pytest.mark.parametrize(
    ("snippet", "message"),
    [
        ('default = "nope"\n[accounts.a]\nemail = "a@gmail.com"\nprovider = "gmail"', "default"),
        ('[accounts.A]\nemail = "a@gmail.com"\nprovider = "gmail"', "латиница"),
        ('[accounts.a]\nemail = "a@x.ru"\nprovider = "rambler"', "provider"),
        ('[accounts.a]\nemail = "a@x.ru"\nimap_host="h"\nsmtp_host="h"\nauth = "oauth"', "oauth_provider"),
    ],
)
def test_validation_messages(tmp_path, snippet, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write(tmp_path, snippet))


@pytest.mark.parametrize(
    ("account", "error"),
    [
        ('provider = "gmail"\nauth = "password"\napi = "gmail"', "только с auth"),
        ('provider = "microsoft"\nauth = "oauth"\napi = "gmail"', "через Google"),
        ('provider = "gmail"\nauth = "oauth"\napi = "graph"', "через Microsoft"),
        ('provider = "gmail"\nauth = "oauth"\napi = "pop3"', "imap | gmail | graph"),
        ('provider = "gmail"\nallowed_recipients = ["uni.edu"]', "@"),
        ('provider = "gmail"\nconfirm_send = "sometimes"', "confirm_send"),
    ],
)
def test_api_and_sending_rules_are_validated(tmp_path, account, error):
    with pytest.raises(ConfigError, match=error):
        load_config(write(tmp_path, f'[accounts.a]\nemail = "a@b.c"\n{account}\n'))


def test_api_and_sending_rules_are_loaded(tmp_path):
    cfg = load_config(write(tmp_path, """
[accounts.work]
email = "me@contoso.com"
provider = "microsoft"
auth = "oauth"
api = "graph"
allowed_recipients = ["@Contoso.com", "Boss@Fabrikam.com"]
confirm_send = "always"
"""))
    acc = cfg.accounts["work"]
    assert (acc.api, acc.confirm_send) == ("graph", "always")
    assert acc.allowed_recipients == ("@contoso.com", "boss@fabrikam.com")
