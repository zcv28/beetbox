"""Starting beetbox over from inside, for what can only be done before it opens its files.

``main.run`` sets ``server``; without it (tests, another way to serve the app) there is
nothing to restart, and the caller says so.
"""

from __future__ import annotations

import os
import sys
from typing import Any

server: Any = None
_wanted = False


def request() -> bool:
    """Stop once the answer is out, then start again. False if that can't be done."""
    global _wanted
    if server is None:
        return False
    _wanted = True
    server.should_exit = True
    return True


def follow_up() -> None:
    """Called once the server has stopped: start over, when that is why it stopped."""
    if _wanted:
        sys.stdout.flush()
        sys.stderr.flush()
        # The same process number, so the container doesn't stop.
        os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])
