#!/usr/bin/env bash
# Fixture test for grype-newest-release.sh's apk waiver: minimal Grype reports
# against a local Alpine mirror (APK_MIRROR=file://...), no network.
#
# Usage: security/grype-newest-release_test.sh
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
script="$here/grype-newest-release.sh"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
now=$(date +%s)
day=86400
fails=0

# index <branch> <arch> <package> <version> <build time>: one APKINDEX.tar.gz
# in main holding that package; community holds an unrelated one.
index() {
  local dir="$work/mirror/$1/main/$2" cdir="$work/mirror/$1/community/$2"
  mkdir -p "$dir" "$cdir"
  printf 'C:Q1x=\nP:%s\nV:%s\nA:%s\nt:%s\n\nC:Q1y=\nP:other\nV:1.0-r0\nA:%s\nt:%s\n\n' \
    "$3" "$4" "$2" "$5" "$2" "$5" > "$dir/APKINDEX"
  tar -czf "$dir/APKINDEX.tar.gz" -C "$dir" APKINDEX
  printf 'C:Q1z=\nP:community-only\nV:2.0-r0\nA:%s\nt:%s\n\n' "$2" "$5" > "$cdir/APKINDEX"
  tar -czf "$cdir/APKINDEX.tar.gz" -C "$cdir" APKINDEX
}

# report <file> <distro> <distro version> <arch> <type> <package> <version>
report() {
  jq -n --arg d "$2" --arg dv "$3" --arg a "$4" --arg t "$5" --arg p "$6" --arg v "$7" '{
    distro: {name: $d, version: $dv},
    source: {target: {architecture: $a}},
    matches: [{
      artifact: {type: $t, name: $p, version: $v},
      vulnerability: {id: "CVE-2026-38753", severity: "High",
        fix: {state: "fixed", versions: ["1.38.0-r10"]}}}]}' > "$1"
}

# expect <name> <exit code> <grep pattern or -> <report> [env...]
expect() {
  local name=$1 want=$2 pattern=$3 rep=$4 got out
  shift 4
  set +e
  out=$(env APK_MIRROR="file://$work/mirror" "$@" bash "$script" "$rep" high 2>&1)
  got=$?
  set -e
  if [ "$got" -ne "$want" ] || { [ "$pattern" != - ] && ! grep -q -- "$pattern" <<< "$out"; }; then
    echo "FAIL $name: exit $got (want $want)"; sed 's/^/  /' <<< "$out"; fails=$((fails + 1))
  else
    echo "ok   $name"
  fi
}

# v3.25: x86_64 built the fix a day ago, aarch64 still serves r9.
index v3.25 x86_64 busybox 1.38.0-r10 $((now - day))
index v3.25 aarch64 busybox 1.38.0-r9 $((now - 20 * day))
# v3.24: x86_64 has had the fix for ten days, aarch64 is still behind.
index v3.24 x86_64 busybox 1.37.0-r34 $((now - 10 * day))
index v3.24 aarch64 busybox 1.37.0-r32 $((now - 20 * day))
# v3.23: no arch has the fix yet.
index v3.23 x86_64 busybox 1.37.0-r31 $((now - 20 * day))
index v3.23 aarch64 busybox 1.37.0-r31 $((now - 20 * day))

report "$work/arm-lag.json" alpine 3.25.1 arm64 apk busybox 1.38.0-r9
expect "arm64 on the newest aarch64 build, x86_64 ahead by a day: waived" 0 'builder lag' "$work/arm-lag.json"

report "$work/amd-stale.json" alpine 3.25.1 amd64 apk busybox 1.38.0-r9
expect "amd64 behind its own index: gated" 2 'gating: apk busybox' "$work/amd-stale.json"

report "$work/arm-old.json" alpine 3.25.1 arm64 apk busybox 1.38.0-r8
expect "arm64 behind its own index: gated" 2 'gating: apk busybox' "$work/arm-old.json"

report "$work/arm-stuck.json" alpine 3.24.2 arm64 apk busybox 1.37.0-r32
expect "arm64 lag past 7 days: gated" 2 'no waiver past 7 days' "$work/arm-stuck.json"
expect "lag limit raised to 14 days: waived" 0 'builder lag' "$work/arm-stuck.json" APK_LAG_DAYS=14

report "$work/nowhere.json" alpine 3.23.4 amd64 apk busybox 1.37.0-r31
expect "fix built on no arch: waived without a lag note" 0 'newest in alpine v3.23/x86_64, nothing' "$work/nowhere.json"

report "$work/missing.json" alpine 3.22.1 arm64 apk busybox 1.37.0-r20
expect "index cannot be fetched: gated" 2 'gating: apk busybox' "$work/missing.json"

report "$work/wolfi.json" wolfi 20230201 arm64 apk busybox 1.38.0-r9
expect "apk outside Alpine: gated" 2 'gating: apk busybox' "$work/wolfi.json"

report "$work/noarch.json" alpine 3.25.1 "" apk busybox 1.38.0-r9
expect "no architecture in the report: gated" 2 'gating: apk busybox' "$work/noarch.json"

report "$work/deb.json" debian 13 arm64 deb busybox 1.38.0-r9
expect "deb stays gated" 2 'gating: deb busybox' "$work/deb.json"

[ "$fails" -eq 0 ] || { echo "$fails case(s) failed"; exit 1; }
echo "all cases passed"
