#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
if (($# == 0)); then
  set -- check
fi
exec "${ADVISOR_LAB_PYTHON:-python3}" "$SCRIPT_DIR/advisor_lab_inputs.py" "$@"
