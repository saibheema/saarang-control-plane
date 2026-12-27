#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
swift build --package-path mac
mkdir -p mac/.build
staging=$(mktemp -d mac/.build/client.XXXXXXXX)
app="$staging/Saarang.app/Contents"
mkdir -p "$app/MacOS"
cp mac/Info.plist "$app/"
cp mac/.build/debug/Saarang "$app/MacOS/"
codesign --force --sign - "$staging/Saarang.app"
codesign --verify --strict "$staging/Saarang.app"
if [ -d mac/.build/Saarang.app ]; then
    mv mac/.build/Saarang.app "$staging/previous.app"
fi
mv "$staging/Saarang.app" mac/.build/Saarang.app
