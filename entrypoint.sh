#!/bin/sh
# Railway volumes are usually root-owned; fix ownership, then drop to a
# non-root user for the actual processes.
set -e
mkdir -p "${MUSE_DATA_DIR:-/data}"
if [ "$(id -u)" = "0" ]; then
  chown -R appuser:appuser "${MUSE_DATA_DIR:-/data}" 2>/dev/null || true
  exec gosu appuser "$@"
fi
exec "$@"
