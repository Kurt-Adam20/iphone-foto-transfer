#!/usr/bin/env bash
# Start iPhone Foto Transfer
cd "$(dirname "$(readlink -f "$0")")"
exec ./.venv/bin/python app.py "$@"
