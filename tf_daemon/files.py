"""Small file helpers shared by the modules that persist state."""

from __future__ import annotations

import os
import uuid
from pathlib import Path


def write_atomic(path: Path, text: str, *, keep_mode: bool = False, parents: bool = False) -> None:
    """Write ``text`` to ``path`` so readers see the old file or the new one, never half.

    ``keep_mode``: the new file gets the old one's permissions (a config the admin
    locked down stays locked). ``parents``: create missing parent directories.

    Writers at the same moment each have their own temporary file, so the last one wins
    whole; a caller that reads, changes and writes back needs its own lock."""
    if parents and path.parent != Path("."):
        path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("x", encoding="utf-8") as f:
            if keep_mode and path.exists():
                os.chmod(tmp, path.stat().st_mode & 0o777)
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
