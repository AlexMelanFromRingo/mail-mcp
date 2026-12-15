"""Конфигурация: где лежат файлы, пресеты провайдеров и загрузка accounts.toml."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .errors import ConfigError

AuthMethod = Literal["password", "oauth"]
Security = Literal["ssl", "starttls", "none"]
Api = Literal["imap", "gmail", "graph"]  # чем ходить в ящик: IMAP/SMTP, Gmail API, Microsoft Graph
ConfirmSend = Literal["auto", "always", "never"]

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def config_dir() -> Path:
    """~/.config/mail-mcp (или $MAIL_MCP_HOME — удобно для тестов)."""
    if env := os.environ.get("MAIL_MCP_HOME"):
        return Path(env).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "mail-mcp"


def config_path() -> Path:
    return config_dir() / "accounts.toml"


@dataclass(frozen=True)
class ProviderPreset:
    imap_host: str
    imap_port: int
    smtp_host: str
    smtp_port: int
    smtp_security: Security
    oauth_provider: str | None  # "google" | "microsoft" | None — какой OAuth поддерживает
    append_to_sent: bool  # True = сервер сам НЕ кладёт SMTP-письма в «Отправленные», делаем это мы
    gmail_extensions: bool = False  # X-GM-RAW поиск в синтаксисе Gmail


PROVIDERS: dict[str, ProviderPreset] = {
    # Gmail и Google Workspace (в т.ч. студенческие ящики на домене вуза)
    "gmail": ProviderPreset("imap.gmail.com", 993, "smtp.gmail.com", 465, "ssl", "google", False, True),
    # Microsoft 365 / Outlook / Exchange Online. Пароли там отключены — только OAuth.
    "microsoft": ProviderPreset(
        "outlook.office365.com", 993, "smtp.office365.com", 587, "starttls", "microsoft", False
    ),
    "yandex": ProviderPreset("imap.yandex.ru", 993, "smtp.yandex.ru", 465, "ssl", None, True),
    "mailru": ProviderPreset("imap.mail.ru", 993, "smtp.mail.ru", 465, "ssl", None, True),
}


@dataclass(frozen=True)
class Account:
    name: str
    email: str
    provider: str
    auth: AuthMethod
    username: str
    imap_host: str
    imap_port: int
    imap_security: Security
    smtp_host: str
    smtp_port: int
    smtp_security: Security
    oauth_provider: str | None
    append_to_sent: bool
    gmail_extensions: bool
    aliases: tuple[str, ...] = ()
    display_name: str | None = None
    signature: str | None = None
    read_only: bool = False  # только чтение: ничего не отправлять и не менять в ящике
    api: Api = "imap"
    # кому можно писать: "@uni.edu" (домен и его поддомены) или точный адрес; пусто — кому угодно
    allowed_recipients: tuple[str, ...] = ()
    # подтверждение отправки диалогом клиента (MCP elicitation): auto — если клиент умеет,
    # always — без диалога не отправлять, never — полагаться только на разрешения клиента
    confirm_send: ConfirmSend = "auto"


@dataclass(frozen=True)
class SemanticConfig:
    """[semantic]: чем считать эмбеддинги и какие папки индексировать."""

    provider: Literal["local", "voyage"] = "local"
    model: str | None = None  # None — модель по умолчанию для провайдера
    folders: tuple[str, ...] = ("inbox", "sent")
    max_per_folder: int = 2000
    endpoint: str = "https://ai.mongodb.com/v1/embeddings"


@dataclass(frozen=True)
class Config:
    accounts: dict[str, Account]
    default: str | None
    google_client_secrets: Path | None
    microsoft_client_id: str | None
    microsoft_tenant: str
    path: Path
    download_dir: Path = field(default_factory=lambda: Path("~/Downloads/mail-mcp").expanduser())
    # откуда разрешено прикладывать файлы к исходящим (защита от «приложи ~/.ssh/id_rsa»)
    attachment_dirs: tuple[Path, ...] = ()
    secrets_backend: Literal["file", "keyring"] = "file"
    semantic: SemanticConfig = field(default_factory=SemanticConfig)


def _require(table: dict[str, Any], key: str, where: str) -> Any:
    if key not in table:
        raise ConfigError(f"{where}: не хватает поля `{key}`")
    return table[key]


def _parse_account(name: str, raw: dict[str, Any]) -> Account:
    where = f"[accounts.{name}]"
    if not _NAME_RE.match(name):
        raise ConfigError(f"{where}: имя аккаунта — только латиница в нижнем регистре, цифры, '-' и '_'")

    email = str(_require(raw, "email", where)).strip()
    if "@" not in email:
        raise ConfigError(f"{where}: `email` не похож на адрес: {email!r}")

    provider = str(raw.get("provider", "custom"))
    preset = PROVIDERS.get(provider)
    if preset is None and provider != "custom":
        known = ", ".join([*PROVIDERS, "custom"])
        raise ConfigError(f"{where}: неизвестный provider {provider!r}; варианты: {known}")

    auth = raw.get("auth", "password")
    if auth not in ("password", "oauth"):
        raise ConfigError(f"{where}: `auth` должен быть \"password\" или \"oauth\"")

    def pick(key: str, preset_value: Any) -> Any:
        if key in raw:
            return raw[key]
        if preset is not None:
            return preset_value
        return _require(raw, key, where)  # для custom хосты обязательны

    imap_host = pick("imap_host", preset and preset.imap_host)
    smtp_host = pick("smtp_host", preset and preset.smtp_host)
    imap_port = int(raw.get("imap_port", preset.imap_port if preset else 993))
    smtp_port = int(raw.get("smtp_port", preset.smtp_port if preset else 465))
    default_smtp_sec = preset.smtp_security if preset else ("ssl" if smtp_port == 465 else "starttls")
    imap_security = raw.get("imap_security", "ssl")
    smtp_security = raw.get("smtp_security", default_smtp_sec)

    for label, sec, host in (("imap", imap_security, imap_host), ("smtp", smtp_security, smtp_host)):
        if sec not in ("ssl", "starttls", "none"):
            raise ConfigError(f"{where}: `{label}_security` = ssl | starttls | none")
        if sec == "none" and host not in _LOCAL_HOSTS:
            raise ConfigError(f"{where}: `{label}_security = \"none\"` разрешено только для localhost")
    if imap_security == "starttls":
        raise ConfigError(f"{where}: для IMAP поддерживается только ssl (порт 993)")

    oauth_provider = raw.get("oauth_provider", preset.oauth_provider if preset else None)
    if auth == "oauth" and oauth_provider not in ("google", "microsoft"):
        raise ConfigError(
            f"{where}: auth = \"oauth\" требует oauth_provider = \"google\" или \"microsoft\" "
            "(для gmail/microsoft он подставляется сам)"
        )

    aliases = raw.get("aliases", [])
    if not isinstance(aliases, list) or not all(isinstance(a, str) for a in aliases):
        raise ConfigError(f"{where}: `aliases` — список строк")
    read_only = raw.get("read_only", False)
    if not isinstance(read_only, bool):
        raise ConfigError(f"{where}: `read_only` — true или false")

    api = raw.get("api", "imap")
    if api not in ("imap", "gmail", "graph"):
        raise ConfigError(f"{where}: `api` = imap | gmail | graph")
    if api == "gmail" and (auth != "oauth" or oauth_provider != "google"):
        raise ConfigError(f"{where}: api = \"gmail\" работает только с auth = \"oauth\" через Google")
    if api == "graph" and (auth != "oauth" or oauth_provider != "microsoft"):
        raise ConfigError(f"{where}: api = \"graph\" работает только с auth = \"oauth\" через Microsoft")

    allowed = raw.get("allowed_recipients", [])
    if not isinstance(allowed, list) or not all(isinstance(a, str) and "@" in a for a in allowed):
        raise ConfigError(f"{where}: `allowed_recipients` — список вида [\"@uni.edu\", \"dean@uni.edu\"]")

    confirm_send = raw.get("confirm_send", "auto")
    if confirm_send not in ("auto", "always", "never"):
        raise ConfigError(f"{where}: `confirm_send` = auto | always | never")

    return Account(
        name=name,
        email=email,
        provider=provider,
        auth=auth,
        username=str(raw.get("username", email)),
        imap_host=imap_host,
        imap_port=imap_port,
        imap_security=imap_security,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        smtp_security=smtp_security,
        oauth_provider=oauth_provider if auth == "oauth" else None,
        append_to_sent=bool(raw.get("append_to_sent", preset.append_to_sent if preset else True)),
        gmail_extensions=bool(raw.get("gmail_extensions", preset.gmail_extensions if preset else False)),
        aliases=tuple(aliases),
        display_name=raw.get("display_name"),
        signature=raw.get("signature"),
        read_only=read_only,
        api=api,
        allowed_recipients=tuple(a.strip().lower() for a in allowed),
        confirm_send=confirm_send,
    )


def load_config(path: Path | None = None) -> Config:
    path = path or config_path()
    if not path.exists():
        raise ConfigError(f"Нет файла конфигурации {path}. Создай его командой `mail-mcp init`.")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: ошибка TOML: {e}") from e

    raw_accounts = data.get("accounts") or {}
    if not raw_accounts:
        raise ConfigError(f"{path}: не описано ни одного [accounts.<имя>]")
    accounts = {name: _parse_account(name, raw) for name, raw in raw_accounts.items()}

    default = data.get("default")
    if default is not None and default not in accounts:
        raise ConfigError(f"{path}: default = {default!r}, но такого аккаунта нет")

    oauth = data.get("oauth", {})
    google = oauth.get("google", {})
    microsoft = oauth.get("microsoft", {})
    secrets = google.get("client_secrets_file")

    download_dir = Path(str(data.get("download_dir", "~/Downloads/mail-mcp"))).expanduser()
    attachment_dirs = data.get("attachment_dirs", ["~/Documents", "~/Downloads", "~/Desktop"])
    if not isinstance(attachment_dirs, list) or not all(isinstance(d, str) for d in attachment_dirs):
        raise ConfigError(f"{path}: `attachment_dirs` — список папок")
    backend = (data.get("secrets") or {}).get("backend", "file")
    if backend not in ("file", "keyring"):
        raise ConfigError(f"{path}: [secrets] backend = file | keyring")
    semantic = _semantic(path, data.get("semantic") or {})

    return Config(
        accounts=accounts,
        default=default,
        google_client_secrets=Path(secrets).expanduser() if secrets else None,
        microsoft_client_id=microsoft.get("client_id"),
        microsoft_tenant=microsoft.get("tenant", "common"),
        path=path,
        download_dir=download_dir,
        attachment_dirs=tuple(Path(d).expanduser() for d in [*attachment_dirs, str(download_dir)]),
        secrets_backend=backend,
        semantic=semantic,
    )


def _semantic(path: Path, raw: dict[str, Any]) -> SemanticConfig:
    where = f"{path} [semantic]"
    provider = raw.get("provider", "local")
    if provider not in ("local", "voyage"):
        raise ConfigError(f"{where}: provider = local | voyage")
    folders = raw.get("folders", ["inbox", "sent"])
    if not isinstance(folders, list) or not folders or not all(isinstance(f, str) and f for f in folders):
        raise ConfigError(f"{where}: folders — непустой список папок")
    limit = raw.get("max_per_folder", 2000)
    if not isinstance(limit, int) or not 1 <= limit <= 100_000:
        raise ConfigError(f"{where}: max_per_folder — число от 1 до 100000")
    endpoint = str(raw.get("endpoint", SemanticConfig.endpoint))
    if not endpoint.startswith("https://"):
        raise ConfigError(f"{where}: endpoint должен начинаться с https://")
    model = raw.get("model")
    return SemanticConfig(provider, str(model) if model else None, tuple(folders), limit, endpoint)


EXAMPLE_CONFIG = """\
# Конфигурация mail-mcp. Документация: README.md в репозитории.
#
# default — ящик для поиска/просмотра, когда Claude не указал, с каким работать.
default = "main"

