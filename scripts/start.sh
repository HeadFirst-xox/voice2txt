#!/usr/bin/env bash
# Linux / macOS：转发到 start.py（例：./scripts/start.sh stop）
cd "$(dirname "$0")/.." || exit 1
if [ -x .venv/bin/python ]; then
    exec .venv/bin/python start.py "$@"
fi
exec python3 start.py "$@"
