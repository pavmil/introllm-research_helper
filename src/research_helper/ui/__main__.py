"""Entry point: ``python -m research_helper.ui [--port 7860] [--share]``."""

from __future__ import annotations

import logging

import typer

from research_helper.ui.app import build_app
from research_helper.ui.backend import default_backend
from research_helper.ui.trace_view import TRACE_CSS

cli = typer.Typer(add_completion=False)


@cli.command()
def main(
    host: str = typer.Option("127.0.0.1", help="Адрес; 0.0.0.0 — доступ из локальной сети."),
    port: int = typer.Option(7860, help="Порт интерфейса."),
    share: bool = typer.Option(
        False, help="Публичная ссылка *.gradio.live на 72 часа: доступна всем, у кого она есть."
    ),
) -> None:
    """Запустить интерфейс SciStorm."""
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    build_app(default_backend()).queue().launch(
        server_name=host,
        server_port=port,
        share=share,
        css=TRACE_CSS,
    )


if __name__ == "__main__":
    cli()
