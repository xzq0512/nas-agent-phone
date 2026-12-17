"""Tests for voice clarity DSP: FIR resamplers, UAC fade-in, and ffmpeg voice filter chain."""
from __future__ import annotations

import io
import shutil
import sys
import types
import unittest
import wave
from pathlib import Path

import numpy as np

APP_DIR = Path(__file__).resolve().parents[1] / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

# Stub websockets if running outside the container venv
if "websockets" not in sys.modules:
    sys.modules["websockets"] = types.ModuleType("websockets")

from seeduplex import Downsampler24kTo8k, Upsampler8kTo16k  # noqa: E402
from uac import FADE_IN_SAMPLES, _fade_in_pcm  # noqa: E402


class TestResamplers(unittest.TestCase):
    def test_downsampler_anti_aliasing_and_passband(self):
        sr_in = 24000
        dur = 0.5
        t = np.arange(int(sr_in * dur), dtype=np.float32) / sr_in
        # 1 kHz speech-band tone should pass; 6 kHz out-of-band tone would alias to 2 kHz without LPF
        sig_pass = (12000.0 * np.sin(2 * np.pi * 1000.0 * t)).astype(np.int16)
        sig_stop = (12000.0 * np.sin(2 * np.pi * 6000.0 * t)).astype(np.int16)

        ds = Downsampler24kTo8k()
        out_pass = np.frombuffer(ds.process(sig_pass.tobytes()), dtype=np.int16).astype(np.float32)
        ds.reset()
        out_stop = np.frombuffer(ds.process(sig_stop.tobytes()), dtype=np.int16).astype(np.float32)

        # Skip initial 50-sample filter transient
        rms_pass = float(np.sqrt(np.mean(out_pass[50:] ** 2)))
        rms_stop = float(np.sqrt(np.mean(out_stop[50:] ** 2)))
        self.assertGreater(rms_pass, 7500.0)
        self.assertLess(rms_stop, 100.0)  # > 37 dB attenuation on 6 kHz alias

    def test_downsampler_chunk_invariance(self):
        sr_in = 24000
        t = np.arange(2400, dtype=np.float32) / sr_in
        sig = (10000.0 * np.sin(2 * np.pi * 750.0 * t)).astype(np.int16).tobytes()

        ds_full = Downsampler24kTo8k()
        full_out = ds_full.process(sig)

        ds_chunk = Downsampler24kTo8k()
        # Unaligned chunk byte sizes (must be even for int16)
        chunks = []
        step = 314
        for i in range(0, len(sig), step):
            chunks.append(ds_chunk.process(sig[i : i + step]))
        self.assertEqual(full_out, b"".join(chunks))

    def test_upsampler_chunk_invariance_and_passband(self):
        sr_in = 8000
        t = np.arange(1600, dtype=np.float32) / sr_in
        sig = (10000.0 * np.sin(2 * np.pi * 1000.0 * t)).astype(np.int16).tobytes()

        up_full = Upsampler8kTo16k()
        full_out = up_full.process(sig)
        self.assertEqual(len(full_out), len(sig) * 2)

        up_chunk = Upsampler8kTo16k()
        parts = [up_chunk.process(sig[i : i + 320]) for i in range(0, len(sig), 320)]
        self.assertEqual(full_out, b"".join(parts))

        # Verify 1 kHz energy preserved and 7 kHz imaging suppressed
        out_f = np.frombuffer(full_out, dtype=np.int16).astype(np.float32)[32:]
        spec = np.abs(np.fft.rfft(out_f * np.hanning(len(out_f))))
        freqs = np.fft.rfftfreq(len(out_f), 1.0 / 16000.0)
        p_1k = spec[np.argmin(np.abs(freqs - 1000.0))]
        p_7k = spec[np.argmin(np.abs(freqs - 7000.0))]
        self.assertGreater(p_1k / max(p_7k, 1e-6), 50.0)


class TestUacFadeIn(unittest.TestCase):
    def test_fade_in_single_and_streaming(self):
        raw = (np.full(100, 10000, dtype=np.int16)).tobytes()
        faded, idx = _fade_in_pcm(raw)
        self.assertEqual(idx, FADE_IN_SAMPLES)
        arr = np.frombuffer(faded, dtype=np.int16)
        self.assertEqual(int(arr[0]), 0)
        self.assertGreater(int(arr[FADE_IN_SAMPLES - 1]), 9000)
        self.assertEqual(int(arr[FADE_IN_SAMPLES]), 10000)

        # Split across two chunks
        c1, idx1 = _fade_in_pcm(raw[:40], 0)
        c2, idx2 = _fade_in_pcm(raw[40:], idx1)
        self.assertEqual(idx2, FADE_IN_SAMPLES)
        self.assertEqual(c1 + c2, faded)


class TestFfmpegClarityChain(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_to_pcm8k_with_clarity_filter(self):
        import subprocess

        # Build a 16 kHz WAV in memory and run the exact ffmpeg clarity filter
        t = np.arange(8000, dtype=np.float32) / 16000.0
        pcm = (8000.0 * np.sin(2 * np.pi * 800.0 * t)).astype(np.int16).tobytes()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(pcm)
        af = (
            "highpass=f=100,lowpass=f=3700,"
            "acompressor=threshold=-18dB:ratio=2.5:attack=10:release=100,"
            "alimiter=limit=0.95"
        )
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
             "-af", af, "-f", "s16le", "-ac", "1", "-ar", "8000", "pipe:1"],
            input=buf.getvalue(), capture_output=True, check=True, timeout=30,
        ).stdout
        self.assertEqual(len(out), 8000)  # 0.5 s @ 8 kHz s16le = 4000 samples = 8000 bytes


if __name__ == "__main__":
    unittest.main()
