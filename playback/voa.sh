#!/usr/bin/env bash
# Run the VOA turbulence playback (oclab_voa) on this PC's own Python 3, without
# changing the system. Its packages live in playback/.voa-py38/, so the system
# Python used by the 5G modem software is never touched.
#   playback/voa.sh --vdd 4.97 set 2.5
#   playback/voa.sh test          (runs the playback tests)
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(dirname "$here")"
deps="$here/.voa-py38"
py="${PYTHON:-/usr/bin/python3}"

if [ ! -d "$deps/numpy" ] || [ ! -d "$deps/serial" ] || [ ! -d "$deps/h5py" ]; then
  echo "Installing the VOA tool's packages into $deps (nothing system-wide)..." >&2
  "$py" -m pip install --disable-pip-version-check --target "$deps" -r "$here/requirements-py38.txt"
fi
# oclab_voa lives here; it reads recordings through the recorder's storage module in src/oclab.
export PYTHONPATH="$here:$repo/src:$deps${PYTHONPATH:+:$PYTHONPATH}"

if [ "${1:-}" = "test" ]; then
  shift
  cd "$here"
  exec "$py" -m pytest -q -p no:cacheprovider -c /dev/null --rootdir "$here" tests "$@"
fi

# playback/voa.sh gui opens the control window (playback, sweeps, 5G modem, link check).
module=oclab_voa
if [ "${1:-}" = "gui" ]; then
  shift
  module=oclab_voa.gui
fi

# The dialout group (serial port access) only applies after logging out and in;
# until then, run through sg so the Arduino can still be reached.
port=/dev/ttyUSB0
if [ -e "$port" ] && { [ ! -r "$port" ] || [ ! -w "$port" ]; } && id -nG "$USER" | grep -qw dialout; then
  exec sg dialout -c "$(printf '%q ' "$py" -m "$module" "$@")"
fi
exec "$py" -m "$module" "$@"
