"""How to run this Kite again (the chat's MCP server, detached jobs started from the chat).

Moved out of ``cli.py`` (30/11/2026, lane lint-imports): ``secretary.py`` needs
the same command, and importing it from ``cli`` (the entry point, which wires
the web back end) dragged the whole web stack into every module that imports
the secretary — the store layer then transitively imported ``web.app``. This
module only uses the standard library, so both ``cli`` and ``secretary`` can
import it without pulling anything else in.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path


def kite_executable() -> list[str]:
    """How to run this Kite again (the chat's MCP server, detached jobs started from the chat)."""
    kite = Path(sys.argv[0]).resolve() if Path(sys.argv[0]).exists() else Path(shutil.which("kite") or "kite")
    return [str(kite)]
