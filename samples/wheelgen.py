"""Minimal stdlib-only wheel builder for the demo package.

Used when ``samples/dist`` has not been generated yet and the ``build``
package is unavailable (fresh checkout, CI sandbox).  Produces a real,
pip-installable wheel: proper ``.dist-info/{METADATA,WHEEL,RECORD}`` and a
``demo_pkg/__init__.py`` with the requested ``__version__``.

    python3 samples/wheelgen.py 1.0.0 --outdir samples/dist
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TEMPLATE = ROOT / "demo-pkg" / "demo_pkg" / "__init__.py"
DIST = ROOT / "dist"


def _record_line(name: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
    return f"{name},sha256={digest},{len(data)}"


def wheel_bytes(version: str, *, name: str = "demo_pkg") -> bytes:
    dist_info = f"{name}-{version}.dist-info"
    package_init = TEMPLATE.read_text(encoding="utf-8").replace(
        '__version__ = "1.0.0"', f'__version__ = "{version}"'
    )
    metadata = (
        "Metadata-Version: 2.1\n"
        "Name: demo-pkg\n"
        f"Version: {version}\n"
        "Summary: Sample package used to smoke-test the intranet Simple index\n"
        "Requires-Python: >=3.8\n"
    )
    wheel_meta = (
        "Wheel-Version: 1.0\n"
        "Generator: pypilab samples/wheelgen.py\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    )
    members = {
        f"{name}/__init__.py": package_init.encode(),
        f"{dist_info}/METADATA": metadata.encode(),
        f"{dist_info}/WHEEL": wheel_meta.encode(),
    }
    record = "\n".join([_record_line(n, b) for n, b in members.items()])
    record += f"\n{dist_info}/RECORD,,\n"
    members[f"{dist_info}/RECORD"] = record.encode()

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for member, data in members.items():
            zf.writestr(member, data)
    return buf.getvalue()


def build(version: str, outdir: Path = DIST) -> Path:
    outdir.mkdir(parents=True, exist_ok=True)
    path = outdir / f"demo_pkg-{version}-py3-none-any.whl"
    path.write_bytes(wheel_bytes(version))
    return path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("version")
    parser.add_argument("--outdir", type=Path, default=DIST)
    args = parser.parse_args()
    print(build(args.version, args.outdir))


if __name__ == "__main__":
    main()
