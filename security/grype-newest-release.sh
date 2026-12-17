#!/usr/bin/env bash
# Grype gate that waives findings on packages already at their newest release.
#
# Usage: grype-newest-release.sh <grype-json-report> [severity-cutoff]
#
# Reads the JSON report of a scan that failed the gate (same config, same
# --only-fixed) and exits 2 when a finding at or above the cutoff is left after
# the waivers, 0 when none is. Any other exit is an error; callers treat every
# non-zero exit as a failed gate.
#
# Why: an advisory can name a fix that no published version carries - a master
# pseudo-version, a pre-release, a release not cut yet, an Alpine package built
# for one architecture but not yet for another. `--only-fixed` still counts that
# as fixable, so the gate fails with nothing to upgrade to. A package's findings
# are waived only when all of them have a fix and the installed version is
# exactly the newest release in its registry: the Go module proxy, npm, PyPI,
# or for apk packages on an Alpine image the APKINDEX of the image's own branch
# and architecture (main and community). Everything else stays gated: other
# ecosystems (deb, binaries, apk outside Alpine), the Go stdlib, lookup errors.
# The package's next release puts its findings back in front of the gate.
#
# apk has one more limit: when the same branch's index for another
# architecture has carried a different version for more than APK_LAG_DAYS
# (default 7) days, that architecture's builder is stuck and the waiver ends,
# so a person looks instead of the lag being waived for good. The age is the
# other index's build time of what it serves now, so it can only understate
# the lag.
#
# Callers: the grype-newest-release action here (docker/go/node/python
# reusables), forgejo-shared-workflows' buildah-build and forgejo-fleet-ops'
# scan-ghcr, the last two by raw URL from master. Needs bash, curl, jq, tar,
# awk and date. APK_MIRROR overrides the Alpine mirror (tests point it at a
# local directory through file://).
set -euo pipefail

report=${1:?usage: grype-newest-release.sh <grype-json-report> [severity-cutoff]}
cutoff=${2:-high}
apk_mirror=${APK_MIRROR:-https://dl-cdn.alpinelinux.org/alpine}
apk_lag_days=${APK_LAG_DAYS:-7}

# The newest release of one package, or nothing when it cannot be resolved.
latest_release() {
  local type=$1 name=$2 url field
  case "$type" in
    go-module)
      # The stdlib is versioned by the toolchain, not the module proxy.
      [ "$name" = stdlib ] && return 0
      # Module proxy case-encoding: every capital becomes "!" + lowercase.
      url="https://proxy.golang.org/$(jq -rn --arg n "$name" '$n | gsub("(?<c>[A-Z])"; "!" + (.c | ascii_downcase))')/@latest"
      field=.Version ;;
    npm)
      url="https://registry.npmjs.org/$(jq -rn --arg n "$name" '$n | @uri')/latest"
      field=.version ;;
    python)
      url="https://pypi.org/pypi/$name/json"
      field=.info.version ;;
    *) return 0 ;;
  esac
  curl -sSfL --max-time 15 "$url" | jq -r "$field // empty"
}

# --- apk on Alpine ------------------------------------------------------------

# The image's Alpine branch (v3.25, edge) and APKINDEX architecture, or empty
# when the report is not of an Alpine image or names no architecture.
apk_branch=""
apk_arch=""
if [ "$(jq -r '.distro.name // empty' "$report")" = alpine ]; then
  distro_version=$(jq -r '.distro.version // empty' "$report")
  case "$distro_version" in
    *_alpha*|*_beta*|*_rc*|edge*) apk_branch=edge ;;
    [0-9]*.[0-9]*) apk_branch="v$(cut -d. -f1-2 <<< "$distro_version")" ;;
  esac
  case "$(jq -r '.source.target.architecture // empty' "$report")" in
    amd64) apk_arch=x86_64 ;;
    arm64) apk_arch=aarch64 ;;
    arm) apk_arch=armv7 ;;
    386) apk_arch=x86 ;;
    ppc64le|s390x|riscv64) apk_arch=$(jq -r '.source.target.architecture' "$report") ;;
  esac
fi

apk_cache=$(mktemp -d)
trap 'rm -rf "$apk_cache"' EXIT

