#!/bin/bash
# One device control-path measurement command. Holds both tablet locks for the run.
# Usage: tools/device_control_bench.sh --engine build/sidetab-engine --action pointer --rates 60,120,240 --load idle
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
T="${TMPDIR:-/tmp}/opencode"
exec lockf -k "$T/tablet.lock" lockf -k "$T/quiet.lock" "$ROOT/.venv/bin/python" "$ROOT/tools/device_control_bench.py" "$@"
