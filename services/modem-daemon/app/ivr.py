"""Hot-reloadable owner incoming-call IVR router and full-agent voice conversation loop."""
from __future__ import annotations

import hashlib
import logging
import math
import re
import struct
import threading
import time
from pathlib import Path
from typing import Any

import yaml

from backends import VOICE_BRIDGE, VoiceBackend, build_backend, voice_sanitize
from dtmf import DTMFDetector

log = logging.getLogger("phone.ivr")


def _synth_tones(notes: list[tuple[float, float, float]], rate: int = 8000, amp: float = 0.28) -> bytes:
    """Synthesize 8kHz s16le mono PCM chime/beep tones with smooth fade-in/out."""
    out = bytearray()
    for freq, dur_s, gap_s in notes:
        n = max(1, int(rate * dur_s))
        fade = min(int(rate * 0.015), n // 3)
        for i in range(n):
            env = 1.0
            if fade > 0 and i < fade:
                env = i / fade
            elif fade > 0 and i >= n - fade:
                env = (n - 1 - i) / fade
            v = math.sin(2.0 * math.pi * freq * i / rate) * amp * env if freq > 0 else 0.0
            out.extend(struct.pack("<h", max(-32767, min(32767, int(v * 32767)))))
        if gap_s > 0:
            out.extend(b"\x00\x00" * int(rate * gap_s))
    return bytes(out)


# 10000-style pleasant 3-note welcome chime (C5-E5-G5) and short key-confirm beep
WELCOME_CHIME_PCM = _synth_tones([(523.25, 0.11, 0.025), (659.25, 0.11, 0.025), (783.99, 0.16, 0.12)])
KEY_BEEP_PCM = _synth_tones([(880.0, 0.08, 0.04)], amp=0.25)


def normalize_number(num: str) -> str:
    s = re.sub(r"[^\d+]", "", str(num or ""))
    if s.startswith("+86"):
        s = s[3:]
    elif s.startswith("86") and len(s) == 13:
        s = s[2:]
    return s


class IVRManager:
    """Loads /data/ivr.yaml on mtime change and handles owner incoming calls via DTMF IVR."""

    def __init__(self, phone, talk, config_path: str | Path = "/data/ivr.yaml"):
        self.phone = phone
        self.talk = talk
        self.config_path = Path(config_path)
        self._cache_dir = Path("/data/ivr_cache")
        self._pcm_cache: dict[str, bytes] = {}
        self._pcm_lock = threading.Lock()
        self._lock = threading.Lock()
        self._mtime: float = -1.0
        self._cfg: dict[str, Any] = {"enabled": False}
        self._active_call_id: str = ""
        self._last_session: dict[str, Any] = {}
        self.reload(force=True)

    def _is_active(self) -> bool:
        return getattr(self.phone.call, "state", "") == "active"

    def reload(self, force: bool = False) -> dict[str, Any]:
        with self._lock:
            try:
                mtime = self.config_path.stat().st_mtime
            except FileNotFoundError:
                self._mtime = 0.0
                self._cfg = {"enabled": False}
                return self._cfg
            if not force and mtime == self._mtime:
                return self._cfg
            try:
                raw = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
                if not isinstance(raw, dict):
                    raw = {"enabled": False}
                self._cfg = raw
                self._mtime = mtime
                log.info(
                    "loaded %s: enabled=%s routes=%s",
                    self.config_path,
                    bool(raw.get("enabled", False)),
                    sorted((raw.get("routes") or {}).keys()),
                )
                if raw.get("enabled", False):
                    self._warm_cache_async(raw)
            except Exception as e:
                log.warning("failed to reload %s: %s", self.config_path, e)
            return self._cfg

    def get_config(self) -> dict[str, Any]:
        return self.reload(force=False)

    def should_intercept(self, caller_number: str) -> bool:
        cfg = self.get_config()
        if not cfg.get("enabled", False):
            return False
        allowed = [normalize_number(x) for x in (cfg.get("allowed_numbers") or [])]
        if not allowed:
            return False
        norm = normalize_number(caller_number)
        return bool(norm and norm in allowed)

    def on_incoming(self, call_id: str, caller_number: str) -> bool:
        """Claim an incoming call for IVR handling. Returns True if claimed."""
        if not self.should_intercept(caller_number):
            return False
        with self._lock:
            if self._active_call_id == call_id:
                return True
            self._active_call_id = call_id
        th = threading.Thread(
            target=self._run_call,
            args=(call_id, caller_number),
            daemon=True,
            name=f"ivr-{call_id}",
        )
        th.start()
        return True

    def _set_qtonedet(self, enable: bool) -> None:
        try:
            val = 1 if enable else 0
            res = self.phone.modem.cmd(f"AT+QTONEDET={val}", timeout=2.0, check=False)
            log.info("AT+QTONEDET=%s -> %s", val, res)
        except Exception as e:
            log.warning("AT+QTONEDET=%s ignored: %s", enable, e)

    def _play_pcm(self, pcm: bytes, stop_evt: threading.Event | None = None) -> None:
        uac = getattr(self.phone, "uac", None)
        if uac is None or not pcm:
            return
        def _intr() -> bool:
            if not self._is_active():
                return True
            return bool(stop_evt and stop_evt.is_set())
        try:
            uac.play(pcm, wait=True, interrupt=_intr)
        except Exception as e:
            log.warning("IVR tone play failed: %s", e)

    def _cache_key(self, text: str) -> str:
        eng = getattr(self.phone, "tts_engine", "")
        mdl = getattr(self.phone, "tts_model", "")
        voice = getattr(self.phone, "tts_voice", "")
        raw = f"{eng}|{mdl}|{voice}|{text}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def _get_or_synth_pcm(self, text: str) -> bytes | None:
        if not text:
            return None
        key = self._cache_key(text)
        with self._pcm_lock:
            hit = self._pcm_cache.get(key)
            if hit:
                return hit
        disk_path = self._cache_dir / f"{key}.pcm"
        if disk_path.exists():
            try:
                pcm = disk_path.read_bytes()
                if pcm:
                    with self._pcm_lock:
                        self._pcm_cache[key] = pcm
                    return pcm
            except Exception as e:
                log.warning("IVR cache read failed (%s): %s", disk_path, e)
        try:
            from phone import to_pcm8k
            pcm = to_pcm8k(self.phone._nas_tts(text))
            if not pcm:
                return None
            with self._pcm_lock:
                self._pcm_cache[key] = pcm
            try:
                self._cache_dir.mkdir(parents=True, exist_ok=True)
                disk_path.write_bytes(pcm)
            except Exception as e:
                log.warning("IVR cache write failed (%s): %s", disk_path, e)
            log.info("IVR cached prompt %s (%d bytes, %.2fs)", key, len(pcm), len(pcm) / 16000.0)
            return pcm
        except Exception as e:
            log.warning("IVR TTS cache synth failed: %s", e)
            return None

    def _warm_cache_async(self, cfg: dict[str, Any]) -> None:
        prompts: list[str] = []
        welcome = str(
            cfg.get("welcome_prompt")
            or "您好，欢迎致电语音助手。赫尔墨斯请按1，Grok请按2，小老鼠请按3，龙虾请按4，不按默认为您转接Grok。"
        )
        prompts.append(welcome)
        routes = cfg.get("routes") or {}
        fb_key = str(cfg.get("fallback_key", "1"))
        fb_name = str((routes.get(fb_key) or {}).get("name", ""))
        for k, rcfg in routes.items():
            name = str((rcfg or {}).get("name", ""))
            if name:
                prompts.append(f"{name}已接通，请说。")
                if fb_name and k != fb_key:
                    prompts.append(f"{name}当前不在线，已为您转接{fb_name}，请说。")
        prompts.append(str(cfg.get("filler_text", "稍等一下，我在查。")))
        prompts.append(str(cfg.get("keepalive_text", "还在处理中，稍等。")))
        prompts.append("好的，再见！")
        prompts.append(str(cfg.get(
            "defer_text",
            "好的，这个任务需要一点时间处理，我已经交给 GrokBot 在后台执行，先挂断电话，等它处理完马上给您回电话汇报。再见！",
        )))
        for rcfg in routes.values():
            if isinstance(rcfg, dict):
                for k_extra in ("filler_text", "defer_text"):
                    if rcfg.get(k_extra):
                        prompts.append(str(rcfg[k_extra]))

        def _run():
            for p in prompts:
                self._get_or_synth_pcm(p)

        threading.Thread(target=_run, name="ivr-cache-warm", daemon=True).start()

    def _say_plain(self, text: str, stop_evt: threading.Event | None = None, use_cache: bool = True) -> None:
        if use_cache and getattr(self.phone, "uac", None) is not None:
            pcm = self._get_or_synth_pcm(text)
            if pcm:
                self._play_pcm(pcm, stop_evt=stop_evt)
                return
        def _intr() -> bool:
            if not self._is_active():
                return True
            return bool(stop_evt and stop_evt.is_set())
        self.talk.say(text, interrupt=_intr)

    def _select_backend(self, cfg: dict[str, Any], key: str) -> tuple[VoiceBackend | None, str, str]:
        routes = cfg.get("routes") or {}
        default_key = str(cfg.get("default_key", "2"))
        fallback_key = str(cfg.get("fallback_key", "1"))
        health_timeout = float(cfg.get("health_timeout_s", 1.5))

        chosen_key = key if key in routes else default_key
        if chosen_key not in routes:
            return None, chosen_key, "route_not_found"

        primary = build_backend(chosen_key, routes[chosen_key])
        ok, why = primary.health_check(timeout_s=health_timeout)
        if ok:
            return primary, chosen_key, "primary_ok"

        log.warning("IVR backend %s (%s) unhealthy (%s), falling back to %s", chosen_key, primary.name, why, fallback_key)
        if fallback_key and fallback_key != chosen_key and fallback_key in routes:
            fb = build_backend(fallback_key, routes[fallback_key])
            return fb, fallback_key, f"fallback_from:{primary.name}:{why}"
        return primary, chosen_key, f"unhealthy_no_fallback:{why}"

    def _run_call(self, call_id: str, caller_number: str) -> None:
        cfg = self.get_config()
        session: dict[str, Any] = {
            "call_id": call_id,
            "caller": caller_number,
            "started_at": time.time(),
            "digit": None,
            "route_key": None,
            "backend": None,
            "route_note": "",
            "turns": 0,
            "transcript": [],
            "reason": "",
        }
        prompt_stop = threading.Event()
        detector = DTMFDetector(
            debounce_s=0.12,
            on_digit=lambda d, src: (log.info("IVR DTMF %s via %s", d, src), prompt_stop.set()),
        )
        try:
            delay_s = float(cfg.get("answer_delay_s", 0.8))
            if delay_s > 0:
                time.sleep(delay_s)
            ans = self.phone.answer(client_id="ivr")
            if not isinstance(ans, dict) or ans.get("state") != "active":
                session["reason"] = f"answer_state:{ans.get('state') if isinstance(ans, dict) else ans}"
                return
            time.sleep(0.4)
            if not self._is_active():
                session["reason"] = "hangup_before_prompt"
                return

            # Enable dual-channel DTMF (hardware URC + UAC Goertzel)
            self._set_qtonedet(True)
            self.phone.set_dtmf_callback(detector.feed_urc)
            detector.attach_uac(self.phone.uac)

            # Play 10000-style welcome chime + cached fixed menu prompt in one seamless PCM stream
            welcome = str(
                cfg.get("welcome_prompt")
                or "您好，欢迎致电语音助手。赫尔墨斯请按1，Grok请按2，小老鼠请按3，龙虾请按4，不按默认为您转接Grok。"
            )
            welcome_pcm = self._get_or_synth_pcm(welcome) if getattr(self.phone, "uac", None) is not None else None
            if welcome_pcm:
                self._play_pcm(WELCOME_CHIME_PCM + welcome_pcm, stop_evt=prompt_stop)
            else:
                self._play_pcm(WELCOME_CHIME_PCM, stop_evt=prompt_stop)
                if not prompt_stop.is_set() and self._is_active():
                    try:
                        self._say_plain(welcome, stop_evt=prompt_stop, use_cache=False)
                    except Exception as e:
                        log.warning("IVR welcome speak failed: %s", e)

            digit = detector.wait_digit(0.05)
            if not digit and self._is_active():
                timeout_s = float(cfg.get("digit_timeout_s", 6.0))
                digit = detector.wait_digit(timeout_s)

            # Disable DTMF detection before conversation to avoid speech false triggers
            detector.detach_uac()
            self.phone.set_dtmf_callback(None)
            self._set_qtonedet(False)

            if not self._is_active():
                session["reason"] = "hangup_during_menu"
                return

            if digit:
                self._play_pcm(KEY_BEEP_PCM)

            session["digit"] = digit or "timeout"
            backend, route_key, note = self._select_backend(cfg, digit or "")
            session["route_key"] = route_key
            session["route_note"] = note
            if backend is None:
                session["reason"] = "no_backend"
                self._say_plain("抱歉，当前没有可用的语音助手，请稍后再试。")
                self.phone.hangup(client_id="ivr", is_admin=True)
                return

            session["backend"] = backend.name
            if note.startswith("fallback_from:"):
                orig_name = note.split(":", 2)[1]
                self._say_plain(f"{orig_name}当前不在线，已为您转接{backend.name}，请说。")
            else:
                self._say_plain(f"{backend.name}已接通，请说。")

            self._converse_with_backend(cfg, backend, call_id, caller_number, session)
        except Exception as e:
            log.exception("IVR call failed: %s", e)
            session["reason"] = f"error:{e}"
        finally:
            detector.detach_uac()
            self.phone.set_dtmf_callback(None)
            self._set_qtonedet(False)
            session["ended_at"] = time.time()
            with self._lock:
                self._last_session = session
                if self._active_call_id == call_id:
                    self._active_call_id = ""

    _GOODBYE_RE = re.compile(
        r"^(好的?|行|嗯+|知道了|收到|明白|谢谢|多谢|辛苦了|可以了?|那行)?[，,。！!？? ]*"
        r"(没事了|没别的事了|没有别的事了|没有了|没其他事了|不用了|先这样吧?|挂了吧?|先挂了|可以挂了|再见|拜拜)"
        r"[，,。！!？?吗呀吧哈呢啦]*$"
    )

    def _converse_with_backend(
        self,
        cfg: dict[str, Any],
        backend: VoiceBackend,
        call_id: str,
        caller_number: str,
        session: dict[str, Any],
        initial_history: list[dict[str, str]] | None = None,
    ) -> None:
        max_turns = int(cfg.get("max_turns", 20))
        barge_in = bool(cfg.get("barge_in", True))
        bcfg = backend.cfg if isinstance(getattr(backend, "cfg", None), dict) else {}
        filler_delay_s = float(bcfg.get("filler_delay_s", cfg.get("filler_delay_s", 2.0)))
        keepalive_s = float(bcfg.get("keepalive_s", cfg.get("keepalive_s", 8.0)))
        filler_text = str(bcfg.get("filler_text", cfg.get("filler_text", "稍等一下，我在查。")))
        keepalive_text = str(bcfg.get("keepalive_text", cfg.get("keepalive_text", "还在处理中，稍等。")))
        default_defer_text = (
            "好的，这个任务需要一点时间处理，我已经交给 GrokBot 在后台执行，"
            "先挂断电话，等它处理完马上给您回电话汇报。再见！"
        )
        defer_text = str(bcfg.get("defer_text") or cfg.get("defer_text") or default_defer_text)

        history: list[dict[str, str]] = list(initial_history or [])
        silent_streak = 0
        reason = "max_turns"

        while session["turns"] < max_turns:
            if not self._is_active():
                reason = "hangup"
                break
            heard = (self.talk.listen_turn(max_s=20, start_timeout_s=12).get("text") or "").strip()
            if not self._is_active():
                reason = "hangup"
                break
            if not heard:
                silent_streak += 1
                if silent_streak >= 2:
                    reason = "silence"
                    break
                self._say_plain("喂，还在听吗？")
                continue

            silent_streak = 0
            session["transcript"].append({"role": "other", "text": heard})
            if self._GOODBYE_RE.match(heard):
                bye_msg = "好的，再见！"
                self._say_plain(bye_msg)
                session["turns"] += 1
                session["transcript"].append({"role": "me", "text": bye_msg})
                reason = "goodbye"
                break

            res = self.talk.stream_backend_reply_and_speak(
                backend,
                heard,
                call_id=call_id,
                caller=caller_number,
                history=history,
                barge_in=barge_in,
                filler_delay_s=filler_delay_s,
                keepalive_s=keepalive_s,
                filler_text=filler_text,
                keepalive_text=keepalive_text,
            )
            raw_reply = (res.get("raw_reply") or "").strip()
            spoken = (res.get("spoken_text") or "").strip()
            if "[DEFERRED_CALLBACK]" in raw_reply:
                if self._is_active():
                    self._say_plain(defer_text)
                session["turns"] += 1
                session["transcript"].append({"role": "me", "text": defer_text, "deferred": True})
                reason = "deferred_callback"
                break
            if not raw_reply and not spoken:
                if not self._is_active():
                    reason = "hangup"
                    break
                fallback_msg = "抱歉，刚才没连上，能再说一遍吗？"
                self._say_plain(fallback_msg)
                raw_reply = fallback_msg
                spoken = fallback_msg

            session["turns"] += 1
            end_call = "[END]" in raw_reply
            clean = voice_sanitize((spoken or raw_reply).replace("[END]", ""))
            session["transcript"].append({"role": "me", "text": clean})
            history.append({"role": "user", "content": heard})
            history.append({"role": "assistant", "content": clean})
            if end_call:
                reason = "done"
                break

        session["reason"] = reason
        if self._is_active():
            try:
                self.phone.hangup(client_id="ivr", is_admin=True)
            except Exception:
                pass

    def start_callback(
        self,
        number: str,
        key: str = "2",
        opening: str = "",
        history: list[dict[str, str]] | None = None,
        wait_answer_s: int = 45,
    ) -> dict[str, Any]:
        """Dial `number` with ring-time TTS preload of `opening`, then continue conversation on `routes[key]`."""
        cfg = self.get_config()
        routes = cfg.get("routes") or {}
        if key not in routes:
            return {"ok": False, "status": 400, "error": f"unknown route key: {key}"}
        if self.phone.call.state not in ("idle", "ended"):
            return {
                "ok": False,
                "status": 409,
                "error_code": "LINE_BUSY",
                "error": f"line is {self.phone.call.state}",
                "call_state": self.phone.call.state,
            }
        backend = build_backend(key, routes[key])
        clean_opening = voice_sanitize((opening or "").replace("[END]", "").replace("[DEFERRED_CALLBACK]", ""))
        dial_res = self.phone.dial(
            number,
            wait_answer_s=float(wait_answer_s),
            client_id=getattr(backend, "client_id", "grokbot") or "grokbot",
            priority="owner",
            preload_text=clean_opening,
        )
        call_id = str(dial_res.get("call_id") or "")
        st = str(dial_res.get("state") or "")
        if st != "active":
            return {"ok": True, "answered": False, "state": st, "call_id": call_id}

        with self._lock:
            self._active_call_id = call_id

        def _run_cb():
            session: dict[str, Any] = {
                "call_id": call_id,
                "caller": number,
                "direction": "out_callback",
                "started_at": time.time(),
                "digit": key,
                "route_key": key,
                "backend": backend.name,
                "route_note": "deferred_callback",
                "turns": 0,
                "transcript": [],
                "reason": "",
            }
            cb_hist: list[dict[str, str]] = []
            for m in (history or []):
                if isinstance(m, dict) and m.get("role") in ("user", "assistant") and m.get("content"):
                    cb_hist.append({"role": str(m["role"]), "content": str(m["content"])})
            try:
                if clean_opening and self._is_active():
                    self.talk.say(clean_opening)
                    session["transcript"].append({"role": "me", "text": clean_opening})
                    cb_hist.append({"role": "assistant", "content": clean_opening})
                if self._is_active():
                    self._converse_with_backend(cfg, backend, call_id, number, session, initial_history=cb_hist)
            except Exception as e:
                log.exception("IVR callback failed (call_id=%s): %s", call_id, e)
                session["reason"] = f"error:{e}"
            finally:
                session["ended_at"] = time.time()
                rec = getattr(self.phone, "recorder", None)
                if rec is not None and session.get("transcript"):
                    try:
                        rec.set_transcript(call_id, session["transcript"])
                    except Exception:
                        pass
                with self._lock:
                    self._last_session = session
                    if self._active_call_id == call_id:
                        self._active_call_id = ""

        threading.Thread(target=_run_cb, name=f"ivr-cb-{call_id}", daemon=True).start()
        return {"ok": True, "answered": True, "state": "active", "call_id": call_id}

    def test_backend(self, key: str, text: str = "你好，只回复两个字：正常") -> dict[str, Any]:
        """Zero-call integration test for a configured route (health + streaming reply)."""
        cfg = self.get_config()
        routes = cfg.get("routes") or {}
        if key not in routes:
            return {"ok": False, "error": f"unknown route key: {key}"}
        backend = build_backend(key, routes[key])
        t0 = time.monotonic()
        healthy, why = backend.health_check(timeout_s=float(cfg.get("health_timeout_s", 1.5)))
        res: dict[str, Any] = {
            "ok": healthy,
            "key": key,
            "name": backend.name,
            "kind": backend.kind,
            "health": why,
            "health_ms": int((time.monotonic() - t0) * 1000),
        }
        if not healthy or not text:
            return res
        cancel = threading.Event()
        t1 = time.monotonic()
        chunks: list[str] = []
        try:
            for ch in backend.stream_reply(text, call_id="test-call", caller="test", history=[], cancel_evt=cancel):
                chunks.append(ch)
                if sum(len(x) for x in chunks) >= 400:
                    cancel.set()
                    break
            raw = "".join(chunks)
            res["reply"] = voice_sanitize(raw)
            res["reply_ms"] = int((time.monotonic() - t1) * 1000)
            res["ok"] = bool(res["reply"])
        except Exception as e:
            res["ok"] = False
            res["error"] = f"{type(e).__name__}: {e}"
        return res

    def status(self) -> dict[str, Any]:
        cfg = self.get_config()
        routes_out = {}
        for k, r in (cfg.get("routes") or {}).items():
            if isinstance(r, dict):
                routes_out[str(k)] = {"name": r.get("name"), "kind": r.get("kind")}
        with self._lock:
            active = self._active_call_id
            last = dict(self._last_session)
        return {
            "enabled": bool(cfg.get("enabled", False)),
            "config_path": str(self.config_path),
            "allowed_numbers": cfg.get("allowed_numbers") or [],
            "default_key": str(cfg.get("default_key", "2")),
            "fallback_key": str(cfg.get("fallback_key", "1")),
            "routes": routes_out,
            "bridge_clients": VOICE_BRIDGE.connected_clients(),
            "active_call_id": active,
            "last_session": last,
        }
