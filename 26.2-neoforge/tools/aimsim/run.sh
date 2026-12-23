#!/bin/sh
# Compiles the rotation and rhythm checks (plain Java, no Minecraft) together with the simulator and runs it.
#   ./run.sh [scale]           scale 1 = 120 players x 1 hour per honest case; 0.1 for a quick look
#   ./run.sh [scale] GROUP     one group only: vanilla, setups, zoom, mods, cheats, attacks
# The groups share nothing and run side by side, at low priority. Exits non-zero if any of them failed.
set -e
here=$(cd "$(dirname "$0")" && pwd)
src="$here/../../src/main/java/com/theproknightgamer/sentinel"
out=${AIMSIM_OUT:-${TMPDIR:-/tmp}/sentinel-aimsim}
scale=${1:-1}
mkdir -p "$out"
javac -d "$out" "$src/check/aim/MouseGrid.java" "$src/check/aim/AimTracker.java" "$src/check/aim/AimPrecision.java" \
    "$src/check/combat/AttackRhythm.java" "$src/data/CheckId.java" "$src/check/Category.java" "$src/enforce/Mode.java" \
    "$here/AimSim.java"
sim() { nice -n 10 java -Xmx512m ${AIMSIM_VERBOSE:+-Dverbose=1} -cp "$out" AimSim "$scale" "$1"; }
if [ -n "$2" ]; then sim "$2"; exit; fi
groups="vanilla setups zoom mods cheats attacks"
for g in $groups; do
    { sim "$g" > "$out/$g.log" 2>&1; echo $? > "$out/$g.exit"; } &
done
wait
failed=0
for g in $groups; do
    cat "$out/$g.log"
    [ "$(cat "$out/$g.exit")" = 0 ] || failed=1
done
exit $failed
