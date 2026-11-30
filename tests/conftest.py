"""Test bootstrap: let ``bunkerweb_mcp.main`` import in a clean environment.

``main.py`` builds ``app = create_app()`` at import time, and the HTTP server now refuses to
start with writes enabled and no token. The override is set only while that first import runs,
then removed, so no test inherits it. Tests that need the fail-closed path build their own app.
"""

from __future__ import annotations

import os

_OVERRIDE = "MCP_ALLOW_UNAUTHENTICATED"
_previous = os.environ.get(_OVERRIDE)
os.environ[_OVERRIDE] = "true"
try:
    from bunkerweb_mcp.config import get_settings

    get_settings.cache_clear()
    import bunkerweb_mcp.main  # noqa: F401,E402  (builds the import-time app)
finally:
    if _previous is None:
        os.environ.pop(_OVERRIDE, None)
    else:
        os.environ[_OVERRIDE] = _previous
    get_settings.cache_clear()
