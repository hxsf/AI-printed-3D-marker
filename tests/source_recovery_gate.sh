#!/bin/sh
# Acceptance image only. Hold stdin open so a test can release the first accepted patch.
set -eu
fifo=/work/source-recovery.stdin
mkfifo -m 600 "$fifo"
exec 3<>"$fifo"
exec /usr/local/bin/cad-agent "$@" --pause-after source-patch <&3
