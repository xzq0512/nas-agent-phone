"""Automated verification tests for dual-track call recording (Scheme A)."""
import hashlib
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np

from recorder import RecordingManager, RATE


def sine_pcm(freq_hz: float, dur_s: float, amp: float = 12000.0) -> bytes:
    t = np.arange(int(RATE * dur_s), dtype=np.float32) / RATE
    sig = (amp * np.sin(2.0 * np.pi * freq_hz * t)).astype(np.int16)
    return sig.tobytes()


def decode_opus_stereo(opus_path: Path) -> np.ndarray:
    pcm = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(opus_path),
         "-f", "s16le", "-ac", "2", "-ar", str(RATE), "pipe:1"],
        check=True, capture_output=True, timeout=30,
    ).stdout
    arr = np.frombuffer(pcm, dtype=np.int16).reshape(-1, 2)
    return arr


def rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(x.astype(np.float32) ** 2))) if len(x) else 0.0


def test_stereo_separation_and_alignment():
    with tempfile.TemporaryDirectory() as td:
        mgr = RecordingManager(td)
        cid = "testcall0001"
        t0 = time.time()
        sess = mgr.start_call(call_id=cid, number="+8613800138000", direction="out",
                              owner_client_id="hermes", started_at=t0, answered_at=t0 + 0.1)
        assert sess is not None

        # Feed 2.0s of 440Hz on L (40ms chunks = 640 bytes)
        # At t=0.52s (chunk 13 = 8320 bytes), push 1.0s of 1000Hz on R
        left_all = sine_pcm(440.0, 2.0)
        right_1s = sine_pcm(1000.0, 1.0)
        chunk_bytes = 640  # 40ms
        pushed = False
        for idx in range(0, len(left_all), chunk_bytes):
            if not pushed and idx >= int(0.5 * RATE * 2):
                pushed = True
                sess.on_playback(right_1s)
            sess.on_capture(left_all[idx : idx + chunk_bytes])

        t_end = time.time()
        mgr.finish_call(cid, ended_at=t_end, end_reason="hangup")
        ok = mgr.wait_transcode(cid, timeout=10.0)
        assert ok, "transcode did not finish within 10s"
        elapsed = time.time() - t_end
        assert elapsed < 10.0, f"transcode took too long: {elapsed:.2f}s"

        # Update transcript AFTER transcode finished (verifies late transcript patching)
        tr = [{"who": "assistant", "text": "你好"}, {"who": "caller", "text": "喂你好"}]
        mgr.set_transcript(cid, tr)

        rec = mgr.get_recording(cid)
        assert rec["ok"] is True
        assert rec["status"] == "ready"
        assert rec["exists"] is True
        assert rec["number"] == "+8613800138000"
        assert rec["direction"] == "out"
        assert rec["transcript"] == tr

        opus_path = Path(rec["recording_path"])
        json_path = Path(rec["meta_path"])
        assert opus_path.exists() and json_path.exists()
        assert not sess.tmp_wav_path.exists(), "temp wav should be cleaned up"

        # Verify sha256
        actual_sha = hashlib.sha256(opus_path.read_bytes()).hexdigest()
        assert rec["sha256"] == actual_sha, "sha256 mismatch"

        # Decode Opus and check L/R separation & timing alignment
        stereo = decode_opus_stereo(opus_path)
        L, R = stereo[:, 0], stereo[:, 1]
        assert len(L) >= int(1.9 * RATE), f"decoded too short: {len(L)}"

        # Left channel: loud throughout
        assert rms(L[int(0.1 * RATE) : int(0.4 * RATE)]) > 4000
        assert rms(L[int(0.6 * RATE) : int(1.4 * RATE)]) > 4000
        assert rms(L[int(1.6 * RATE) : int(1.9 * RATE)]) > 4000

        # Right channel: silent [0.05..0.44], loud [0.60..1.44], silent [1.60..1.92]
        r_pre = rms(R[int(0.05 * RATE) : int(0.44 * RATE)])
        r_mid = rms(R[int(0.60 * RATE) : int(1.44 * RATE)])
        r_post = rms(R[int(1.60 * RATE) : int(1.92 * RATE)])
        assert r_pre < 150, f"R pre-silence too loud: {r_pre}"
        assert r_mid > 4000, f"R active speech too quiet: {r_mid}"
        assert r_post < 150, f"R post-silence too loud: {r_post}"

        # Check list_recordings filter
        lst = mgr.list_recordings(limit=10, number="13800138000")
        assert lst["ok"] is True and lst["count"] == 1
        assert lst["items"][0]["call_id"] == cid

        lst_miss = mgr.list_recordings(limit=10, number="19999999999")
        assert lst_miss["count"] == 0
        print(f"[PASS] stereo_separation_and_alignment (transcode={elapsed:.2f}s, size={rec['size_bytes']}B, r_pre={r_pre:.1f}, r_mid={r_mid:.1f}, r_post={r_post:.1f})")


