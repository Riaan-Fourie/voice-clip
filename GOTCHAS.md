# VoiceClip — Gotchas & Lessons Learned

## macOS TCC (Transparency, Consent, Control)

### Apple SFSpeechRecognizer crashes from Python
- Apple's Speech framework requires `NSSpeechRecognitionUsageDescription` in the calling app's Info.plist
- When running via `python main.py`, the "app" is Python.app (a trampoline binary inside the Python framework)
- Python.app's Info.plist doesn't have speech recognition keys → hard TCC crash (SIGKILL)
- **Patching Python.app's Info.plist breaks its code signature** → macOS still rejects it
- `codesign --force --deep --sign -` to re-sign doesn't help — the trampoline delegates to the framework Python
- `tccutil reset SpeechRecognition org.python.python` doesn't help either
- Creating a .app bundle wrapper doesn't work because the Python binary is a trampoline that delegates to framework Python.app — TCC still checks that binary's plist
- **Solution: Don't use Apple Speech from Python. Use mlx-whisper instead (no TCC needed).**

## Hotkey Detection

### Fn key is unusable on macOS
- Fn is intercepted by macOS system (triggers dictation, emoji picker, Spotlight depending on settings)
- CGEventTap never sees Fn events — they're consumed before reaching user-space event taps
- **Solution: Use Right Command key instead**

### pynput requires Input Monitoring permission
- pynput uses `CGEventTapCreate` internally but macOS classifies it as Input Monitoring, not Accessibility
- User rejected granting Input Monitoring (too broad)
- **Solution: Use CGEventTap directly via Quartz — only needs Accessibility permission**

### NSEvent.addGlobalMonitorForEvents doesn't fire for modifier-only keys
- Only fires for "complete" key events (keyDown/keyUp), not flagsChanged for modifiers pressed alone
- **Solution: CGEventTap with kCGEventFlagsChanged mask**

### CGEventTap must be on main thread's run loop
- If attached to a background thread's run loop, HID events are never delivered
- Must call `CGEventTapCreate` + `CFRunLoopAddSource` on the main thread BEFORE `NSApplication.run()`
- rumps.App.run() starts the NSApplication run loop, so attach the tap in __init__ before .run()

### NEVER do blocking work in the tap callback (issue #156)
- The tap callback runs on the main run loop. If it blocks longer than macOS's tap timeout (~1s), macOS disables the tap.
- We hit this because the release handler called `recorder.stop()` (closing the PortAudio stream + assembling a 31s WAV) synchronously inside the callback. A long hold blew the timeout, the tap was disabled, and the app went silently dead while still "running".
- **Solution: the callback only does cheap flag/debounce checks; press/release handlers are dispatched to worker threads (`HotkeyListener._dispatch`).**

### A disabled tap may not recover from `CGEventTapEnable` alone — recreate it
- Once the tap/source is wedged (run loop stops delivering events to it), re-enabling with `CGEventTapEnable(tap, True)` does NOT restore delivery — the old watchdog looped on this forever.
- **Solution: the watchdog tears down the source (`CFRunLoopRemoveSource`) and rebuilds the tap from scratch (`_recreate_tap`) when a re-enable doesn't stick after a couple of checks.** When the run loop IS healthy, the in-callback re-enable handles transient disables instantly; recreation is the backstop for the wedged case.

### Lazily-bound Quartz symbols can race when first touched from a background thread
- `Quartz.CGEventTapIsEnabled` is only used by the watchdog thread. The first access went through pyobjc's lazy import and intermittently raised `KeyError` from a background thread.
- **Solution: "warm up" such symbols by referencing them once on the main thread in `start()` before spawning the watchdog.**

## Transcription pipeline

### A raised exception in the transcribe thread can wedge dictation forever (issue #170)
- `_do_transcribe` runs on a daemon thread, mutates AppKit/rumps UI off the main thread, and the app gates new recordings on a `self._transcribing` flag.
- The flag was cleared only as the *last statement* of `_do_transcribe`. If anything before it raised — a `unknown format: 3` WAV decode error, a `rumps.notification` failure, any off-main-thread UI call — the flag stayed `True`, and `_on_hotkey_press` then silently ignored every future key-press. The app looks alive (icon present, CGEventTap healthy) but does nothing. This is a *different* failure from the #156 tap-wedge.
- **Solution: transcription runs through `_safe_transcribe`, which clears the flag in a `finally`.** Belt-and-suspenders: `_on_hotkey_press` force-resets the flag if it's been held past `TRANSCRIBE_STUCK_TIMEOUT` (30s).
- **But a flag reset alone does NOT recover a true *hang*** — see the next entry.

