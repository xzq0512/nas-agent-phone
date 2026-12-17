"""Tests for sentence-pipelined TTS synthesis & zero-gap streaming playback."""
from __future__ import annotations

import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

if "requests" not in sys.modules:
    sys.modules["requests"] = types.ModuleType("requests")

if "serial" not in sys.modules:
    serial = types.ModuleType("serial")
    serial.Serial = object
    serial.SerialException = Exception
    sys.modules["serial"] = serial

if "gsmmodem" not in sys.modules:
    gsmmodem = types.ModuleType("gsmmodem")
    pdu = types.ModuleType("gsmmodem.pdu")
    pdu.decodeSmsPdu = lambda *a, **kw: None
    pdu.encodeSmsSubmitPdu = lambda *a, **kw: []
    pdu.Concatenation = object
    gsmmodem.pdu = pdu
    sys.modules["gsmmodem"] = gsmmodem
    sys.modules["gsmmodem.pdu"] = pdu

import phone as phone_mod
from tts_cache import TtsPcmCache


class _FakeUac:
    def __init__(self, delay_per_chunk: float = 0.0) -> None:
        self.delay_per_chunk = delay_per_chunk
        self.chunks_played: list[bytes] = []
        self.play_calls = 0
        self.stream_calls = 0

    def play(self, pcm: bytes, wait: bool = True, interrupt=None) -> dict:
        self.play_calls += 1
        self.chunks_played.append(pcm)
        return {"ok": True, "played_s": round(len(pcm) / 16000.0, 2), "audio_s": round(len(pcm) / 16000.0, 2), "interrupted": False}

    def play_stream(self, chunks, interrupt=None) -> dict:
        self.stream_calls += 1
        total = 0
        cut = False
        for c in chunks:
            if interrupt is not None and interrupt():
                cut = True
                break
            self.chunks_played.append(c)
            total += len(c)
            if self.delay_per_chunk:
                time.sleep(self.delay_per_chunk)
                if interrupt is not None and interrupt():
                    cut = True
                    break
        return {
            "ok": True,
            "played_s": round(total / 16000.0, 2),
            "audio_s": round(total / 16000.0, 2),
            "first_audio_s": 0.05,
            "interrupted": cut,
            "stream_error": None,
        }


def _make_fake_phone(tmpdir: str, synth_fn):
    p = object.__new__(phone_mod.Phone)
    p.data = Path(tmpdir)
    p.kind = "ec20"
    p.tts_engine = "volc"
    p.volc_key = "k"
    p.tts_url = ""
    p.tts_model = "m"
    p.tts_voice = "v"
    p.volc_voice = "vv"
    p.call = phone_mod.CallState(call_id="c1", state="active")
    p._call_has_spoken = False
    p._audio_on = lambda: None
    p.uac = _FakeUac()
    p.tts_cache = TtsPcmCache(Path(tmpdir) / "cache", synth_fn=synth_fn, identity_fn=lambda: ("volc", "m", "vv"))
    return p


class TestSplitTtsChunks(unittest.TestCase):
    def test_first_chunk_short_and_later_larger(self) -> None:
        text = (
            "庆历四年春，滕子京谪守巴陵郡。越明年，政通人和，百废具兴，乃重修岳阳楼，"
            "增其旧制，刻唐贤今人诗赋于其上，属予作文以记之。予观夫巴陵胜状，在洞庭一湖。"
        )
        chunks = phone_mod._split_tts_chunks(text, first_max=35, next_max=90)
        self.assertGreaterEqual(len(chunks), 2)
        self.assertLessEqual(len(chunks[0]), 35)
        self.assertEqual("".join(chunks), text)

    def test_short_text_single_chunk(self) -> None:
        chunks = phone_mod._split_tts_chunks("您好，测试一下。", first_max=35, next_max=90)
        self.assertEqual(chunks, ["您好，测试一下。"])


class TestSayPipelined(unittest.TestCase):
    def test_pipelined_preserves_order_and_caches_full_text(self) -> None:
        calls: list[str] = []
        lock = threading.Lock()

        def synth(txt: str) -> bytes:
            with lock:
                calls.append(txt)
            # Simulate variable synthesis time (later chunk faster than earlier)
            time.sleep(0.03 if len(txt) < 40 else 0.01)
            return txt.encode("utf-8")[:8].ljust(16, b"x")

        with tempfile.TemporaryDirectory() as td:
            p = _make_fake_phone(td, synth)
            text = "第一句话很短。第二句话稍微长一点，用来测试流水线并发合成与顺序播放，看看是否无缝衔接。第三句话收尾。"
            res = p.say_ec20(text)
            self.assertTrue(res["ok"])
            self.assertEqual(res["engine"], "uac-pipeline")
            self.assertGreater(res["chunks"], 1)
            self.assertEqual(p.uac.stream_calls, 1)

            # Verify playback order matches chunk order
            chunks = phone_mod._split_tts_chunks(text)
            expected = [c.encode("utf-8")[:8].ljust(16, b"x") for c in chunks]
            self.assertEqual(p.uac.chunks_played, expected)

            # Full text should now be cached -> second call hits cache directly via uac.play
            res2 = p.say_ec20(text)
            self.assertEqual(p.uac.play_calls, 1)
            self.assertEqual(res2["tts_cache"], "memory")

    def test_pipelined_interrupt_stops_early(self) -> None:
        def synth(txt: str) -> bytes:
            time.sleep(0.05)
            return b"\x01\x00" * 80

        with tempfile.TemporaryDirectory() as td:
            p = _make_fake_phone(td, synth)
            p.uac = _FakeUac(delay_per_chunk=0.05)
            text = "第一句很短。第二句稍微长一点用来触发流水线分片，确保会被拆成多个句段进行并发合成。第三句继续补充内容，保证足够长。"
            stop_flag = {"v": False}

            def interrupt() -> bool:
                if len(p.uac.chunks_played) >= 1:
                    stop_flag["v"] = True
                return stop_flag["v"]

            res = p.say_ec20(text, interrupt=interrupt)
            self.assertTrue(res["interrupted"])
            self.assertLess(len(p.uac.chunks_played), len(phone_mod._split_tts_chunks(text)))


if __name__ == "__main__":
    unittest.main()