def test_barge_in_clears_right_channel():
    with tempfile.TemporaryDirectory() as td:
        mgr = RecordingManager(td)
        cid = "bargein0002"
        sess = mgr.start_call(call_id=cid, number="13900000000", direction="in")
        sess.on_playback(sine_pcm(900.0, 2.0))
        # Capture 0.5s while playing, then barge-in clears remaining 1.5s
        sess.on_capture(b"\x00" * int(0.5 * RATE * 2))
        sess.on_playback_clear()
        sess.on_capture(b"\x00" * int(0.5 * RATE * 2))
        mgr.finish_call(cid, end_reason="hangup")
        assert mgr.wait_transcode(cid, timeout=10.0)
        rec = mgr.get_recording(cid)
        stereo = decode_opus_stereo(Path(rec["recording_path"]))
        R = stereo[:, 1]
        assert rms(R[int(0.1 * RATE) : int(0.42 * RATE)]) > 4000
        assert rms(R[int(0.58 * RATE) : int(0.92 * RATE)]) < 150
        print("[PASS] barge_in_clears_right_channel")


def test_abnormal_hangup_and_next_call():
    with tempfile.TemporaryDirectory() as td:
        mgr = RecordingManager(td)
        # Call 1: abnormal hangup (no_carrier) after 0.3s
        c1 = mgr.start_call(call_id="abnorm0003", number="13700000001", direction="out")
        c1.on_capture(sine_pcm(500.0, 0.3))
        mgr.finish_call("abnorm0003", end_reason="no_carrier")
        assert mgr.wait_transcode("abnorm0003", timeout=10.0)
        r1 = mgr.get_recording("abnorm0003")
        assert r1["ok"] and r1["status"] == "ready" and r1["end_reason"] == "no_carrier"

        # Call 2 immediately after: zero bytes captured (instant hangup) should still succeed
        c2 = mgr.start_call(call_id="nextcall004", number="13700000002", direction="out")
        mgr.finish_call("nextcall004", end_reason="local_hangup")
        assert mgr.wait_transcode("nextcall004", timeout=10.0)
        r2 = mgr.get_recording("nextcall004")
        assert r2["ok"] and r2["status"] == "ready" and r2["exists"] is True
        print("[PASS] abnormal_hangup_and_next_call")


def test_retention_and_global_switch():
    with tempfile.TemporaryDirectory() as td:
        os.environ["RECORDING_ENABLED"] = "0"
        try:
            mgr_off = RecordingManager(td)
            assert mgr_off.enabled is False
            assert mgr_off.start_call(call_id="disabled005", number="13600000000") is None
        finally:
            os.environ["RECORDING_ENABLED"] = "1"

        os.environ["RECORDING_RETENTION_DAYS"] = "30"
        try:
            mgr = RecordingManager(td)
            old_dir = Path(td) / "recordings" / "2025" / "01"
            old_dir.mkdir(parents=True)
            old_opus = old_dir / "oldcall0006.opus"
            old_json = old_dir / "oldcall0006.json"
            old_opus.write_bytes(b"OggS")
            old_json.write_text("{}", encoding="utf-8")
            old_ts = time.time() - 40 * 86400
            os.utime(old_opus, (old_ts, old_ts))
            os.utime(old_json, (old_ts, old_ts))
            removed = mgr.cleanup_expired()
            assert removed == 2
            assert not old_opus.exists() and not old_json.exists()
        finally:
            os.environ.pop("RECORDING_RETENTION_DAYS", None)
        print("[PASS] retention_and_global_switch")


if __name__ == "__main__":
    test_stereo_separation_and_alignment()
    test_barge_in_clears_right_channel()
    test_abnormal_hangup_and_next_call()
    test_retention_and_global_switch()
    print("ALL_TESTS_PASSED")
