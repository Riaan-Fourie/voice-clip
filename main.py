#!/usr/bin/env python3
"""
VoiceClip — Hold-to-record speech-to-text for macOS.
Hold Right Command key to record, release to transcribe, result auto-pastes.

Uses CGEventTap (passive/listen-only) for hotkey detection.
Requires Accessibility (hotkey) and Microphone permissions.
"""

# Closed on purpose (Jarvis #1107)? Then exit 0 here, before the heavy imports
# below load AppKit and the speech model. This is the single gate: launchd, the
# watchdog, a kickstart and the Mac guard all get the same answer, and the
# launcher mirrors the 0, so launchd leaves VoiceClip down. Stdlib-only module.
# The one exception: opening VoiceClip Launcher by hand (Spotlight, Finder, the
# Dock) reopens it. The gate removes the flag, kickstarts the launchd job and
# exits 0, so the copy that runs is the job's (closed_flag.startup_gate).
import closed_flag

if __name__ == "__main__":
    closed_flag.exit_if_closed()

import atexit
import contextlib
import fcntl
import os
import subprocess
import threading
import time
import logging
import sys

import rumps
from AppKit import NSPasteboard, NSPasteboardItem, NSPasteboardTypeString
from PyObjCTools import AppHelper

from recorder import (
    Recorder,
    MIC_AIRPODS,
    MIC_MACBOOK,
    MIC_SYSTEM,
    MIC_AUTO,
    MIC_PREFERENCES,
    DEFAULT_MIC_PREFERENCE,
)
from room_check import voice_to_noise_db, next_choice
from transcriber import SALVAGE_MARK, Transcriber
from overlay import RecordingOverlay
import mascots
from hotkey import HotkeyListener
from transition import (
    TransitionManager,
    MODE_HOLD,
    MODE_FADE,
    MODE_PAUSE,
    MODE_OFF,
    TRANSITION_MODES,
    DEFAULT_TRANSITION_MODE,
)
from utils import _log, STATE_DIR, LOG_PATH, load_settings, save_settings

# Menu labels for the Microphone submenu, in display order.
MIC_MENU_LABELS = {
    MIC_AUTO: "Auto (by room noise)",
    MIC_AIRPODS: "AirPods",
    MIC_MACBOOK: "MacBook Mic",
    MIC_SYSTEM: "System Default",
}

# Menu labels for the Transition submenu (how to mask the Bluetooth HFP flip
# when recording starts on AirPods), in display order.
TRANSITION_MENU_LABELS = {
    MODE_HOLD: "Hold Volume",
    MODE_FADE: "Volume Fade",
    MODE_PAUSE: "Auto-Pause Music",
    MODE_OFF: "Off",
}

PID_FILE = os.path.join(STATE_DIR, "voiceclip.pid")
_instance_lock_fd = None

# If a transcription has held the `_transcribing` gate longer than this, assume it
# hung. small.en on this Mac transcribes in well under a second; 30s is far beyond
# any real run (incl. the first cold model load). Recovery depends on whether the
# worker thread is still alive: a leaked gate just needs a reset (issue #170), but a
# thread genuinely wedged inside the native MLX/Metal speech-model call needs a full
# process re-exec — no in-process reset can unwedge the GPU (jarvis-system #6).
TRANSCRIBE_STUCK_TIMEOUT = 30.0

# How often the background watchdog checks for a wedged transcription. Kept short so
# recovery is automatic within ~5s of crossing the timeout, with no user keypress.
TRANSCRIBE_WATCHDOG_INTERVAL = 5.0

# The re-exec watchdog only fires when the transcribe THREAD is still alive (a true
# native Metal wedge). But jarvis-system #6 recorded the app sitting dead for HOURS
# while the gate merely "leaked … resetting" on a loop — the wedge was elsewhere
# (a hung recorder.stop, or a stale thread handle), so the classifier kept choosing
# the cheap reset and never escalated. This is the backstop: N consecutive gate-resets
# with no successful transcription in between means something a reset can't fix is
# stuck, so escalate to a full re-exec — the same recovery a native wedge already gets.
RESET_ESCALATE_THRESHOLD = 3

# A blocking call into the native audio stack (PortAudio → CoreAudio HAL) that has
# not returned within this many seconds is deadlocked, not slow: a real start()/stop()
# is milliseconds. Issue #333 caught PortAudio's `startStopCallback` calling
# `AudioUnitGetProperty` from inside the CoreAudio IO workloop (holding the HAL mutex,
# wanting the AudioToolbox mutex) while `FinishStoppingStream` on the Python thread
# held AudioToolbox and wanted HAL — a textbook ABBA deadlock, 1647/1647 stack samples
# frozen in it. The HAL mutex is PROCESS-GLOBAL, so once this happens the process can
# never do audio again and no in-process reset can help: re-exec is the only recovery.
AUDIO_CALL_STUCK_TIMEOUT = 10.0

# How long a hotkey handler waits for `_rec_lock` before giving up on this gesture.
# In #333 the lock was held forever by the deadlocked `recorder.stop()`, so every
# later press blocked *inside the CGEventTap callback*. A tap callback that doesn't
# return promptly is disabled by macOS, which would have cost us the hotkey itself on
# top of the wedge. Bailing out keeps the tap responsive; the watchdog does recovery.
REC_LOCK_ACQUIRE_TIMEOUT = 2.0

# Heartbeat for the EXTERNAL watchdog (~/.voice-clip/watchdog.sh). Touched from the
# main run loop, so a stale file means the run loop itself is wedged — the one failure
# `ps -p <pid>` can never see, and the reason #333 sat dead for 31 minutes with four
# recovery mechanisms armed and a "healthy" process.
HEARTBEAT_PATH = os.path.join(STATE_DIR, "heartbeat")
HEARTBEAT_INTERVAL = 5.0

