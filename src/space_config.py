"""Environment-driven Confluence space configuration."""
from __future__ import annotations

import os


def get_target_spaces() -> list[str]:
    """Parse configured Confluence spaces in stable order without hard-coded keys."""
    spaces: list[str] = []
    for variable in ("CONFLUENCE_SPACE_KEYS", "CONFLUENCE_SPACE_KEY"):
        for raw in os.getenv(variable, "").split(","):
            key = raw.strip().upper()
            if key and key not in spaces:
                spaces.append(key)
    return spaces