### A hang INSIDE the native transcribe call can't be unwedged in-process — re-exec (issue #187 / jarvis-system #6)
- On 2026-06-30 a transcription hung *inside* `mlx_whisper.transcribe` (native Metal) and never returned. The #170 backstop fired (`_transcribing stuck 556s — force-resetting`) and cleared the flag, but the app stayed functionally dead: every later press logged PRESS/RELEASE with **no `Transcribing` line** until a manual `kill`+restart.
- Why a reset isn't enough: Python can't kill the wedged worker thread, clearing the gate just piles the next recording behind the same stuck GPU queue, and a fresh `Transcriber` reuses `mlx_whisper`'s **process-global** model singleton. Nothing in-process clears a wedged Metal command queue.
- **Solution: a background `_transcribe_watchdog` re-execs the process (`os.execv`) when a transcription is stuck past the timeout AND its worker thread is still alive** (`_stuck_recovery_action() == "reexec"`). `execv` keeps the PID but discards all in-process state — the automatic equivalent of the manual kill+restart. A *leaked* gate (worker already dead) still gets the cheap flag reset; only a live wedge re-execs.
- The watchdog can run during a wedge **because a native Metal hang releases the GIL** (confirmed: the incident log still recorded hotkey events while transcription was wedged).
- **Self-relaunch via `execv`, NOT self-exit.** `execv` keeps the pid, so the process stays the launcher's child and keeps its grants, and recovery doesn't wait on launchd's restart throttle or the 120s watchdog.
- The instance-lock fd is opened `O_CLOEXEC` so the exec releases the `flock` and the fresh image re-acquires it; without it the re-exec'd process would see the lock held and exit as a false "duplicate". Witnessed end-to-end by `tests/manual_reexec.py`.

### Whisper does not see only PCM — decode defensively
- The Recorder always writes 16-bit PCM, but a format-3 (IEEE-float) WAV reached the decoder on 2026-06-26. Python's stdlib `wave` module is PCM-only and raises `wave.Error: unknown format: 3` for it.
- **Solution: `_wav_bytes_to_float32` falls back to libsndfile (`soundfile`) for anything `wave` rejects** (lazy import — only the rare non-PCM path pays the cost). `soundfile` had been removed from `requirements.txt`; it's back for this.

### Maccy keeps every clipboard write unless told one replaces another (#629)
- `pbcopy` (and any plain write) makes Maccy record a new history entry, so each dictation piled up.
- Maccy honours `x.nspasteboard.ModifiedType`: a write carrying it, valued with an earlier write's `changeCount`, deletes that earlier entry. It also honours `org.nspasteboard.TransientType`, but that keeps a write out of history entirely, not just the old ones.
- Maccy holds the `changeCount` → entry map in memory, so the chain breaks once whenever Maccy restarts. Never persist VoiceClip's side of it: the counter restarts at logout, and a stale value could delete an unrelated entry.
- NSPasteboard is main-thread-only (not documented; reported from Apple), so `_copy_to_clipboard` hops to the main thread with a timeout and falls back to `pbcopy`.

## Audio

### PortAudio can DEADLOCK CoreAudio while closing a stream (#333)
- `recorder.stop()` never returned on 2026-08-11. Two threads, each holding the
  lock the other wanted:
  - **Python thread:** `FinishStoppingStream` -> `AudioOutputUnitStop` ->
    `AudioDeviceStop_mac_imp` -> `HALC_ProxyIOContext::StopIOProc` ->
    `HALB_Mutex::Lock()` — blocked
  - **CoreAudio IO thread:** `HALC_ProxyIOContext::IOWorkLoop()` ->
    PortAudio's `startStopCallback` -> `AudioUnitGetProperty` ->
    `std::recursive_mutex::lock()` — blocked
- PortAudio calls `AudioUnitGetProperty` from *inside* the IO workloop. Classic
  ABBA. 1647/1647 stack samples frozen in it — stuck, not slow
