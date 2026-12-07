from __future__ import annotations

import io

from rich.console import Console

from crewplane.cli.memory.rendering import print_literal


def test_print_literal_escapes_controls_and_preserves_markup_text():
    stream = io.StringIO()
    console = Console(file=stream, force_terminal=True, color_system="standard")

    result = print_literal(console, "[red]True 123[/red]\x1b[2J\u202e\x07\r\nnext")

    assert result is None
    assert stream.getvalue() == (
        "[red]True 123[/red]\\u001b[2J\\u202e\\u0007\\u000d\nnext\n"
    )
