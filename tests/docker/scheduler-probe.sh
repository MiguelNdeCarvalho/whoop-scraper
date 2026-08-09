#!/bin/sh
set -eu

: "${PROBE_STATE:?PROBE_STATE is required}"
lock="${PROBE_STATE}/active"

if ! mkdir "$lock" 2>/dev/null; then
  echo "probe-overlap"
  touch "${PROBE_STATE}/overlap"
  exit 1
fi

cleanup() {
  rm -rf "$lock"
}
terminate() {
  echo "probe-term"
  touch "${PROBE_STATE}/term"
  cleanup
  exit 0
}
trap cleanup EXIT
trap terminate TERM

touch "${PROBE_STATE}/start-$$"
echo "probe-start $$"
sleep 4
echo "probe-finish $$"
