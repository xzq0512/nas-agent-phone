#!/usr/bin/env python3
"""Single, verified AI phone call through the NAS modem daemon.

No redial. No silent call. Every result is timestamped (UTC) and written as JSON.

Usage:
  python phone_call_once.py --dry-run                 # handshake + health + STT probe, never dials
  python phone_call_once.py --number 138****0000 \
      --opening '喂，你好，我是机主的 AI 助理...' --out /path/report.json
"""
import argparse
import datetime as dt
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

CFG = Path("/opt/data/profiles/phone/config.yaml")


def utc():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def cfg_values():
    text = CFG.read_text()
    def grab(pattern, default=""):
        m = re.search(pattern, text, re.S)
        return m.group(1) if m else default
    # config.yaml masks the MCP bearer token; the STT key is the same full token.
    key = grab(r"stt:.*?api_key:\s*(\S+)")
    return {"url": grab(r"mcp_servers:.*?url:\s*(\S+)",
                         "http://<NAS_LAN_IP>:18766/mcp"),
            "token": key, "stt_key": key}


class Daemon:
    def __init__(self, url, token):
        self.url, self.token = url, token
        self.id = 0

    def rpc(self, method, params=None, timeout=180):
        self.id += 1
        body = json.dumps({"jsonrpc": "2.0", "id": self.id, "method": method,
                           "params": params or {}}).encode()
        req = urllib.request.Request(self.url, data=body, headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + self.token})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())

    def tool(self, name, **arguments):
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})
        if "error" in result:
            raise RuntimeError(result["error"])
        payload = json.loads(result["result"]["content"][0]["text"])
        if isinstance(payload, dict) and payload.get("ok") is False:
            raise RuntimeError(payload.get("error", name + " failed"))
        return payload

    def health(self):
        root = self.url.rsplit("/mcp", 1)[0]
        with urllib.request.urlopen(root + "/health", timeout=10) as r:
            return json.loads(r.read().decode())


def stt_probe(cfg):
    key = cfg.get("stt_key", "")
    if not key:
        return {"ok": False, "error": "no STT api_key in config"}
    root = cfg["url"].rsplit("/mcp", 1)[0]
    wav = Path("/tmp/phone_stt_probe.wav")
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono",
                    "-t", "1", "-y", str(wav)], check=True)
    boundary = "----phone-probe"
    parts = []
    for k, v in (("model", "whisper-small"), ("language", "zh")):
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n"
                      % (boundary, k, v)).encode())
    parts.append(("--%s\r\nContent-Disposition: form-data; name=\"file\"; "
                  "filename=\"probe.wav\"\r\nContent-Type: audio/wav\r\n\r\n"
                  % boundary).encode() + wav.read_bytes() + b"\r\n")
    parts.append(("--%s--\r\n" % boundary).encode())
    body = b"".join(parts)
    req = urllib.request.Request(root + "/v1/audio/transcriptions", data=body,
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "multipart/form-data; boundary=" + boundary})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return {"ok": True, "result": json.loads(r.read().decode())}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--number")
    ap.add_argument("--opening", default="喂，你好，我是机主的 AI 助理，可以听到吗？")
    ap.add_argument("--instructions", default="")
    ap.add_argument("--max-turns", type=int, default=6)
    ap.add_argument("--wait-answer", type=int, default=45)
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    cfg = cfg_values()
    d = Daemon(cfg["url"], cfg["token"])
    report = {"started": utc(), "number": args.number, "events": []}

    def log(event, **kw):
        entry = {"at": utc(), "event": event}
        entry.update(kw)
        report["events"].append(entry)
        print(json.dumps(entry, ensure_ascii=False))

    try:
        init = d.rpc("initialize", {"protocolVersion": "2024-11-05",
            "capabilities": {}, "clientInfo": {"name": "phone-call-once", "version": "1"}})
        tools = d.rpc("tools/list")["result"]["tools"]
        report["handshake"] = {"ok": True,
            "server": init["result"]["serverInfo"],
            "tools": [t["name"] for t in tools]}
        log("handshake", ok=True, tools=len(tools))
        report["health_before"] = d.health()
        log("health_before", **report["health_before"])
        report["stt"] = stt_probe(cfg)
        log("stt_probe", ok=report["stt"]["ok"])
        if args.dry_run:
            report["outcome"] = "dry_run"
            return 0
        if not report["health_before"].get("modem_connected"):
            report["outcome"] = "aborted_modem_offline"
            return 2
        state = d.tool("call_status")
        if state.get("state") not in ("idle", "ended"):
            report["outcome"] = "aborted_stale_call"
            report["stale_state"] = state
            return 3
        log("dial")
        call = d.tool("call", number=args.number, wait_answer_s=args.wait_answer)
        report["call"] = call
        log("call_result", state=call.get("state"),
            answered_at=call.get("answered_at"), end_reason=call.get("end_reason"))
        if call.get("state") != "active":
            report["outcome"] = "not_answered"
            return 4
        try:
            d.tool("say", text=args.opening, engine="auto")
            log("opening_spoken")
        except Exception as e:
            log("speech_failed", error=str(e))
            report["outcome"] = "connected_but_silent"
            return 5
        transcript = [{"role": "assistant", "text": args.opening}]
        for i in range(args.max_turns):
            try:
                heard = d.tool("listen_turn", max_s=15, start_timeout_s=7, ack="嗯")
            except Exception as e:
                log("listen_failed", error=str(e))
                break
            reason = heard.get("reason")
            text = (heard.get("text") or "").strip()
            log("heard", turn=i + 1, reason=reason, text=text)
            if text:
                transcript.append({"role": "caller", "text": text})
            if reason == "call_ended" or not text:
                break
        report["transcript"] = transcript
        report["outcome"] = "completed"
    except Exception as e:
        report["outcome"] = "error"
        report["error"] = str(e)
        log("error", error=str(e))
        return 1
    finally:
        report["ended"] = utc()
        try:
            report["health_after"] = d.health()
            log("health_after", **report["health_after"])
            cur = d.tool("call_status")
            if cur.get("state") == "active":
                report["hangup"] = d.tool("hangup")
                log("hangup")
        except Exception as e:
            log("cleanup_failed", error=str(e))
        if args.out:
            Path(args.out).write_text(json.dumps(report, ensure_ascii=False, indent=2))
            print("report: " + args.out)
    return 0 if report.get("outcome") in ("completed", "dry_run") else 6


if __name__ == "__main__":
    sys.exit(main())
