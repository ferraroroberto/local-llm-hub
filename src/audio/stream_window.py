"""Sliding-window state for streaming transcription with partial results.

whisper-server has no streaming route, so the hub keeps the caller's PCM and
re-decodes the uncommitted tail on every pass. A word that two consecutive
passes agree on, and that ends clear of the window's leading edge, is committed:
its audio is dropped from the window, so each pass decodes only the last few
seconds and its cost stays flat however long the person speaks.

This module is pure state: it never does I/O. ``server_audio_stream.py``
drives it, posts :meth:`StreamWindow.window_wav` to a backend and feeds the
``verbose_json`` answer back through :meth:`StreamWindow.apply_pass`.
"""

from __future__ import annotations

import io
import wave
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2  # s16le
# A word ending this close to the window's leading edge may still be cut
# mid-syllable, so it stays uncommitted even when two passes agree on it.
EDGE_GUARD_S = 0.6
# With no agreement for this long (a backend that keeps rewording), words
# older than FORCE_KEEP_S are committed anyway so a pass never grows unbounded.
MAX_WINDOW_S = 15.0
FORCE_KEEP_S = 2.0
# whisper drops the first words of audio that starts mid-sentence, so each pass
# also decodes this much already-committed audio as context and discards the
# words that fall in it.
LOOKBACK_S = 1.0
# The seam is found by matching up to this many trailing committed words again
# near the start of a pass; whisper's word timestamps are too rough to cut on.
SEAM_WORDS = 6
SEAM_SEARCH = 4


@dataclass(frozen=True)
class Word:
    """One word with absolute times (seconds since the stream started)."""

    text: str
    start: float
    end: float

    @property
    def key(self) -> str:
        """The word for comparison: case and punctuation do not count, since
        whisper re-punctuates a sentence as more of it arrives."""
        return "".join(ch for ch in self.text.lower() if ch.isalnum())


@dataclass(frozen=True)
class Partial:
    """What a caller is shown after a pass: the whole hypothesis and how many
    leading characters of it are committed and will not change."""

    text: str
    stable_len: int


def _pieces(result: Dict[str, Any]) -> List[Tuple[str, float, float]]:
    """``(text, start, end)`` units from a whisper ``verbose_json`` answer,
    relative to the window: word timestamps when present, else segments, else
    the whole text as one unit (which never commits, see :meth:`apply_pass`)."""
    segments = result.get("segments")
    out: List[Tuple[str, float, float]] = []
    if isinstance(segments, list):
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            words = seg.get("words")
            if isinstance(words, list) and words:
                for w in words:
                    if isinstance(w, dict) and isinstance(w.get("word"), str):
                        out.append((w["word"], float(w.get("start", 0.0)), float(w.get("end", 0.0))))
            elif isinstance(seg.get("text"), str):
                out.append((seg["text"], float(seg.get("start", 0.0)), float(seg.get("end", 0.0))))
    if out:
        return out
    text = result.get("text")
    if isinstance(text, str) and text.strip():
        return [(text, 0.0, float("inf"))]
    return []


def parse_words(result: Dict[str, Any], offset_s: float) -> List[Word]:
    """Words of one pass on the absolute timeline.

    whisper emits sub-word tokens (`` Qu`` + ``iero``); a token with no leading
    space continues the word before it, so they are merged here and a commit
    can never split a word in two.
    """
    words: List[Word] = []
    for text, start, end in _pieces(result):
        if not text.strip():
            continue
        if words and not text[:1].isspace():
            prev = words[-1]
            words[-1] = Word(prev.text + text, prev.start, max(prev.end, offset_s + end))
            continue
        words.append(Word(text if text[:1].isspace() else " " + text, offset_s + start, offset_s + end))
    return [w for w in words if w.key]


def after_seam(committed: List[Word], words: List[Word], commit_s: float) -> List[Word]:
    """The words of a pass that come after what is already committed.

    A pass starts ``LOOKBACK_S`` before the commit point, so it repeats the last
    committed words. The longest run of trailing committed words found again
    among the pass's first words marks the seam; with no such run (whisper
    heard the context differently) a word counts as new when its midpoint lies
    past the commit point.
    """
    if not committed:
        return words
    keys = [w.key for w in words]
    for k in range(min(SEAM_WORDS, len(committed)), 0, -1):
        tail = [w.key for w in committed[-k:]]
        for i in range(min(SEAM_SEARCH, len(words) - k) + 1):
            if keys[i:i + k] == tail and words[i + k - 1].start <= commit_s:
                return words[i + k:]
    return [w for w in words if (w.start + w.end) / 2 >= commit_s]


