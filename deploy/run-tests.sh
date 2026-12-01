#!/bin/sh
# Run the whole test suite on the Pi, one pytest process per test folder, and print
# one line that adds them up. Real USB is forbidden, as tests/conftest.py also makes sure.
#
# Run as the login user, never as root or the station's user, from an unpacked release:
#     sh deploy/run-tests.sh
# deploy.ps1 -Tests on the PC does this for you.
#
# Two things about the Pi that the suite does not expect, both seen on 2026-11-16:
# - It has 1 GB. A single pytest process for all of the suite keeps growing, and the
#   kernel's out-of-memory killer ended it halfway, with nothing reported. Each folder in
#   a fresh process stays small.
# - /tmp is a 453 MB tmpfs, held in that same memory. The journal tests alone leave over
#   300 MB of files there, and once /tmp was full every later test failed. The tests'
#   temporary files go to the SD card instead, and each folder's are removed after it.
set -u

here=$(cd "$(dirname "$0")/.." && pwd)
cd "$here/station" || exit 1
export LASERSTATION_FORBID_USB=1
export PYTHONDONTWRITEBYTECODE=1
work=$(mktemp -d /var/tmp/laser-station-tests.XXXXXX) || exit 1
trap 'rm -rf "$work"' EXIT
export TMPDIR="$work/tmp"
mkdir "$TMPDIR"
failed=""
start=$(date +%s)

for dir in tests/*/; do
    name=$(basename "$dir")
    set -- "$dir"test_*.py
    [ -e "$1" ] || continue # fixtures, snapshots: no tests in them
    echo "== tests/$name"
    python3 -m pytest -q -p no:cacheprovider --basetemp "$work/base-$name" "tests/$name" \
        > "$work/$name.log" 2>&1
    code=$?
    rm -rf "$work/base-$name"
    cat "$work/$name.log"
    tail -n 1 "$work/$name.log" >> "$work/summaries"
    [ "$code" = 0 ] || failed="$failed tests/$name"
done

seconds=$(( $(date +%s) - start ))
total=$(awk -v seconds="$seconds" '
    { for (i = 1; i < NF; i++) if ($i ~ /^[0-9]+$/) { word = $(i + 1); sub(/,$/, "", word); n[word] += $i } }
    END {
        split("failed passed skipped deselected xfailed xpassed error errors warning warnings", order, " ")
        line = ""
        for (k = 1; k <= 10; k++) if (n[order[k]] > 0) line = line (line == "" ? "" : ", ") n[order[k]] " " order[k]
        print line " in " seconds "s"
    }' "$work/summaries")
echo
echo "Whole suite on this machine: $total"
if [ -n "$failed" ]; then
    echo "Test folders with failures:$failed" >&2
    exit 1
fi