# Вложения (ключи верхнего уровня — до первой [таблицы]): куда сохранять полученные и откуда разрешено прикладывать к исходящим.
# download_dir = "~/Downloads/mail-mcp"
# attachment_dirs = ["~/Documents", "~/Downloads", "~/Desktop"]

# --- OAuth-клиенты (нужны только аккаунтам с auth = "oauth") ---------------------
[oauth.google]
# JSON «OAuth client ID → Desktop app» из Google Cloud Console
client_secrets_file = "~/.config/mail-mcp/google_client_secret.json"

# [oauth.microsoft]
# client_id = "00000000-0000-0000-0000-000000000000"   # App registration в Entra ID
# tenant = "organizations"                              # или "common" / id тенанта вуза

# [secrets]
# backend = "keyring"         # шифровать токены ключом из системного keyring (uv sync --extra keyring)

# [semantic]                  # поиск по смыслу: uv sync --extra semantic, затем mail-mcp index
# provider = "local"          # local — модель на этой машине; voyage — Voyage AI (текст писем уходит в их API)
# model = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"   # для voyage: "voyage-4"
# folders = ["inbox", "sent"]
# max_per_folder = 2000

# --- Ящики ------------------------------------------------------------------------
[accounts.main]
email = "you@gmail.com"
provider = "gmail"            # gmail | microsoft | yandex | mailru | custom
auth = "oauth"                # oauth | password (пароль приложения)
display_name = "Имя Фамилия"
aliases = ["основная", "личная", "personal"]
# read_only = true            # запретить отправку, черновики, пометки и перемещение
# api = "gmail"               # imap (по умолчанию) | gmail | graph; API — только с auth = "oauth"
# confirm_send = "auto"       # auto | always | never — подтверждать отправку диалогом

[accounts.student]
email = "you@student.university.edu"
provider = "gmail"            # студенческий Google Workspace — тоже gmail
auth = "password"
display_name = "Имя Фамилия"
aliases = ["студенческая", "учёба", "uni"]
allowed_recipients = ["@university.edu"]   # писать с этого ящика только внутри вуза
signature = \"\"\"
--
Имя Фамилия, группа ИВТ-21
\"\"\"

# Свой сервер вуза:
# [accounts.uni-mail]
# email = "ivanov@mail.university.edu"
# provider = "custom"
# imap_host = "mail.university.edu"   # порт 993, SSL
# smtp_host = "mail.university.edu"
# smtp_port = 587                     # 465 → ssl, 587 → starttls
# auth = "password"
# username = "ivanov"                 # если логин не совпадает с адресом
"""
