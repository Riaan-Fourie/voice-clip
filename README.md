# VoiceClip

macOS speech-to-text tool. Hold Right Command to record, release to transcribe, result auto-pastes into the focused window.

## Demo

![VoiceClip demo — hold Right Command to record, release to transcribe and auto-paste](demo/voiceclip-demo.gif)

## Download

**[→ Download latest VoiceClip.dmg](../../releases/latest)**

> Requires Apple Silicon (M1/M2/M3/M4) and macOS 13+.
>
> **First launch:** macOS will warn "unidentified developer" — right-click → Open to bypass it. You only need to do this once.

Runs locally on Apple Silicon using mlx-whisper (Metal GPU). No cloud APIs. Internet is only needed once for the first model download.

## How It Works

1. Hold **Right Command** key — recording starts with a floating VU meter overlay
2. Release — audio is transcribed locally via mlx-whisper
3. Result is copied to clipboard and auto-pasted (simulated Cmd+V) into whatever app is focused

## Architecture

| File | Purpose |
|------|---------|
| `main.py` | rumps menubar app + glue logic + auto-paste |
| `hotkey.py` | CGEventTap on main run loop for Right Command detection |
| `recorder.py` | sounddevice audio capture (built-in mic), RMS for VU meter |
| `transcriber.py` | mlx-whisper (`mlx-community/whisper-base-mlx`) on Metal GPU |
| `overlay.py` | Floating VU meter (NSPanel + custom NSView, works in fullscreen) |

## Requirements

- macOS (Apple Silicon)
- Python 3.10+
- **Accessibility permission** for VoiceClip/terminal (for CGEventTap)
- **Microphone permission** (macOS prompt on first recording)

## Install

```bash
./install.sh
```

Installer output:
- Creates `~/.voiceclip` (app + venv)
- Creates `/Applications/VoiceClip.app`

## Usage

Installed app:
- Launch `/Applications/VoiceClip.app`

Development run from this repo:
```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
./venv/bin/python main.py
```

Headless auto-start from this repo, with no Terminal window:
```bash
./scripts/install-launcher.sh   # launcher app + LaunchAgent
./scripts/install-watchdog.sh   # wedge watchdog
./scripts/install-control.sh    # `voiceclip` command + SwiftBar "off" item
```
Then switch on **VoiceClip Launcher** in System Settings > Privacy & Security >
Accessibility, and allow the microphone when asked. Never point a LaunchAgent at
`python main.py` directly: the hotkey tap goes dead (see `GOTCHAS.md`).

Closing it: **Quit** in the VoiceClip menu, or `voiceclip off`, keeps it closed
until you reopen it or the Mac restarts. `voiceclip status` prints `running`,
`closed` or `down`. A crash still restarts it by itself.

Reopening it, any one of:
- Open **VoiceClip Launcher** by hand, from Spotlight, Finder or the Dock. It
  removes the flag, hands the start to the launchd job and quits; VoiceClip's
  icon is back within a few seconds.
- Run `voiceclip on`.
- Click the SwiftBar "off" item, if macOS shows SwiftBar items in your menu bar.

A start by launchd or the watchdog while closed still exits at once and stays
closed.

## Uninstall

```bash
./install.sh --uninstall
rm -f ~/.local/bin/voiceclip ~/.config/swiftbar-plugins/voiceclip-closed.10s.sh ~/.voice-clip/closed
```
The second line removes the `voiceclip` command, its SwiftBar item and any
"closed on purpose" flag that `scripts/install-control.sh` and Quit left behind.

## Key Design Decisions

- **mlx-whisper** over Apple SFSpeechRecognizer — SFSpeechRecognizer crashes from Python due to broken TCC code signature chain
- **CGEventTap** over pynput/NSEvent — pynput needs Input Monitoring; NSEvent can't detect modifier-only keys; CGEventTap works with Accessibility only
- **Right Command** over Fn — macOS intercepts Fn for dictation/emoji
- **NSPanel** over NSWindow — NSPanel floats above fullscreen spaces

See [ARCHITECTURE.md](ARCHITECTURE.md) for the full module breakdown, threading model, and design rationale.
See [GOTCHAS.md](GOTCHAS.md) for macOS-specific pitfalls and workarounds.
See [CHANGELOG.md](CHANGELOG.md) for version history.
