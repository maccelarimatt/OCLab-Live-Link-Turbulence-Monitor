#!/usr/bin/env bash
# Run oclab-voa (VOA turbulence playback) on this PC's own Python 3, without
# changing the system. Its packages live in .voa-py38/ inside the project, so the
# system Python used by the 5G modem software is never touched.
#   ./voa.sh --vdd 4.97 set 2.5
#   ./voa.sh test          (runs the VOA tests)
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
deps="$here/.voa-py38"
py="${PYTHON:-/usr/bin/python3}"

if [ ! -d "$deps/numpy" ] || [ ! -d "$deps/serial" ] || [ ! -d "$deps/h5py" ]; then
  echo "Installing the VOA tool's packages into $deps (nothing system-wide)..." >&2
  "$py" -m pip install --disable-pip-version-check --target "$deps" -r "$here/requirements-voa-py38.txt"
fi
export PYTHONPATH="$here/src:$deps${PYTHONPATH:+:$PYTHONPATH}"

if [ "${1:-}" = "test" ]; then
  shift
  cd "$here"
  exec "$py" -m pytest -q -p no:cacheprovider tests/test_voa.py tests/test_voa_firmware.py "$@"
fi

# The dialout group (serial port access) only applies after logging out and in;
# until then, run through sg so the Arduino can still be reached.
port=/dev/ttyUSB0
if [ -e "$port" ] && { [ ! -r "$port" ] || [ ! -w "$port" ]; } && id -nG "$USER" | grep -qw dialout; then
  exec sg dialout -c "$(printf '%q ' "$py" -m oclab.voa "$@")"
fi
exec "$py" -m oclab.voa "$@"
