"""Local demo harness: run the real app in uvicorn, with a controllable fsync.

Used only by ``scripts/consistency-demo.sh`` to hold a yank's state.json write
while downloads are measured.  The application code is untouched; the patch
lives in this process and is never loaded by the Docker image or tests.

    PYPILAB_DATA_DIR=/tmp/data python -m uvicorn demo_harness:app --app-dir scripts

Control endpoints:
    GET /control/arm     hold the next os.fsync (once) in the server process
    GET /control/fire    release it
    GET /control/state   {"entered": bool, "released": bool}
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_REAL_FSYNC = os.fsync
_RELEASE = threading.Event()
_ENTERED = threading.Event()
_ARMED = threading.Event()
_HELD: list[bool] = []


def _fsync(fd: int) -> None:
    if _ARMED.is_set() and not _HELD:
        _HELD.append(True)
        _ENTERED.set()
        _RELEASE.wait(timeout=120)
    _REAL_FSYNC(fd)


os.fsync = _fsync

from app.main import create_app  # noqa: E402

app = create_app(data_dir=os.environ.get("PYPILAB_DATA_DIR", "./data"))


@app.get("/control/arm")
def _arm() -> dict:
    _HELD.clear()
    _ENTERED.clear()
    _RELEASE.clear()
    _ARMED.set()
    return {"armed": True}


@app.get("/control/fire")
def _fire() -> dict:
    _RELEASE.set()
    return {"released": True}


@app.get("/control/state")
def _state() -> dict:
    return {"entered": _ENTERED.is_set(), "released": _RELEASE.is_set()}
