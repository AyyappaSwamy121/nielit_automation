#!/usr/bin/env bash
set -euo pipefail

PYTHON_BIN="${PYTHON_BIN:-python3}"

"$PYTHON_BIN" -m pip install --upgrade pip
"$PYTHON_BIN" -m pip install -r requirements.txt

# Install Playwright Chromium + system libraries cleanly on Linux servers
"$PYTHON_BIN" -m playwright install chromium
"$PYTHON_BIN" -m playwright install-deps chromium || true

mkdir -p staticfiles media/portal_cache logs local_data/tmp

"$PYTHON_BIN" manage.py collectstatic --noinput
"$PYTHON_BIN" manage.py migrate --noinput
"$PYTHON_BIN" manage.py check --deploy || "$PYTHON_BIN" manage.py check
