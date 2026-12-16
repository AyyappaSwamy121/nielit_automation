#!/usr/bin/env bash
set -euo pipefail

PYTHON_BIN="${PYTHON_BIN:-python3}"
export PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-$PWD/local_data/ms-playwright}"

"$PYTHON_BIN" -m pip install --upgrade pip
"$PYTHON_BIN" -m pip install -r requirements.txt

mkdir -p staticfiles media/portal_cache logs local_data/tmp "$PLAYWRIGHT_BROWSERS_PATH"

# Install Playwright Chromium + system libraries into PLAYWRIGHT_BROWSERS_PATH
"$PYTHON_BIN" -m playwright install chromium
"$PYTHON_BIN" -m playwright install-deps chromium || true

"$PYTHON_BIN" manage.py collectstatic --noinput
"$PYTHON_BIN" manage.py migrate --noinput
"$PYTHON_BIN" manage.py check --deploy || "$PYTHON_BIN" manage.py check
