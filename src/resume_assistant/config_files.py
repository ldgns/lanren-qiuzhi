"""Create machine-local settings from the distributable configuration examples."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile


LOCAL_CONFIG_NAMES = (
    "ai_worker.json",
    "detail_screening.json",
    "manual_review.json",
    "prefilter.json",
    "wechat_followup.json",
)


def ensure_local_configs(root: Path) -> None:
    """Seed missing settings only; publish complete files without replacing a user file."""
    config_dir = Path(root) / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    for name in LOCAL_CONFIG_NAMES:
        destination = config_dir / name
        if destination.exists():
            continue
        contents = (config_dir / "examples" / name).read_bytes()
        descriptor, temporary_name = tempfile.mkstemp(prefix=".config-init-", dir=config_dir)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(contents)
            try:
                os.link(temporary, destination)
            except FileExistsError:
                pass  # Another process or the user created it while we prepared the example.
            except OSError:
                if os.name != "nt":
                    raise
                # Windows rename does not replace an existing target; also supports FAT volumes.
                try:
                    temporary.rename(destination)
                except FileExistsError:
                    pass
        finally:
            temporary.unlink(missing_ok=True)