# Clipboard history (Maccy) should hold only the latest dictation, not every one
# (#629). Maccy reads this pasteboard type as "this write replaces an earlier one":
# its value is the changeCount of that earlier write, and Maccy deletes the entry it
# recorded then. Clipboard managers that don't know the type ignore it.
MACCY_MODIFIED_TYPE = "x.nspasteboard.ModifiedType"

# changeCount of VoiceClip's own last clipboard write; main thread only. Kept in
# memory on purpose: the counter restarts at logout, so a value saved to disk could
# name an unrelated Maccy entry and delete it. The cost is that a restart of either
# app leaves one older dictation behind.
_last_clip_change_count = None

# NSPasteboard is main-thread-only, so a clipboard write from the transcribe thread
# hops to the main thread and waits this long for it. Past that the run loop is
# wedged, and pbcopy writes the text instead: the dictation still lands and pastes,
# but no later write can replace it, so that one stays in Maccy's history.
CLIPBOARD_MAIN_THREAD_TIMEOUT = 2.0

os.makedirs(STATE_DIR, exist_ok=True)

logging.basicConfig(
    filename=LOG_PATH,
    level=logging.DEBUG,
    format="%(asctime)s %(message)s",
)
log = logging.getLogger("voiceclip")


class VoiceClipApp(rumps.App):
    def __init__(self):
        super().__init__(
            name="VoiceClip",
            icon=None,
            title="\U0001f399",  # 🎙
            # rumps forces its own Quit item's callback to quit_application, which
            # exits without the closed flag, so the watchdog brought VoiceClip back
            # within minutes (#1107). Our own Quit item replaces it (`_on_quit`).
            quit_button=None,
        )
        _log("init: creating overlay")
        # Pikachu or, once evolved, Raichu (#1169). A settings read that fails
        # is just defaults, so this never stops the app from starting.
        mascot_progress = mascots.current()
        self.overlay = RecordingOverlay(mascot=mascot_progress.stage)
        _log("init: creating recorder")
        settings = load_settings()
        mic_pref = settings.get("mic_preference", DEFAULT_MIC_PREFERENCE)
        if mic_pref not in MIC_PREFERENCES:
            mic_pref = DEFAULT_MIC_PREFERENCE
        transition_mode = settings.get("transition_mode", DEFAULT_TRANSITION_MODE)
        if transition_mode not in TRANSITION_MODES:
            transition_mode = DEFAULT_TRANSITION_MODE
        self.transition = TransitionManager(mode=transition_mode)
        self.recorder = Recorder(
            on_level=self._on_audio_level,
            mic_preference=mic_pref,
            hooks=self.transition,
        )
        # Auto mic (#767): remember the last room-check choice across restarts,
        # so a restart in a noisy room does not cost one bad dictation.
        auto_choice = settings.get("auto_mic_choice", MIC_MACBOOK)
        if auto_choice in (MIC_AIRPODS, MIC_MACBOOK):
            self.recorder.auto_choice = auto_choice
        _log("init: creating transcriber")
        self.transcriber = Transcriber()
        # Load the speech model now, off the main thread, so the first dictation
        # after a start or re-exec does not wait ~4 s for it (#769).
        threading.Thread(target=self.transcriber._ensure_init, daemon=True).start()
        # A dictation saved just before a re-exec is transcribed and put on the
        # clipboard as soon as the model is ready (#998).
        threading.Thread(target=self._recover_salvaged, daemon=True).start()
        _log("init: transcriber done")
        self._key_pressed = False
        # Recording state machine. mode: None (idle) | "hold" (classic hold Right-Cmd,
        # stops on release) | "locked" (hands-free, started/stopped by the Right-Shift+Cmd
        # toggle so you can walk away from the keyboard). _recording gates both.
        self._recording = False
        self._mode = None
        # Serialise the press/release/toggle handlers — they arrive on separate
        # dispatch threads and a chord can race a plain press, which without this
        # could double-open the recorder.
        self._rec_lock = threading.RLock()
        self._transcribing = False
        self._consecutive_resets = 0  # gate-leak resets since the last good transcription
        self._transcribe_started_at = 0.0  # monotonic ts; backstop for a hung transcribe
        self._transcribe_thread = None  # the in-flight worker; lets the watchdog tell a
        #                                 true native wedge (alive) from a leaked gate (dead)
        # In-flight blocking call into the native audio stack, guarded by
        # `_audio_call()`. The watchdog re-execs if one never returns (#333).
        self._audio_call_name = None
        self._audio_call_started_at = 0.0
        self._lock_timeout_logged = False  # log a lock timeout once, not per keypress

        # Build menu — Microphone submenu holds one check-marked item per
        # preference; picking one persists to ~/.voice-clip/settings.json.
        self._mic_items = {}
        mic_menu = rumps.MenuItem("Microphone")
        for pref in MIC_PREFERENCES:
            item = rumps.MenuItem(MIC_MENU_LABELS[pref], callback=self._on_mic_select)
            item.state = 1 if pref == mic_pref else 0
            self._mic_items[pref] = item
            mic_menu.add(item)
        self._transition_items = {}
        transition_menu = rumps.MenuItem("Transition")
        for mode in TRANSITION_MODES:
            item = rumps.MenuItem(
                TRANSITION_MENU_LABELS[mode], callback=self._on_transition_select
            )
            item.state = 1 if mode == transition_mode else 0
            self._transition_items[mode] = item
            transition_menu.add(item)
        # Mascot submenu (#1169): a greyed progress line, then Evolve (enabled
        # while Pikachu) and Devolve (enabled while Raichu). One click each, no
        # confirmation.
        self._mascot_progress_item = rumps.MenuItem(
            mascots.progress_label(mascot_progress), callback=None)
        self._evolve_item = rumps.MenuItem(mascots.EVOLVE_LABEL, callback=self._on_evolve)
        self._devolve_item = rumps.MenuItem(mascots.DEVOLVE_LABEL, callback=self._on_devolve)
        mascot_menu = rumps.MenuItem("Mascot")
        mascot_menu.add(self._mascot_progress_item)
        mascot_menu.add(self._evolve_item)
        mascot_menu.add(self._devolve_item)
        self._refresh_mascot_menu(mascot_progress)
        self.menu = [
            rumps.MenuItem("Status: Ready", callback=None),
            None,  # separator
            mic_menu,
            transition_menu,
            mascot_menu,
            None,
            rumps.MenuItem("Retry Failed (0)", callback=self._retry_failed),
            None,
            rumps.MenuItem("Quit", callback=self._on_quit),
        ]
        self._update_failed_count()

        # Start hotkey listener (CGEventTap — passive, Accessibility only)
        log.info("Starting VoiceClip — registering CGEventTap hotkey listener")
        self._hotkey = HotkeyListener(
            on_press=self._on_hotkey_press,
            on_release=self._on_hotkey_release,
            on_toggle=self._on_hotkey_toggle,
            on_cancel=self._on_hotkey_cancel,
        )
        self._hotkey.start()
        log.info("Hotkey listener started")

        # Background watchdog: re-exec the process if a transcription hangs inside the
        # native MLX/Metal speech-model call (jarvis-system #6). The hotkey-press backstop
        # only recovers on the *next* press; this recovers with no user interaction.
        self._transcribe_watchdog_thread = threading.Thread(
            target=self._transcribe_watchdog, daemon=True
        )
        self._transcribe_watchdog_thread.start()

        # Heartbeat for the external watchdog. Deliberately driven by a rumps.Timer
        # (main run loop) rather than a daemon thread: a background thread would keep
        # ticking while the run loop — and with it the CGEventTap — was wedged, which
        # is exactly the false "healthy" reading we are trying to eliminate (#333).
        self._touch_heartbeat()
        self._heartbeat_timer = rumps.Timer(self._touch_heartbeat, HEARTBEAT_INTERVAL)
        self._heartbeat_timer.start()

    def _on_quit(self, _sender=None):
        """Quit from the menu: write the closed flag, then quit (#1107).

        The flag tells the watchdog and the start-up gate that this exit was on
        purpose, so VoiceClip stays closed until `voiceclip on`, the menu-bar item,
        or the next restart of the Mac. If the flag cannot be written, quit anyway:
        that is no worse than before, when every quit came back."""
        try:
            closed_flag.write_flag("Quit from the VoiceClip menu")
            _log("quit: closed on purpose from the menu, flag written")
        except Exception as e:
            log.error(f"quit: could not write the closed flag: {e}")
            _log(f"quit: could not write the closed flag: {e}")
        rumps.quit_application()

    def _touch_heartbeat(self, _timer=None):
        """Stamp the heartbeat file — proof the main run loop is still turning."""
        try:
            with open(HEARTBEAT_PATH, "w") as fh:
                fh.write(f"{int(time.time())} {os.getpid()}\n")
        except Exception as e:  # never let a disk hiccup kill the run loop
            log.warning(f"heartbeat write failed: {e}")

    @contextlib.contextmanager
    def _audio_call(self, name: str):
        """Mark a blocking call into the native audio stack as in-flight.

        Everything between `recorder.start()`/`recorder.stop()` and CoreAudio is
        native code holding native mutexes; Python cannot interrupt or time it out.
        All we can do is record that we went in and when — the watchdog notices we
        never came out and replaces the process (#333). Deliberately just two plain
        attribute writes: the watchdog must be able to read this state without taking
        any lock, because in a real wedge every lock in the app is already held.
        """
        self._audio_call_name = name
        self._audio_call_started_at = time.monotonic()
        try:
            yield
        finally:
            self._audio_call_started_at = 0.0
            self._audio_call_name = None

    def _audio_wedge_seconds(self) -> float:
        """Seconds the current native audio call has been in flight (0.0 if none).

        Lock-free by design — see `_audio_call`.

        `getattr` rather than plain attribute access because this runs inside the
        watchdog, the last line of defence: if it ever raised (partially-built app,
        an attribute renamed by a future refactor) the exception would be swallowed
        by the loop's `except` and EVERY recovery mechanism would go quietly dead —
        the same silent-failure shape as the bug it exists to catch.
        """
        started = getattr(self, "_audio_call_started_at", 0.0)
        if not started:
            return 0.0
        return max(0.0, time.monotonic() - started)

    def _acquire_rec_lock(self, what: str) -> bool:
        """Take `_rec_lock` for a hotkey gesture, or give up and say so.

        Returns False if the lock could not be taken in time — the caller must
        return immediately rather than block. See REC_LOCK_ACQUIRE_TIMEOUT: this
        runs on the CGEventTap callback thread, and blocking there gets the tap
        killed by macOS on top of whatever wedged us (#333).
        """
        if self._rec_lock.acquire(timeout=REC_LOCK_ACQUIRE_TIMEOUT):
            self._lock_timeout_logged = False
            return True
        if not self._lock_timeout_logged:
            self._lock_timeout_logged = True
            stuck = self._audio_wedge_seconds()
            detail = (
                f"native audio call '{self._audio_call_name}' in flight {stuck:.0f}s"
                if stuck else "holder unknown"
            )
            log.error(f"{what}: _rec_lock unavailable after "
                      f"{REC_LOCK_ACQUIRE_TIMEOUT:.0f}s — {detail}")
            _log(f"{what}: _rec_lock unavailable — {detail}")
        return False

    def _recover_if_stuck(self) -> bool:
        """If a transcription is in flight, decide whether we can start a new
        recording. Returns True if the caller should abort (legitimately busy).

        Shared by the press path and the lock toggle so both agree on recovery.
        """
        if not self._transcribing:
            return False
        action = self._stuck_recovery_action()
        if action == "busy":
            return True
        stuck_for = time.monotonic() - self._transcribe_started_at
        if action == "reexec":
            # Thread still alive past the timeout = wedged in the native
            # MLX/Metal speech-model call. No reset can unwedge it (jarvis-system #6).
            log.error(f"Transcription wedged {stuck_for:.0f}s (on press) — re-execing")
            _log(f"Transcription wedged {stuck_for:.0f}s (on press) — re-execing")
            self._reexec()  # never returns
        # "reset" — gate leaked but the worker already died (issue #170)
        log.warning(f"_transcribing gate leaked {stuck_for:.0f}s — force-resetting")
        _log(f"_transcribing gate leaked {stuck_for:.0f}s — force-resetting")
        self._transcribing = False
        self._note_gate_reset()  # escalates to re-exec if this keeps happening
        return False

    def _start_recording(self, mode: str):
        """Begin capturing audio in the given mode ("hold" or "locked")."""
        log.info(f"Start recording (mode={mode})")
        self._recording = True
        self._mode = mode
        self._key_pressed = (mode == "hold")
        label = "Recording (locked)..." if mode == "locked" else "Recording..."
        self._set_status(label)
        self.title = "\U0001f534"  # 🔴
        self.overlay.show()
        try:
            with self._audio_call("recorder.start"):
                self.recorder.start()
        except Exception as e:
            # A dead mic must NEVER be a silent no-op (#265: five recordings
            # failed with zero user-visible signal) — and an exception must
            # never escape into the CGEventTap callback.
            log.error(f"recorder.start failed: {e}", exc_info=True)
            _log(f"recorder.start failed: {e}")
            self._recording = False
            self._mode = None
            self._key_pressed = False
            self.overlay.hide()
            self._set_status(f"Mic error: {str(e)[:40]}")
            self.title = "⚠️"  # ⚠️
            self._notify("Microphone Error", f"Could not open the mic: {str(e)[:80]}")
            threading.Timer(3.0, self._reset_status).start()
            return
        if self.recorder.last_device_name:
            suffix = " (locked)" if mode == "locked" else ""
            self._set_status(f"Recording ({self.recorder.last_device_name}){suffix}...")

    def _on_hotkey_press(self):
        """Right Command pressed — start a hold recording."""
        if not self._acquire_rec_lock("press"):
            return
        try:
            if self._recover_if_stuck():
                return
            if self._recording:
                return  # already recording (hold or locked) — ignore
            self._start_recording("hold")
        finally:
            self._rec_lock.release()

    def _stop_and_transcribe(self):
        """Stop capturing and kick off transcription of what was recorded."""
        log.info("Stop recording — transcribe")
        self._recording = False
        self._mode = None
        self._key_pressed = False
        self._transcribing = True
        self._transcribe_started_at = time.monotonic()
        self._set_status("Transcribing...")
        self.title = "\u23f3"  # ⏳
        self.overlay.hide()

        with self._audio_call("recorder.stop"):
            wav_bytes = self.recorder.stop()

        if not wav_bytes or len(wav_bytes) < 1000:
            self._set_status("Ready (recording too short)")
            self.title = "\U0001f399"  # 🎙
            self._transcribing = False
            return

        # Keep the handle so the watchdog can distinguish a true native wedge
        # (thread still alive) from a merely leaked gate (thread already gone).
        self._transcribe_thread = threading.Thread(
            target=self._safe_transcribe, args=(wav_bytes,), daemon=True
        )
        self._transcribe_thread.start()

    def _on_hotkey_release(self):
        """Right Command released — stop, but ONLY if this was a hold recording.
        A locked recording ignores key release; it stops on the next toggle."""
        if not self._acquire_rec_lock("release"):
            return
        try:
            if self._mode != "hold":
                return
            self._stop_and_transcribe()
        finally:
            self._rec_lock.release()

    def _on_hotkey_cancel(self):
        """Right Command released too fast to be a real hold — an accidental tap.

        The press already opened the mic, so this MUST close it again. Before
        #327 the sub-threshold release was simply swallowed, which left the
        recorder running until some later unrelated release stopped it; the
        resulting minutes-long buffer of room audio transcribed to one stray
        sentence, which reads as "VoiceClip truncated my dictation".

        The audio is discarded rather than transcribed — a hold this short is
        by definition not speech the user meant to dictate.

        A locked recording is untouched: it is deliberately hands-free and
        stops only on the next lock toggle.
        """
        if not self._acquire_rec_lock("cancel"):
            return
        try:
            if not self._recording or self._mode != "hold":
                return
            log.info("Cancel recording — hold too short (accidental tap)")
            _log("Cancel recording — hold too short (accidental tap)")
            self._recording = False
            self._mode = None
            self._key_pressed = False
            self.overlay.hide()
            try:
                with self._audio_call("recorder.stop (cancel)"):
                    self.recorder.stop()  # return value intentionally dropped
            except Exception as e:
                # Never let a mic teardown error escape into the hotkey thread;
                # the gesture is already over and there is nothing to transcribe.
                log.error(f"recorder.stop failed during cancel: {e}", exc_info=True)
                _log(f"recorder.stop failed during cancel: {e}")
            self._reset_status()
        finally:
            self._rec_lock.release()

    def _on_hotkey_toggle(self):
        """Right-Shift+Cmd chord — toggle hands-free (locked) recording.

        idle   → start recording locked (walk away, keep talking)
        locked → stop + transcribe
        hold   → promote the in-progress hold to locked, so releasing the keys
                 no longer stops it."""
        if not self._acquire_rec_lock("toggle"):
            return
        try:
            if self._recording and self._mode == "locked":
                log.info("Lock toggle — stop locked recording")
                self._stop_and_transcribe()
                return
            if self._recording and self._mode == "hold":
                log.info("Lock toggle — promote hold → locked")
                self._mode = "locked"
                self._key_pressed = False
                name = self.recorder.last_device_name
                suffix = f" ({name})" if name else ""
                self._set_status(f"Recording{suffix} (locked)...")
                return
            if self._recover_if_stuck():
                return
            log.info("Lock toggle — start locked recording")
            self._start_recording("locked")
        finally:
            self._rec_lock.release()

    def _on_audio_level(self, level: float):
        """Called from recorder with current audio RMS level."""
        self.overlay.set_level(level)

    def _on_mic_select(self, sender):
        """Microphone submenu click — switch preference and persist it."""
        pref = next(
            (p for p, item in self._mic_items.items() if item is sender),
            DEFAULT_MIC_PREFERENCE,
        )
        self.recorder.mic_preference = pref
        for p, item in self._mic_items.items():
            item.state = 1 if p == pref else 0
        settings = load_settings()
        settings["mic_preference"] = pref
        save_settings(settings)
        log.info(f"Mic preference set to {pref}")
        self._set_status(f"Mic: {MIC_MENU_LABELS[pref]}")
        threading.Timer(3.0, self._reset_status).start()

    def _on_transition_select(self, sender):
        """Transition submenu click — switch HFP-flip masking mode, persist."""
        mode = next(
            (m for m, item in self._transition_items.items() if item is sender),
            DEFAULT_TRANSITION_MODE,
        )
        self.transition.mode = mode
        for m, item in self._transition_items.items():
            item.state = 1 if m == mode else 0
        settings = load_settings()
        settings["transition_mode"] = mode
        save_settings(settings)
        log.info(f"Transition mode set to {mode}")
        self._set_status(f"Transition: {TRANSITION_MENU_LABELS[mode]}")
        threading.Timer(3.0, self._reset_status).start()

    def _do_transcribe(self, wav_bytes: bytes):
        """Run transcription and copy result to clipboard."""
        text, error = self.transcriber.transcribe(wav_bytes)

        if error:
            log.error(f"Transcription error: {error}")
            self._set_status(f"Error: {error[:40]}...")
            self.title = "\u26a0\ufe0f"  # ⚠️
            self._update_failed_count()
            self._notify("Transcription Failed", f"Saved for retry. Error: {error[:60]}")
            threading.Timer(3.0, self._reset_status).start()
        elif text:
            log.info(f"Transcribed: {text[:80]}")
            self._consecutive_resets = 0  # a healthy transcription clears the escalation
            _copy_to_clipboard(text)
            _paste_from_clipboard()
            self._set_status(f"Pasted: {text[:50]}...")
            self.title = "\u2705"  # ✅
            self._notify("Copied to Clipboard", text[:100])
            threading.Timer(3.0, self._reset_status).start()
            if any(c.isalnum() for c in text):
                self._count_dictation()
                self._room_check()
        else:
            self._set_status("No speech detected")
            self.title = "\U0001f399"  # 🎙
        self.recorder.take_probe_audio()  # a clip never outlives its dictation

    # --- mascot evolution (#1169) -------------------------------------------

    def _count_dictation(self):
        """Count a dictation toward Pikachu's evolution, and evolve on the one
        that reaches the threshold. Runs after the paste, on the transcribe
        thread. Never raises: the dictation is already pasted."""
        try:
            progress, evolved = mascots.apply(mascots.count_dictation)
        except Exception as e:
            log.error(f"Mascot count failed: {e}", exc_info=True)
            _log(f"Mascot count failed: {e}")
            return
        self._on_main(self._refresh_mascot_menu, progress)
        if evolved:
            log.info(f"Pikachu evolves into Raichu at dictation {progress.count}")
            _log(f"mascot: Pikachu evolves into Raichu at dictation {progress.count}")
            self.overlay.play_evolution(mascots.PIKACHU, mascots.RAICHU)

    def _on_evolve(self, _sender=None):
        """Menu: Evolve to Raichu (Thunder Stone) — now, whatever the count,
        with the evolution animation."""
        try:
            progress, changed = mascots.apply(mascots.evolve_now)
        except Exception as e:  # an exception must never escape into the run loop
            log.error(f"Evolve failed: {e}", exc_info=True)
            return
        self._refresh_mascot_menu(progress)
        if changed:
            log.info("Evolve to Raichu (Thunder Stone)")
            _log("mascot: Thunder Stone, Pikachu evolves into Raichu")
            self.overlay.play_evolution(mascots.PIKACHU, mascots.RAICHU)

    def _on_devolve(self, _sender=None):
        """Menu: Devolve to Pikachu — at once, no animation. The next evolution
        is the Thunder Stone or another 1,000 dictations from here."""
        try:
            progress, changed = mascots.apply(mascots.devolve)
        except Exception as e:  # an exception must never escape into the run loop
            log.error(f"Devolve failed: {e}", exc_info=True)
            return
        self._refresh_mascot_menu(progress)
        if changed:
            log.info(f"Devolved to Pikachu; evolves again at {progress.evolve_at}")
            _log(f"mascot: devolved to Pikachu, evolves again at dictation {progress.evolve_at}")
            self.overlay.set_mascot(mascots.PIKACHU)

    def _refresh_mascot_menu(self, progress):
        """Show the progress line, and enable the one action that applies (a
        rumps item with no callback is greyed out). Main thread."""
        state = mascots.menu_state(progress)
        self._mascot_progress_item.title = state.progress
        self._evolve_item.set_callback(self._on_evolve if state.evolve_enabled else None)
        self._devolve_item.set_callback(self._on_devolve if state.devolve_enabled else None)

    @staticmethod
    def _on_main(fn, *args):
        """Run fn on the main thread: menus are AppKit, AppKit is main-thread only."""
        if threading.current_thread() is threading.main_thread():
            fn(*args)
        else:
            AppHelper.callAfter(fn, *args)

    def _room_check(self):
        """Auto mic (#767): score the room on the MacBook mic and pick the mic
        for the NEXT dictation. Runs only after a transcription found words
        (Whisper renders a silent or drowned clip as "!"), so a silent hold
        can never read as a noisy room. Never raises: the
        dictation is already pasted, and a failed check just keeps the mic."""
        try:
            if self.recorder.mic_preference != MIC_AUTO:
                return
            audio = self.recorder.take_probe_audio()
            score = voice_to_noise_db(audio) if audio is not None else None
            old = self.recorder.auto_choice
            new = next_choice(old, score)
            shown = "n/a" if score is None else f"{score:.1f} dB"
            log.info(f"Room check: Mac mic voice-to-noise {shown}, next dictation: {new}")
            if new == old:
                return
            self.recorder.auto_choice = new
            settings = load_settings()
            settings["auto_mic_choice"] = new
            save_settings(settings)
            if new == MIC_AIRPODS:
                _show_banner("Mic: AirPods", f"Noisy room ({shown}). The next dictation uses the AirPods.")
            else:
                _show_banner("Mic: MacBook", f"Quiet room ({shown}). The next dictation uses the MacBook mic.")
        except Exception as e:
            log.error(f"Room check failed: {e}", exc_info=True)
            _log(f"Room check failed: {e}")

    def _safe_transcribe(self, wav_bytes: bytes):
        """Thread entry point that GUARANTEES `_transcribing` is cleared.

        `_do_transcribe` runs on this daemon thread and touches AppKit/rumps
        (self.title, _set_status, _notify) off the main thread — any of which can
        raise. If the flag stayed True after such a raise, `_on_hotkey_press` would
        hit `if self._transcribing: return` and silently ignore every future press,
        leaving the app dead-while-running with no log of why (issue #170). The
        `finally` here is the single guarantee that one bad transcription cannot
        permanently wedge dictation.
        """
        try:
            self._do_transcribe(wav_bytes)
        except Exception as e:
            log.error(f"_do_transcribe crashed: {e}", exc_info=True)
            _log(f"_do_transcribe crashed: {e}")
            try:
                self.title = "\U0001f399"  # 🎙
            except Exception:
                pass
        finally:
            self._transcribing = False

    def _stuck_recovery_action(self) -> str:
        """Classify the in-flight transcription so press-path and watchdog agree.

        Returns:
            "busy"   — not stuck (no transcription, or still within the timeout).
            "reset"  — gate held past the timeout but the worker thread is already
                       gone: a cheap flag reset is enough (the leaked-gate case the
                       #170 `finally` is meant to prevent, kept as belt-and-braces).
            "reexec" — gate held past the timeout AND the worker thread is still
                       alive: it's wedged inside the native MLX/Metal speech-model call,
                       which nothing in-process can unwedge (jarvis-system #6). The
                       process must be replaced.
        """
        if not self._transcribing:
            return "busy"
        if time.monotonic() - self._transcribe_started_at <= TRANSCRIBE_STUCK_TIMEOUT:
            return "busy"
        t = self._transcribe_thread
        if t is not None and t.is_alive():
            return "reexec"
        return "reset"

    def _transcribe_watchdog(self):
        """Daemon loop: auto-recover from a hang in native code, in either direction.

        Two failure modes, both invisible to `ps` because the process stays alive:

        1. AUDIO (#333) — `recorder.start()`/`stop()` deadlocks inside the CoreAudio
           HAL. This one also holds `_rec_lock`, so it kills the entire hotkey path,
           not just one recording. Checked first; always fatal, always re-exec.
        2. TRANSCRIPTION (jarvis-system #6) — a hang inside the MLX speech model
           (native Metal) never returns, so the thread stays alive and no in-process
           reset can unwedge the GPU. Every later press logs PRESS/RELEASE with no
           Transcribing line until a manual restart.

        This loop can run *because* both native hangs release the GIL — confirmed
        twice by incident logs still recording hotkey events while wedged.

        What this loop CANNOT catch is a wedge of the main run loop itself (it would
        still tick happily). That is what the heartbeat + external watchdog.sh are
        for; the two mechanisms are deliberately complementary.
        """
        while True:
            time.sleep(TRANSCRIBE_WATCHDOG_INTERVAL)
            try:
                # Check the audio stack FIRST. A wedged CoreAudio call is strictly
                # worse than a wedged transcription: it holds `_rec_lock`, so it
                # takes the whole hotkey path down with it, and it poisons a
                # process-global HAL mutex that no reset can clear (#333).
                wedged_for = self._audio_wedge_seconds()
                if wedged_for > AUDIO_CALL_STUCK_TIMEOUT:
                    name = self._audio_call_name
                    log.error(f"Native audio call '{name}' wedged {wedged_for:.0f}s "
                              "— re-execing to recover (#333)")
                    _log(f"Native audio call '{name}' wedged {wedged_for:.0f}s — re-execing")
                    if name == "recorder.stop":
                        self._salvage_recording()
                    self._reexec()  # never returns

                action = self._stuck_recovery_action()
                if action == "busy":
                    continue
                stuck_for = time.monotonic() - self._transcribe_started_at
                if action == "reexec":
                    log.error(f"Transcription wedged {stuck_for:.0f}s — re-execing to recover")
                    _log(f"Transcription wedged {stuck_for:.0f}s — re-execing to recover")
                    self._reexec()  # never returns
                else:  # "reset"
                    log.warning(f"_transcribing gate leaked {stuck_for:.0f}s — resetting")
                    _log(f"_transcribing gate leaked {stuck_for:.0f}s — resetting")
                    self._transcribing = False
                    self._note_gate_reset()  # escalates to re-exec on repeated leaks
            except Exception as e:
                log.error(f"transcribe watchdog error: {e}", exc_info=True)

    def _note_gate_reset(self):
        """Record a gate-leak reset and escalate to a full re-exec if they keep
        happening. The re-exec watchdog only fires for a *live* wedged thread, but
        jarvis-system #6 saw the app dead for HOURS while the gate merely leaked and
        reset on a loop (the wedge was elsewhere — a hung recorder.stop, a stale
        thread handle — so `_stuck_recovery_action` kept picking the cheap reset). A
        reset that a healthy transcription never follows means something a reset can't
        fix is stuck; after RESET_ESCALATE_THRESHOLD in a row we re-exec (same
        recovery a native wedge already gets). The counter is cleared by a genuinely
        successful transcription in `_do_transcribe`."""
        self._consecutive_resets += 1
        log.warning(f"gate reset #{self._consecutive_resets} since last good transcription")
        if self._consecutive_resets >= RESET_ESCALATE_THRESHOLD:
            log.error(
                f"{self._consecutive_resets} consecutive gate-resets with no successful "
                "transcription — escalating to re-exec (jarvis-system #6)")
            _log(f"{self._consecutive_resets} consecutive gate-resets — re-execing")
            self._reexec()  # never returns

    def _salvage_recording(self):
        """Save the dictation in progress before a re-exec throws it away (#998).

        A wedged `recorder.stop` used to cost the whole recording: on 29 and 30
        Nov holds of 37 s and 65 s vanished. The audio is written to the failed
        folder with SALVAGE_MARK, and `_recover_salvaged` picks it up after the
        restart."""
        try:
            wav_bytes = self.recorder.salvage()
            if wav_bytes:
                self.transcriber._save_failed(wav_bytes, SALVAGE_MARK)
                _log(f"salvage: saved {len(wav_bytes)} bytes before re-exec")
        except Exception as e:
            log.error(f"salvage failed: {e}", exc_info=True)
            _log(f"salvage failed: {e}")

    def _recover_salvaged(self):
        """Transcribe dictations saved by `_salvage_recording`, copy the text to
        the clipboard and say so. Left in the failed folder if transcription fails."""
        try:
            pending = self.transcriber.salvaged_paths()
            if not pending:
                return
            self.transcriber._ensure_init()
            texts = []
            for wav_path in pending:
                with open(wav_path, "rb") as f:
                    text, error = self.transcriber.transcribe(f.read(), save_on_fail=False)
                if text and not error:
                    texts.append(text)
                    self.transcriber.discard_failed(wav_path)
            if texts:
                joined = " ".join(texts)
                _copy_to_clipboard(joined)
                _log(f"salvage: recovered {len(texts)} dictation(s) to the clipboard")
                self._notify("Dictation recovered", "VoiceClip restarted mid-dictation. The text is on your clipboard.")
            self._update_failed_count()
        except Exception as e:
            log.error(f"salvage recovery failed: {e}", exc_info=True)
            _log(f"salvage recovery failed: {e}")

    def _reexec(self):
        """Replace this wedged process image with a fresh one — the automatic
        equivalent of the manual kill+restart that has always been the only fix.

        A hang in the speech model's native Metal call can't be unwedged in-process:
        Python can't kill the worker thread, clearing the gate just piles the next
        recording behind the same stuck GPU queue, and the GPU queue is
        process-global. `os.execv` keeps the PID but
        discards ALL in-process state, so the fresh image re-loads the model and
        re-attaches the CGEventTap from clean. The instance-lock fd is O_CLOEXEC, so
        exec releases the flock and the new image re-acquires it. execv keeps the
        PID, so the process stays the launcher's child and keeps its Accessibility
        and Microphone grants (GOTCHAS.md, #407), and it recovers at once instead
        of waiting on launchd's restart throttle.
        """
        _log("re-exec: replacing process image to recover wedged transcription")
        log.error("re-exec: replacing process image to recover wedged transcription")
        os.execv(sys.executable, [sys.executable] + sys.argv)

    def _retry_failed(self, sender):
        """Retry all failed transcriptions."""
        count = self.transcriber.get_failed_count()
        if count == 0:
            self._notify("No Failed Recordings", "Nothing to retry.")
            return

        self._set_status(f"Retrying {count} failed...")
        self.title = "\u23f3"  # ⏳

        def _do_retry():
            results = self.transcriber.retry_failed()
            successes = [r for r in results if r[1] is not None]
            if successes:
                all_text = "\n".join(r[1] for r in successes)
                _copy_to_clipboard(all_text)
                self._notify(
                    f"Retried: {len(successes)}/{len(results)} succeeded",
                    all_text[:100],
                )
            else:
                self._notify("Retry Failed", "All transcriptions failed again.")
            self._update_failed_count()
            self._reset_status()

        threading.Thread(target=_do_retry, daemon=True).start()

    def _set_status(self, text):
        """Update the status menu item."""
        for key in self.menu:
            item = self.menu[key]
            if isinstance(item, rumps.MenuItem) and str(item.title).startswith("Status"):
                item.title = f"Status: {text}"
                break

    def _reset_status(self):
        self._set_status("Ready")
        self.title = "\U0001f399"  # 🎙

    def _update_failed_count(self):
        """Update the retry menu item with current failed count."""
        count = self.transcriber.get_failed_count()
        for key in self.menu:
            item = self.menu[key]
            if isinstance(item, rumps.MenuItem) and "Retry" in str(item.title):
                item.title = f"Retry Failed ({count})"
                break

    def _notify(self, title, message):
        """Show macOS notification."""
        rumps.notification(
            title="VoiceClip",
            subtitle=title,
            message=message,
            sound=False,
        )


