#!/usr/bin/env python3
"""Developer/build entry point for GoExport's shared dependency manager."""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from goexport.dependencies import DependencyManager  # noqa: E402
from goexport.dependencies.definitions import DOWNLOADS  # noqa: E402
from goexport.dependencies.installers import make_executable  # noqa: E402
from goexport.dependencies.manager import ALL_DEPENDENCIES  # noqa: E402
from goexport.log import setup_logging  # noqa: E402

__all__ = ["DOWNLOADS", "make_executable"]


def main(argv: Sequence[str] = ()) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--update",
        action="store_true",
        help="download every dependency again, even if it is installed",
    )
    args = parser.parse_args(argv)
    setup_logging()
    logging.getLogger(__name__).info("GoExport dependency installer")
    manager = DependencyManager()
    if args.update:
        manager.install(ALL_DEPENDENCIES)
    else:
        manager.install_all()
    logging.getLogger(__name__).info("All dependencies are installed and healthy.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
