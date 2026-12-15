"""Учётные данные: хранение, получение токенов и интерактивный вход.

Хранилище выбирается в accounts.toml:

    [secrets]
    backend = "file"      # по умолчанию: JSON с правами 0600
    backend = "keyring"   # тот же файл, зашифрованный AES-256-GCM ключом из системного keyring

Права 0600 защищают от других пользователей, но не от тех, кто получил доступ к учётной записи
или её резервным копиям. Режим keyring закрывает это: ключ лежит в Keychain / Credential Manager /
Secret Service, без него файл бесполезен. Под WSL и на headless-серверах keyring обычно недоступен.

Права (scopes) зависят от того, чем ходить в ящик (`api`) и разрешено ли что-то менять (`read_only`):
Gmail API с read_only получает только gmail.readonly, а IMAP Gmail требует полный mail.google.com.
Интерактивные функции login_* вызываются только из CLI: у MCP-сервера stdout занят протоколом.
"""

from __future__ import annotations

import base64
import json
import os
import secrets as pysecrets
import tempfile
import threading
import webbrowser
from dataclasses import dataclass
from getpass import getpass
from pathlib import Path
from typing import Any, Literal

from .config import Account, Config, config_dir
from .errors import AuthError, ConfigError, MailError

GOOGLE_IMAP_SCOPES = ["https://mail.google.com/"]  # единственный scope, который даёт IMAP/SMTP
GOOGLE_API_SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]  # всё, кроме безвозвратного удаления
GOOGLE_API_READONLY = ["https://www.googleapis.com/auth/gmail.readonly"]
MICROSOFT_IMAP_SCOPES = [
    "https://outlook.office.com/IMAP.AccessAsUser.All",
    "https://outlook.office.com/SMTP.Send",
]  # offline_access MSAL добавляет сам (и запрещает передавать явно)
GRAPH_SCOPES = ["https://graph.microsoft.com/Mail.ReadWrite", "https://graph.microsoft.com/Mail.Send"]
GRAPH_READONLY = ["https://graph.microsoft.com/Mail.Read"]

KEYRING_SERVICE = "mail-mcp"

_refresh_lock = threading.Lock()  # инструменты могут выполняться параллельно в разных потоках


def scopes(account: Account) -> list[str]:
    if account.oauth_provider == "google":
        if account.api == "gmail":
            return GOOGLE_API_READONLY if account.read_only else GOOGLE_API_SCOPES
        return GOOGLE_IMAP_SCOPES
    if account.api == "graph":
        return GRAPH_READONLY if account.read_only else GRAPH_SCOPES
    return MICROSOFT_IMAP_SCOPES


@dataclass(frozen=True)
class AuthInfo:
    mechanism: Literal["password", "xoauth2"]
    username: str
    secret: str  # пароль или access-токен

    def __repr__(self) -> str:  # не светим секрет в логах и трейсбеках
        return f"AuthInfo({self.mechanism!r}, {self.username!r}, secret=***)"


# --- хранилище -------------------------------------------------------------------


def _store_dir() -> Path:
    return config_dir() / "credentials"


def _plain_path(account: Account) -> Path:
    return _store_dir() / f"{account.name}.json"


def _sealed_path(account: Account) -> Path:
    return _store_dir() / f"{account.name}.json.enc"


def _backend(config: Config | None) -> str:
    return config.secrets_backend if config else "file"


def _keyring() -> Any:
    try:
        import keyring
        from keyring.errors import KeyringError
    except ImportError as e:
        raise ConfigError(
            "[secrets] backend = \"keyring\" требует пакет keyring: uv sync --extra keyring "
            "(или pip install 'mail-mcp[keyring]')"
        ) from e
    return keyring, KeyringError


def _master_key(create: bool) -> bytes | None:
    """Ключ шифрования из системного keyring; одна запись на папку конфигурации."""
    keyring, KeyringError = _keyring()
    user = f"master-key:{config_dir().resolve()}"
    try:
        stored = keyring.get_password(KEYRING_SERVICE, user)
        if stored is None and create:
            stored = base64.b64encode(pysecrets.token_bytes(32)).decode()
            keyring.set_password(KEYRING_SERVICE, user, stored)
    except KeyringError as e:
        raise ConfigError(
            f"Системный keyring недоступен ({type(e).__name__}: {e}). Под WSL и на серверах без "
            "графической сессии его обычно нет — верни [secrets] backend = \"file\" и зашифруй диск."
        ) from e
    return base64.b64decode(stored) if stored else None


