#!/usr/bin/env bash
# 本地直接运行（无需 Docker）：./run.sh
set -euo pipefail
cd "$(dirname "$0")"
export WHEEL_DB_PATH="${WHEEL_DB_PATH:-$PWD/data/wheel.db}"
export WHEEL_HOST="${WHEEL_HOST:-0.0.0.0}"
export WHEEL_PORT="${WHEEL_PORT:-8000}"
exec python3 wsgi.py