def _show_banner(subtitle: str, message: str):
    """A notification banner that actually reaches the screen.

    `rumps.notification` posts as org.python.python, which has no entry in
    Notification Centre settings, so macOS delivers it with no visible banner
    (witnessed on #767: "Copied to Clipboard" has been invisible all along).
    `osascript` banners do show. Used only for the auto-mic switch, which is
    rare, so turning on every per-dictation notification is not a side effect.
    Fire-and-forget: never blocks or raises."""
    def q(s):
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    script = f"display notification {q(message)} with title {q('VoiceClip')} subtitle {q(subtitle)}"
    try:
        subprocess.Popen(["osascript", "-e", script],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        _log(f"banner failed: {e}")


def _copy_to_clipboard(text: str):
    """Copy text to the macOS clipboard, replacing VoiceClip's previous entry in
    Maccy's history (#629). Blocks until the text is on the clipboard, because
    the auto-paste that follows reads it."""
    if threading.current_thread() is threading.main_thread():
        _write_pasteboard(text)
        return

    done = threading.Event()
    claim = threading.Lock()  # the main thread or the pbcopy fallback, never both
    wrote = []

    def _on_main():
        if not claim.acquire(blocking=False):
            return  # the fallback already wrote it
        try:
            _write_pasteboard(text)
            wrote.append(True)
        except Exception:
            # An exception escaping into the run loop can take the whole app down.
            log.exception("clipboard: pasteboard write failed, falling back to pbcopy")
        finally:
            done.set()

    AppHelper.callAfter(_on_main)
    if done.wait(CLIPBOARD_MAIN_THREAD_TIMEOUT):
        if wrote:
            return
    elif claim.acquire(blocking=False):
        log.error("clipboard: main thread did not take the write in "
                  f"{CLIPBOARD_MAIN_THREAD_TIMEOUT}s, falling back to pbcopy")
    elif done.wait(CLIPBOARD_MAIN_THREAD_TIMEOUT) and wrote:
        return  # the main thread took it at the deadline and has finished
    _pbcopy(text)


def _write_pasteboard(text: str):
    """Write text to the general pasteboard, marked as replacing VoiceClip's last
    write so Maccy keeps only this one. Main thread only."""
    global _last_clip_change_count
    item = NSPasteboardItem.alloc().init()
    item.setString_forType_(text, NSPasteboardTypeString)
    if _last_clip_change_count is not None:
        item.setString_forType_(str(_last_clip_change_count), MACCY_MODIFIED_TYPE)
    pasteboard = NSPasteboard.generalPasteboard()
    # clearContents returns the changeCount this write will carry, which is the
    # key Maccy files the new entry under.
    _last_clip_change_count = pasteboard.clearContents()
    pasteboard.writeObjects_([item])


def _pbcopy(text: str):
    """Copy text to macOS clipboard via pbcopy."""
    process = subprocess.Popen(["pbcopy"], stdin=subprocess.PIPE)
    process.communicate(text.encode("utf-8"))


def _paste_from_clipboard():
    """Simulate Cmd+V to paste into the focused window."""
    import Quartz
    import time
    time.sleep(0.1)  # small delay to ensure clipboard is ready
    # Key code 9 = 'v'
    event_down = Quartz.CGEventCreateKeyboardEvent(None, 9, True)
    event_up = Quartz.CGEventCreateKeyboardEvent(None, 9, False)
    # Set Command flag
    Quartz.CGEventSetFlags(event_down, Quartz.kCGEventFlagMaskCommand)
    Quartz.CGEventSetFlags(event_up, Quartz.kCGEventFlagMaskCommand)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, event_down)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, event_up)


