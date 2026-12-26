#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
swift build --package-path mac
app=mac/.build/Saarang.app/Contents
mkdir -p "$app/MacOS" "$app/Resources/saarang/ui"
cp mac/Info.plist "$app/"
cp mac/.build/debug/Saarang "$app/MacOS/"
cp saarang/*.py "$app/Resources/saarang/"
cp saarang/ui/* "$app/Resources/saarang/ui/"
codesign --force --sign - mac/.build/Saarang.app
codesign --verify --strict mac/.build/Saarang.app
