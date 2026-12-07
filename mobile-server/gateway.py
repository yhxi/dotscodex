"""Single-user mobile gateway. Run behind a TLS reverse proxy."""

import argparse
import base64
import binascii
import hmac
import http.client
import json
import logging
import os
import re
import socket
import sqlite3
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID

from dots import DotPlugin, RpcError

CHANNELS = ("dots", "codex")
ACTIVE = ("queued", "running", "awaiting")


def read_attachment(value):
    if value is None:
        return None
    try:
        name, mime, encoded = (value[key] for key in ("name", "mime", "data"))
        if (not isinstance(name, str) or not 1 <= len(name) <= 120 or
                not isinstance(encoded, str) or len(encoded) > 700000):
            raise ValueError()
        data = base64.b64decode(encoded, validate=True)
        if not data or len(data) > 512 * 1024:
            raise ValueError()
        if mime == "text/plain":
            data.decode("utf-8")
            if len(data) > 65536 or b"\0" in data:
                raise ValueError()
        elif not ((mime == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n")) or
                  (mime == "image/jpeg" and data.startswith(b"\xff\xd8\xff"))):
            raise ValueError()
        return {"name": name, "mime": mime, "data": encoded}
    except (ValueError, TypeError, KeyError, binascii.Error):
        raise ApiError(400, "附件须为 UTF-8 文本（64 KB 内）、JPEG 或 PNG（512 KB 内）") from None


class ApiError(Exception):
    def __init__(self, status, message):
        self.status = status
        self.message = message


def chat_id(value):
    try:
        if isinstance(value, str) and str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise ApiError(400, "会话或消息 ID 无效")


class Store:
    def __init__(self, path):
        self.path = path
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS turns (
                    id TEXT PRIMARY KEY, thread TEXT NOT NULL, channel TEXT NOT NULL,
                    prompt TEXT NOT NULL, created INTEGER NOT NULL,
                    state TEXT NOT NULL, reply TEXT NOT NULL DEFAULT '',
                    deadline INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS thread_turns ON turns(channel, thread);
                CREATE TABLE IF NOT EXISTS dot_subscription (
                    id TEXT PRIMARY KEY, url TEXT NOT NULL, secret TEXT NOT NULL,
                    expires INTEGER NOT NULL
                );
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(turns)")}
            for name, kind in {"started": "INTEGER", "finished": "INTEGER", "error": "TEXT",
                               "project": "TEXT", "write": "INTEGER", "attachment": "TEXT"}.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE turns ADD COLUMN {name} {kind}")
            db.execute("UPDATE turns SET state='failed',reply=? WHERE state='running' AND channel='codex'",
                       ("服务重启，无法确认这次 Codex 执行的结果。",))
            # Dot delivery uses a stable webhook ID, including after a restart.
            db.execute("UPDATE turns SET state='queued' WHERE state='running' AND channel='dots'")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def submit(self, channel, body, ready):
        uid, thread = chat_id(body.get("id")), chat_id(body.get("thread"))
        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 3000:
            raise ApiError(400, "请输入 1 至 3000 字的消息")
        prompt = prompt.strip()
        project = body.get("project", "default")
        write = body.get("write", False)
        if not isinstance(project, str) or not re.fullmatch(r"[a-z0-9_-]{1,40}", project) or type(write) is not bool:
            raise ApiError(400, "项目或写入模式无效")
        attachment = read_attachment(body.get("attachment"))
        data = json.dumps(attachment, ensure_ascii=False) if attachment else None
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM turns WHERE id=?", (uid,)).fetchone()
            if old:
                if (old["channel"], old["thread"], old["prompt"], old["project"] or "default",
                    bool(old["write"]), old["attachment"]) != (channel, thread, prompt, project, write, data):
                    raise ApiError(409, "消息 ID 已被使用")
                return
            if not ready:
                raise ApiError(503, "此入口尚未配置，请查看主机设置")
            if db.execute("""SELECT count(*) FROM turns WHERE channel=?
                             AND state IN ('queued','running','awaiting')""", (channel,)).fetchone()[0] >= 8:
                raise ApiError(429, "队列已满，请稍后重试")
            db.execute("""INSERT INTO turns(id,thread,channel,prompt,created,state,project,write,attachment)
                          VALUES(?,?,?,?,?,'queued',?,?,?)""",
                       (uid, thread, channel, prompt, self.now(), project, write, data))

    @staticmethod
    def now():
        return int(time.time() * 1000)

    def threads(self, channel):
        with self.connect() as db:
            rows = db.execute("""SELECT thread AS id, substr(prompt, 1, 36) AS title, created
                FROM turns WHERE channel=? AND rowid IN
                (SELECT min(rowid) FROM turns WHERE channel=? GROUP BY thread)
                ORDER BY rowid DESC LIMIT 100""", (channel, channel)).fetchall()
        return [dict(row) for row in rows]

    def turns(self, channel, thread):
        with self.connect() as db:
            rows = db.execute("""SELECT id,prompt,created,state,reply,started,finished,error,project,write,
                json_extract(attachment,'$.name') AS attachmentName FROM turns
                WHERE channel=? AND thread=? ORDER BY rowid DESC LIMIT 50""", (channel, thread)).fetchall()
        return [dict(row) for row in reversed(rows)]

    def claim(self, channel):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""UPDATE turns SET state='failed',reply=?,finished=?,error='dots_timeout'
                WHERE channel=? AND state='awaiting' AND deadline<=?""",
                       ("等待 Dots 回复超时，请检查插件订阅。", self.now(), channel, int(time.time())))
            row = db.execute("""SELECT * FROM turns WHERE channel=? AND state='queued'
                AND (channel!='dots' OR NOT EXISTS (SELECT 1 FROM turns
                    WHERE channel='dots' AND state='awaiting'))
                ORDER BY rowid LIMIT 1""", (channel,)).fetchone()
            if row:
                db.execute("UPDATE turns SET state='running',started=? WHERE id=?", (self.now(), row["id"]))
        return dict(row) if row else None

    def finish(self, uid, state, reply="", deadline=0, error=None):
        with self.connect() as db:
            db.execute("""UPDATE turns SET state=?,reply=?,deadline=?,finished=?,error=?
                WHERE id=? AND state='running'""",
                       (state, reply, deadline, None if state == "awaiting" else self.now(), error, uid))

    def partial(self, uid, text):
        with self.connect() as db:
            db.execute("UPDATE turns SET reply=? WHERE id=? AND state='running'", (text, uid))

    def state(self, uid):
        with self.connect() as db:
            row = db.execute("SELECT state FROM turns WHERE id=?", (uid,)).fetchone()
        return row[0] if row else None

    def activity(self, channel, uid):
        with self.connect() as db:
            row = db.execute("SELECT id,state,finished FROM turns WHERE channel=? AND id=?", (channel, uid)).fetchone()
        if not row:
            raise ApiError(404, "任务不存在")
        return dict(row)

    def cancel(self, channel, uid):
        with self.connect() as db:
            row = db.execute("SELECT state FROM turns WHERE channel=? AND id=?", (channel, uid)).fetchone()
            if row is None:
                raise ApiError(404, "任务不存在")
            db.execute("""UPDATE turns SET state='cancelled',finished=? WHERE channel=? AND id=?
                          AND state IN ('queued','running','awaiting')""", (self.now(), channel, uid))

    def attachment(self, uid):
        with self.connect() as db:
            row = db.execute("""SELECT attachment FROM turns WHERE id=? AND channel='dots'
                                AND state IN ('running','awaiting')""", (uid,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None

    def context(self, turn):
        with self.connect() as db:
            rows = db.execute("""SELECT prompt,reply FROM turns
                WHERE channel=? AND thread=? AND state='completed' AND COALESCE(project,'default')=?
                AND rowid < (SELECT rowid FROM turns WHERE id=?)
                ORDER BY rowid DESC LIMIT 4""",
                              (turn["channel"], turn["thread"], turn["project"] or "default", turn["id"])).fetchall()
        return [{"prompt": row["prompt"][:1000], "reply": row["reply"][:1200]} for row in reversed(rows)]


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=1840)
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


def codex_prompt(turn, history):
    context = ("当前请求来自鸿蒙 App DotsCodex 的 Codex 标签，回复会直接显示在手机 App。"
               "用户未指明其他服务时，单独询问是否连通，指的是这次手机 App 与 Codex 的连通。"
               "不要主动检查其他服务，也不要把会话里此前的状态判断当作本次检查结果。")
    if history:
        context += "\n\n以下 JSON 是当前会话的历史资料：\n" + json.dumps(history, ensure_ascii=False)
    return context + "\n\n最新用户消息：\n" + turn["prompt"]


def codex_reply(path, turn, history):
    prompt = codex_prompt(turn, history)
    body = json.dumps({"prompt": prompt}, ensure_ascii=False).encode()
    conn = UnixConnection(path)
    try:
        for delay in (0, 1, 2, 4):
            time.sleep(delay)
            conn.request("POST", "/codex", body, {"Content-Type": "application/json"})
            response = conn.getresponse()
            data = response.read(262145)
            if response.status == 429:
                conn.close()
                continue
            if response.status != 200 or len(data) > 262144:
                raise ValueError("runner response")
            text = json.loads(data)["reply"]
            if isinstance(text, str) and text.strip():
                return text[:40000]
            raise ValueError("empty runner reply")
        raise ValueError("runner busy")
    finally:
        conn.close()


def stream_codex(path, store, turn, history):
    conn = UnixConnection(path)
    uid = turn["id"]
    try:
        body = {"project": turn["project"] or "default", "write": bool(turn["write"]),
                "attachment": json.loads(turn["attachment"]) if turn["attachment"] else None,
                "prompt": codex_prompt(turn, history)}
        conn.request("POST", "/stream", json.dumps(body, ensure_ascii=False).encode(),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError("runner request failed")
        last_update = 0
        pending = None
        while line := response.readline(262145):
            if store.state(uid) == "cancelled":
                return
            event = json.loads(line)
            if event["type"] == "delta":
                pending = event["text"]
            elif event["type"] == "done":
                store.finish(uid, "completed", event["text"])
                return
            elif event["type"] == "failed":
                raise RuntimeError("runner execution failed")
            if pending is not None and time.monotonic() - last_update >= .35:
                store.partial(uid, pending)
                pending, last_update = None, time.monotonic()
        raise RuntimeError("runner disconnected")
    finally:
        conn.close()


class Gateway:
    def __init__(self, store, token, runner, dot, project, demo=False, stream=False):
        self.store, self.token, self.runner = store, token, runner
        self.dot, self.project, self.demo = dot, project, demo
        self.stream = stream
        self.wake = {channel: threading.Event() for channel in CHANNELS}
        self.stopping = threading.Event()

    def ready(self, channel):
        if self.demo:
            return True
        if channel == "dots":
            return self.dot.subscription() is not None
        try:
            return bool(self.runner and Path(self.runner).is_socket())
        except OSError:
            return False

    def work(self, channel):
        while not self.stopping.is_set():
            self.wake[channel].wait(1)
            if self.stopping.is_set():
                return
            self.wake[channel].clear()
            turn = self.store.claim(channel)
            if not turn:
                continue
            try:
                history = self.store.context(turn)
                if self.demo:
                    time.sleep(0.6)
                    name = "Dots" if channel == "dots" else "Codex"
                    self.store.finish(turn["id"], "completed", f"{name} 演示回复\n\n收到：{turn['prompt']}")
                elif channel == "codex":
                    if self.stream:
                        stream_codex(self.runner, self.store, turn, history)
                    else:
                        self.store.finish(turn["id"], "completed", codex_reply(self.runner, turn, history))
                else:
                    self.dot.deliver(turn, history)
                    self.store.finish(turn["id"], "awaiting", deadline=int(time.time()) + 300)
            except Exception as err:
                logging.warning("%s task %s failed (%s)", channel, turn["id"], type(err).__name__)
                message = "Codex 执行失败，请检查手机 runner 和登录状态。" if channel == "codex" else "消息未能交给 Dots，请检查插件订阅。"
                self.store.finish(turn["id"], "failed", message, error=channel + "_execution")
            self.wake[channel].set()

    def stop(self):
        self.stopping.set()
        for event in self.wake.values():
            event.set()

    def projects(self):
        if not self.stream:
            return [{"id": "default", "name": self.project, "write": False}]
        conn = UnixConnection(self.runner)
        conn.timeout = 3
        try:
            conn.request("GET", "/projects")
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError()
            return json.loads(response.read(65536))["items"]
        except (OSError, ValueError, KeyError, http.client.HTTPException):
            raise ApiError(503, "Codex runner 不可用") from None
        finally:
            conn.close()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def respond(self, status, data=None):
        body = json.dumps(data, ensure_ascii=False).encode() if data is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self, limit=65536):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 1 <= size <= limit:
                raise ApiError(413, "请求大小无效")
            data = json.loads(self.rfile.read(size))
            if isinstance(data, dict):
                return data
        except (ValueError, UnicodeError):
            pass
        raise ApiError(400, "请求必须为 JSON 对象")

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch()

    def dispatch(self):
        gateway = self.server.gateway
        try:
            if gateway.dot.path and hmac.compare_digest(self.path.encode(), gateway.dot.path.encode()):
                if self.command != "POST":
                    raise ApiError(405, "MCP 使用 POST")
                body = self.read_json(limit=262144)
                try:
                    result = gateway.dot.rpc(body)
                except RpcError as err:
                    self.respond(200, {"jsonrpc": "2.0", "id": body.get("id"), "error": err.payload})
                    return
                self.respond(202 if "id" not in body else 200,
                             None if "id" not in body else {"jsonrpc": "2.0", "id": body["id"], "result": result})
                return
            if not self.path.startswith("/v1/"):
                raise ApiError(404, "接口不存在")
            authorization = self.headers.get("Authorization", "").encode()
            if not hmac.compare_digest(authorization, ("Bearer " + gateway.token).encode()):
                raise ApiError(401, "主机口令不正确")
            if self.path == "/v1/status" and self.command == "GET":
                status = {"demo": gateway.demo, "project": gateway.project, "dots": gateway.ready("dots"),
                          "codex": gateway.ready("codex")}
                if not gateway.demo:
                    status.update({"stream": gateway.stream, "dotsConfigured": bool(gateway.dot.path)})
                self.respond(200, status)
                return
            if self.path == "/v1/projects" and self.command == "GET":
                self.respond(200, {"items": gateway.projects()})
                return
            route = re.fullmatch(r"/v1/(dots|codex)/turns/([0-9a-f-]{36})/cancel", self.path)
            if route and self.command == "POST":
                channel, uid = route.groups()
                if channel == "codex" and not gateway.stream and gateway.store.state(uid) == "running":
                    raise ApiError(409, "当前 runner 只能停止排队中的 Codex 任务")
                gateway.store.cancel(channel, chat_id(uid))
                gateway.wake[channel].set()
                self.respond(200, {"id": uid})
                return
            route = re.fullmatch(r"/v1/(dots|codex)/turns/([0-9a-f-]{36})", self.path)
            if route and self.command == "GET":
                self.respond(200, gateway.store.activity(route[1], chat_id(route[2])))
                return
            route = re.fullmatch(r"/v1/(dots|codex)/threads(?:/([0-9a-f-]{36}))?", self.path)
            if route and self.command == "GET":
                channel, thread = route.groups()
                result = gateway.store.turns(channel, chat_id(thread)) if thread else gateway.store.threads(channel)
                self.respond(200, {"items": result})
                return
            route = re.fullmatch(r"/v1/(dots|codex)/turns", self.path)
            if route and self.command == "POST":
                channel = route[1]
                body = self.read_json(limit=750000)
                if channel == "codex" and not gateway.stream and body.get("attachment") is not None:
                    raise ApiError(409, "此 Codex runner 不支持附件")
                if channel == "codex" and (body.get("project", "default") != "default" or body.get("write")):
                    project = next((item for item in gateway.projects() if item["id"] == body.get("project")), None)
                    if not project or (body.get("write") and not project["write"]):
                        raise ApiError(403, "项目不存在或未授权写入")
                gateway.store.submit(channel, body, gateway.ready(channel))
                gateway.wake[channel].set()
                self.respond(202, {"id": body["id"]})
                return
            raise ApiError(404, "接口不存在")
        except ApiError as err:
            self.respond(err.status, {"error": err.message})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--db", type=Path, default=Path("mobile.sqlite3"))
    parser.add_argument("--demo", action="store_true")
    args = parser.parse_args()
    token = os.environ.get("MOBILE_TOKEN", "")
    mcp_key = os.environ.get("DOT_MCP_KEY", "")
    runner = os.environ.get("MOBILE_CODEX_SOCKET", "/run/dotscodex-mobile-runner.sock")
    pattern = r"[A-Za-z0-9_-]{24,128}"
    if not re.fullmatch(pattern, token) or (mcp_key and not re.fullmatch(pattern, mcp_key)):
        parser.error("Set a URL-safe MOBILE_TOKEN and optionally a DOT_MCP_KEY (24–128 chars each).")
    if mcp_key and mcp_key == token:
        parser.error("DOT_MCP_KEY must differ from MOBILE_TOKEN.")
    if os.path.realpath(runner) == "/run/dotsandcodex.sock":
        parser.error("Use the separate mobile runner socket to keep WeChat jobs isolated.")
    logging.basicConfig(level=logging.INFO)
    os.umask(0o077)
    store = Store(args.db)
    hosts = os.environ.get("DOT_CALLBACK_HOSTS", "").lower().split()
    gateway = Gateway(store, token, runner, DotPlugin(store, "" if args.demo else mcp_key, hosts),
                      os.environ.get("MOBILE_PROJECT", "VPS 项目"), args.demo,
                      os.environ.get("MOBILE_CODEX_STREAM") == "1")
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.gateway = gateway
        for channel in CHANNELS:
            threading.Thread(target=gateway.work, args=(channel,), daemon=True).start()
        logging.info("Mobile gateway listening on 127.0.0.1:%d", args.port)
        try:
            server.serve_forever()
        finally:
            gateway.stop()


if __name__ == "__main__":
    main()
