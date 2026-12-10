from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from atomic_write_retry import safe_os_replace

ROOT = Path(__file__).resolve().parents[2]
OUTPUT_DIR = ROOT / "Output"
LOGS_DIR = ROOT / "Logs"
DATA_DIR = ROOT / "Data"


def ensure_dirs() -> None:
    for path in (OUTPUT_DIR, LOGS_DIR, DATA_DIR):
        path.mkdir(parents=True, exist_ok=True)


def now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .astimezone()
        .isoformat(timespec="seconds")
    )


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    safe_os_replace(temporary, path)
