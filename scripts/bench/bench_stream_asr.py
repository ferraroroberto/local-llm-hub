"""Measure the streaming transcription endpoint on any hub.

Streams a WAV clip to ``WS /v1/audio/transcriptions/stream`` at real time (or
faster with ``--speed``), in ``--frame-ms`` frames, and prints when each
partial arrived and how long the final took after the last frame:

    .venv/Scripts/python.exe scripts/bench/bench_stream_asr.py --wav clip_es.wav --language es
    .venv/Scripts/python.exe scripts/bench/bench_stream_asr.py --base-url ws://<hub-host>:8000 --wav clip_ca.wav --language ca

Any mono or stereo 16-bit WAV works; it is mixed down and resampled to the
16 kHz mono PCM the endpoint takes. Clips are personal audio: keep them out of
the tree. Wire contract: docs/clients/api-usage.md ("Streaming transcription").
"""

from __future__ import annotations

import argparse
import array
import asyncio
import json
import logging
import sys
import time
import wave
from pathlib import Path
from typing import Optional

import websockets

logger = logging.getLogger("bench_stream_asr")

TARGET_RATE = 16000


def load_pcm16k(path: Path) -> bytes:
    """The clip as 16 kHz mono s16le, by linear interpolation (stdlib only)."""
    with wave.open(str(path)) as w:
        if w.getsampwidth() != 2:
            raise SystemExit(f"{path}: need 16-bit PCM, got {8 * w.getsampwidth()}-bit")
        rate, channels = w.getframerate(), w.getnchannels()
        raw = array.array("h", w.readframes(w.getnframes()))
    if sys.byteorder == "big":
        raw.byteswap()
    mono = [sum(raw[i:i + channels]) / channels for i in range(0, len(raw), channels)]
    n = int(len(mono) * TARGET_RATE / rate)
    out = array.array("h", [0] * n)
    for i in range(n):
        pos = i * rate / TARGET_RATE
        j = int(pos)
        frac = pos - j
        nxt = mono[j + 1] if j + 1 < len(mono) else mono[j]
        out[i] = max(-32768, min(32767, int(mono[j] * (1 - frac) + nxt * frac)))
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


async def stream(url: str, pcm: bytes, frame_ms: int, speed: float, token: Optional[str]) -> int:
    headers = {"X-Client-Id": "local-llm-hub/bench-stream-asr"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    frame = TARGET_RATE * 2 * frame_ms // 1000
    started = time.perf_counter()
    async with websockets.connect(url, additional_headers=headers, max_size=None) as ws:

        async def send() -> float:
            for i in range(0, len(pcm), frame):
                await ws.send(pcm[i:i + frame])
                await asyncio.sleep(frame_ms / 1000 / speed)
            await ws.send(json.dumps({"type": "end"}))
            return time.perf_counter()

        sender = asyncio.create_task(send())
        partials = 0
        async for msg in ws:
            event = json.loads(msg)
            at = time.perf_counter() - started
            if event["type"] == "partial":
                partials += 1
                logger.info("ℹ️ %6.2fs partial (stable %d): %s", at, event["stable_len"], event["text"])
            elif event["type"] == "final":
                ended = await sender
                logger.info("✅ %6.2fs final, %.0f ms after the last frame (hub says %.0f ms), "
                            "%d partials, served by %s @ %s: %s",
                            at, (time.perf_counter() - ended) * 1000, event["latency_ms"], partials,
                            event["model"], event["host"], event["text"])
                return 0
            else:
                logger.error("❌ %6.2fs %s: %s", at, event.get("code"), event.get("detail"))
                sender.cancel()
                return 1
    logger.error("❌ socket closed with no final")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default="ws://127.0.0.1:8000")
    parser.add_argument("--wav", type=Path, required=True)
    parser.add_argument("--language", default="auto")
    parser.add_argument("--model", default="")
    parser.add_argument("--frame-ms", type=int, default=100)
    parser.add_argument("--speed", type=float, default=1.0, help="1.0 streams at real time")
    parser.add_argument("--token", default=None, help="bearer token for a non-loopback hub")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    query = f"language={args.language}" + (f"&model={args.model}" if args.model else "")
    url = f"{args.base_url.rstrip('/')}/v1/audio/transcriptions/stream?{query}"
    return asyncio.run(stream(url, load_pcm16k(args.wav), args.frame_ms, args.speed, args.token))


if __name__ == "__main__":
    sys.exit(main())
