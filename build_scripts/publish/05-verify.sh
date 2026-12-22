#!/bin/bash
#
# 05-verify.sh — verify the exported / notarized Blink.app before it goes
# into the DMG.
#
# Five gates:
#   [1/5] code signature     codesign --verify --deep --strict
#   [2/5] Gatekeeper policy  spctl -a -t exec
#   [3/5] share extension    BlinkShare.appex embedded, signed and sandboxed
#   [4/5] architectures      check-universal.sh on the finished .app —
#                            every Mach-O universal (x86_64 + arm64) and both
#                            slices loading the same libraries
#   [5/5] SDK core           _core has the same UUIDs, per architecture, as
#                            the one staged in Distribution/Resources
#
# Gate 3 exists because a missing share extension is invisible: the app runs
# perfectly, Blink is simply absent from Finder's Share menu and nothing says
# why. Cheaper to fail here than to hear about it from a user.
#
# Gate 3 is the same audit 01-check.sh runs before archiving; the difference
# is what it points at. 01-check.sh audits the staged payload under
# Distribution/ so a problem is caught before archive + notarization; this
# runs on the actual shipping artifact, after Xcode has copied, re-signed and
# stapled it — the last chance to catch something the pipeline introduced
# along the way.
#
# Gate 5 exists because an app archived with an older SDK looks fine: the
# version number is the new one, the fixes made in sipsimple/pjsip are not in
# it. A UUID survives re-signing, so it identifies the build of the binary
# where a checksum would not. It says nothing about a DMG already uploaded.
#
# See check-universal.sh for what the architecture audit covers and how
# slice differences are classified.
#
# Usage:  ./05-verify.sh [/path/to/Blink.app]
# Exit:   0 = all gates pass, 1 = at least one failed.
#
# https://developer.apple.com/library/archive/technotes/tn2206/_index.html

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP="${1:-$SCRIPT_DIR/../../Distribution/Notary/Blink.app}"
AUDIT="$SCRIPT_DIR/check-universal.sh"
STAGED_CORE_DIR="$SCRIPT_DIR/../../Distribution/Resources/lib/sipsimple/core"

if [ ! -d "$APP" ]; then
    echo "error: app bundle not found: $APP" >&2
    echo "       run ./03-export.sh (and ./04-notarize.sh) first." >&2
    exit 1
fi

if [ ! -x "$AUDIT" ]; then
    echo "error: required checker not found or not executable:" >&2
    echo "       $AUDIT" >&2
    exit 1
fi

overall=0

# --------------------------------------------------------------- signature
echo "==> [1/5] Code signature"
echo "    codesign -vv --deep --strict $APP"
if codesign -vv --deep --strict "$APP"; then
    echo "    OK"
else
    echo "    FAILED — signature is not valid." >&2
    overall=1
fi
echo

# -------------------------------------------------------------- Gatekeeper
echo "==> [2/5] Gatekeeper assessment"
echo "    spctl -a -t exec -vvv $APP"
if spctl -a -t exec -vvv "$APP"; then
    echo "    OK"
else
    echo "    FAILED — Gatekeeper rejected the bundle." >&2
    echo "             Not notarized, or the ticket was never stapled" >&2
    echo "             (see ./04-notarize.sh)." >&2
    overall=1
fi
echo

# --------------------------------------------------------- share extension
echo "==> [3/5] Share extension"
APPEX="$APP/Contents/PlugIns/BlinkShare.appex"
if [ ! -d "$APPEX" ]; then
    echo "    FAILED — $APPEX is missing." >&2
    echo "             The Blink target's 'Embed Share Extension' copy phase" >&2
    echo "             did not run, or the BlinkShare target did not build." >&2
    overall=1
else
    echo "    codesign -vv --strict $APPEX"
    if codesign -vv --strict "$APPEX"; then
        echo "    OK — embedded and signed"
    else
        echo "    FAILED — the extension's signature is not valid." >&2
        overall=1
    fi
    if codesign -d --entitlements - --xml "$APPEX" 2>/dev/null | grep -q "app-sandbox"; then
        echo "    OK — sandboxed"
    else
        echo "    FAILED — the extension is not sandboxed; macOS will refuse" >&2
        echo "             to load it (ShareExtension/BlinkShare.entitlements)." >&2
        overall=1
    fi
fi
echo

# ------------------------------------------------------------ architectures
echo "==> [4/5] Architectures"
echo
CHECK_INDENT="    " "$AUDIT" "$APP" || overall=1
echo

# ---------------------------------------------------------------- SDK core
echo "==> [5/5] SDK core"

# "<arch> <uuid>" for each slice of the _core extension in directory $1
core_uuids() {
    dwarfdump --uuid "$1"/_core.cpython-*-darwin.so 2>/dev/null \
        | awk '/^UUID:/ {print $3, $2}' | sort
}

staged_uuids="$(core_uuids "$STAGED_CORE_DIR")"
app_uuids="$(core_uuids "$APP/Contents/Resources/lib/sipsimple/core")"

if [ -z "$staged_uuids" ] || [ -z "$app_uuids" ]; then
    echo "    FAILED — cannot read the _core UUIDs." >&2
    [ -n "$staged_uuids" ] || echo "             staged: $STAGED_CORE_DIR" >&2
    [ -n "$app_uuids" ]    || echo "             app:    $APP" >&2
    overall=1
elif [ "$staged_uuids" = "$app_uuids" ]; then
    echo "$app_uuids" | sed 's/^/    /'
    echo "    OK — same build as Distribution/Resources"
else
    echo "    FAILED — the app does not carry the staged SDK build." >&2
    echo "    staged:" >&2
    echo "$staged_uuids" | sed 's/^/      /' >&2
    echo "    app:" >&2
    echo "$app_uuids" | sed 's/^/      /' >&2
    echo "             Archive again (./02-archive.sh, ./03-export.sh)." >&2
    overall=1
fi

echo
if [ "$overall" -eq 0 ]; then
    echo "==> OK — signature, Gatekeeper, share extension, architectures and SDK core all pass."
    echo "    Proceed with ./06-dmg.sh"
else
    echo "==> FAILED — do not ship this build." >&2
fi
exit "$overall"