# Prints the path of one branch/arch index (main and community together),
# fetching it once per run; fails when either repository cannot be read.
apk_index() {
  local arch=$1 file="$apk_cache/$apk_branch-$1" repo
  if [ ! -s "$file" ]; then
    : > "$file.tmp"
    for repo in main community; do
      curl -sSfL --max-time 30 "$apk_mirror/$apk_branch/$repo/$arch/APKINDEX.tar.gz" \
        | tar -xzOf - APKINDEX >> "$file.tmp" || return 1
      echo >> "$file.tmp"
    done
    grep -q '^P:' "$file.tmp" || return 1
    mv "$file.tmp" "$file"
  fi
  echo "$file"
}

# "<version> <build time>" of one package in an index, or nothing.
apk_entry() {
  awk -v want="P:$2" '
    $0 == want { hit = 1; next }
    hit && /^V:/ { v = substr($0, 3) }
    hit && /^t:/ { t = substr($0, 3) }
    hit && $0 == "" { exit }
    END { if (hit && v != "") print v, t }' "$1"
}

# Decides one apk package: sets apk_note and returns 0 when its findings are
# waived, returns 1 (gated) otherwise, lookup errors included.
apk_note=""
apk_waived() {
  local name=$1 version=$2 index entry other other_index other_entry ov ot age since
  [ -n "$apk_branch" ] && [ -n "$apk_arch" ] || return 1
  index=$(apk_index "$apk_arch") || return 1
  entry=$(apk_entry "$index" "$name")
  [ -n "$entry" ] && [ "${entry%% *}" = "$version" ] || return 1
  apk_note="the newest in alpine $apk_branch/$apk_arch"
  # The lag limit: compare with the same branch's index for another arch.
  if [ "$apk_arch" = x86_64 ]; then other=aarch64; else other=x86_64; fi
  other_index=$(apk_index "$other") || return 1
  other_entry=$(apk_entry "$other_index" "$name")
  ov=${other_entry%% *}
  ot=${other_entry#* }
  if [ -n "$ov" ] && [ "$ov" != "$version" ]; then
    [[ $ot =~ ^[0-9]+$ ]] || return 1
    age=$(( ($(date +%s) - ot) / 86400 ))
    # GNU date on the runners, BSD date on a Mac.
    since=$(date -u -d "@$ot" +%F 2>/dev/null || date -u -r "$ot" +%F)
    if [ "$age" -ge "$apk_lag_days" ]; then
      echo "apk $name: $other has had $ov since $since, $apk_arch is stuck at $version: no waiver past $apk_lag_days days"
      return 1
    fi
    apk_note="$apk_note ($other has had $ov since $since: builder lag)"
  fi
  return 0
}

# --- the gate -----------------------------------------------------------------

# One line per package with a finding at or above the cutoff: type, name,
# installed version, whether every such finding has a fix, and the findings.
packages=$(jq -r --arg cutoff "$cutoff" '
  def rank: ascii_downcase | {negligible: 1, low: 2, medium: 3, high: 4, critical: 5}[.] // 0;
  ($cutoff | rank) as $min
  | if $min == 0 then error("unknown severity cutoff: \($cutoff)") else . end
  | [ .matches[] | select((.vulnerability.severity | rank) >= $min) ]
  | group_by([.artifact.type, .artifact.name, .artifact.version])[]
  | [ .[0].artifact.type, .[0].artifact.name, .[0].artifact.version,
      all(.vulnerability.fix.state == "fixed"),
      (map("\(.vulnerability.id) (fix \(.vulnerability.fix.versions | join(", ")))") | unique | join("; ")) ]
  | @tsv' "$report")

left=0
while IFS=$'\t' read -r type name version fixed findings; do
  [ -n "$name" ] || continue
  if [ "$fixed" = true ] && [ "$type" = apk ] && apk_waived "$name" "$version"; then
    echo "::warning::grype waiver: apk $name $version is $apk_note, nothing to upgrade to: $findings"
  elif [ "$fixed" = true ] && [ "$type" != apk ] \
    && [ "$(latest_release "$type" "$name" 2>/dev/null || true)" = "$version" ]; then
    echo "::warning::grype waiver: $name $version is the newest release, nothing to upgrade to: $findings"
  else
    echo "gating: $type $name $version: $findings"
    left=$((left + 1))
  fi
done <<< "$packages"

[ "$left" -eq 0 ] || { echo "$left package(s) with findings at or above $cutoff and a newer release to move to"; exit 2; }
