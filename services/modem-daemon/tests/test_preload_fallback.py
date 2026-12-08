"""Unit tests for unspoken preload_text -> opening fallback and server audit fixes (no real calls)."""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

APP_DIR = Path(__file__).resolve().parent.parent / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from phone import Phone
from talk import Talker


class _FakeModem:
    def __init__(self):
        self.connected = threading.Event()
        self.cmds: list[str] = []

    def cmd(self, c: str, **kw):
        self.cmds.append(c)
        return SimpleNamespace(final="OK", lines=[], binary=bytearray())


class _FakeUac:
    def __init__(self):
        self.played: list[bytes] = []
        self._pos = 0

    def running(self) -> bool:
        return True

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def pos(self) -> int:
        return self._pos

    def read(self, start: int, end: int | None = None) -> bytes:
        return b""

    def set_recorder(self, sess) -> None:
        pass

    def play(self, pcm: bytes, wait: bool = True, interrupt=None) -> dict:
        self.played.append(pcm)
        return {"audio_s": round(len(pcm) / 16000.0, 2), "played_s": round(len(pcm) / 16000.0, 2),
                "interrupted": False, "first_audio_s": 0.005}


def _make_phone_and_talker(tmp_dir: str) -> tuple[Phone, Talker, list[str]]:
    p = Phone("/dev/null", tmp_dir)
    p.kind = "ec20"
    p.modem = _FakeModem()
    p.uac = _FakeUac()
    p.tts_url = "http://fake-tts/v1/audio/speech"
    p.recorder.enabled = False
    p.emit = lambda *a, **kw: None  # type: ignore[method-assign]
    spoken_log: list[str] = []

    def fake_preload(text: str, wait: bool = False) -> dict:
        return {"ok": True, "source": "memory"}

    def fake_say_ec20(text: str, interrupt=None) -> dict:
        p._require_active()
        spoken_log.append(text)
        return p.play_pcm(b"\x01\x00" * 800, interrupt=interrupt)

    p.preload_tts = fake_preload  # type: ignore[method-assign]
    p.say_ec20 = fake_say_ec20    # type: ignore[method-assign]
    p.wait_call = lambda states, timeout: {**vars(p.call)}  # type: ignore[method-assign]

    t = Talker(p)
    t._converse_loop = lambda msgs, log_, max_turns, ack, hangup_at_end, **kw: {  # type: ignore[method-assign]
        "ok": True,
        "ended_by": "test_done",
        "transcript": log_,
        "msgs": msgs,
    }
    return p, t, spoken_log


def test_empty_opening_promotes_unspoken_dial_preload():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        p, t, spoken = _make_phone_and_talker(td)
        p.dial("13800138000", preload_text="  今天长沙多云，15到22度。  ")
        with p._call_cv:
            p._set_state("active")

        res = t.converse(instructions="播报天气", opening="", max_turns=4)
        assert res["ok"] is True
        assert spoken == ["今天长沙多云，15到22度。"], f"unexpected spoken={spoken}"
        assert res["transcript"][0]["who"] == "assistant"
        assert res["transcript"][0]["text"] == "今天长沙多云，15到22度。"
        assert p._call_has_spoken is True
        assert p.consume_unspoken_preload(p.call.call_id) == ""


def test_say_before_converse_prevents_double_playback():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        p, t, spoken = _make_phone_and_talker(td)
        p.dial("13800138000", preload_text="今天长沙多云，15到22度。")
        with p._call_cv:
            p._set_state("active")

        p.say("今天长沙多云，15到22度。")
        assert p._call_has_spoken is True
        res = t.converse(instructions="继续问答", opening="", max_turns=4)
        assert res["ok"] is True
        assert spoken == ["今天长沙多云，15到22度。"], f"must not double-play: {spoken}"
        assert res["transcript"] == []


def test_explicit_opening_not_overridden_or_double_played():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        p, t, spoken = _make_phone_and_talker(td)
        p.dial("13800138000", preload_text="预热文本")
        with p._call_cv:
            p._set_state("active")

        res = t.converse(instructions="测试", opening="自定义开场", max_turns=4)
        assert res["ok"] is True
        assert spoken == ["自定义开场"], f"unexpected spoken={spoken}"
        assert res["transcript"][0]["text"] == "自定义开场"


def test_no_preload_keeps_empty_opening():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        p, t, spoken = _make_phone_and_talker(td)
        p.dial("13800138000", preload_text="")
        with p._call_cv:
            p._set_state("active")

        res = t.converse(instructions="测试", opening="", max_turns=4)
        assert res["ok"] is True
        assert spoken == []
        assert res["transcript"] == []


def test_converse_start_promotes_unspoken_preload():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        p, t, spoken = _make_phone_and_talker(td)
        p.dial("13800138000", preload_text="异步开场天气播报")
        with p._call_cv:
            p._set_state("active")

        started = t.converse_start(instructions="异步", opening="", max_turns=4)
        assert started["ok"] is True
        job_id = started["job_id"]
        st = {}
        for _ in range(50):
            st = t.converse_status(job_id)
            if st["status"] != "running":
                break
            time.sleep(0.02)
        assert st["status"] == "done"
        assert spoken == ["异步开场天气播报"]
        assert st["transcript"][0]["text"] == "异步开场天气播报"


def test_new_call_resets_preload_and_rejects_stale_call_id():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        p, t, _ = _make_phone_and_talker(td)
        p.dial("13800138000", preload_text="第一通预热")
        old_cid = p.call.call_id
        assert p.consume_unspoken_preload("wrong_id") == ""
        p._end_call("hangup")
        p.dial("13800138000", preload_text="")
        assert p.call.call_id != old_cid
        assert p._call_has_spoken is False
        assert p.consume_unspoken_preload(p.call.call_id) == ""
        assert p.consume_unspoken_preload(old_cid) == ""


def test_server_audit_status_coercion_and_call_hint():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        os.environ["DATA_DIR"] = td
        os.environ["API_TOKEN"] = "test-token-123"
        os.environ["CLIENTS_FILE"] = str(Path(td) / "clients.yaml")
        if "server" in sys.modules:
            del sys.modules["server"]
        srv = importlib.import_module("server")
        from auth import ClientIdentity, current_client, hash_token

        ident = ClientIdentity(client_id="grokbot", token_hash=hash_token("test-token-123"), role="client")
        tok = current_client.set(ident)
        try:
            async def _run():
                r1 = await srv.invoke_tool("get_recording", lambda: {"status": "ready", "call_id": "abc"}, target="abc")
                assert not r1.isError
                rows = srv.phone.audit_tail(1, "grokbot")
                assert rows[0]["status_code"] == 200

                orig_dial = srv.phone.dial
                srv.phone.dial = lambda num, wait_s, **kw: {"call_id": "c1", "state": "active", "number": num}
                try:
                    r2 = await srv.call("13800138000", 45, "今天有雨")
                    payload = json.loads(r2.content[0].text)
                    assert payload["preload_cached_not_played"] is True
                    assert "converse" in payload["next_action_hint"]
                finally:
                    srv.phone.dial = orig_dial

            asyncio.run(_run())
        finally:
            current_client.reset(tok)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("PASS", name)
    print("ALL_TESTS_PASSED")
