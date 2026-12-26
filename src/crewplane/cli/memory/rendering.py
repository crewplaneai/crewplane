from __future__ import annotations

import unicodedata

from rich.console import Console


def terminal_text(value: str) -> str:
    """Keep line structure, but make terminal control and bidi bytes visible."""
    return "".join(
        character
        if character in "\n\t" or not unicodedata.category(character).startswith("C")
        else f"\\u{ord(character):04x}"
        for character in value
    )


def print_literal(console: Console, value: str) -> None:
    """Escape terminal controls and bidi characters, then print without styling."""
    console.print(terminal_text(value), markup=False, highlight=False, soft_wrap=True)
