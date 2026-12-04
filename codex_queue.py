"""Durable delivery from the bridge's private SQLite store to the Codex service."""

import http.client
import json
import socket

REPLY_KEY = "dotsandcodex-result"
INTERRUPTED = "【Codex】服务在任务完成前重启了，请重新发送指令。"
FAILED = "【Codex】任务未完成。请检查新加坡 VPS 上的 Codex 登录和服务状态。"


def setup(store):
    with store._transaction():
        store.db.execute("""
            CREATE TABLE IF NOT EXISTS dotsandcodex_jobs (
                message_id TEXT PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
                prompt TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('waiting', 'running', 'result')),
                result TEXT
            )
        """)


def route(text):
    parts = text.split(maxsplit=1)
    if parts and parts[0] == "/codex":
        return parts[1].strip() if len(parts) > 1 else ""
    return None


def enqueue(store, message_id, prompt, has_attachments):
    """Called inside the same transaction that persists the inbound cursor."""
    result = None
    if has_attachments:
        result = "【Codex】目前只接收文字指令，请单独发送 /codex 加任务描述。"
    elif not prompt:
        result = "【Codex】用法：/codex 查看当前项目的 README"
    store.db.execute(
        "INSERT INTO dotsandcodex_jobs VALUES (?, ?, ?, ?)",
        (message_id, prompt if result is None else "", "result" if result else "waiting", result),
    )
    # The Dot event dispatcher and its pending list both exclude completed work.
    store.db.execute(
        "UPDATE message_work SET state='completed', updated_at=? WHERE message_id=?",
        (store.clock(), message_id),
    )


def recover(store):
    with store._transaction():
        store.db.execute(
            "UPDATE dotsandcodex_jobs SET state='result', result=?, prompt='' WHERE state='running'",
            (INTERRUPTED,),
        )


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=190)
        self.path = path

    def connect(self):
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            conn.settimeout(self.timeout)
            conn.connect(self.path)
        except OSError:
            conn.close()
            raise
        self.sock = conn


def request_codex(path, prompt):
    conn = UnixConnection(path)
    try:
        body = json.dumps({"prompt": prompt}, ensure_ascii=False).encode()
        conn.request("POST", "/codex", body, {"Content-Type": "application/json"})
        response = conn.getresponse()
        payload = response.read(262145)
        if response.status != 200 or len(payload) > 262144:
            return FAILED
        reply = json.loads(payload)["reply"]
        if not isinstance(reply, str) or not reply.strip():
            return FAILED
        return "【Codex】\n" + reply
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
        return FAILED
    finally:
        conn.close()


def tick(store, execute):
    with store._transaction():
        binding = store.get_binding()
        if not binding or not binding["enabled"] or binding["status"] != "ready":
            return False
        job = store.db.execute("""
            SELECT j.* FROM dotsandcodex_jobs j JOIN messages m ON m.id=j.message_id
            WHERE j.state IN ('result', 'waiting') AND m.account=? AND m.peer=?
            ORDER BY j.state='waiting', m.rowid LIMIT 1
        """, (binding["id"], binding["owner"])).fetchone()
        if job is None:
            return False
        message_id = job["message_id"]
        if job["state"] == "waiting":
            store.db.execute(
                "UPDATE dotsandcodex_jobs SET state='running' WHERE message_id=?", (message_id,)
            )

    result = job["result"]
    if job["state"] == "waiting":
        result = execute(job["prompt"])
        with store._transaction():
            store.db.execute(
                "UPDATE dotsandcodex_jobs SET state='result', result=?, prompt='' WHERE message_id=?",
                (result, message_id),
            )
    store.queue_reply(message_id, result, reply_key=REPLY_KEY, notice=True)
    with store._transaction():
        store.db.execute("DELETE FROM dotsandcodex_jobs WHERE message_id=?", (message_id,))
    return True
