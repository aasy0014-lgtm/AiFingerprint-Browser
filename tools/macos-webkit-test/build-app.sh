#!/bin/zsh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PACKAGE_DIR="$ROOT/tools/macos-webkit-test"
BUILD_DIR="${BUILD_DIR:-/private/tmp/macos-webkit-test-build}"
FIXTURE_DIR="$ROOT/tools/ipad-webkit-test/App/Fixture"
OUTPUT_APP="${OUTPUT_APP:-/private/tmp/MacWebKitTest-$(date +%Y%m%d-%H%M%S).app}"

if [[ -e "$OUTPUT_APP" ]]; then
  print -u2 "Refusing to overwrite existing app: $OUTPUT_APP"
  exit 73
fi

swift build --package-path "$PACKAGE_DIR" --build-path "$BUILD_DIR"
mkdir -p "$OUTPUT_APP/Contents/MacOS" "$OUTPUT_APP/Contents/Resources/Fixture"
cp "$BUILD_DIR/debug/MacWebKitTest" "$OUTPUT_APP/Contents/MacOS/MacWebKitTest"
cp "$PACKAGE_DIR/Info.plist" "$OUTPUT_APP/Contents/Info.plist"
cp "$FIXTURE_DIR/index.html" "$FIXTURE_DIR/fixture.css" "$FIXTURE_DIR/fixture.js" \
  "$OUTPUT_APP/Contents/Resources/Fixture/"
print "Built app: $OUTPUT_APP"