def _check_single_instance():
    """Ensure only one VoiceClip instance is active using an advisory file lock."""
    global _instance_lock_fd
    os.makedirs(os.path.dirname(PID_FILE), exist_ok=True)
    # O_CLOEXEC so a watchdog re-exec (os.execv) releases this flock as the old
    # image is torn down — letting the fresh image re-acquire it. Without it the
    # re-exec'd process would see the lock still held and exit as a "duplicate".
    _instance_lock_fd = os.open(PID_FILE, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(_instance_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False

    os.ftruncate(_instance_lock_fd, 0)
    os.write(_instance_lock_fd, f"{os.getpid()}\n".encode("utf-8"))

    def _release_instance_lock():
        global _instance_lock_fd
        if _instance_lock_fd is not None:
            try:
                fcntl.flock(_instance_lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(_instance_lock_fd)
            _instance_lock_fd = None

    atexit.register(_release_instance_lock)
    return True


if __name__ == "__main__":
    try:
        _log("main: starting VoiceClipApp")
        if not _check_single_instance():
            _log("main: another VoiceClip instance is already running; exiting")
            sys.exit(0)
        app = VoiceClipApp()
        _log("main: calling app.run()")
        app.run()
    except Exception as e:
        _log(f"FATAL: {e}")
        import traceback
        _log(traceback.format_exc())
        raise
