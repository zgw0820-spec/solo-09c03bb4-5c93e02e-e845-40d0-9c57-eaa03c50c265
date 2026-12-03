"""Test setup: make the sample wheels available on a fresh checkout.

``samples/dist`` is git-ignored, so tests generate the two wheels with the
stdlib-only builder when they are missing (no ``build``/network needed).
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "samples" / "dist"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

for _version in ("1.0.0", "2.0.0"):
    _wheel = DIST / f"demo_pkg-{_version}-py3-none-any.whl"
    if not _wheel.exists():
        from samples.wheelgen import build

        build(_version, DIST)
