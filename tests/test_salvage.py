"""A dictation survives a wedged recorder.stop and the re-exec after it (#998)."""

import io
import os
import threading
import wave

import numpy as np

import recorder
import transcriber
from tests.test_transcriber_parakeet import _wav, t  # noqa: F401  (fixture)


def test_salvage_reads_frames_while_stop_holds_the_lock():
    rec = recorder.Recorder.__new__(recorder.Recorder)
    rec._lock = threading.Lock()
    rec._frames = [np.full((16000, 1), 100, dtype=np.int16), np.full((8000, 1), 100, dtype=np.int16)]
    with rec._lock:  # the wedged stop() holds it
        wav_bytes = rec.salvage()
    with wave.open(io.BytesIO(wav_bytes)) as w:
        assert w.getframerate() == 16000
        assert w.getnframes() == 24000


def test_salvage_with_nothing_captured_is_empty():
    rec = recorder.Recorder.__new__(recorder.Recorder)
    rec._frames = []
    assert rec.salvage() == b""


def test_salvaged_clip_is_found_and_discarded_after_recovery(t):  # noqa: F811
    t._save_failed(_wav(1), "No speech detected")
    t._save_failed(_wav(2), transcriber.SALVAGE_MARK)
    found = t.salvaged_paths()
    assert len(found) == 1
    t.discard_failed(found[0])
    assert t.salvaged_paths() == []
    assert not os.path.exists(found[0])


def test_recovery_transcribe_does_not_save_a_second_copy(t):  # noqa: F811
    t.reply = ""
    assert t.transcribe(_wav(2), save_on_fail=False) == (None, "No speech detected")
    assert t.get_failed_count() == 0
