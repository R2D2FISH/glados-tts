#!/bin/sh
# Builds build/GladosVoice.app (the container app + the GLaDOS speech-synthesizer extension) with the command-line
# tools only (xcode-select --install); no Xcode project. rust/libglados_apple.a comes prebuilt (cross-built on Linux);
# REBUILD_RUST=1 rebuilds it from src/ with cargo (rustup needed).
#   SIGN_ID="Apple Development: ..." ./build.sh   signs with a real identity instead of ad hoc ("-")
set -eu
cd "$(dirname "$0")"
ID=${SIGN_ID:--}
T=arm64-apple-macos13.0

# The command-line tools can ship an SDK newer than their swiftc (SDK 27 vs Swift 6.3); pick the newest one that works.
if [ -z "${SDKROOT:-}" ]; then
    probe=$(mktemp -d)/p.swift; echo 'import Foundation' > "$probe"
    for sdk in $(ls -d /Library/Developer/CommandLineTools/SDKs/MacOSX[0-9]*.*.sdk 2>/dev/null | sort -t X -k 3 -rV) $(xcrun --show-sdk-path); do
        if SDKROOT=$sdk swiftc -typecheck -target $T "$probe" 2>/dev/null; then export SDKROOT=$sdk; break; fi
    done
    echo "== SDK ${SDKROOT:-default}"
fi

if [ -n "${REBUILD_RUST:-}" ] || [ ! -f rust/libglados_apple.a ]; then
    # cargo's output stays out of the synced folder
    export CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-$HOME/Library/Caches/glados-voice-target}
    export MACOSX_DEPLOYMENT_TARGET=13.0 # the C parts (espeak-ng) too, as the app
    (cd src/glados-k210/apple && cargo build --release --lib)
    mkdir -p rust && cp "$CARGO_TARGET_DIR/aarch64-apple-darwin/release/libglados_apple.a" rust/
fi

APP=build/GladosVoice.app
EXT=$APP/Contents/PlugIns/GladosVoiceExtension.appex
rm -rf build
mkdir -p "$APP/Contents/MacOS" "$EXT/Contents/MacOS" "$EXT/Contents/Resources"

echo "== extension"
swiftc -O -swift-version 5 -target $T -parse-as-library -application-extension -module-name GladosVoiceExtension \
    -import-objc-header Extension/glados.h Extension/GladosAudioUnit.swift \
    -Lrust -lglados_apple -lobjc -framework CoreML -framework Foundation -framework AVFoundation -framework AudioToolbox \
    -Xlinker -e -Xlinker _NSExtensionMain -Xlinker -application_extension \
    -o "$EXT/Contents/MacOS/GladosVoiceExtension"
cp Extension/Info.plist "$EXT/Contents/"
cp voice.bin "$EXT/Contents/Resources/"

echo "== app"
swiftc -O -swift-version 5 -target $T -parse-as-library -module-name GladosVoice App/GladosVoiceApp.swift \
    -o "$APP/Contents/MacOS/GladosVoice"
cp App/Info.plist "$APP/Contents/"

echo "== sign ($ID)"
codesign -f -s "$ID" --entitlements Extension/Extension.entitlements "$EXT"
codesign -f -s "$ID" --entitlements App/App.entitlements "$APP"
codesign --verify --deep --strict "$APP" && echo "built $APP"
