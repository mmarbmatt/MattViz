#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
export FLASK_ENV=production
export VIZ7_HOST="${VIZ7_HOST:-0.0.0.0}"
exec python3 viz7_server.py
