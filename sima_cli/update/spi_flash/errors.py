"""Errors that end a tRoot SPI flash run with a short, actionable message."""
from typing import Iterable, Optional, Union

import click

WIRING_URL = (
    "https://developer.sima.ai/hardware/deployment/factory-build-and-test"
    "#connect-the-aardvark-to-the-modalix-devkit"
)


class SpiFlashError(click.ClickException):
    """A failure shown as one ``❌`` line and the steps that fix it.

    ``hint`` is one line or a list of lines. It says what to do next; the
    message says what went wrong. Neither includes a traceback.
    """

    exit_code = 1

    def __init__(self, message: str, hint: Optional[Union[str, Iterable[str]]] = None):
        super().__init__(message)
        if hint is None:
            self.hint_lines = []
        elif isinstance(hint, str):
            self.hint_lines = [hint]
        else:
            self.hint_lines = list(hint)

    def format_message(self) -> str:
        return "\n".join([self.message] + self.hint_lines)

    def show(self, file=None) -> None:
        click.secho(f"❌ {self.message}", fg="red", err=True, file=file)
        for line in self.hint_lines:
            click.echo(f"   {line}", err=True, file=file)


class FlashIncompleteError(SpiFlashError):
    """Programming stopped after the flash was erased: the board will not boot."""

    def __init__(self, message: str, hint: Optional[Union[str, Iterable[str]]] = None):
        lines = [
            "The tRoot SPI flash is now incomplete, and the board will not boot until it is programmed.",
        ]
        if hint is None:
            lines.append("Run this command again and let it finish before you power off the board.")
        elif isinstance(hint, str):
            lines.append(hint)
        else:
            lines.extend(hint)
        super().__init__(message, lines)
