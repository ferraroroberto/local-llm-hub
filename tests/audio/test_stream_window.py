"""The sliding-window commit rule behind streaming transcription.

``StreamWindow`` is pure state, so these feed it hand-written whisper
``verbose_json`` answers instead of driving a backend.
"""

from __future__ import annotations

import io
import wave

from src.audio import stream_window as sw

BYTES_PER_S = sw.SAMPLE_RATE * sw.SAMPLE_WIDTH


def _answer(words, offset=0.0):
    """A verbose_json body; ``words`` are (text, abs_start, abs_end)."""
    return {"segments": [{"text": "".join(w for w, _, _ in words),
                          "words": [{"word": w, "start": s - offset, "end": e - offset}
                                    for w, s, e in words]}]}


def _window(seconds):
    win = sw.StreamWindow()
    win.add_pcm(b"\0\0" * int(seconds * sw.SAMPLE_RATE))
    return win


def _pass(win, words):
    _wav, offset, covered = win.snapshot()
    return win.apply_pass(_answer(words, offset), offset, covered)


def test_subword_tokens_merge_into_one_word():
    words = sw.parse_words(_answer([(" Qu", 1.0, 1.1), ("iero", 1.1, 1.4), (" saber", 1.4, 1.7)]), 0.0)
    assert [w.text for w in words] == [" Quiero", " saber"]
    assert words[0].end == 1.4


def test_first_pass_commits_nothing():
    win = _window(2.0)
    partial = _pass(win, [(" Hola", 0.0, 0.4), (" buenos", 0.5, 0.9)])
    assert partial.text == "Hola buenos" and partial.stable_len == 0


def test_agreed_words_clear_of_the_edge_commit_and_trim_the_window():
    win = _window(2.0)
    _pass(win, [(" Hola", 0.0, 0.4), (" buenos", 0.5, 0.9), (" dí", 1.6, 1.9)])
    win.add_pcm(b"\0\0" * int(1.0 * sw.SAMPLE_RATE))
    partial = _pass(win, [(" Hola", 0.0, 0.4), (" buenos", 0.5, 0.9), (" días", 1.6, 2.1)])
    # 'Hola' and 'buenos' agree and end before 3.0 - EDGE_GUARD_S; 'días' changed.
    assert partial.text == "Hola buenos días"
    assert partial.text[: partial.stable_len] == "Hola buenos"
    _wav, offset, _ = win.snapshot()
    assert offset == max(0.0, 0.9 - sw.LOOKBACK_S)  # lookback never reaches before the stream


def test_word_near_the_leading_edge_stays_uncommitted():
    win = _window(2.0)
    _pass(win, [(" uno", 0.0, 0.3), (" dos", 1.6, 1.9)])
    partial = _pass(win, [(" uno", 0.0, 0.3), (" dos", 1.6, 1.9)])
    assert partial.text[: partial.stable_len] == "uno"


def test_seam_drops_the_repeated_lookback_words():
    win = _window(4.0)
    first = [(" quin", 0.5, 0.8), (" temps", 0.9, 1.3), (" farà", 3.5, 3.8)]
    _pass(win, first)
    win.add_pcm(b"\0\0" * int(1.0 * sw.SAMPLE_RATE))
    _pass(win, first[:2] + [(" farà", 3.5, 3.8), (" demà", 4.2, 4.6)])
    # The next pass starts LOOKBACK_S before 'temps' ended and re-hears it,
    # with timestamps too rough to cut on: the text match finds the seam.
    win.add_pcm(b"\0\0" * int(1.0 * sw.SAMPLE_RATE))
    partial = _pass(win, [(" temps", 0.2, 1.6), (" farà", 3.5, 3.8), (" demà", 4.2, 4.6),
                          (" a", 4.7, 4.8), (" Girona", 4.9, 5.4)])
    assert partial.text == "quin temps farà demà a Girona"


def test_seam_falls_back_to_time_when_context_is_heard_differently():
    committed = [sw.Word(" temps", 0.9, 1.3)]
    words = [sw.Word(" tems", 0.4, 1.2), sw.Word(" farà", 1.5, 1.8)]
    assert [w.text for w in sw.after_seam(committed, words, 1.3)] == [" farà"]


def test_punctuation_and_case_do_not_break_agreement():
    assert sw.Word(" Barcelona,", 0, 1).key == sw.Word(" barcelona.", 0, 1).key


def test_final_reuses_the_last_pass_only_when_it_covered_every_frame():
    win = _window(1.0)
    _pass(win, [(" hola", 0.1, 0.5)])
    assert win.final_from_last_pass() == "hola"
    win.add_pcm(b"\0\0" * 160)
    assert win.final_from_last_pass() is None


def test_final_text_joins_committed_and_tail():
    win = _window(2.0)
    _pass(win, [(" a", 0.0, 0.3), (" b", 0.4, 0.7)])
    _pass(win, [(" a", 0.0, 0.3), (" b", 0.4, 0.7)])
    _wav, offset, _ = win.snapshot()
    assert win.final_text(_answer([(" b", 0.4, 0.7), (" c", 1.2, 1.5)], offset), offset) == "a b c"


def test_runaway_window_force_commits_old_words():
    win = _window(sw.MAX_WINDOW_S + 1)
    end = sw.MAX_WINDOW_S + 1
    words = [(f" w{i}", float(i), i + 0.5) for i in range(int(end))]
    partial = _pass(win, words)  # first pass, no agreement possible
    assert partial.stable_len > 0
    assert all(w.end <= end - sw.FORCE_KEEP_S for w in win._committed)


def test_text_without_timestamps_never_commits():
    win = _window(3.0)
    _wav, offset, covered = win.snapshot()
    win.apply_pass({"text": " hola"}, offset, covered)
    partial = win.apply_pass({"text": " hola"}, offset, covered)
    assert partial.text == "hola" and partial.stable_len == 0


def test_window_wav_is_16k_mono_pcm():
    wav, _offset, covered = _window(0.5).snapshot()
    with wave.open(io.BytesIO(wav)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)
        assert w.getnframes() * 2 == covered == BYTES_PER_S // 2
