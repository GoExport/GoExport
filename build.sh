#!/bin/sh
# Linux and macOS launcher for build.py. All arguments are passed on.
root=$(cd "$(dirname "$0")" && pwd) || exit 1
for python in python3.13 python3 python; do
    if "$python" -c 'import sys; sys.exit(sys.version_info < (3, 10))' >/dev/null 2>&1; then
        exec "$python" "$root/build.py" "$@"
    fi
done
echo "Python 3.13 is required to build GoExport but was not found." >&2
echo "Install python3.13 with your package manager (macOS: brew install python@3.13)." >&2
exit 1
