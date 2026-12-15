"""Командная строка: mail-mcp [serve|init|accounts|login|logout|check|secrets|index]."""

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
        mark = "✓" if has_credentials(acc, config) else "✗ нужен login"
        default = "  (по умолчанию)" if acc.name == config.default else ""
        flags = " read-only" if acc.read_only else ""
        print(f"{acc.name:<14} {acc.email:<36} {acc.provider:<9} {acc.api:<6} {acc.auth:<8} {mark}{flags}{default}")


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
    from .backends import open_mailbox

    config = load_config()
    accounts = [_get(config, name)] if name else list(config.accounts.values())
    failed = False
    for acc in accounts:
        try:
            if acc.api == "imap":
                with imap.connect(acc, config) as client:
                    inbox = client.select_folder("INBOX", readonly=True)
                    sent = imap.special_folder(client, SENT)
                if not acc.read_only:
                    smtp.check_login(acc, config)
                what = "IMAP" if acc.read_only else "IMAP и SMTP"
                print(f"✓ {acc.name}: {what} ок — во входящих {inbox[b'EXISTS']} писем, «Отправленные» = {sent!r}")
            else:
                with open_mailbox(acc, config) as box:
                    folders = box.list_folders()
                api = {"gmail": "Gmail API", "graph": "Microsoft Graph"}[acc.api]
                print(f"✓ {acc.name}: {api} ок — папок и ярлыков: {len(folders)}")
        except MailError as e:
            failed = True
            print(f"✗ {acc.name}: {e}")
    if failed:
        sys.exit(1)


def cmd_index(name: str | None, rebuild: bool) -> None:
    from . import semantic

    config = load_config()
    accounts = [_get(config, name)] if name else list(config.accounts.values())
    settings = config.semantic
    print(f"Индексирую {', '.join(settings.folders)} (до {settings.max_per_folder} писем в папке), "
          f"модель: {semantic.make_embedder(config).name}", flush=True)
    added = semantic.update(config, accounts, rebuild=rebuild, progress=lambda line: print(f"  {line}", flush=True))
    with semantic.open_index() as index:
        total = index.stats()
    for acc in accounts:
        print(f"✓ {acc.name}: +{added.get(acc.name, 0)}, всего в индексе {total.get(acc.name, 0)}")


def cmd_secrets_migrate() -> None:
    from .credentials import migrate_secrets

    config = load_config()
    moved = migrate_secrets(config)
    where = "зашифрованы ключом из keyring" if config.secrets_backend == "keyring" else "лежат в файлах 0600"
    print(f"Перенесено: {', '.join(moved) or 'нечего'}. Теперь секреты {where}.")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="mail-mcp", description="MCP-маршрутизатор для нескольких почтовых ящиков")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve", help="запустить MCP-сервер по stdio (так его запускает Claude Code)")
    sub.add_parser("init", help="создать accounts.toml с примером")
    sub.add_parser("accounts", help="показать ящики и статус входа")
    sub.add_parser("login", help="войти в ящик (пароль приложения или OAuth)").add_argument("account")
    sub.add_parser("logout", help="удалить сохранённые учётные данные").add_argument("account")
    sub.add_parser("check", help="проверить вход в ящик (ничего не отправляет)").add_argument("account", nargs="?")
    index = sub.add_parser("index", help="обновить индекс семантического поиска")
    index.add_argument("account", nargs="?")
    index.add_argument("--rebuild", action="store_true", help="пересчитать всё заново")
    secrets = sub.add_parser("secrets", help="хранилище учётных данных")
    secrets.add_argument("action", choices=["migrate"], help="migrate — переложить секреты в backend из [secrets]")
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
            case "secrets":
                cmd_secrets_migrate()
            case "index":
                cmd_index(args.account, args.rebuild)
    except MailError as e:
        print(f"Ошибка: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
