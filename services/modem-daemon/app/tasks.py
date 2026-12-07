"""Phone tasks: the owner asks for something on the phone -> Hermes (full agent, all tools) does it in the
background -> the result comes back through the `task_update` MCP tool and is spoken in the running call,
or the owner is called back (quiet hours: WeChat only, which Hermes' own reply already covers).

Env: OWNER_NUMBER (only this caller may give tasks), TASK_WEBHOOK_URL (Hermes webhook route for tasks),
     QUIET_HOURS (e.g. "22-8", no callbacks then), TASK_CALLBACK_RETRIES (default 2)."""
from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time

log = logging.getLogger("tasks")


def norm(number: str | None) -> str:
    d = "".join(ch for ch in (number or "") if ch.isdigit())
    return d[-11:]


class TaskHub:
    def __init__(self, phone, talker):
        self.p = phone
        self.t = talker
        self.owner = norm(os.environ.get("OWNER_NUMBER", ""))
        self.url = os.environ.get("TASK_WEBHOOK_URL", "").strip()
        self.quiet = os.environ.get("QUIET_HOURS", "22-8").strip()
        self.retries = int(os.environ.get("TASK_CALLBACK_RETRIES", "2"))
        self.inbox: queue.Queue = queue.Queue()      # results for the call in progress
        self._cb_lock = threading.Lock()
        self._cb_pending: list[dict] = []             # results waiting for a callback
        self._cb_running = False
        with self.p._conn() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, text TEXT,
                         context TEXT, parent INTEGER, status TEXT, result TEXT, updated REAL)""")
            c.commit()
        talker.hub = self
        self.auto_answer = os.environ.get("OWNER_AUTO_ANSWER", "1") == "1"
        self._answered_cid = None
        phone.listeners.append(self._on_event)

    # ------------------------------------------------------------------ owner calls in: answer ourselves
    def _on_event(self, etype: str, data: dict) -> None:
        if (etype == "call_ended" and data.get("direction") == "in" and not data.get("answered")
                and not self.is_owner(data.get("number"))):
            self.p.emit("missed_call", number=data.get("number"), call_id=data.get("call_id"))   # -> WeChat notice
            return
        if etype != "incoming_call":
            return
        cid = data.get("call_id")
        ivr_mgr = getattr(self.p, "ivr", None)
        if ivr_mgr is not None and ivr_mgr.on_incoming(cid, data.get("number") or ""):
            return
        if not self.auto_answer or not self.is_owner(data.get("number")):
            return                       # other callers: not answered here (they ring out -> missed_call)
        if cid == self._answered_cid:
            return
        self._answered_cid = cid
        threading.Thread(target=self._answer_owner, args=(cid,), name="owner-answer", daemon=True).start()

    def _answer_owner(self, cid) -> None:
        time.sleep(0.8)
        if self.p.call.call_id != cid or self.p.call.state not in ("incoming", "waiting"):
            return
        try:
            self.p.answer(client_id="hermes")
            self.p.call.priority = "owner"
            if self.p.call.state == "active":
                r = self.t.converse(owner=True)
                log.info("owner call done: %s, %d lines", r.get("ended_by"), len(r.get("transcript", [])))
        except Exception:
            log.exception("owner call failed")

    # ------------------------------------------------------------------ helpers
    @property
    def enabled(self) -> bool:
        return bool(self.owner and self.url)

    def is_owner(self, number: str | None) -> bool:
        return self.enabled and norm(number) == self.owner

    def in_quiet_hours(self) -> bool:
        try:
            a, b = (int(x) for x in self.quiet.split("-"))
        except ValueError:
            return False
        h = time.localtime().tm_hour
        return (a <= h or h < b) if a > b else (a <= h < b)

    def get(self, tid: int) -> dict | None:
        rows = self.p._exec("SELECT * FROM tasks WHERE id=?", (tid,))
        return dict(rows[0]) if rows else None

    def recent(self, limit: int = 10) -> list[dict]:
        return [dict(r) for r in self.p._exec("SELECT * FROM tasks ORDER BY id DESC LIMIT ?", (limit,))]

    # ------------------------------------------------------------------ owner -> Hermes
    def create(self, text: str, context: str = "", parent: int | None = None) -> int:
        with self.p._db_lock, self.p._conn() as c:
            cur = c.execute("INSERT INTO tasks(ts,text,context,parent,status,updated) VALUES(?,?,?,?,?,?)",
                            (time.time(), text, context, parent, "sent", time.time()))
            tid = cur.lastrowid
            c.commit()
        prev = ""
        if parent:
            pt = self.get(parent)
            if pt:
                prev = f"这是对任务 #{parent} 的继续。原任务：{pt['text']}\n你上次的结果/提问：{pt.get('result') or ''}\n"
        payload = {"type": "phone_task", "task_id": tid, "text": text, "previous": prev,
                   "context": context[-1500:], "owner": self.owner}
        self.p.enqueue_webhook("phone_task", payload, "task", self.url)
        log.info("task #%s queued for webhook delivery: %s", tid, text)
        return tid

    # ------------------------------------------------------------------ Hermes -> owner
    def update(self, task_id: int, status: str, result: str) -> dict:
        task = self.get(task_id)
        if task is None:
            raise ValueError(f"unknown task {task_id}")
        status = status if status in ("done", "need_input", "failed", "progress") else "done"
        with self.p._db_lock, self.p._conn() as c:
            c.execute("UPDATE tasks SET status=?, result=?, updated=? WHERE id=?", (status, result, time.time(), task_id))
            c.commit()
        item = {"task_id": task_id, "text": task["text"], "status": status, "result": result}
        log.info("task #%s -> %s: %s", task_id, status, result[:120])
        if status == "progress":
            return {"ok": True, "delivery": "none"}
        if self.t.owner_call_active():
            self.inbox.put(item)
            return {"ok": True, "delivery": "in_call"}
        if self.in_quiet_hours():
            return {"ok": True, "delivery": "wechat_only", "note": "quiet hours: no callback; your final reply goes to WeChat"}
        with self._cb_lock:
            self._cb_pending.append(item)
            if not self._cb_running:
                self._cb_running = True
                threading.Thread(target=self._callback_worker, name="task-callback", daemon=True).start()
        return {"ok": True, "delivery": "callback"}

    def _callback_worker(self) -> None:
        try:
            time.sleep(3)                     # let several results that finish together share one call
            for attempt in range(self.retries + 1):
                # wait while another call is going on (max 10 min)
                t0 = time.time()
                while self.p.call.state not in ("idle", "ended") and time.time() - t0 < 600:
                    time.sleep(2)
                with self._cb_lock:
                    items, self._cb_pending = self._cb_pending, []
                if not items:
                    return
                try:
                    r = self.p.dial(self.owner, wait_answer_s=40, client_id="hermes", priority="owner")
                except Exception as e:
                    r = {"ok": False, "error": str(e)}
                if r.get("state") == "active" or self.p.call.state == "active":
                    try:
                        self.t.converse_callback(items)
                    except Exception:
                        log.exception("callback converse failed")
                    return
                log.warning("callback attempt %d not answered: %s", attempt + 1, r)
                try:
                    if self.p.call.state not in ("idle", "ended"):
                        self.p.hangup(client_id="hermes", is_admin=True)
                except Exception:
                    pass
                with self._cb_lock:
                    self._cb_pending = items + self._cb_pending
                if attempt < self.retries:
                    time.sleep(120)
            log.warning("owner did not answer callbacks; results stay in WeChat")
            with self._cb_lock:
                self._cb_pending = []
        finally:
            with self._cb_lock:
                self._cb_running = False
                again = bool(self._cb_pending)
            if again:
                with self._cb_lock:
                    self._cb_running = True
                threading.Thread(target=self._callback_worker, name="task-callback", daemon=True).start()
