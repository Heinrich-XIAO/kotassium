#!/bin/sh
# Portable pre-ship checks for agents. No external services or optional UI
# system packages are required; the MPRIS unittest self-skips without a bus.
set -eu
cd "$(dirname "$0")/.."
PYTHON=${PYTHON:-python3}
# Every module-level path in serve_web.py comes from KOTASSIUM_LIB at import.
# A test that patches LIB but misses one of them writes to the real library,
# which is how a preflight run once emptied ~/Music/Kotassium's trackids.json.
KOTASSIUM_LIB=$(mktemp -d "${TMPDIR:-/tmp}/kot-preflight.XXXXXX")
export KOTASSIUM_LIB
trap 'rm -rf "$KOTASSIUM_LIB"' EXIT

"$PYTHON" -m unittest discover -s tests -v
"$PYTHON" -m py_compile audiomatch.py desktop.py matching.py mpris_linux.py notify.py playlist_sync.py serve_web.py spotify_get.py titlebar_macos.py updater.py

if command -v npm >/dev/null 2>&1; then
    npm ci
    npm run build
    node --check web/app.js
else
    echo "npm not installed; skipped React build and JavaScript syntax check" >&2
fi

echo "Preflight passed."
