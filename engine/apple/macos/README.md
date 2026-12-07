# GLaDOS Voice for macOS (preliminary)

A macOS system voice: once installed, "GLaDOS (Sarcasm / Deadpan / Announcer / Taunt / Rant)" can be chosen in
System Settings > Accessibility > Spoken Content, and used by VoiceOver, Speak Selection, `say`-style apps and any app
that uses AVSpeechSynthesizer. Apple silicon, macOS 13 or later.

The voice runs in Rust (`rust/libglados_apple.a`, built from `src/`); F0Net and the decoder run on the Neural Engine
through Core ML. No Python anywhere.

## Install

    xcode-select --install      # once: the command-line tools (swiftc, codesign)
    ./build.sh                  # -> build/GladosVoice.app
    ./install.sh                # -> /Applications, registers the extension, opens the app

In the app: pick a voice, **Speak**. The volume slider starts at -30 dB; raise it once it sounds right.
The first sentence after install takes a few seconds longer: Core ML compiles the models once, then caches them.

## If the voices don't appear

- `./install.sh` prints whether the extension is registered (`pluginkit`) and whether the audio unit is listed (`auval`).
- Logs: `log stream --predicate 'subsystem == "com.r2d2fish.GladosVoice"'` while pressing Speak.
- Ad hoc signing may not be enough on some setups: `SIGN_ID="Apple Development: you@example.com (TEAMID)" ./build.sh`
  (any free Apple ID gives one in Xcode > Settings > Accounts).

## Command line

With Rust installed (https://rustup.rs): `cd src/glados-k210/apple && CARGO_TARGET_DIR=~/Library/Caches/glados-voice-target cargo build --release`
(build output outside this synced folder), then `~/Library/Caches/glados-voice-target/aarch64-apple-darwin/release/glados -v "text"` (see `--help`; `--compute rust` runs without Core ML).

License: the G2P is espeak-ng (GPL-3.0), so this build is GPL-3.0.
