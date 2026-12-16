#!/usr/bin/env bash
set -euo pipefail

if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi

PORT="${PORT:-8000}"
BIND_ADDR="${BIND_ADDR:-0.0.0.0:$PORT}"
export PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-$PWD/local_data/ms-playwright}"
HEADLESS_LC="$(printf '%s' "${PORTAL_HEADLESS:-false}" | tr '[:upper:]' '[:lower:]')"
DISPLAY_MODE_LC="$(printf '%s' "${PORTAL_DISPLAY_MODE:-headed}" | tr '[:upper:]' '[:lower:]')"

mkdir -p staticfiles media/portal_cache logs local_data/tmp

# Single-worker multi-threaded Gunicorn keeps PersistentPortalWorker in one process
CMD=(gunicorn config.wsgi:application --bind "$BIND_ADDR" --workers 1 --threads 4 --timeout 120 --access-logfile - --error-logfile -)

if [ -z "${DISPLAY:-}" ] && [ "$DISPLAY_MODE_LC" != "headless" ] && [ "$HEADLESS_LC" != "true" ] && [ "$HEADLESS_LC" != "1" ]; then
  if command -v xvfb-run >/dev/null 2>&1; then
    exec xvfb-run -a "${CMD[@]}"
  fi
fi

exec "${CMD[@]}"
