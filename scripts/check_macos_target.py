#!/usr/bin/env python3
"""Fail if a bundled Mach-O file cannot run on the oldest supported macOS."""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path

MACHO_MAGIC = {
    b"\xcf\xfa\xed\xfe",  # 64-bit
    b"\xca\xfe\xba\xbe",  # universal
}


def minimum_version(output: str) -> tuple[int, ...] | None:
    """Read the deployment target from ``otool -l`` output."""
    match = re.search(
        r"cmd LC_BUILD_VERSION\n.*?minos ([\d.]+)"
        r"|cmd LC_VERSION_MIN_MACOSX\n.*?version ([\d.]+)",
        output,
        re.DOTALL,
    )
    if match is None:
        return None
    return tuple(int(part) for part in (match[1] or match[2]).split("."))


def load_commands(path: Path) -> subprocess.CompletedProcess[str]:
    # otool reads "name (GPU)" as an archive member, so give it a plain name.
    with tempfile.TemporaryDirectory() as directory:
        link = Path(directory) / "binary"
        link.symlink_to(path.resolve())
        return subprocess.run(
            ["otool", "-arch", "x86_64", "-l", str(link)],
            capture_output=True,
            text=True,
        )


def main() -> int:
    limit = tuple(int(part) for part in sys.argv[1].split("."))
    checked = 0
    failures = []
    for root in sys.argv[2:]:
        for path in sorted(Path(root).rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            with path.open("rb") as file:
                if file.read(4) not in MACHO_MAGIC:
                    continue
            result = load_commands(path)
            checked += 1
            if result.returncode or "Load command" not in result.stdout:
                failures.append(f"{path}: no Intel (x86_64) code")
                continue
            version = minimum_version(result.stdout)
            if version is not None and version > limit:
                failures.append(f"{path}: needs macOS {'.'.join(map(str, version))}")
    print(f"Checked {checked} Mach-O files against macOS {sys.argv[1]}.")
    if not checked:
        failures.append("No Mach-O files found.")
    print("\n".join(failures))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
