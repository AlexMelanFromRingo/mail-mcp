"""mail-mcp — MCP-сервер-маршрутизатор для нескольких почтовых ящиков."""


def main() -> None:
    from .cli import main as cli_main

    cli_main()