def _seal(account: Account, data: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = _master_key(create=True)
    assert key is not None
    nonce = pysecrets.token_bytes(12)
    # имя аккаунта — associated data: файл одного аккаунта нельзя подложить другому
    return b"MMCP1" + nonce + AESGCM(key).encrypt(nonce, data, account.name.encode())


def _unseal(account: Account, blob: bytes) -> bytes:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not blob.startswith(b"MMCP1"):
        raise AuthError(f"{_sealed_path(account)}: неизвестный формат")
    key = _master_key(create=False)
    if key is None:
        raise AuthError(
            f"Ключ для {_sealed_path(account)} не найден в keyring (другая машина или keyring очищен). "
            f"Войди заново: mail-mcp login {account.name}"
        )
    try:
        return AESGCM(key).decrypt(blob[5:17], blob[17:], account.name.encode())
    except InvalidTag as e:
        raise AuthError(f"{_sealed_path(account)} не расшифровывается: ключ не тот или файл повреждён") from e


def _write_atomic(path: Path, data: bytes) -> None:
    """Атомарная запись с правами 0600: временный файл в той же папке, затем rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def load_secret(account: Account, config: Config | None = None) -> dict[str, Any]:
    """Читает оба формата, свой — первым: до `mail-mcp secrets migrate` (или следующей записи) остаётся старый."""
    plain, sealed = _plain_path(account), _sealed_path(account)
    for path in (sealed, plain) if _backend(config) == "keyring" else (plain, sealed):
        if not path.exists():
            continue
        if path == sealed:
            return json.loads(_unseal(account, path.read_bytes()))
        return json.loads(path.read_text(encoding="utf-8"))
    return {}


def save_secret(account: Account, data: dict[str, Any], config: Config | None = None) -> None:
    payload = json.dumps({**data, "email": account.email}, ensure_ascii=False, indent=2).encode()
    if _backend(config) == "keyring":
        _write_atomic(_sealed_path(account), _seal(account, payload))
        _plain_path(account).unlink(missing_ok=True)  # открытая копия больше не нужна
    else:
        _write_atomic(_plain_path(account), payload)
        _sealed_path(account).unlink(missing_ok=True)


def delete_secret(account: Account) -> bool:
    existed = False
    for path in (_plain_path(account), _sealed_path(account)):
        existed = existed or path.exists()
        path.unlink(missing_ok=True)
    return existed


def migrate_secrets(config: Config) -> list[str]:
    """Перезаписать секреты всех аккаунтов в текущий backend; вернуть имена перенесённых."""
    moved = []
    for account in config.accounts.values():
        if data := load_secret(account, config):
            data.pop("email", None)
            save_secret(account, data, config)
            moved.append(account.name)
    return moved


def _missing_scopes(account: Account, data: dict[str, Any]) -> list[str]:
    if account.oauth_provider == "google":
        granted = set((data.get("google") or {}).get("scopes") or GOOGLE_IMAP_SCOPES)
    else:
        granted = set(data.get("microsoft_scopes") or MICROSOFT_IMAP_SCOPES)
    return [s for s in scopes(account) if s not in granted]


def has_credentials(account: Account, config: Config | None = None) -> bool:
    try:
        data = load_secret(account, config)
    except (AuthError, ConfigError):
        return False
    if data.get("email") not in (None, account.email):
        return False  # в конфиге поменяли адрес — старые данные не годятся
    if account.auth == "password":
        return "password" in data
    return account.oauth_provider in data and not _missing_scopes(account, data)


def _not_logged_in(account: Account, reason: str = "нет сохранённых учётных данных") -> AuthError:
    return AuthError(
        f"Аккаунт {account.name!r} ({account.email}): {reason}. "
        f"Пользователю нужно выполнить в терминале: mail-mcp login {account.name}"
    )


# --- токены ----------------------------------------------------------------------


def get_auth(account: Account, config: Config) -> AuthInfo:
    """Логин для IMAP/SMTP: пароль или XOAUTH2."""
    if account.auth == "password":
        data = load_secret(account, config)
        if "password" not in data or data.get("email") not in (None, account.email):
            raise _not_logged_in(account)
        return AuthInfo("password", account.username, data["password"])
    return AuthInfo("xoauth2", account.username, access_token(account, config))


def access_token(account: Account, config: Config) -> str:
    """OAuth access-токен с правами, которые нужны этому аккаунту (IMAP/SMTP, Gmail API или Graph)."""
    if account.auth != "oauth":
        raise ConfigError(f"{account.name}: access-токен есть только у auth = \"oauth\"")
    data = load_secret(account, config)
    if account.oauth_provider not in data or data.get("email") not in (None, account.email):
        raise _not_logged_in(account)
    if missing := _missing_scopes(account, data):
        raise _not_logged_in(
            account, f"сохранённый вход выдан на другие права (нужно ещё {', '.join(missing)}: сменился api или read_only)"
        )
    if account.oauth_provider == "google":
        return _google_access_token(account, config, data)
    return _microsoft_access_token(account, config, data)


def _google_access_token(account: Account, config: Config | None, data: dict[str, Any]) -> str:
    from google.auth.exceptions import RefreshError, TransportError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    with _refresh_lock:
        creds = Credentials.from_authorized_user_info(data["google"], scopes(account))
        if creds.valid:
            return creds.token
        try:
            creds.refresh(Request())
        except RefreshError as e:
            raise _not_logged_in(
                account,
                "Google отклонил refresh-токен (отозван, сменён пароль, или OAuth-приложение "
                f"в статусе Testing — тогда токен живёт 7 дней). Детали: {e}",
            ) from e
        except TransportError as e:
            raise MailError(
                f"{account.name}: не удалось связаться с Google для обновления токена (нет сети?): {e}"
            ) from e
        data["google"] = json.loads(creds.to_json())
        save_secret(account, data, config)
        return creds.token


def _microsoft_app(config: Config, cache: Any) -> Any:
    import msal

    if not config.microsoft_client_id:
        raise ConfigError("Для Microsoft OAuth заполни [oauth.microsoft] client_id в accounts.toml")
    return msal.PublicClientApplication(
        config.microsoft_client_id,
        authority=f"https://login.microsoftonline.com/{config.microsoft_tenant}",
        token_cache=cache,
    )


def _microsoft_access_token(account: Account, config: Config, data: dict[str, Any]) -> str:
    import msal

    with _refresh_lock:
        cache = msal.SerializableTokenCache()
        cache.deserialize(data["microsoft"])
        app = _microsoft_app(config, cache)
        accounts = app.get_accounts(username=account.email) or app.get_accounts()
        try:
            result = app.acquire_token_silent(scopes(account), account=accounts[0]) if accounts else None
        except Exception as e:  # MSAL пробрасывает сетевые ошибки requests как есть
            raise MailError(
                f"{account.name}: не удалось связаться с Microsoft для обновления токена (нет сети?): "
                f"{type(e).__name__}: {e}"
            ) from e
        if not result or "access_token" not in result:
            detail = (result or {}).get("error_description", "токен не найден в кэше")
            raise _not_logged_in(account, f"Microsoft не выдал токен: {detail}")
        if cache.has_state_changed:
            data["microsoft"] = cache.serialize()
            save_secret(account, data, config)
        return result["access_token"]


# --- интерактивный вход (только CLI) ---------------------------------------------


def login(account: Account, config: Config) -> None:
    if account.auth == "password":
        _login_password(account, config)
    elif account.oauth_provider == "google":
        _login_google(account, config)
    else:
        _login_microsoft(account, config)


def _login_password(account: Account, config: Config) -> None:
    hint = ""
    if account.provider == "gmail":
        hint = " (пароль приложения: myaccount.google.com/apppasswords, нужна включённая 2FA)"
    password = getpass(f"Пароль для {account.username}{hint}: ")
    if account.provider == "gmail":
        password = password.replace(" ", "")  # Google показывает его как «abcd efgh ijkl mnop»
    if not password:
        raise AuthError("Пустой пароль — ничего не сохранено")
    save_secret(account, {"password": password}, config)


def _login_google(account: Account, config: Config) -> None:
    from google_auth_oauthlib.flow import InstalledAppFlow

    secrets = config.google_client_secrets
    if not secrets or not secrets.exists():
        raise ConfigError(
            f"Не найден JSON OAuth-клиента Google ({secrets or 'не задан'}). "
            "Создай его в Google Cloud Console (APIs & Services → Credentials → "
            "OAuth client ID → Desktop app) и укажи путь в [oauth.google] client_secrets_file."
        )
    try:
        webbrowser.get()
        can_open = True
    except webbrowser.Error:
        can_open = False  # WSL без wslview, headless-сервер — просто печатаем ссылку

    flow = InstalledAppFlow.from_client_secrets_file(str(secrets), scopes=scopes(account))
    creds = flow.run_local_server(
        port=0,
        open_browser=can_open,
        authorization_prompt_message=(
            f"Открой ссылку и войди именно как {account.email}:\n{{url}}\n"
        ),
        success_message="Готово, вкладку можно закрыть и вернуться в терминал.",
        login_hint=account.email,
        prompt="consent",  # без этого при повторном входе Google не выдаёт refresh_token
    )
    if not creds.refresh_token:
        raise AuthError("Google не вернул refresh_token — попробуй ещё раз")
    save_secret(account, {"google": json.loads(creds.to_json())}, config)


def _login_microsoft(account: Account, config: Config) -> None:
    import msal

    cache = msal.SerializableTokenCache()
    app = _microsoft_app(config, cache)
    wanted = scopes(account)
    flow = app.initiate_device_flow(scopes=wanted)
    if "user_code" not in flow:
        raise AuthError(f"Microsoft отказал в device flow: {flow.get('error_description', flow)}")
    print(flow["message"], f"\n(входи как {account.email})", flush=True)
    result = app.acquire_token_by_device_flow(flow)
    if "access_token" not in result:
        raise AuthError(f"Вход не удался: {result.get('error_description', result)}")
    signed_in = (result.get("id_token_claims") or {}).get("preferred_username", "")
    if signed_in and signed_in.lower() != account.email.lower():
        raise AuthError(f"Ты вошёл как {signed_in}, а аккаунт настроен на {account.email} — не сохраняю")
    save_secret(account, {"microsoft": cache.serialize(), "microsoft_scopes": wanted}, config)
