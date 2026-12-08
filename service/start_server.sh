#!/bin/sh
# Start the CoVal REST API (Arelle web server with service/plugin/coval_api.py) in the sandbox image.
#
# Vercel Sandbox ignores CMD and may not apply image ENV to runCommand, so everything the server needs is set
# here with absolute paths. Start it detached and expose PORT, e.g.:
#   sandbox.runCommand({ cmd: "/app/service/start_server.sh", detached: true, env: { COVAL_API_TOKEN: "..." } })
#
# Required: COVAL_API_TOKEN (bearer token callers must send). Optional: PORT (default 8080),
# COVAL_API_MAX_UPLOAD_MB (default 100). See service/plugin/coval_api.py for the API.
set -eu

APP_DIR="${ARELLE_APP_DIR:-/app}"
PYTHON="${ARELLE_PYTHON:-/opt/venv/bin/python}"
export ARELLE_APP_DIR="$APP_DIR"
export ARELLE_CACHE_DIR="${ARELLE_CACHE_DIR:-/opt/arelle/cache}"
export XDG_CONFIG_HOME="${XDG_CONFIG_HOME:-/var/lib/arelle}"
export ARELLE_WORK_OFFLINE=true
export PYTHONUNBUFFERED=1
# The plugin replaces the stock routes, so Arelle's warning about them doesn't apply.
export ARELLE_WEBSERVER_NO_SECURITY_WARNING=1

if [ -z "${COVAL_API_TOKEN:-}" ] && [ "${COVAL_API_ALLOW_NO_TOKEN:-}" != "1" ]; then
  echo "COVAL_API_TOKEN must be set." >&2
  exit 2
fi

cd "$APP_DIR"
# One request at a time per process (default Bottle server): Arelle's controller and log buffer are shared.
# Offline comes from ARELLE_WORK_OFFLINE (applied on every request), not --workOffline/--internetConnectivity:
# those also patch socket.socket to print a warning, which then fires for every connection the server accepts.
exec "$PYTHON" "$APP_DIR/arelleCmdLine.py" \
  --webserver "0.0.0.0:${PORT:-8080}" \
  --cacheDirectory "$ARELLE_CACHE_DIR" \
  --httpsRedirectCache \
  --plugins "$APP_DIR/service/plugin/coval_api.py"