- Preceded in `stdout.log` by `PaMacCore (AUHAL) Error on line 1322: err='-10851'`
- **The HAL mutex is PROCESS-GLOBAL.** Once this happens the process can never do
  audio again; no flag reset, new `Recorder`, or stream reopen can help
- **Solution: `_audio_call()` marks the call in flight, the watchdog re-execs
  after `AUDIO_CALL_STUCK_TIMEOUT`.** Re-exec is the only recovery that exists
- Suspected aggravator: `resolve_with_refresh()` re-initialises PortAudio on
  EVERY recording when the preferred mic (AirPods) isn't connected — a lot of
  AUHAL teardown/setup churn for a race to find. Not yet changed: rate-limiting
  the refresh would regress the #265/#270 reconnect responsiveness

### Diagnosing a wedged VoiceClip: `sample`, not py-spy
- `py-spy dump` needs **root** on macOS (`task_for_pid`) — useless in a
  non-interactive shell with no sudo password
- `sample <pid> 2 -f out.txt` needs **no privileges** for your own process and
  gives full native stacks — which is what you need anyway, because these
  wedges are in CoreAudio/Metal, below Python
- **Take the sample BEFORE killing.** The stack IS the diagnosis and a restart
  destroys it forever. (#333's whole root cause came from one 2-second sample)
- A wedged process **ignores SIGTERM** — the run loop never runs Python's signal
  handler. Go straight to `kill -9`

### AirPods mic flips the Bluetooth link to HFP (harsh audible clip)
- Opening ANY AirPods mic stream renegotiates A2DP -> HFP: playback crunches to
  call quality with a harsh clip, popping back ~1s after the mic closes
- OS/Bluetooth-level; no app can remove it (issue #190 was reverted over this)
- macOS 26 "studio-quality" AirPods recording does NOT reach plain CoreAudio
  streams — probed 2026-07-17: nominal rate stays 24kHz wideband, not 48kHz
- **Solution: Transition submenu (#264) masks the flip — Hold Volume (default,
  #269), Volume Fade or Auto-Pause Music; zero overhead on non-Bluetooth mics**

### The HFP flip can make playback JUMP IN VOLUME (#269)
- macOS remembers an output volume per Bluetooth profile. When A2DP and HFP
  have drifted apart, opening the mic swaps in HFP's level with no warning —
  measured 2026-07-20 on AirPods Pro 3: A2DP 38 -> HFP **50** -> back to 38
- Nothing in VoiceClip caused it; it reproduced with `transition_mode: off`
- **The two levels are NOT independent once you write one.** Setting the
  volume while HFP is live sets BOTH profiles, and they then track each other
  under any subsequent write. A single correction therefore fixes the
  divergence permanently — which is also why the bug is hard to re-create
  once healed (probing it destroys the very state you are trying to test)
- **Solution: Hold Volume mode** — read the level just before the flip, write
  it back once HFP is live. Cheap and self-healing, and a no-op when the
  profiles already agree
- The pre-flip read is done OFF-THREAD: `pre_open` runs on the hotkey press
  path and an osascript round trip is ~124ms, enough to clip the first word.
  Measured margin: read completes at ~122ms, stream goes live at ~248ms, so
  the async read still captures the pre-flip level. If it does not land in
  time the correction is skipped rather than guessed

### AirPods mic produces poor transcription
- Bluetooth SCO/HFP codec is low quality (8kHz mono)
- Whisper struggles with this audio quality
- Originally solved by hard-preferring the MacBook built-in mic
- **Superseded (Jarvis #263): Riaan accepts the trade-off for convenience — AirPods
  is now the default, with a Microphone submenu (persisted to
  `~/.voice-clip/settings.json`) to switch back to MacBook Mic / System Default
  in one click. If transcription quality drops noticeably, that toggle is the fix.**

### VU meter sensitivity
- int16 audio RMS for normal speech at MacBook mic distance: ~200-2000
- Dividing by 8000 makes bars barely move at normal volume
- **Solution: Divide by 1500 for good sensitivity at normal speaking distance**

## Overlay / Window

### NSWindow cannot appear above fullscreen apps
- Even with high window levels, NSWindow from a non-fullscreen app won't render on fullscreen spaces
- `NSWindowCollectionBehaviorCanJoinAllSpaces` alone is not enough
- **Solution: Use NSPanel with NSWindowStyleMaskNonactivatingPanel + setFloatingPanel_(True) + setHidesOnDeactivate_(False)**
- Also use `orderFrontRegardless()` instead of `orderFront_(None)`
- Collection behavior: `canJoinAllSpaces | fullScreenAuxiliary | stationary`

### setFloatingPanel_(True) silently clobbers the window level
- `setFloatingPanel_(True)` forces the panel to `NSFloatingWindowLevel` (**3**), discarding
  any `setLevel_()` called before it. Measured: `setLevel_(1100)` → `level()` is 1100, then
  `setFloatingPanel_(True)` → `level()` is **3**.
- Level 3 still beats ordinary windows (level 0), so the overlay looks fine over Chrome,
  Finder and the desktop. It is **not** enough to clear a native-fullscreen space — the
  mascot never drew over Comet (#284).
- **Solution: always call `setLevel_(ABOVE_ALL_LEVEL)` LAST**, after `setFloatingPanel_`,
  and re-assert it on every `show()` (`_raise_level()`) rather than treating it as write-once.
- Verify with `CGWindowListCopyWindowInfo` — `kCGWindowLayer` for the Python overlay window
  must read 1100, not 3. Do not trust the source order; measure the live window.

### A long-lived overlay window can wedge — and AppKit will lie about it (#323)
- The overlay panel is created once per process. After enough uptime + Space churn macOS
  can leave that window **permanently unable to join any Space**. Measured on a 6-day-old
  process: `alpha` animated 0.0 → 1.0, `kCGWindowLayer` 1100, bounds an exact match for the
  display — and `kCGWindowIsOnscreen` **False** on every single recording. Nothing rendered
  for six days.
- **`NSWindow.isVisible()` is useless for this.** A wedged window reports visible, accepts
  `setAlphaValue_` and `orderFrontRegardless` without error, and keeps a correct frame and
  level. Only the WindowServer knows: check membership in
  `CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly)` by `windowNumber()`.
- **It is not a config bug — don't go hunting collection behaviours.** A throwaway process
  creating panels with the *identical* level + `CanJoinAllSpaces|FullScreenAuxiliary|Stationary`
  config rendered fine on the same fullscreen Space at the same moment. The *window instance*
  is the stale thing, which is why re-asserting the screen (#275) or the level (#284) can't
  rescue it — those patch a property of a window that itself needs replacing.
- **Solution: verify on screen ~0.35s after `show()` and rebuild the panel if not** (see
  `_verify_onscreen` / `_rebuild_window`). Check late — a probe inline after
  `orderFrontRegardless` always reads False because compositing hasn't settled. Rebuild at
  most once per recording, and never when healthy (rebuilding every show thrashes the
  WindowServer and restarts the mascot animation). Re-arm the `NSTimer` after a rebuild — it
  targets the *view*, which the rebuild replaces.
- **The scariest part was the log.** `_show_on_main` → record → transcribe stayed perfectly
  paired the whole six days. Any silent-render failure must log explicitly, or it is invisible.

### Mascot assets: where they come from and how the cheeks are found (#273, #1169)
- **Pikachu is GIPHY `FCffpN404oRZpFbSzl`** ("3D Yes Sticker by Pokémon"). That 3D
  set covers the starters and Pikachu only. **GIPHY has no 3D Raichu** (searched by
  title, tag and Pokédex number on 4 Dec 2026). The official "Gen 1 Sticker by
  Pokémon" set is 2D art with a white outline; Raichu `Kumur5n4lxLkTaQ1Ep` comes from
  it, as did the #274 roster picks. The only 3D moving Raichus found elsewhere are
  game sprites about 100 px tall, too small for a 118 pt mascot at 2x
- **Decoded frames are held in memory once drawn:** width x height x 4 bytes each.
  Pikachu (480 px, 20 frames) holds about 18 MB. Raichu's sticker at 480 px with 75
  frames would hold 69 MB, so it ships at 240 px (the mascot's 2x size) with every
  other frame, about 9 MB. `_forget_mascots()` drops the form no longer on screen
- **Cheek anchors are baked, never found at runtime** (`scripts/bake_mascot.py`).
  Colour alone is not enough on either mascot:
  - Pikachu's mouth is red like its cheeks, and the far cheek is in shadow, often
    *smaller* than the mouth. "Two largest red blobs" picks the mouth. The mouth
    always sits between the cheeks, so the far cheek is the red blob furthest from
    the near (largest) one
  - Raichu's cheeks are yellow, and so are its ears and its tail bolt. The red mouth
    is the reference: the cheeks are the compact yellow blobs within a fifth of the
    frame of it, one per side. The turned-away cheek is a crescent, so allow an
    aspect ratio up to 3
- Always check a bake with `--crosshair` and look at every frame. Run
  `--check` on Pikachu to confirm the script still reproduces the committed anchors

### Drawing the evolution (#1169)
- **Python helpers on the NSView subclass need `@objc.python_method`.** Without it
  PyObjC turns `begin_evolution(self, a, b)` into a selector, and a mismatch between
  underscores and arguments fails only when called
- **The white silhouette:** draw the frame inside `CGContextBeginTransparencyLayer`,
  then fill white with `NSCompositingOperationSourceAtop`, which paints only where
  the frame is opaque. A shadow set before the layer (`CGContextSetShadowWithColor`,
  offset 0) becomes a glow that follows the outline
- **The 10 s evolution runs on the view's own clock, never a timer.**
  `MascotView.step()` (the overlay's 30 fps `NSTimer` tick) adds to `_elapsed`
  and starts the evolution when it reaches `EVOLVE_AFTER_SECONDS`, then hands
  over to Raichu when the animation ends. `show()` calls `start_recording()`,
  which clears any evolution left by a recording that ended mid-animation and
  resets the clock, so nothing can carry over to the next recording
- **The Thunder Stone's show must never hide a recording.** Outside a recording
  it ends on an `AppHelper.callLater` timer, and a recording can start before
  that fires. Every start or cut bumps `_evo_token`; the end timer carries its
  token and does nothing if it is stale
- The bolts point away from the middle of the mascot's square (Pikachu, #273). On
  Raichu, whose cheeks sit high in the frame, that sends every bolt up, so its
  `anchors.json` sets `"fan": "sideways"`

## LaunchAgent

### launchd must start the launcher app, NEVER python itself (#407)
- macOS checks Accessibility and Microphone against the **responsible process**:
  the app that started the process tree. From Terminal, that is Terminal
- launchd makes every process it starts its own responsible process. A bare
  `python main.py` LaunchAgent is judged as Python.app, which holds no grant
- The CGEventTap is then silently disabled (every 30s the hotkey watchdog
  re-enables it, macOS disables it again). The app looks fine and hears no keys
- **Solution: `~/Applications/VoiceClip Launcher.app`** (`launcher/main.swift`).
  It holds the two grants, and launchd starts it. It spawns python as a child,
  and the child inherits the launcher's grants as it used to inherit Terminal's
- **Spawn and wait, never exec.** An exec turns the responsible process into the
  Python trampoline, and the grants are lost
- **Never rebuild the launcher casually.** It is ad-hoc signed, so its grant is
  pinned to the binary's hash. `scripts/install-launcher.sh` keeps the installed
  app unless you pass `--rebuild`. After a rebuild, switch Accessibility on again
- The launcher waits for Accessibility and asks for the mic before python
  starts, so the one-time prompts never land mid-dictation

### "Is the process running?" is the WRONG health check (#333, jarvis-system #6)
- launchd's `KeepAlive` restarts VoiceClip after a crash or kill. A clean quit
  stays quit. `watchdog.sh` covers the rest on a 120s LaunchAgent timer
- It used to test only `ps -p <pid> | grep main.py`. **Every serious VoiceClip
  failure to date has left the process alive** — wedged transcriber, wedged
  overlay, wedged CoreAudio — so it passed inspection through all of them
- **Solution: heartbeat.** The app stamps `~/.voice-clip/heartbeat` every 5s from
  the MAIN run loop; the watchdog kills + relaunches if it goes stale for 90s
- **It must be driven by a `rumps.Timer`, not a daemon thread.** A background
  thread keeps ticking while the run loop (and its CGEventTap) is wedged — that
  would just re-create the false-healthy reading in a new place
- Ignore a heartbeat whose pid ≠ the running pid: it's a leftover from the
  previous run (or a just-completed re-exec), and judging a live process on it
  would kill a healthy app
- Deploy with `scripts/install-watchdog.sh` — the script and plist are in the
  repo now. They were previously untracked, living only in `~/.voice-clip/`
- A stale heartbeat after sleep is NOT a wedge (#630). The heartbeat timer
  can't fire while the Mac sleeps, and a DarkWake (a ~2s maintenance wake with
  the lid shut) runs the watchdog before the app stamps again. Measure staleness
  from the later of the last stamp and `kern.waketime`, which DarkWakes update
  too, so only time awake counts

### A deliberate quit looks exactly like a crash to the watchdog (#1107)
- The watchdog relaunched whenever no `main.py` ran, so every Quit came back
  within minutes. Exit codes cannot help it: it only sees that nothing runs
- **Solution: the flag `~/.voice-clip/closed` means "closed on purpose".** Quit
  and `voiceclip off` write it. `voiceclip on`, the SwiftBar item and a restart of
  the Mac clear it
- **The gate lives in VoiceClip, not in each starter.** `main.py` calls
  `closed_flag.exit_if_closed()` before any heavy import and before the
  single-instance lock, and exits **0**. The launcher mirrors the 0, so launchd's
  `KeepAlive` leaves it down. A non-zero exit here would make launchd restart it
  in a loop. Keep `closed_flag.py` and `utils.py` stdlib-only, or the gate starts
  paying for AppKit and the speech model on every refused start
- **rumps' own Quit item cannot be hooked.** `App.run()` forces its callback to
  `quit_application`, overwriting yours. Pass `quit_button=None` and add a plain
  `MenuItem("Quit")` that writes the flag, then calls `rumps.quit_application()`
- `voiceclip off` causes one harmless respawn. SIGTERM kills python, the launcher
  exits 143, `KeepAlive` starts it again, and the new process exits 0 at the gate.
  `stderr.log` shows a launcher start and an "exit 0" right after an off. That is
  the gate working, not a crash loop
- **Closed means down.** If a VoiceClip process is still alive while the flag
  is there on two watchdog polls in a row (a Quit that never exited, a failed
  `voiceclip off`), the watchdog ends it (SIGTERM, then SIGKILL) and does not
  relaunch. Left running, a later wedge in it would have no recovery, and the
  SwiftBar item would stay hidden because status says `running`. One poll is
  not enough: it may land a second after a Quit that is still exiting
- The flag counts only if it is newer than `kern.boottime`. The watchdog and the
  command apply the same rule, so a flag left from before a restart never keeps
  VoiceClip down. If the boot time cannot be read, the flag counts
- **`kern.boottime` does not move across sleep, measured on 2 Dec 2026.** It read
  `sec = 1795704880` (26 Nov 16:54:40), matching `who -b` and `last reboot`
  (26 Nov 16:54). `pmset -g log` shows 164 sleeps, 8 full wakes and 157
  DarkWakes since that boot, the last full wake on 1 Dec 16:58, and the seconds
  never changed. Only `usec` moved, by 57 ms within one session (370264 to 427073):
  macOS keeps boottime as "now minus uptime", so a clock correction shifts it.
  NTP corrections are milliseconds. A manual clock change of hours would shift
  it by hours, which is the one way the rule could misfire

### "Is VoiceClip running?" is the pidfile LOCK HOLDER, not a pid plus a name (#1107)
- The pidfile keeps the last pid after VoiceClip exits, and the argv is a bare
  relative `main.py`. `ps -p <pid> | grep main.py` therefore passes for any other
  `python main.py` that reuses the pid. Once `voiceclip off` and the watchdog's
  closed check could kill, that became a way to kill the wrong process
- **Solution: the pid in the pidfile must also hold the pidfile open
  read-write.** VoiceClip opens it `O_RDWR` and holds the flock on that fd for
  its whole life. `lsof -F pa` lists it with access `u`; `cat` and other readers
  show `r` and are ignored. Both scripts check `kill -0` first, so lsof (about
  0.1 s) runs only when the pid is alive
- macOS `lsof` does not show flock locks (its lock column stays blank), so the
  read-write fd is the mark. **Never probe the lock by taking it yourself**: a
  probe that wins the flock for a moment makes a VoiceClip starting at that
  instant exit 0 as a "duplicate", and launchd leaves it down
- If identity cannot be confirmed (lsof missing, or the pid is alive but not
  the holder), `voiceclip off` writes the flag, kills nothing and says so.
  Identity is checked again just before any SIGKILL
- SwiftBar 2.1.1: a plugin that prints nothing shows no item, and a title line
  with an action (`bash=`) and no dropdown runs that action on a left click
  instead of opening a menu. Add a dropdown line and the one-click reopen is gone
- **Do not rely on SwiftBar alone to reopen.** The witness on 2 Dec 2026 found
  that macOS does not show SwiftBar's items in the menu bar on Riaan's Mac at
  all (the older `needs-you` item is hidden too). `voiceclip on` worked, but
  Riaan had nothing to click. Check that a menu-bar item is visible before a
  design leans on it

### Opening VoiceClip by hand while it is closed reopens it (#1107, round 2)
- The gate tells a start by hand from a start by the launchd job by
  `XPC_SERVICE_NAME`. launchd sets it to the job label, and the launcher passes
  its environment to python unchanged (`posix_spawn` with `environ`)
- **Measured on 2 Dec 2026, read-only:** the live VoiceClip python and its
  launcher both had `XPC_SERVICE_NAME=com.riaanfourie.voiceclip`. A throwaway
  `.app` opened with `open -a` (the LaunchServices path that Spotlight, Finder
  and the Dock use) had `XPC_SERVICE_NAME=0`. A shell inside VS Code has
  `application.com.microsoft.VSCode.<n>.<n>`
- A start by hand with the flag there removes the flag, runs
  `launchctl kickstart gui/<uid>/com.riaanfourie.voiceclip`, and exits 0. The
  copy that runs is the job's, so KeepAlive and the watchdog still cover it.
  Running the hand-started copy instead would leave VoiceClip outside launchd
- **Fail closed.** A missing or empty `XPC_SERVICE_NAME` proves nothing, so it
  counts as a launchd start and VoiceClip stays closed. The cost is one more
  step for Riaan (`voiceclip on`); the other way round, a closed VoiceClip could
  come back in a meeting
- `os.execv` (the wedge re-exec) keeps the environment, so a re-exec'd job
  process still carries the label
- The tests set `XPC_SERVICE_NAME` to the label and stub `launchctl` for the
  whole run (`tests/conftest.py`). Without that a test inherits the terminal's
  value, the gate reads it as a start by hand, and a test could kickstart the
  live job

## Packaging

### Python.app trampoline problem
- The `python3` binary in a Homebrew/framework install is a small C trampoline
- It calls `posix_spawn` to launch the real Python from `Python.framework/.../Python.app/Contents/MacOS/Python`
- This means any .app bundle that execs `python3` (a shell-script bundle) takes the framework Python.app's identity for TCC purposes
- **Cannot use Python.app as a proper macOS .app for TCC-gated features**
- A compiled launcher that spawns python as a child does work: the child inherits the launcher's responsibility (see the LaunchAgent gotcha)

## Gesture handling

### Debouncing the release edge strands the recorder (Jarvis #327)
- A press/release gesture is **asymmetric**: the press has a side effect (it opens the mic).
- The original debounce rejected the *release* when the hold was shorter than
  `MIN_HOLD_DURATION`, intending to discard accidental taps. But by then the press had
  already started recording — so "ignore the release" meant "never stop the recorder".
- The recorder then ran until some later, unrelated release happened to clear the
  threshold. Every intermediate press also reset `_press_time`, which is why the final
  stop logged a plausible-looking short hold.
- **The symptom was not "stuck recording".** The overlay is easy to miss, so what the
  user saw was a *short, truncated, unrelated transcript* — a 25s buffer of room audio
  containing one stray sentence transcribes to one stray sentence. It was reported as
  "VoiceClip is truncating my dictation", which sent diagnosis toward Whisper and the
  mic (both innocent) rather than the hotkey state machine.
- Measured over the live debug log before the fix: 27 runaways / 1346 hold recordings,
  median 25.0s, worst 217.4s.
- **Rule: a debounce may change *what a gesture means*, but it must never skip the
  cleanup for a side effect that has already happened.** Sub-threshold releases now
  dispatch `on_cancel` (stop the mic, discard the audio) instead of returning silently.
- Diagnosis tip: `mlx_whisper.transcribe` returns *all* segments. If a long recording
  yields a short transcript, suspect the **audio going in**, not the decoder — feed a
  known-good long WAV through `Transcriber` to rule the decoder out in one step.