def _join(words: List[Word]) -> str:
    return "".join(w.text for w in words)


def to_wav(pcm: bytes) -> bytes:
    """Wrap 16 kHz mono s16le PCM in a WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(SAMPLE_WIDTH)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(pcm)
    return buf.getvalue()


class StreamWindow:
    """Committed words plus the PCM tail that is still being decoded."""

    def __init__(self) -> None:
        self._pcm = bytearray()
        self._offset_s = 0.0            # absolute time of the window's first sample
        self._commit_s = 0.0            # absolute end of the last committed word
        self._total_bytes = 0
        self._committed: List[Word] = []
        self._previous: List[Word] = []  # last pass's uncommitted words
        self._last_pass: Optional[Tuple[int, List[Word]]] = None  # (bytes covered, words)

    # ------------------------------------------------------------ audio
    def add_pcm(self, frame: bytes) -> None:
        self._pcm.extend(frame)
        self._total_bytes += len(frame)

    @property
    def total_seconds(self) -> float:
        return self._total_bytes / (SAMPLE_RATE * SAMPLE_WIDTH)

    def seconds_since_last_pass(self) -> float:
        covered = self._last_pass[0] if self._last_pass else 0
        return (self._total_bytes - covered) / (SAMPLE_RATE * SAMPLE_WIDTH)

    def snapshot(self) -> Tuple[bytes, float, int]:
        """``(wav, window offset, bytes covered)`` for one pass, taken before the
        await so frames that arrive mid-pass are not attributed to it."""
        return to_wav(bytes(self._pcm)), self._offset_s, self._total_bytes

    # ----------------------------------------------------------- passes
    def apply_pass(self, result: Dict[str, Any], offset_s: float, covered: int) -> Partial:
        """Fold one pass's answer in, commit what is stable, return the partial."""
        words = after_seam(self._committed, parse_words(result, offset_s), self._commit_s)
        window_end = covered / (SAMPLE_RATE * SAMPLE_WIDTH)
        agreed = 0
        for old, new in zip(self._previous, words):
            if old.key != new.key:
                break
            agreed += 1
        commit = 0
        for i, w in enumerate(words[:agreed]):
            if w.end <= window_end - EDGE_GUARD_S:
                commit = i + 1
        if commit == 0 and window_end - self._commit_s > MAX_WINDOW_S:
            for i, w in enumerate(words):
                if w.end <= window_end - FORCE_KEEP_S:
                    commit = i + 1
        if commit:
            self._commit(words[:commit])
            words = words[commit:]
        self._previous = words
        self._last_pass = (covered, words)
        return self._partial(words)

    def _commit(self, words: List[Word]) -> None:
        self._committed.extend(words)
        self._commit_s = max(self._commit_s, words[-1].end)
        new_offset = max(self._offset_s, self._commit_s - LOOKBACK_S)
        drop = int((new_offset - self._offset_s) * SAMPLE_RATE) * SAMPLE_WIDTH
        del self._pcm[: min(drop, len(self._pcm))]
        self._offset_s = new_offset

    def _partial(self, tail: List[Word]) -> Partial:
        stable = _join(self._committed).lstrip()
        text = (_join(self._committed) + _join(tail)).strip()
        return Partial(text=text, stable_len=min(len(stable), len(text)))

    def final_from_last_pass(self) -> Optional[str]:
        """The final text when the last pass already covered every frame, so no
        extra decode is needed; ``None`` when audio arrived after it."""
        if self._last_pass is None or self._last_pass[0] != self._total_bytes:
            return None
        return (_join(self._committed) + _join(self._last_pass[1])).strip()

    def final_text(self, result: Dict[str, Any], offset_s: float) -> str:
        """Committed words plus the closing pass over the remaining tail."""
        tail = after_seam(self._committed, parse_words(result, offset_s), self._commit_s)
        return (_join(self._committed) + _join(tail)).strip()
