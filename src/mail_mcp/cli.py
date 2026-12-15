"""Командная строка: mail-mcp [serve|init|accounts|login|logout|check]."""

from __future__ import annotations

import argparse
import sys

from .config import EXAMPLE_CONFIG, Account, Config, config_path, load_config
from .errors import MailError


def _get(config: Config, name: str) -> Account:
    if name not in config.accounts:
        raise MailError(f"Нет аккаунта {name!r}. Есть: {', '.join(config.accounts)}")
    return config.accounts[name]


def cmd_init() -> None:
    path = config_path()
    if path.exists():
        print(f"Конфиг уже есть: {path}")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(EXAMPLE_CONFIG, encoding="utf-8")
    print(f"Создан {path}\nОтредактируй адреса, затем: mail-mcp login <аккаунт>")


def cmd_accounts() -> None:
    from .credentials import has_credentials

    config = load_config()
    for acc in config.accounts.values():
        mark = "✓" if has_credentials(acc) else "✗ нужен login"
        default = "  (по умолчанию)" if acc.name == config.default else ""
        print(f"{acc.name:<14} {acc.email:<36} {acc.provider:<9} {acc.auth:<8} {mark}{default}")


def cmd_login(name: str) -> None:
    from .credentials import login

    config = load_config()
    acc = _get(config, name)
    login(acc, config)
    print("Учётные данные сохранены, проверяю подключение…")
    cmd_check(name)


def cmd_logout(name: str) -> None:
    from .credentials import delete_secret

    acc = _get(load_config(), name)
    print("Удалено." if delete_secret(acc) else "Сохранённых данных и так не было.")


def cmd_check(name: str | None) -> None:
    from imapclient.imapclient import SENT

    from . import imap, smtp

    config = load_config()
    accounts = [_get(config, name)] if name else list(config.accounts.values())
    failed = False
    for acc in accounts:
        try:
            with imap.connect(acc, config) as client:
                inbox = client.select_folder("INBOX", readonly=True)
                sent = imap.special_folder(client, SENT)
            smtp.check_login(acc, config)
            print(f"✓ {acc.name}: IMAP и SMTP ок — во входящих {inbox[b'EXISTS']} писем, «Отправленные» = {sent!r}")
        except MailError as e:
            failed = True
            print(f"✗ {acc.name}: {e}")
    if failed:
        sys.exit(1)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="mail-mcp", description="MCP-маршрутизатор для нескольких почтовых ящиков")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="запустить MCP-сервер по stdio (так его запускает Claude Code)")
    sub.add_parser("init", help="создать accounts.toml с примером")
    sub.add_parser("accounts", help="показать ящики и статус входа")
    sub.add_parser("login", help="войти в ящик (пароль приложения или OAuth)").add_argument("account")
    sub.add_parser("logout", help="удалить сохранённые учётные данные").add_argument("account")
    sub.add_parser("check", help="проверить IMAP+SMTP вход (ничего не отправляет)").add_argument("account", nargs="?")
    args = parser.parse_args(argv)

    if args.command in (None, "serve"):
        from .server import run

        run()
        return
    try:
        match args.command:
            case "init":
                cmd_init()
            case "accounts":
                cmd_accounts()
            case "login":
                cmd_login(args.account)
            case "logout":
                cmd_logout(args.account)
            case "check":
                cmd_check(args.account)
    except MailError as e:
        print(f"Ошибка: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
