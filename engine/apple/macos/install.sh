#!/bin/sh
# Copies the app to /Applications, registers the extension, opens the app (which registers the voices).
set -eu
cd "$(dirname "$0")"
[ -d build/GladosVoice.app ] || ./build.sh
killall GladosVoice 2>/dev/null || true
rm -rf /Applications/GladosVoice.app
cp -R build/GladosVoice.app /Applications/
pluginkit -a /Applications/GladosVoice.app/Contents/PlugIns/GladosVoiceExtension.appex
open /Applications/GladosVoice.app
sleep 2
echo "== extension registered?"
pluginkit -m -v -i com.r2d2fish.GladosVoice.Extension || echo "NOT registered"
echo "== audio component (type ausp, subtype glds, manufacturer R2DF)?"
auval -s ausp 2>/dev/null | grep -i glds || echo "not listed by auval"
echo
echo "Then: System Settings > Accessibility > Spoken Content > System voice > Manage Voices... / the voice list,"
echo "or the app's Speak button. Logs: log stream --predicate 'subsystem == \"com.r2d2fish.GladosVoice\"'"
